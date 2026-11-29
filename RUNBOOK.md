# CASE Platform — Runbook

Zero-to-running for the unified CASE stack:

- **One backend** — FastAPI in `backend/` (security, workflow engine, AI intent, audit)
- **One database** — PostgreSQL 16, shared by every module
- **One dashboard** — React + Vite in `dashboard/`

`template-module/` is gone: there is no Node API and no auth gateway. Every
route lives under `/api` on the FastAPI app.

| Component | Where | Address |
|---|---|---|
| PostgreSQL 16 | Compose service `postgres` | `127.0.0.1:5433`, database `case_workflow_db` |
| FastAPI | `backend/` | `http://127.0.0.1:8000` |
| React dashboard | `dashboard/` | `http://localhost:5174` |

```text
Browser :5174 ── /api/* ──▶ Vite proxy ──▶ FastAPI :8000 ──▶ PostgreSQL :5433
```

The browser only talks to `:5174`, so cookies and CORS stay on one origin. Use
`127.0.0.1` (not `localhost`) in the database URLs: on Windows `localhost`
resolves to IPv6 first and psycopg's async connect hangs.

---

## 1. One-Time Setup (Fresh Clone)

### Prerequisites

| Tool | Version | Check |
|---|---|---|
| Python | 3.11+ | `python --version` |
| Node.js | 22.12+ (Vite 8) | `node -v` |
| npm | 10+ | `npm -v` |
| Docker Desktop | current, Compose v2 | `docker compose version` |
| Google OAuth Web client | for sign-in | Google Cloud Console |
| Ollama | optional, AI drafting | `ollama list` |
| Tesseract | optional, scanned intake | `tesseract --version` |

### 1.1 Backend dependencies

```bash
cd backend
python -m venv .venv
source .venv/bin/activate        # macOS / Linux / Git Bash
.venv\Scripts\Activate.ps1       # Windows PowerShell
pip install -r requirements.txt
```

Optional: `start-dev` (Section 2) creates `.venv` and installs requirements when
the venv is missing or `requirements.txt` is newer than the last install.

### 1.2 Dashboard dependencies

```bash
cd dashboard
npm ci
```

`start-dev` runs `npm ci` for you when `dashboard/node_modules` is missing.

### 1.3 Environment file

```bash
cp backend/.env.example backend/.env
```

Edit `backend/.env` (never commit it). The shipped defaults already use port
`5433` and the `case_workflow_db` database. Fill these in:

| Key | Value |
|---|---|
| `DATABASE_URL` | `postgresql://case_app:case_app_dev@127.0.0.1:5433/case_workflow_db` |
| `CASE_MIGRATION_URL` | `postgresql://case_owner:case_owner_dev@127.0.0.1:5433/case_workflow_db` |
| `CASE_WORKSPACE_ID` | keep the template UUID |
| `AUTH_JWT_SECRET` | long random string |
| `VAULT_MASTER_KEY` | exactly 32 bytes, hex (64 characters) |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Google OAuth Web client |

Generate the two secrets (same commands in PowerShell, Git Bash, macOS, Linux):

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"   # AUTH_JWT_SECRET
python -c "import secrets; print(secrets.token_hex(32))"       # VAULT_MASTER_KEY
```

`VAULT_MASTER_KEY` encrypts every stored integration credential. Changing it
makes existing vault rows unreadable (members must reconnect), so keep it.

SMTP is optional: with `AUTH_DEV_LOG_MAGIC_LINKS=true` and blank `SMTP_*`,
invitation links are printed in the backend log.

### 1.4 Google OAuth redirect URI

In Google Cloud Console → APIs & Services → Credentials → your **Web** client →
**Authorized redirect URIs**, add exactly:

```text
http://localhost:5174/api/auth/google/callback
```

and keep these in `backend/.env`:

```dotenv
AUTH_GOOGLE_REDIRECT_URI=http://localhost:5174/api/auth/google/callback
AUTH_PUBLIC_URL=http://localhost:5174
DASHBOARD_URL=http://localhost:5174
```

The callback travels through the Vite proxy to FastAPI on `:8000`, so the
browser stays on one origin. A `:8000` callback also works, but then
`AUTH_GOOGLE_REDIRECT_URI` and the console entry must both say `:8000`.

---

## 2. Everyday Startup (1 Command)

Both options start PostgreSQL for you. Choose one.

### Option A — local hot reload (recommended for development)

```powershell
.\start-dev.ps1
```

```bash
./start-dev.sh
```

One command does all of this:

1. checks `backend/.env` exists and warns about empty/placeholder secrets;
2. creates `backend/.venv` and installs requirements if missing or changed;
3. runs `npm ci` if `dashboard/node_modules` is missing;
4. `docker compose up -d postgres`, then waits for the container to report
   **healthy** before going on;
5. runs `python -m src.storage.migrate` and `checkpoint_setup` — **migrations
   run automatically and are safe to re-run**: applied files are recorded in
   `schema_migrations` and skipped, only new `.sql` files are applied;
6. starts FastAPI on `http://127.0.0.1:8000` **with reload** and Vite on
   `http://localhost:5174` **with HMR**.

