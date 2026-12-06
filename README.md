# Money Room gateway

Small HTTPS server for the Money Room (Same Page spec v1.0). It is the
only thing Marcus, Claude, and Gemini all talk to. Python stdlib only
— no pip installs, nothing to build.

## Files

| File | What it is |
|---|---|
| `app.py` | The gateway. All `/api/v1` endpoints, per-agent Bearer auth, SQLite store, Gemini/Claude task queue + worker. |
| `render.yaml` | Render web service, free tier. Secrets are `sync: false` — set them in the dashboard, never here. |
| `requirements.txt` | Empty on purpose (stdlib only). |
| `test_gateway.py` | Local test — 33 checks, no real keys, no provider calls. Run `python3 test_gateway.py`. |

## Endpoints (`/api/v1`)

- `GET /projects` — list projects this key can access
- `GET /projects/{square-one|swamp-livin|frontline}` — one project, notes + tasks
- `GET /memory/search?q=&project_id=` — search Same Page memory
- `GET /memory/{id}` — read one memory entry
- `POST /memory` — write one Same Page entry (category: decision/note/business/task/instruction/history)
- `POST /tasks` — create a task in a project
- `GET /tasks/{id}` — read task status
- `POST /agents/gemini/tasks` / `GET /agents/gemini/tasks/{id}` — Gemini tasks
- `POST /agents/claude/tasks` / `GET /agents/claude/tasks/{id}` — Claude tasks
- `GET /` and `GET /health` — public, no auth (Render health check)

No ChatGPT route — ChatGPT is out of the Money Room (James, Dec 1).
The server never issues redirects. Rate limits per key per minute:
reads 60, memory writes 20, task submissions 10.

## Auth

Four Bearer keys, from the environment only:

- `GATEWAY_KEY_MARCUS` — Marcus, full access to all 3 projects
- `GATEWAY_KEY_GEMINI` — the Gemini seat's key
- `GATEWAY_KEY_CLAUDE` — the Claude seat's key
- `GATEWAY_KEY_DAVID` — Brother David's seat key. David is a person,
  not an AI: he opens the Money Room link in his browser and his seat
  talks to the gateway with this key. Scoped to the Frontline project
  by default — widen only on purpose with `GATEWAY_PROJECTS_DAVID`.
  David uses the same project / memory / task endpoints as the other
  keys (no AI-agent route — there is nothing to call for a person);
  he can also queue jobs for Gemini/Claude on Frontline through the
  `/agents/.../tasks` endpoints.

Optional per-key project scope, e.g. `GATEWAY_PROJECTS_GEMINI=square-one`.
The server refuses to start with no keys set — it never runs
unauthenticated. Generate keys with `openssl rand -hex 32`.

Provider keys (used by the gateway to call Gemini/Claude):

- `GOOGLE_AI_STUDIO_KEY` — James's Google AI Studio key
- `ANTHROPIC_API_KEY` — James's Anthropic key

Leave them unset until James supplies them via the secure flow.
Agent tasks submitted without a provider key stay `pending` with an
honest note, and run automatically once the key is set and the
service restarts.

## Deploy (James's step)

1. Sign in to **render.com** (or make a free account — email + password, no card for the free tier).
2. Make a GitHub repo holding this folder's files at its root (`app.py`, `render.yaml`, `requirements.txt`) and push it. (The folder is already a git repo, committed — see below.)
3. In Render: **New → Web Service → connect that repo → pick the Free plan**.
4. When Render asks for environment variables, paste in four long random keys for `GATEWAY_KEY_MARCUS`, `GATEWAY_KEY_GEMINI`, `GATEWAY_KEY_CLAUDE`, `GATEWAY_KEY_DAVID`. Leave the two provider keys blank for now.
5. Hit **Deploy**. Render gives the service a free address like `https://money-room-gateway.onrender.com`.
6. That address + `/api/v1` goes into `../config.json` as `base_url`, then the `custom.money-room` connection gets registered (secure flow, Marcus's key).

## Free-tier limits (honest)

- The service sleeps after ~15 min idle; the first request after that takes ~30–60s to wake it.
- The disk is ephemeral: the SQLite file resets on redeploy/restart. Same Page memory kept only here can be lost. For durable memory, move to Render's free Postgres (90-day expiry) or a paid disk later — the schema is plain SQL and ports cleanly.

## Local test

```bash
python3 test_gateway.py   # 33 checks, placeholder keys, scratch DB
```

Verified Dec 6: 33/33 pass — auth 401s, project boundaries (403),
memory/task round-trips, agent tasks pending without provider keys,
ChatGPT route 404s, read rate limit trips at 60/min with a 429.
Provider calls (Gemini/Claude) are NOT tested — no keys exist yet.
