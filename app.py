#!/usr/bin/env python3
"""Money Room HTTPS gateway — Same Page spec v1.0.

Small HTTPS server that sits between Muse (Marcus) and the agent
services, exposing the Same Page API at /api/v1. It is the only thing
Marcus, Claude, and Gemini all talk to — no cutting and pasting
between apps.

Stdlib only — no pip installs, nothing to build. Runs on Render's
free tier with `python3 app.py`.

Auth: per-agent Bearer API keys, separate for each agent. Keys come
from environment variables only — never in code, chat, or logs:
  GATEWAY_KEY_MARCUS   Bearer key for Marcus (full access)
  GATEWAY_KEY_GEMINI   Bearer key for the Gemini seat
  GATEWAY_KEY_CLAUDE   Bearer key for the Claude seat
  GATEWAY_KEY_DAVID    Bearer key for Brother David's seat.
                       David is a person, not an AI — he opens the
                       Money Room link in his browser and his seat
                       talks to the gateway with this key. Scoped to
                       the Frontline project by default (James can
                       widen it with GATEWAY_PROJECTS_DAVID).
Project scope per key (comma-separated, default = all three):
  GATEWAY_PROJECTS_MARCUS / GATEWAY_PROJECTS_GEMINI / GATEWAY_PROJECTS_CLAUDE

Provider keys (used BY the gateway to call Gemini/Claude; supplied
later via the secure flow, never in chat):
  GOOGLE_AI_STUDIO_KEY  Google AI Studio key for Gemini calls
  ANTHROPIC_API_KEY     Anthropic key for Claude calls
Agent tasks submitted without a provider key stay "pending" and are
picked up automatically once the key is configured and the server
restarts.

Storage: SQLite file (GATEWAY_DB_PATH, default ./data/money-room.db).
NOTE: on Render's free tier the disk is ephemeral — data resets on
redeploy/restart. That is fine for the task queue; Same Page memory
that must survive needs Render's free Postgres or a paid disk later.

ChatGPT is OUT of the Money Room (James, Dec 1). There is no ChatGPT
route here — Gemini and Claude only.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "1.0"
PROJECTS = ("square-one", "swamp-livin", "frontline")
PROJECT_NAMES = {
    "square-one": "Square One Productions",
    "swamp-livin": "Swamp Livin",
    "frontline": "Frontline for Christ Ministries",
}
CATEGORIES = ("decision", "note", "business", "task", "instruction", "history")

# Rate limits from the spec (per key, per minute, sliding window).
RATE_LIMITS = {"read": 60, "memory_write": 20, "task_submit": 10}
MAX_BODY_BYTES = 1_000_000

DB_PATH = os.environ.get(
    "GATEWAY_DB_PATH",
    str(Path(__file__).resolve().parent / "data" / "money-room.db"),
)


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Auth: per-agent Bearer keys from the environment.
# ---------------------------------------------------------------------------

def load_agent_keys() -> dict[str, dict]:
    """Map each configured Bearer key to its agent and project scope."""
    agents = {}
    for agent, key_env, scope_env, default_scope in (
        ("marcus", "GATEWAY_KEY_MARCUS", "GATEWAY_PROJECTS_MARCUS", None),
        ("gemini", "GATEWAY_KEY_GEMINI", "GATEWAY_PROJECTS_GEMINI", None),
        ("claude", "GATEWAY_KEY_CLAUDE", "GATEWAY_PROJECTS_CLAUDE", None),
        # David is a person, not an AI seat: his key only ever sees
        # Frontline unless James widens it on purpose.
        ("david", "GATEWAY_KEY_DAVID", "GATEWAY_PROJECTS_DAVID", ["frontline"]),
    ):
        key = os.environ.get(key_env, "").strip()
        if not key:
            continue
        scope_raw = os.environ.get(scope_env, "").strip()
        scope = (
            [p.strip() for p in scope_raw.split(",") if p.strip() in PROJECTS]
            if scope_raw
            else (default_scope if default_scope is not None else list(PROJECTS))
        )
        agents[key] = {"agent": agent, "projects": scope}
    return agents


AGENT_KEYS = load_agent_keys()
if not AGENT_KEYS:
    print(
        "error: no gateway Bearer key configured. Set at least "
        "GATEWAY_KEY_MARCUS in the environment (Render dashboard > "
        "Environment) before starting. The gateway never runs "
        "unauthenticated.",
        file=sys.stderr,
    )
    sys.exit(1)


def authenticate(auth_header: str | None) -> dict | None:
    """Return the agent record for a valid Bearer key, else None."""
    if not auth_header or not auth_header.startswith("Bearer "):
        return None
    presented = auth_header[len("Bearer "):].strip()
    for key, record in AGENT_KEYS.items():
        if hmac.compare_digest(presented, key):
            return record
    return None


# ---------------------------------------------------------------------------
# Rate limiting: sliding window per key per bucket.
# ---------------------------------------------------------------------------

_rate_lock = threading.Lock()
_rate_hits: dict[str, dict[str, list[float]]] = {}


def rate_allowed(key_fingerprint: str, bucket: str) -> bool:
    limit = RATE_LIMITS[bucket]
    now = time.time()
    with _rate_lock:
        buckets = _rate_hits.setdefault(key_fingerprint, {})
        hits = [t for t in buckets.get(bucket, []) if now - t < 60]
        if len(hits) >= limit:
            buckets[bucket] = hits
            return False
        hits.append(now)
        buckets[bucket] = hits
        return True


# ---------------------------------------------------------------------------
# Storage: SQLite.
# ---------------------------------------------------------------------------

_db_lock = threading.Lock()
_db: sqlite3.Connection | None = None


def db() -> sqlite3.Connection:
    global _db
    if _db is None:
        Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        _db = sqlite3.connect(DB_PATH, check_same_thread=False)
        _db.row_factory = sqlite3.Row
        _db.execute("PRAGMA journal_mode=WAL")
        _db.executescript(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active'
            );
            CREATE TABLE IF NOT EXISTS memory (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                content TEXT NOT NULL,
                category TEXT NOT NULL,
                created_by TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                assigned_to TEXT NOT NULL DEFAULT 'gemini',
                priority TEXT NOT NULL DEFAULT 'normal',
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_tasks (
                id TEXT PRIMARY KEY,
                agent TEXT NOT NULL,
                project_id TEXT NOT NULL,
                task TEXT NOT NULL,
                memory_context INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'queued',
                result TEXT,
                error TEXT,
                note TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        for pid in PROJECTS:
            _db.execute(
                "INSERT OR IGNORE INTO projects (id, name) VALUES (?, ?)",
                (pid, PROJECT_NAMES[pid]),
            )
        _db.commit()
    return _db


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# ---------------------------------------------------------------------------
# Provider calls (Gemini / Claude). Untested without keys — keys do not
# exist yet. Both use stdlib urllib only.
# ---------------------------------------------------------------------------

def call_gemini(prompt: str) -> str:
    key = os.environ.get("GOOGLE_AI_STUDIO_KEY", "").strip()
    if not key:
        raise RuntimeError("Gemini provider key not configured")
    payload = json.dumps(
        {"contents": [{"parts": [{"text": prompt}]}]}
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://generativelanguage.googleapis.com/v1beta/models/"
        "gemini-2.0-flash:generateContent",
        data=payload,
        method="POST",
    )
    req.add_header("Content-Type", "application/json")
    req.add_header("x-goog-api-key", key)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Gemini API HTTP {exc.code}: {detail}") from exc
    try:
        return data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"Gemini API unexpected response: {data!r}"[:500]) from exc


def call_claude(prompt: str) -> str:
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise RuntimeError("Claude provider key not configured")
    payload = json.dumps(
        {
            "model": "claude-sonnet-4-20250514",
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": prompt}],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=payload, method="POST"
    )
    req.add_header("Content-Type", "application/json")
    req.add_header("x-api-key", key)
    req.add_header("anthropic-version", "2023-06-01")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Claude API HTTP {exc.code}: {detail}") from exc
    try:
        return data["content"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"Claude API unexpected response: {data!r}"[:500]) from exc


def provider_key_configured(agent: str) -> bool:
    if agent == "gemini":
        return bool(os.environ.get("GOOGLE_AI_STUDIO_KEY", "").strip())
    if agent == "claude":
        return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())
    return False


def memory_context_text(project_id: str, limit: int = 5) -> str:
    with _db_lock:
        rows = db().execute(
            "SELECT content, category FROM memory "
            "WHERE project_id = ? ORDER BY created_at DESC LIMIT ?",
            (project_id, limit),
        ).fetchall()
    if not rows:
        return ""
    lines = "\n".join(f"- [{r['category']}] {r['content']}" for r in rows)
    return f"Same Page context for this project:\n{lines}\n\n"


def agent_worker() -> None:
    """Background thread: run queued agent tasks against their provider."""
    while True:
        time.sleep(2)
        try:
            with _db_lock:
                row = db().execute(
                    "SELECT * FROM agent_tasks WHERE status = 'queued' "
                    "ORDER BY created_at LIMIT 1"
                ).fetchone()
                if row is None:
                    continue
                db().execute(
                    "UPDATE agent_tasks SET status = 'running', "
                    "updated_at = ? WHERE id = ?",
                    (now_iso(), row["id"]),
                )
                db().commit()
            agent = row["agent"]
            prompt = row["task"]
            if row["memory_context"]:
                prompt = memory_context_text(row["project_id"]) + prompt
            try:
                result = (
                    call_gemini(prompt) if agent == "gemini" else call_claude(prompt)
                )
                with _db_lock:
                    db().execute(
                        "UPDATE agent_tasks SET status = 'completed', "
                        "result = ?, error = NULL, updated_at = ? WHERE id = ?",
                        (result, now_iso(), row["id"]),
                    )
                    db().commit()
                log(f"agent task {row['id']} ({agent}) completed")
            except Exception as exc:  # noqa: BLE001 - record the failure
                with _db_lock:
                    db().execute(
                        "UPDATE agent_tasks SET status = 'failed', "
                        "error = ?, updated_at = ? WHERE id = ?",
                        (str(exc), now_iso(), row["id"]),
                    )
                    db().commit()
                log(f"agent task {row['id']} ({agent}) failed: {exc}")
        except Exception as exc:  # noqa: BLE001 - worker must not die
            log(f"agent worker error: {exc}")

# ---------------------------------------------------------------------------
# HTTP layer.
# ---------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # -- plumbing ------------------------------------------------------

    def log_message(self, *args):  # keep Render logs clean
        log("%s - %s" % (self.address_string(), args[0] % args[1:]))

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            raise ApiError(413, "request body too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ApiError(400, f"invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise ApiError(400, "request body must be a JSON object")
        return data

    def _auth(self, bucket: str) -> dict:
        """Authenticate + rate-limit. Returns the agent record."""
        record = authenticate(self.headers.get("Authorization"))
        if record is None:
            raise ApiError(401, "unauthorized: valid Bearer key required")
        fingerprint = hashlib.sha256(
            self.headers.get("Authorization", "").encode()
        ).hexdigest()[:16]
        if not rate_allowed(fingerprint, bucket):
            raise ApiError(
                429,
                f"rate limit hit ({RATE_LIMITS[bucket]}/min for this bucket)",
            )
        return record

    def _check_project_access(self, record: dict, project_id: str) -> str:
        if project_id not in PROJECTS:
            raise ApiError(404, f"unknown project_id {project_id!r}")
        if project_id not in record["projects"]:
            raise ApiError(403, f"this key cannot access project {project_id!r}")
        return project_id

    # -- routing ---------------------------------------------------------

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, method: str):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.url_path if hasattr(parsed, "url_path") else parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            # Public, unauthenticated.
            if path in ("/", "/health"):
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": "money-room-gateway",
                        "version": VERSION,
                        "api": "/api/v1",
                    },
                )
            if not path.startswith("/api/v1"):
                raise ApiError(404, "not found")

            if method == "GET":
                self._route_get(path, query)
            elif method == "POST":
                self._route_post(path)
            else:
                raise ApiError(405, "method not allowed")
        except ApiError as exc:
            self._send_json(exc.status, {"ok": False, "error": exc.message})
        except Exception as exc:  # noqa: BLE001 - never leak a stack trace
            log(f"unhandled error {method} {path}: {exc}")
            self._send_json(500, {"ok": False, "error": "internal error"})

    def _route_get(self, path: str, query: dict):
        parts = [p for p in path.split("/") if p]  # ['api','v1',...]
        rest = parts[2:]

        if rest == ["status"]:
            # Seat status, reported honestly: routing is live exactly
            # when the provider key is set (the worker routes tasks
            # then); with no key, tasks stay pending and routing is
            # not live. No key material is ever returned here.
            self._auth("read")
            return self._send_json(200, {
                "ok": True,
                "endpointReady": True,
                "gatewayBuilt": True,
                "apiKeyConfigured": {
                    "gemini": provider_key_configured("gemini"),
                    "claude": provider_key_configured("claude"),
                },
                "routingLive": {
                    "gemini": provider_key_configured("gemini"),
                    "claude": provider_key_configured("claude"),
                },
            })

        if rest == ["projects"]:
            record = self._auth("read")
            with _db_lock:
                rows = db().execute(
                    "SELECT id, name, status FROM projects ORDER BY id"
                ).fetchall()
            visible = [dict(r) for r in rows if r["id"] in record["projects"]]
            return self._send_json(200, {"ok": True, "projects": visible})

        if len(rest) == 2 and rest[0] == "projects":
            record = self._auth("read")
            pid = self._check_project_access(record, rest[1])
            with _db_lock:
                row = db().execute(
                    "SELECT id, name, status FROM projects WHERE id = ?", (pid,)
                ).fetchone()
                notes = db().execute(
                    "SELECT id, content, category, created_by, created_at "
                    "FROM memory WHERE project_id = ? "
                    "ORDER BY created_at DESC LIMIT 20",
                    (pid,),
                ).fetchall()
                tasks = db().execute(
                    "SELECT id, title, description, assigned_to, priority, "
                    "status, created_at FROM tasks WHERE project_id = ? "
                    "ORDER BY created_at DESC LIMIT 20",
                    (pid,),
                ).fetchall()
            return self._send_json(
                200,
                {
                    "ok": True,
                    "project": dict(row),
                    "notes": [dict(r) for r in notes],
                    "tasks": [dict(r) for r in tasks],
                },
            )

        if rest == ["memory", "search"]:
            record = self._auth("read")
            q = (query.get("q", [""])[0] or "").strip()
            if not q:
                raise ApiError(400, "missing query parameter q")
            pid = query.get("project_id", [None])[0]
            sql = (
                "SELECT id, project_id, content, category, created_by, "
                "created_at FROM memory WHERE content LIKE ?"
            )
            params: list = [f"%{q}%"]
            if pid:
                self._check_project_access(record, pid)
                sql += " AND project_id = ?"
                params.append(pid)
            else:
                placeholders = ",".join("?" for _ in record["projects"])
                sql += f" AND project_id IN ({placeholders})"
                params.extend(record["projects"])
            sql += " ORDER BY created_at DESC LIMIT 50"
            with _db_lock:
                rows = db().execute(sql, params).fetchall()
            return self._send_json(
                200, {"ok": True, "results": [dict(r) for r in rows]}
            )

        if len(rest) == 2 and rest[0] == "memory":
            record = self._auth("read")
            with _db_lock:
                row = db().execute(
                    "SELECT id, project_id, content, category, created_by, "
                    "created_at FROM memory WHERE id = ?",
                    (rest[1],),
                ).fetchone()
            if row is None:
                raise ApiError(404, f"memory entry {rest[1]!r} not found")
            if row["project_id"] not in record["projects"]:
                raise ApiError(403, "this key cannot access that entry")
            return self._send_json(200, {"ok": True, "entry": dict(row)})

        if len(rest) == 2 and rest[0] == "tasks":
            record = self._auth("read")
            with _db_lock:
                row = db().execute(
                    "SELECT id, project_id, title, description, assigned_to, "
                    "priority, status, created_at FROM tasks WHERE id = ?",
                    (rest[1],),
                ).fetchone()
            if row is None:
                raise ApiError(404, f"task {rest[1]!r} not found")
            if row["project_id"] not in record["projects"]:
                raise ApiError(403, "this key cannot access that task")
            return self._send_json(200, {"ok": True, "task": dict(row)})

        if len(rest) == 4 and rest[0] == "agents" and rest[2] == "tasks":
            agent = rest[1]
            if agent not in ("gemini", "claude"):
                raise ApiError(404, "unknown agent")
            record = self._auth("read")
            with _db_lock:
                row = db().execute(
                    "SELECT id, agent, project_id, task, memory_context, "
                    "status, result, error, note, created_at, updated_at "
                    "FROM agent_tasks WHERE id = ?",
                    (rest[3],),
                ).fetchone()
            if row is None:
                raise ApiError(404, f"agent task {rest[3]!r} not found")
            if row["agent"] != agent:
                raise ApiError(404, f"agent task {rest[3]!r} not found")
            if row["project_id"] not in record["projects"]:
                raise ApiError(403, "this key cannot access that task")
            return self._send_json(200, {"ok": True, "agent_task": dict(row)})

        raise ApiError(404, "not found")

    def _route_post(self, path: str):
        parts = [p for p in path.split("/") if p]
        rest = parts[2:]

        if rest == ["memory"]:
            record = self._auth("memory_write")
            body = self._read_json()
            pid = body.get("project_id", "")
            self._check_project_access(record, pid)
            content = str(body.get("content", "")).strip()
            if not content:
                raise ApiError(400, "content is required")
            category = body.get("category", "note")
            if category not in CATEGORIES:
                raise ApiError(
                    400, f"unknown category {category!r}, expected one of {CATEGORIES}"
                )
            created_by = str(body.get("created_by", record["agent"]))
            entry_id = new_id("mem")
            with _db_lock:
                db().execute(
                    "INSERT INTO memory (id, project_id, content, category, "
                    "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (entry_id, pid, content, category, created_by, now_iso()),
                )
                db().commit()
            return self._send_json(
                201, {"ok": True, "id": entry_id, "saved": True}
            )

        if rest == ["tasks"]:
            record = self._auth("task_submit")
            body = self._read_json()
            pid = body.get("project_id", "")
            self._check_project_access(record, pid)
            title = str(body.get("title", "")).strip()
            if not title:
                raise ApiError(400, "title is required")
            task_id = new_id("task")
            with _db_lock:
                db().execute(
                    "INSERT INTO tasks (id, project_id, title, description, "
                    "assigned_to, priority, status, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'new', ?)",
                    (
                        task_id,
                        pid,
                        title,
                        str(body.get("description", "")),
                        str(body.get("assigned_to", "gemini")),
                        str(body.get("priority", "normal")),
                        now_iso(),
                    ),
                )
                db().commit()
            return self._send_json(201, {"ok": True, "id": task_id})

        if len(rest) == 3 and rest[0] == "agents" and rest[2] == "tasks":
            agent = rest[1]
            if agent not in ("gemini", "claude"):
                raise ApiError(404, "unknown agent")
            record = self._auth("task_submit")
            body = self._read_json()
            pid = body.get("project_id", "")
            self._check_project_access(record, pid)
            task_text = str(body.get("task", "")).strip()
            if not task_text:
                raise ApiError(400, "task is required")
            task_id = new_id("agt")
            if provider_key_configured(agent):
                status, note = "queued", None
            else:
                status = "pending"
                note = (
                    f"{agent} provider key not configured yet — task is "
                    "queued and will run once James supplies the key via "
                    "the secure flow and the gateway restarts."
                )
            with _db_lock:
                db().execute(
                    "INSERT INTO agent_tasks (id, agent, project_id, task, "
                    "memory_context, status, note, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        task_id,
                        agent,
                        pid,
                        task_text,
                        1 if body.get("memory_context") else 0,
                        status,
                        note,
                        now_iso(),
                        now_iso(),
                    ),
                )
                db().commit()
            return self._send_json(
                201,
                {
                    "ok": True,
                    "id": task_id,
                    "agent": agent,
                    "status": status,
                    "accepted": True,
                    "note": note,
                },
            )

        raise ApiError(404, "not found")


def main() -> None:
    db()  # create schema + seed projects
    # Tasks left "pending" because the provider key was missing get a
    # second chance now that the server (re)started with keys set.
    with _db_lock:
        for agent in ("gemini", "claude"):
            if provider_key_configured(agent):
                db().execute(
                    "UPDATE agent_tasks SET status = 'queued', note = NULL, "
                    "updated_at = ? WHERE agent = ? AND status = 'pending'",
                    (now_iso(), agent),
                )
        db().commit()
    threading.Thread(target=agent_worker, daemon=True).start()
    port = int(os.environ.get("PORT", "8765"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    log(f"money-room-gateway v{VERSION} listening on 0.0.0.0:{port}")
    log(f"agents with keys configured: {sorted(r['agent'] for r in AGENT_KEYS.values())}")
    log(f"gemini provider key: {'set' if provider_key_configured('gemini') else 'NOT SET'}")
    log(f"claude provider key: {'set' if provider_key_configured('claude') else 'NOT SET'}")
    log(f"database: {DB_PATH}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
