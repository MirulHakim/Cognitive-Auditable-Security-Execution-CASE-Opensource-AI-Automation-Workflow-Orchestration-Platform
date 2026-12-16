# CASE Platform — Runbook

Zero-to-running for the unified CASE stack:

- **One backend** — FastAPI in `backend/` (security, workflow engine, AI intent, audit)
- **One database** — PostgreSQL 16, shared by every module
- **One dashboard** — React + Vite in `dashboard/`

The tracked stack has no Node API and no auth gateway. Every route lives under `/api` on
the FastAPI app. The original Node/Express `template-module` was retired after its
behaviour was ported into `backend/src/workflow` and `backend/src/ai_intent`; nothing in
this runbook starts it (see `docs/workflow/CLEANUP_INVENTORY.md`).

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

`start-dev` creates this file for you on a fresh clone (see Section 2). To do it
by hand instead:

```bash
cp backend/.env.example backend/.env
```

The launcher generates `AUTH_JWT_SECRET` and `VAULT_MASTER_KEY` with a
cryptographically secure random source and keeps the `:5174` URLs, so the only
values it asks for are the two Google OAuth credentials. Never commit
`backend/.env`.

The shipped defaults already use port `5433` and the `case_workflow_db`
database. The keys that matter:

| Key | Value |
|---|---|
| `DATABASE_URL` | `postgresql://case_app:case_app_dev@127.0.0.1:5433/case_workflow_db` |
| `CASE_MIGRATION_URL` | `postgresql://case_owner:case_owner_dev@127.0.0.1:5433/case_workflow_db` |
| `CASE_WORKSPACE_ID` | keep the template UUID |
| `OLLAMA_NUM_CTX` / `OLLAMA_NUM_PREDICT` | context window and answer bound sent to Ollama; defaults `8192` / `1024` |
| `AUTH_JWT_SECRET` | generated on first run; long random string |
| `VAULT_MASTER_KEY` | generated on first run; exactly 32 bytes, hex (64 characters) |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Google OAuth Web client |
| `INITIAL_ADMIN_EMAIL` | optional; reserve the root admin for one address |

Generate the two secrets (same commands in PowerShell, Git Bash, macOS, Linux):

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"   # AUTH_JWT_SECRET
python -c "import secrets; print(secrets.token_hex(32))"       # VAULT_MASTER_KEY
```

`VAULT_MASTER_KEY` encrypts every stored integration credential. Changing it
makes existing vault rows unreadable (members must reconnect), so keep it.

SMTP is optional at this stage: the first-login wizard can seal a platform
mailbox in PostgreSQL, or you can skip it and print invitation links in the
backend log with `AUTH_DEV_LOG_MAGIC_LINKS=true`.

### 1.4 Public URL and Google OAuth redirect URI

Set one public address in `backend/.env` (no trailing slash). It drives the
Google callback, invitation links, login redirects and CORS:

```dotenv
APP_BASE_URL=http://localhost:5174
```

For a Tailscale host use `https://<machine>.<tailnet>.ts.net`; for a custom
domain or Cloudflare Tunnel use `https://case.example.com`. Then set
`AUTH_COOKIE_SECURE=true` for any HTTPS address.

In Google Cloud Console → APIs & Services → Credentials → your **Web** client:

- **Authorized JavaScript origins**: add `APP_BASE_URL` (for example
  `http://localhost:5174` or `https://<machine>.<tailnet>.ts.net`).
- **Authorized redirect URIs**: add `${APP_BASE_URL}/api/auth/google/callback`
  (for example `http://localhost:5174/api/auth/google/callback`).

`GOOGLE_REDIRECT_URI` is optional: when blank it defaults to
`${APP_BASE_URL}/api/auth/google/callback`. `CORS_ORIGINS` is also optional and
adds extra comma-separated origins; `APP_BASE_URL` is always allowed.

`GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` may be left blank. The backend
still starts and the login screen hides the Google button with a short note.
CASE has no email/password login: Google sign-in is the only sign-in method.

The callback travels through the dashboard proxy to FastAPI on `:8000`, so the
browser stays on one origin.

#### Tailscale (host-level, no Tailscale container)

Keep `docker compose` publishing only `127.0.0.1` (the default). Run Tailscale
on the host and proxy to the dashboard port:

