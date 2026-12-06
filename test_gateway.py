#!/usr/bin/env python3
"""Local test for the Money Room gateway — no real keys, no network
calls to providers. Starts app.py on a scratch port with placeholder
Bearer keys and exercises every endpoint, including auth failures,
project boundaries, and rate limits.

Usage: python3 test_gateway.py
Exit 0 = all checks passed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PORT = 18765
BASE = f"http://127.0.0.1:{PORT}"

MARCUS = "test-marcus-key-aaa"
GEMINI = "test-gemini-key-bbb"
CLAUDE = "test-claude-key-ccc"
DAVID = "test-david-key-ddd"

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}")


def call(method: str, path: str, key: str | None = None, body: dict | None = None):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode())
        except Exception:
            payload = {"error": exc.reason}
        return exc.code, payload
    except Exception as exc:  # noqa: BLE001
        return 0, {"error": str(exc)}


def main() -> int:
    env = dict(os.environ)
    env.update(
        {
            "PORT": str(PORT),
            "GATEWAY_DB_PATH": str(HERE / "data" / "test-money-room.db"),
            "GATEWAY_KEY_MARCUS": MARCUS,
            "GATEWAY_KEY_GEMINI": GEMINI,
            "GATEWAY_KEY_CLAUDE": CLAUDE,
            "GATEWAY_KEY_DAVID": DAVID,
            # David is scoped to Frontline by default (no env override).
            # Gemini seat scoped to one project on purpose, to test boundaries.
            "GATEWAY_PROJECTS_GEMINI": "square-one",
        }
    )
    db_file = Path(env["GATEWAY_DB_PATH"])
    if db_file.exists():
        db_file.unlink()
    for suffix in ("-wal", "-shm"):
        p = Path(str(db_file) + suffix)
        if p.exists():
            p.unlink()

    proc = subprocess.Popen(
        [sys.executable, "app.py"],
        cwd=HERE,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        # Wait for health.
        up = False
        for _ in range(50):
            status, _ = call("GET", "/health")
            if status == 200:
                up = True
                break
            time.sleep(0.1)
        check("server starts and /health answers", up)
        if not up:
            return 1

        status, body = call("GET", "/")
        check("GET / returns service info", status == 200 and body.get("service") == "money-room-gateway", str(body))

        # Auth failures.
        status, _ = call("GET", "/api/v1/projects")
        check("no key -> 401", status == 401, f"got {status}")
        status, _ = call("GET", "/api/v1/projects", key="wrong-key")
        check("wrong key -> 401", status == 401, f"got {status}")

        # Projects.
        status, body = call("GET", "/api/v1/projects", key=MARCUS)
        check(
            "marcus lists 3 projects",
            status == 200 and len(body.get("projects", [])) == 3,
            str(body),
        )
        status, body = call("GET", "/api/v1/projects/square-one", key=MARCUS)
        check(
            "marcus reads one project",
            status == 200 and body["project"]["name"] == "Square One Productions",
            str(body)[:120],
        )
        status, _ = call("GET", "/api/v1/projects/nope", key=MARCUS)
        check("unknown project -> 404", status == 404, f"got {status}")

        # Project boundary: gemini key is scoped to square-one only.
        status, _ = call("GET", "/api/v1/projects/swamp-livin", key=GEMINI)
        check("scoped key blocked from other project -> 403", status == 403, f"got {status}")
        status, _ = call("GET", "/api/v1/projects/square-one", key=GEMINI)
        check("scoped key allowed its own project", status == 200, f"got {status}")

        # Memory round-trip.
        status, body = call(
            "POST", "/api/v1/memory", key=MARCUS,
            body={"project_id": "square-one", "content": "Test note: Beat Kit Vol 2 is live.", "category": "note"},
        )
        mem_id = body.get("id")
        check("memory create -> 201 with id", status == 201 and bool(mem_id), str(body))
        status, body = call("GET", f"/api/v1/memory/{mem_id}", key=MARCUS)
        check("memory read back", status == 200 and "Beat Kit" in body["entry"]["content"], str(body)[:120])
        status, body = call("GET", "/api/v1/memory/search?q=Beat%20Kit", key=MARCUS)
        check("memory search finds it", status == 200 and len(body["results"]) == 1, str(body)[:120])
        status, body = call("GET", "/api/v1/memory/search?q=Beat%20Kit&project_id=swamp-livin", key=MARCUS)
        check("memory search scoped to other project finds nothing", status == 200 and body["results"] == [], str(body))
        status, _ = call(
            "POST", "/api/v1/memory", key=MARCUS,
            body={"project_id": "square-one", "content": "x", "category": "bogus"},
        )
        check("bad category -> 400", status == 400, f"got {status}")
        status, _ = call("GET", "/api/v1/memory/mem_doesnotexist", key=MARCUS)
        check("missing memory entry -> 404", status == 404, f"got {status}")

        # Tasks round-trip.
        status, body = call(
            "POST", "/api/v1/tasks", key=MARCUS,
            body={"project_id": "frontline", "title": "Draft Frontline ad", "assigned_to": "gemini"},
        )
        task_id = body.get("id")
        check("task create -> 201 with id", status == 201 and bool(task_id), str(body))
        status, body = call("GET", f"/api/v1/tasks/{task_id}", key=MARCUS)
        check("task read back", status == 200 and body["task"]["title"] == "Draft Frontline ad", str(body)[:120])

        # Agent tasks without provider keys -> pending, honest note.
        status, body = call(
            "POST", "/api/v1/agents/gemini/tasks", key=MARCUS,
            body={"project_id": "square-one", "task": "Summarize the latest notes.", "memory_context": True},
        )
        agt_id = body.get("id")
        check(
            "gemini task accepted as pending (no provider key)",
            status == 201 and body.get("status") == "pending" and "not configured" in (body.get("note") or ""),
            str(body),
        )
        status, body = call("GET", f"/api/v1/agents/gemini/tasks/{agt_id}", key=MARCUS)
        check(
            "gemini task read shows pending",
            status == 200 and body["agent_task"]["status"] == "pending",
            str(body)[:160],
        )
        status, body = call(
            "POST", "/api/v1/agents/claude/tasks", key=MARCUS,
            body={"project_id": "square-one", "task": "Draft a script."},
        )
        check(
            "claude task accepted as pending (no provider key)",
            status == 201 and body.get("status") == "pending",
            str(body),
        )
        status, _ = call(
            "POST", "/api/v1/agents/chatgpt/tasks", key=MARCUS,
            body={"project_id": "square-one", "task": "x"},
        )
        check("chatgpt route does not exist -> 404", status == 404, f"got {status}")

        # Seat status: honest flags, no provider keys yet.
        status, body = call("GET", "/api/v1/status", key=MARCUS)
        check(
            "status reports seat flags honestly (no keys yet)",
            status == 200
            and body.get("endpointReady") is True
            and body.get("gatewayBuilt") is True
            and body.get("apiKeyConfigured") == {"gemini": False, "claude": False}
            and body.get("routingLive") == {"gemini": False, "claude": False},
            str(body),
        )
        status, _ = call("GET", "/api/v1/status")
        check("status needs a key -> 401", status == 401, f"got {status}")

        # David's seat: Frontline only by default.
        status, body = call("GET", "/api/v1/projects", key=DAVID)
        check(
            "david lists 1 project (frontline only)",
            status == 200
            and [p["id"] for p in body.get("projects", [])] == ["frontline"],
            str(body),
        )
        status, _ = call("GET", "/api/v1/projects/square-one", key=DAVID)
        check("david blocked from square-one -> 403", status == 403, f"got {status}")
        status, body = call("GET", "/api/v1/projects/frontline", key=DAVID)
        check(
            "david reads the frontline project",
            status == 200 and body["project"]["name"] == "Frontline for Christ Ministries",
            str(body)[:120],
        )
        status, body = call(
            "POST", "/api/v1/tasks", key=DAVID,
            body={"project_id": "frontline", "title": "Call James about the domain", "assigned_to": "david"},
        )
        david_task_id = body.get("id")
        check("david creates a frontline task -> 201", status == 201 and bool(david_task_id), str(body))
        status, body = call("GET", f"/api/v1/tasks/{david_task_id}", key=DAVID)
        check("david reads his task back", status == 200 and body["task"]["title"] == "Call James about the domain", str(body)[:120])
        status, _ = call(
            "POST", "/api/v1/tasks", key=DAVID,
            body={"project_id": "square-one", "title": "x"},
        )
        check("david blocked from creating a square-one task -> 403", status == 403, f"got {status}")
        status, body = call(
            "POST", "/api/v1/memory", key=DAVID,
            body={"project_id": "frontline", "content": "Test note from David: domain is paid.", "category": "note", "created_by": "david"},
        )
        check("david writes frontline memory -> 201", status == 201 and bool(body.get("id")), str(body))
        status, _ = call(
            "POST", "/api/v1/memory", key=DAVID,
            body={"project_id": "square-one", "content": "x", "category": "note"},
        )
        check("david blocked from writing square-one memory -> 403", status == 403, f"got {status}")

        # Bad JSON / bad method surface.
        status, _ = call("GET", "/api/v1/nowhere", key=MARCUS)
        check("unknown route -> 404", status == 404, f"got {status}")

        # Rate limit: reads allow 60/min per key. Use the claude key
        # (fresh bucket) and hammer it.
        limited = False
        for _ in range(65):
            status, _ = call("GET", "/api/v1/projects", key=CLAUDE)
            if status == 429:
                limited = True
                break
        check("read rate limit trips at 60/min -> 429", limited)

        passed = sum(1 for _, ok, _ in CHECKS if ok)
        print(f"\n{passed}/{len(CHECKS)} checks passed")
        return 0 if passed == len(CHECKS) else 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