Open `http://localhost:5174`. Edit Python or React files and each side reloads.
`Ctrl+C` stops both apps; PostgreSQL keeps running (see Section 4 to stop it).

If the default ports are taken, move both:

```powershell
$env:API_PORT=8010; $env:WEB_PORT=5184; .\start-dev.ps1
```

```bash
API_PORT=8010 WEB_PORT=5184 ./start-dev.sh
```

The script points the Vite proxy at the chosen API port.

### Option B — all-in-one Docker (no local Python or Node)

```bash
cp backend/.env.example backend/.env    # once, then edit it
docker compose up -d --build
```

What Compose does:

1. starts `postgres` and waits for its health check;
2. starts `backend`, which runs `python -m src.storage.migrate` and
   `checkpoint_setup` before uvicorn — so the tables exist before the API
   answers;
3. starts `dashboard` only after the backend `/health` check passes, and serves
   Vite on `:5174` with `/api` proxied to `http://backend:8000`.

The first build takes a few minutes.

```bash
docker compose logs -f backend     # migrations + API log
docker compose ps                  # health of all three services
docker compose up -d --build       # rebuild after pulling
```

### Verify

```bash
curl http://127.0.0.1:8000/health
# {"status":"ok","database":true,"workflow":true}
```

`http://localhost:5174` should show the sign-in screen.

---

## 3. First-Time Root Admin Bootstrap

Sign-in is Google-only, and the first admin has to exist before anyone can
invite the rest.

**Automatic:** if the `operators` table is empty, the first Google sign-in
becomes the root **admin**.

**Explicit seed (works on an existing database too):** insert the Google account
email as an admin, then sign in with that same address:

```bash
docker compose exec postgres psql -U postgres -d case_workflow_db -c "INSERT INTO operators (operator_id, display_name, role, email) VALUES ('root-admin', 'Root Admin', 'admin', 'you@example.com') ON CONFLICT DO NOTHING;"
```

Or from the host, through the published port `5433`:

```bash
psql "postgresql://case_owner:case_owner_dev@127.0.0.1:5433/case_workflow_db" -c "INSERT INTO operators (operator_id, display_name, role, email) VALUES ('root-admin', 'Root Admin', 'admin', 'you@example.com') ON CONFLICT DO NOTHING;"
```

Replace `you@example.com` with the Google account you will sign in with. On the
first sign-in the Google account is linked to that row (email match is
case-insensitive) and keeps the `admin` role.

Check the roster:

```bash
docker compose exec postgres psql -U postgres -d case_workflow_db -c "SELECT operator_id, email, role, revoked_at FROM operators ORDER BY created_at;"
```

Admins then invite operators/auditors from the dashboard. Invitations are
emailed through SMTP, or printed in the backend log when
`AUTH_DEV_LOG_MAGIC_LINKS=true`.

---

## 4. Manual Per-Terminal Commands & Troubleshooting

Everything below is what the scripts do, one step at a time — for debugging, or
when you only want one half of the stack.

### Backend only

```bash
cd backend
source .venv/bin/activate          # Windows: .venv\Scripts\Activate.ps1

# load backend/.env into the shell (Git Bash / macOS / Linux)
set -a; . ./.env; set +a

python -m src.storage.migrate      # idempotent: skips applied files
python -m src.storage.checkpoint_setup
python run.py                      # http://127.0.0.1:8000
RELOAD=true python run.py          # same, with hot reload
```

`run.py` always runs on a `SelectorEventLoop` on Windows; uvicorn's default
Proactor loop cannot run psycopg's async mode. Do not start bare `uvicorn` on
Windows.