```bash
tailscale serve --bg 5174
```

Then open the printed `https://<machine>.<tailnet>.ts.net` URL. Do not add a
Tailscale daemon or sidecar to Compose.

#### Custom domain / Cloudflare Tunnel

Point your tunnel or reverse proxy at `http://127.0.0.1:5174`. Set
`APP_BASE_URL=https://case.example.com` and `AUTH_COOKIE_SECURE=true`, then
register `https://case.example.com/api/auth/google/callback` in Google Console.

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

1. on a fresh clone, creates `backend/.env` from the example, generates
   `AUTH_JWT_SECRET` and `VAULT_MASTER_KEY`, keeps the `:5174` URLs and asks
   only for `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET`; later runs skip prompts;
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
The first Google sign-in on an admin-less database becomes root admin and lands
on `/setup` (Section 3).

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
cp backend/.env.example backend/.env    # once; then set Google + generated secrets (1.3)
docker compose up -d --build
```

What Compose does:

1. starts `postgres` and waits for its health check;
2. starts `backend`, which runs `python -m src.storage.migrate` and
   `checkpoint_setup` before uvicorn — so the tables exist before the API
   answers;
3. starts `dashboard` only after the backend `/health` check passes, and serves
   Vite on `:5174` with `/api` proxied to `http://backend:8000`.

The backend container also maps `host.docker.internal` to the host gateway, so
the wizard's **Docker container** Ollama preset works on Windows, macOS and
Linux.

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

## 3. First Login: Zero-SQL Root Admin + Setup Wizard

Sign-in is Google-only and the first admin has to exist before anyone can be
invited. There is no SQL step.

### 3.1 Who becomes the root admin

When the database has **no active admin**:

- with `INITIAL_ADMIN_EMAIL` empty (the default), the **first Google account**
  to complete sign-in is created as the root `ADMIN` and sent straight to
  `/setup`;
- with `INITIAL_ADMIN_EMAIL` set, only that address may claim the role. Anyone
  else who signs in before the root admin sees `INVITATION_REQUIRED`.

The decision is made atomically under a PostgreSQL advisory lock, so two people
signing in at once cannot both become root admin. The event is logged as
`ROOT_ADMIN_INITIALIZED`.

Once at least one active admin exists, every uninvited account is redirected to
`/login?error=INVITATION_REQUIRED`. There is no self-service sign-up.

### 3.2 Finish configuration in the browser (`/setup`)

The setup wizard is admin-only and appears before the dashboard until it is
complete. Non-admin members see "Workspace setup is in progress" if they sign in
early.

1. **Workspace identity** — any human name (`CASE Lab`, `Acme Operations`). The
   UUID underneath is `workspace_id`, the identifier the audit module validates;
   it is displayed read-only.
2. **AI engine (Ollama)** — choose one:
   - **Localhost** → `http://127.0.0.1:11434` (Ollama on this computer);
   - **Docker container** → `http://host.docker.internal:11434` (backend in
     Compose, Ollama on the host; `docker-compose.yml` adds the required
     `host.docker.internal:host-gateway` mapping on Linux);
   - **Custom URL** → a remote/reverse-proxied endpoint plus an optional API
     token.
   **Test connection** calls `GET {url}/api/tags` (5 s timeout) and fills the
   model dropdown with the installed models. The default model is
   `qwen3.5:9b`.
3. **Outbound email (SMTP)** — the platform Gmail address and its 16-character
   Google App Password. CASE verifies the STARTTLS sign-in before saving. Choose
   **Skip for now** to print invitation links in the backend log instead.

Every submitted secret is verified live, then sealed with the same
AES-256-GCM helper as the integration vault (`cipher_text` + fresh `iv` +
`auth_tag`) and stored in `workspace_settings`. No endpoint returns the secret or
the ciphertext; status exposes only booleans and a masked address. AI and
invitation email read the decrypted values from memory immediately after saving
— no restart.

The same settings can be changed later in **Settings → Workspace & System
Settings** (admin only).

Admins then invite operators/auditors from the dashboard. Invitations use the
wizard mailbox when configured, otherwise `.env` SMTP, otherwise the backend log
when `AUTH_DEV_LOG_MAGIC_LINKS=true`.

### 3.3 Optional: seed an admin with SQL (existing databases)