### Dashboard only

```bash
cd dashboard
npm run dev                                  # :5174, /api → 127.0.0.1:8000
VITE_API_PROXY=http://127.0.0.1:8010 npm run dev
npm run build                                # typecheck + production bundle
npm run preview                              # http://localhost:4174
```

### Tests

```bash
cd backend
python -m pytest tests -q                    # 701 passed, 57 skipped
python -m pytest tests/security -q           # one suite

cd dashboard
npm run build                                # typecheck + build
```

### Reset the database

```bash
docker compose down -v                       # delete the volume
docker compose up -d postgres                # re-runs backend/db/init/01_roles.sql
cd backend
python -m src.storage.migrate
python -m src.storage.checkpoint_setup
```

Then repeat the Section 3 seed if you need the admin row back.

### Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Backend hangs on DB connect (Windows) | `127.0.0.1`, not `localhost`; start via `run.py`, not bare `uvicorn` |
| `start-dev` says `.env` is missing | `cp backend/.env.example backend/.env`, then fill the required keys |
| PostgreSQL never becomes healthy | `docker compose logs postgres`; another Postgres on `5433`? |
| `CASE_MIGRATION_URL` error | Migrations must run as `case_owner`, not `case_app` |
| `permission denied for schema public` | Recreate the volume (`down -v`) or run the `ALTER DATABASE`/`ALTER SCHEMA` lines from `01_roles.sql` as `postgres` |
| `/health` database `false` | Check `DATABASE_URL`, container health, port `5433` |
| `column ... does not exist` after a pull | Migrations are behind: `cd backend && python -m src.storage.migrate` |
| Dashboard calls 401 | Sign in with Google; `x-operator-id` no longer authenticates |
| Google `redirect_uri_mismatch` | Console URI must equal `AUTH_GOOGLE_REDIRECT_URI` exactly (`:5174` by default) |
| CORS error | Add the browser origin to `CORS_ORIGINS` (defaults include `:5174` and `:4174`) |
| AI `502` | Start Ollama and pull `OLLAMA_MODEL`; everything else still runs |
| Vault `400 INVALID_TELEGRAM_TOKEN` | Token must come from @BotFather and the bot must answer `getMe` within 10 s |
| Vault `400 INVALID_GMAIL_CREDENTIALS` | Gmail needs the mailbox address plus a 16-character app password (2-Step Verification on); an account password never works |
| Vault `503 VAULT_NOT_CONFIGURED` | `VAULT_MASTER_KEY` is missing or not 32 bytes |
| Audit chain verify fails | Do not edit `audit_events` rows; use `/api/v1/audit/verify` to locate `broken_at_seq` |
| Port `8000` / `5174` already in use | Stop the old process, or use `API_PORT` / `WEB_PORT` with `start-dev` |

### Stop and clean

```bash
# Ctrl+C stops start-dev (backend + dashboard)
docker compose down        # stop Docker services, keep data
docker compose down -v     # stop Docker services and delete the database volume
```

Do not copy `node_modules/`, `dist/`, `.venv/` or the Docker volume between
machines. Reinstall dependencies and rerun migrations instead.

### Reference — API map

| Area | Prefix | Notes |
|---|---|---|
| Health | `GET /health` | DB + workflow readiness |
| Auth | `/api/auth/*` | Google start/callback, refresh, logout, me, presence |
| Members | `/api/operators/*` | Roster, roles, revocation, invitations |
| Vault | `/api/auth/vault` | Per-operator Telegram/Gmail secrets (write-only; status exposes only a verified label) |
| Templates | `/api/templates/*` | Draft, approve, activate, versions |
| Runs | `/api/instances/*` | Start, gates, intake, cancel, timeline |
| AI intent | `/api/ai/*` | Draft/select/match/health |
| Node catalogue | `/api/nodes` | Server-owned step catalogue |
| Audit read | `/api/v1/audit/*` | Events, chain view, verify, export |

Permissions are enforced server-side; the dashboard's `can()` is display-only.

### Reference — workflow gates

A template contains only the 17 real step types — there is no `approval` step
type. Every run is `intake → AI/planning steps → Gate 1 → steps → document →
Gate 2 → delivery`; rejection closes the run as `REJECTED_GATE1` /
`REJECTED_GATE2`. `type="approval"` exists only as a dashboard display
pseudo-step, and each run's `thread_id` equals its audit `execution_id`.