Only needed for an older database you do not want to re-bootstrap. Insert the
Google address as an admin, then sign in with that same address:

```bash
docker compose exec postgres psql -U postgres -d case_workflow_db -c "INSERT INTO operators (operator_id, display_name, role, email) VALUES ('root-admin', 'Root Admin', 'admin', 'you@example.com') ON CONFLICT DO NOTHING;"
```

Or from the host, through the published port `5433`:

```bash
psql "postgresql://case_owner:case_owner_dev@127.0.0.1:5433/case_workflow_db" -c "INSERT INTO operators (operator_id, display_name, role, email) VALUES ('root-admin', 'Root Admin', 'admin', 'you@example.com') ON CONFLICT DO NOTHING;"
```

Replace `you@example.com` with the Google account you will sign in with. The
first sign-in links the account by email (case-insensitive) and keeps the
`admin` role.

Check the roster:

```bash
docker compose exec postgres psql -U postgres -d case_workflow_db -c "SELECT operator_id, email, role, revoked_at FROM operators ORDER BY created_at;"
```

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
python -m pytest tests -q                    # 1158 passed, 3 warnings (Postgres test DB)
python -m pytest tests -m "not integration" -q  # 1026 passed, 132 deselected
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

Then sign in again: with no active admin, the first Google sign-in becomes root
admin and `/setup` runs from a clean slate.

### Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Backend hangs on DB connect (Windows) | `127.0.0.1`, not `localhost`; start via `run.py`, not bare `uvicorn` |
| `start-dev` asks for Google credentials every time | It only prompts when `backend/.env` is missing; check the script runs from the repo root |
| Admin is sent to `/setup` and wants a different root admin | There is no in-app "change root admin". Set `INITIAL_ADMIN_EMAIL` **before** the first sign-in, or update the claimed row with SQL (`UPDATE operators SET role='operator' WHERE lower(email)=lower('wrong@example.com');`) and seed the intended address (Section 3.3) |
| Non-admin sees the waiting screen | Expected while `setupCompleted=false`; the root/admin must finish `/setup` first |
| Setup says `VAULT_NOT_CONFIGURED` | `VAULT_MASTER_KEY` is missing or not 32 bytes; rerun `start-dev` or regenerate it (existing secrets become unreadable) |
| Setup test says `OLLAMA_UNREACHABLE` | Check the URL and that Ollama answers `GET /api/tags`; inside Docker use `http://host.docker.internal:11434` |
| Invitations are not emailed | Set the mailbox in the wizard, or use `AUTH_DEV_LOG_MAGIC_LINKS=true` and read the backend log |
| `workspace_settings` does not exist after a pull | `cd backend && python -m src.storage.migrate` (migration 008) |
| PostgreSQL never becomes healthy | `docker compose logs postgres`; another Postgres on `5433`? |
| `CASE_MIGRATION_URL` error | Migrations must run as `case_owner`, not `case_app` |
| `permission denied for schema public` | Recreate the volume (`down -v`) or run the `ALTER DATABASE`/`ALTER SCHEMA` lines from `01_roles.sql` as `postgres` |
| `/health` database `false` | Check `DATABASE_URL`, container health, port `5433` |
| `column ... does not exist` after a pull | Migrations are behind: `cd backend && python -m src.storage.migrate` |
| Dashboard calls 401 | Sign in with Google; `x-operator-id` no longer authenticates |
| Google `redirect_uri_mismatch` | Console URI must equal `${APP_BASE_URL}/api/auth/google/callback` (or `GOOGLE_REDIRECT_URI` if set) exactly |
| CORS error | Set `APP_BASE_URL` to the browser origin, or add extras to `CORS_ORIGINS` |
| AI `502` | Start Ollama and pull `OLLAMA_MODEL`; everything else still runs |
| AI error `OLLAMA_TRUNCATED` | The answer hit `OLLAMA_NUM_PREDICT`; raise it (and `OLLAMA_NUM_CTX`) in `backend/.env` and restart the backend |
| AI error `OLLAMA_PROMPT_TOO_LARGE` | The request cannot fit `OLLAMA_NUM_CTX`; raise it, or shorten the request. Matching falls back to its keyword score instead |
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
| Setup | `/api/setup/*` | Status, Ollama test, complete wizard, update settings (admin) |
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
