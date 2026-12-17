# 🚀 CASE — Cognitive Auditable Security Execution

> Open-source, human-in-the-loop AI automation and workflow orchestration.
> One FastAPI backend, one PostgreSQL database, one React dashboard.

---

## Overview

CASE combines:

- **Security** — Google OAuth, HttpOnly JWT sessions, role-based access, invitations and a per-operator integration vault.
- **Workflow** — a real LangGraph engine with two fixed human approval gates, durable checkpoints and document delivery.
- **AI intent** — local Ollama drafting, template matching, document content and file intake.
- **Audit** — a hash-chained, append-only audit trail with provenance and integrity verification.

The tracked application has no Node API or auth gateway; every route is served by
`backend/`. The original Node/Express `template-module` was retired once its behaviour
was ported into `backend/src/workflow` and `backend/src/ai_intent`; the official
`develop` branch never contained it. See `docs/workflow/CLEANUP_INVENTORY.md`.

---

## Repository structure

```text
CASE-Platform/
├── backend/
│   ├── src/
│   │   ├── security/            # OAuth, sessions, RBAC, invitations, vault
│   │   ├── workflow/            # templates, LangGraph engine, gates, documents
│   │   ├── ai_intent/           # Ollama drafting, matching, file intake
│   │   ├── audit/               # hash chain, provenance, verification, export
│   │   ├── storage/             # async pool, migration runner, checkpoint setup
│   │   └── document_generators/ # PDF, Word, Excel builders
│   ├── migrations/              # numbered SQL (001–014), applied in order
│   ├── db/init/                 # one-time Postgres roles and database
│   ├── tests/                   # security, workflow, AI and audit suites
│   ├── server.py                # unified FastAPI app
│   ├── run.py                   # Windows-safe uvicorn entrypoint
│   └── requirements.txt
├── dashboard/                   # React + Vite dashboard (:5174)
├── docs/                        # auth, workflow and audit documentation
├── docker-compose.yml           # Postgres + backend + dashboard
├── RUNBOOK.md                   # zero-to-running local setup
└── README.md
```

---

## Architecture

```text
Browser :5174
  └── /api/* ──▶ FastAPI :8000 ──▶ PostgreSQL :5433
                   │
                   ├── /api/auth/*        security + vault
                   ├── /api/templates/*   workflow templates
                   ├── /api/instances/*   runs, Gate 1 / Gate 2, intake
                   ├── /api/ai/*          Ollama intent + drafting
                   └── /api/v1/audit/*    hash-chained audit read API
```

A run is a LangGraph graph:

```text
intake → AI/planning steps → 🛑 Gate 1 → steps → document → 🛑 Gate 2 → deliver
```

`gate_1` and `gate_2` are engine gates, not template step types. A template has
exactly 17 real step types; `type="approval"` exists only as a dashboard display
pseudo-step.

---

## Prerequisites

| Tool | Version | Check |
|---|---|---|
| Python | 3.11+ | `python --version` |
| Node.js | 22.12+ | `node -v` |
| npm | 10+ | `npm -v` |
| Docker Desktop | current, Compose v2 | `docker compose version` |
| Ollama | optional, AI drafting | `ollama list` |
| Tesseract | optional, scanned intake | `tesseract --version` |

For the one-command dev launcher you need Docker, Python 3.11+, Node.js 22.12+
and npm. For the all-in-one Docker option you only need Docker Desktop.

---

## Required tokens, credentials and environment variables

Copy `backend/.env.example` to `backend/.env` and fill the values there. The
launchers (`start-dev.sh` and `start-dev.ps1`) create `backend/.env` on a fresh
clone, generate `AUTH_JWT_SECRET` and `VAULT_MASTER_KEY`, and ask for the Google
OAuth values. Never commit `backend/.env` or paste real secrets into tickets,
chat, logs or docs.

### 1. Core CASE secrets (in `backend/.env`)

| Variable | Required | Purpose |
|---|---|---|
| `AUTH_JWT_SECRET` | Yes for real use | Signs session tokens. Generate with `openssl rand -base64 48` or `python -c "import secrets; print(secrets.token_urlsafe(48))"`. |
| `VAULT_MASTER_KEY` | Yes for integrations | AES-256-GCM key for the integration vault. Exactly 32 bytes, hex-encoded: `openssl rand -hex 32` or `python -c "import secrets; print(secrets.token_hex(32))"`. Changing it makes saved vault credentials unreadable. |
| `CASE_WORKSPACE_ID` | Yes | Keep the template UUID unless you run several separate workspaces. |
| `DATABASE_URL` | Yes | App database role. Keep the template value for Compose or the dev scripts. |
| `CASE_MIGRATION_URL` | Yes | Owner role used by the migration runner. |
| `INITIAL_ADMIN_EMAIL` | Optional | Reserves the first root admin for one Google account. Leave blank to let the first completed Google sign-in become root admin. |

Use `127.0.0.1`, not `localhost`, in database URLs. On Windows `localhost`
resolves to IPv6 first and psycopg's async connect can hang.

### 2. Google OAuth Client ID and Client Secret

These are optional for starting the backend, but Google is the **only** sign-in
method. When `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` are blank, CASE still
starts; the login screen hides the Google button and shows a setup note.
`GET /api/auth/config` returns `{"googleConfigured": false}` in that state.

To enable sign-in:

1. Open Google Cloud Console → **Google Auth Platform / APIs & Services** →
   **Credentials** → **Create credentials** → **OAuth client ID** → **Web
   application**.
2. Add an **Authorized JavaScript origin**: use your `APP_BASE_URL` exactly,
   with no trailing slash.
3. Add an **Authorized redirect URI**:
   `${APP_BASE_URL}/api/auth/google/callback`.
   The callback passes through the dashboard proxy on port `5174` to FastAPI
   on port `8000`. The callback path is `/api/auth/google/callback`.
4. Copy the client ID and client secret into `backend/.env`:

```dotenv
GOOGLE_CLIENT_ID=your-google-client-id.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=your-google-client-secret
```

5. While the OAuth consent screen is in **Testing** mode, add every Google
   account that will sign in under **Test users**. For a wider rollout, publish
   the app or use an **Internal** audience for a Google Workspace organisation.
6. Optional: set `GOOGLE_HOSTED_DOMAIN=your-workspace-domain.example` to limit
   sign-in to one Google Workspace domain.

Related optional variables:

| Variable | Default | Notes |
|---|---|---|
| `GOOGLE_REDIRECT_URI` | `${APP_BASE_URL}/api/auth/google/callback` | Set only if the callback must differ from the default. |
| `CORS_ORIGINS` | blank | Extra comma-separated browser origins. `APP_BASE_URL` and local dev origins are always allowed. |
| `AUTH_COOKIE_SECURE` | `false` | Set `true` for any HTTPS address (Tailscale, tunnel or TLS proxy). |

Legacy keys `AUTH_GOOGLE_REDIRECT_URI`, `AUTH_PUBLIC_URL`, and `DASHBOARD_URL` are still accepted as overrides when set. Leave them blank to derive the callback, invitation links, login redirects and CORS from `APP_BASE_URL`.

After the first successful Google sign-in on a database with no active admin,
that account becomes root admin and is sent to `/setup`. Later users need an
invitation from an admin.

### 3. Telegram Bot Token

The Telegram bot token is **not** stored in `backend/.env`. Each operator
connects it in the dashboard so it is verified live, encrypted with
`VAULT_MASTER_KEY`, and stored in the per-operator vault.

Get the token:

1. In Telegram, open **@BotFather**.
2. Send `/newbot`, follow the prompts for a name and a username ending in `bot`.
3. Copy the HTTP API token that BotFather returns. It looks like
   `<bot-id>:<secret>`.
4. In CASE, sign in and open **Integrations**.
5. In the **Telegram** card, click connect, paste the token, and save. CASE calls
   Telegram `getMe` before saving. A bad token is rejected as
   `INVALID_TELEGRAM_TOKEN`; a good token is encrypted and shown only as the bot
   username, for example `@example_bot`.

Do not commit, screenshot or share the token. To replace or remove it, unlink
the Telegram integration in the dashboard.

Optional ingress settings for Telegram polling (in `backend/.env`, normally left
at defaults):

```dotenv
INGRESS_LISTENERS_ENABLED=true
TELEGRAM_POLL_INTERVAL_SECONDS=3
```

### 4. Gmail App Password (email ingress and sending)

CASE uses Gmail in two places:

- each operator's **personal Gmail link** (Integrations → Gmail) for email
  trigger polling over IMAP and Gmail sending over SMTP;
- optionally, the **workspace platform mailbox** in the Setup Wizard for
  invitation emails (or the `SMTP_*` fallback in `backend/.env`).

A normal Gmail password does not work. CASE requires a 16-character **Google
App Password**:

1. Open the Google Account for the mailbox.
2. Enable **2-Step Verification**: Google Account → **Security** → **2-Step
   Verification**.
3. Create an App Password: Google Account → **Security** → **2-Step
   Verification** → **App passwords**. Choose a name such as `CASE`, generate
   the 16-character password, and copy it.
4. In Gmail, enable **IMAP**: Gmail → **Settings** → **See all settings** →
   **Forwarding and POP/IMAP** → **IMAP access** → **Enable IMAP**.
5. In CASE, sign in and open **Integrations**.
6. In the **Gmail / Google Workspace** card, click **Connect Inbox**, enter the
   Gmail address and the App Password, then save. CASE signs in to
   `smtp.gmail.com:587` with STARTTLS before saving. A bad address/password pair
   is rejected as `INVALID_GMAIL_CREDENTIALS`; a good pair is encrypted in the
   vault and shown only as a masked address.

CASE defaults fit Gmail without extra configuration:

| Setting | Default | Used for |
|---|---|---|
| `GMAIL_IMAP_HOST` | `imap.gmail.com` | Inbound email polling |
| `GMAIL_IMAP_PORT` | `993` | Inbound email polling |
| `GMAIL_IMAP_TIMEOUT_SECONDS` | `30` | IMAP socket timeout |
| `GMAIL_POLL_INTERVAL_SECONDS` | `30` | Inbound email poll interval |
| SMTP delivery host/port | `smtp.gmail.com:587` (STARTTLS) | Outbound email and credential verification |

Optional in `backend/.env`:

```dotenv
# Usually leave these at their Gmail defaults.
GMAIL_IMAP_HOST=imap.gmail.com
GMAIL_IMAP_PORT=993
GMAIL_POLL_INTERVAL_SECONDS=30
```

The workspace platform mailbox for invitations is separate from the personal
Gmail vault link. You can enter it in the first-login Setup Wizard (preferred;
stored encrypted in `workspace_settings`), or leave `SMTP_*` blank and read
invitation links from the backend log while
`AUTH_DEV_LOG_MAGIC_LINKS=true`.

```dotenv
# Optional fallback for invitation email.
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_SECURE=false
SMTP_USER=
SMTP_PASS=
AUTH_EMAIL_FROM=
AUTH_DEV_LOG_MAGIC_LINKS=true
```

Never commit a Gmail address/password pair, Telegram token or other secret.

---

## Choosing your hosting setup

Set **one** `APP_BASE_URL` in `backend/.env`, with no trailing slash. It drives
the Google OAuth callback, invitation links, login redirects and CORS. Restart
the backend after you change it. The same value must be registered in Google
Cloud Console as an Authorized JavaScript origin and used to build the
Authorized redirect URI `${APP_BASE_URL}/api/auth/google/callback`.

### Option A — Localhost (default, local testing)

Best for one computer and development or UAT on the same machine.

```dotenv
# backend/.env
APP_BASE_URL=http://localhost:5174
AUTH_COOKIE_SECURE=false
GOOGLE_CLIENT_ID=your-google-client-id.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=your-google-client-secret
GOOGLE_REDIRECT_URI=
CORS_ORIGINS=
```

Google Cloud Console entries for this mode:

- Authorized JavaScript origin: `http://localhost:5174`
- Authorized redirect URI:
  `http://localhost:5174/api/auth/google/callback`

Start with `./start-dev.sh` (Windows: `.\start-dev.ps1`) or
`docker compose up -d --build`. Open `http://localhost:5174`.

### Option B — Tailscale (remote or mobile access, host `tailscale serve`)

Keep Tailscale on the host machine, outside Docker. Compose publishes only
`127.0.0.1` ports, so the host proxy is the only way in.

1. Install and sign in to Tailscale on the host.
2. Start CASE on the host port `5174` (dev scripts or Docker Compose).
3. Expose that port from the host:

```bash
tailscale serve --bg 5174
```

4. Use the HTTPS address Tailscale prints, in this form:
   `https://<machine>.<tailnet>.ts.net`. Set it in `backend/.env`:

```dotenv
# backend/.env
APP_BASE_URL=https://<machine>.<tailnet>.ts.net
AUTH_COOKIE_SECURE=true
GOOGLE_CLIENT_ID=your-google-client-id.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=your-google-client-secret
GOOGLE_REDIRECT_URI=
CORS_ORIGINS=
```

5. Add these to the Google Cloud Console Web client:

   - Authorized JavaScript origin:
     `https://<machine>.<tailnet>.ts.net`
   - Authorized redirect URI:
     `https://<machine>.<tailnet>.ts.net/api/auth/google/callback`

6. Restart CASE after editing `backend/.env`, then open the Tailscale HTTPS URL
   from any device in your tailnet.

Do not add a Tailscale container or sidecar to `docker-compose.yml`. Do not use
`http://` for the `APP_BASE_URL` when accessing CASE through `tailscale serve`.

### Option C — Custom domain (production, tunnel or reverse proxy)

Use this for a stable HTTPS address, for example through Cloudflare Tunnel or
another reverse proxy on the host.

1. Point the tunnel or reverse proxy at the dashboard on
   `http://127.0.0.1:5174`.
2. Set the public HTTPS origin in `backend/.env`:

```dotenv
# backend/.env
APP_BASE_URL=https://case.example.com
AUTH_COOKIE_SECURE=true
GOOGLE_CLIENT_ID=your-google-client-id.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=your-google-client-secret
GOOGLE_REDIRECT_URI=
CORS_ORIGINS=
```

3. Add these to the Google Cloud Console Web client:

   - Authorized JavaScript origin: `https://case.example.com`
   - Authorized redirect URI:
     `https://case.example.com/api/auth/google/callback`

4. Restart CASE after editing `backend/.env`.
5. If you use more than one public browser origin, list the extras in
   `CORS_ORIGINS` as a comma-separated value. If you intentionally use a
   different callback path, set `GOOGLE_REDIRECT_URI` to the full URL and
   register that exact URL in Google Cloud Console.

Replace `case.example.com` with your own domain. Do not use a real personal
domain as a repository example.

---

## Quick start

### One-command dev stack (recommended for local use)

```bash
./start-dev.sh                     # macOS / Linux / Git Bash
```

```powershell
.\start-dev.ps1                    # Windows PowerShell
```

On a fresh clone the script creates `backend/.env` from
`backend/.env.example`, generates `AUTH_JWT_SECRET` and `VAULT_MASTER_KEY`,
keeps the `:5174` localhost defaults, and asks for
`GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET`. It then starts PostgreSQL through
Docker Compose, runs migrations and checkpoint setup, and starts FastAPI on
`http://127.0.0.1:8000` and Vite on `http://localhost:5174`.

If you plan to use Tailscale or a custom domain, edit `backend/.env` after the
first run and restart the stack.

### All-in-one Docker stack

```bash
cp backend/.env.example backend/.env
# Edit backend/.env: add Google OAuth values, generated AUTH_JWT_SECRET and VAULT_MASTER_KEY,
# plus APP_BASE_URL and AUTH_COOKIE_SECURE for your hosting mode.
docker compose up -d --build
```

Compose starts PostgreSQL, FastAPI and the dashboard. The backend container runs
migrations before serving. The dashboard is on `127.0.0.1:5174` and proxies
`/api` to the backend. For Tailscale or a custom domain, keep the host proxy
outside Compose as described above.

### Verify

```bash
curl http://127.0.0.1:8000/health
# Expected: {"status":"ok","database":true,"workflow":true}
```

Check the public sign-in configuration through the browser origin:

```bash
curl http://localhost:5174/api/auth/config
# With Google OAuth set: {"googleConfigured":true}
```

For Tailscale or a custom domain, replace `http://localhost:5174` with your
`APP_BASE_URL`.

Then open `APP_BASE_URL` in the browser, sign in with Google, and complete the
admin Setup Wizard. If Google OAuth is blank, the login screen hides the Google
button and shows a setup note instead.

### Repository guardrail

Do not modify `backend/src/audit/` or `docs/audit/` for setup changes. Confirm
the audit packages are untouched before you finish a change:

```bash
git diff --stat backend/src/audit docs/audit
# Expected: no output
```

---

## Configuration reference (`backend/.env`)

| Group | Keys |
|---|---|
| Database | `DATABASE_URL` (app), `CASE_MIGRATION_URL` (owner) |
| Workspace | `CASE_WORKSPACE_ID` |
| Sessions | `AUTH_JWT_SECRET`, `AUTH_*` cookie/TTL settings |
| Public URL | `APP_BASE_URL` (`http://localhost:5174`, `https://<machine>.<tailnet>.ts.net`, or `https://case.example.com`); legacy `AUTH_PUBLIC_URL`, `PUBLIC_URL` and `DASHBOARD_URL` remain overrides |
| Google | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`; optional `GOOGLE_REDIRECT_URI` (defaults to `${APP_BASE_URL}/api/auth/google/callback`; `AUTH_GOOGLE_REDIRECT_URI` and `AUTH_REDIRECT_URI` remain overrides), `GOOGLE_HOSTED_DOMAIN` |
| Vault | `VAULT_MASTER_KEY` (32 bytes, hex) |
| Invitations | `SMTP_*`, `AUTH_DEV_LOG_MAGIC_LINKS` |
| AI | `OLLAMA_BASE_URL`, `OLLAMA_MODEL`, `OLLAMA_TIMEOUT_MS`, `OLLAMA_NUM_CTX`, `OLLAMA_NUM_PREDICT` |
| First admin | `INITIAL_ADMIN_EMAIL` (optional allow-list) |
| CORS | `CORS_ORIGINS` (optional extra origins; `APP_BASE_URL` is always allowed) |
| Ingress | `INGRESS_LISTENERS_ENABLED`, `TELEGRAM_POLL_INTERVAL_SECONDS`, `GMAIL_POLL_INTERVAL_SECONDS`, `GMAIL_IMAP_HOST`, `GMAIL_IMAP_PORT` |

Ollama and the platform invitation mailbox are normally stored in
`workspace_settings` from the Setup Wizard, with secrets encrypted. The `.env`
values are pre-setup or fallback defaults. Telegram and personal Gmail
credentials are always connected in the dashboard and stored encrypted in the
integration vault, not in `.env`.

---

## Tests

```bash
cd backend
python -m pytest tests -q
```

The suite runs against the isolated PostgreSQL test database (set
`CASE_TEST_ADMIN_URL`); Ollama and external delivery are mocked, while audit writes are
real. A live provider send, live Ollama generation and OCR are still not part of
the suite.

Dashboard typecheck and build:

```bash
cd dashboard
npm run build
```

---

## Documentation

| Topic | Document |
|---|---|
| Full local setup, ports, auth, troubleshooting | [RUNBOOK.md](RUNBOOK.md) |
| Security module design and routes | [docs/auth/README.md](docs/auth/README.md) |
| Integration vault | [docs/auth/vault.md](docs/auth/vault.md) |
| Audit rules and module contract | [docs/audit/README.md](docs/audit/README.md) |
| Unification decisions (historical) | [docs/workflow/UNIFICATION_PLAN.md](docs/workflow/UNIFICATION_PLAN.md) |

---

## Security notes

- No LLM-generated path can write outside its designated directory.
- Every audit event is hash-chained; `case_app` cannot delete audit rows.
- Session JWTs stay in HttpOnly cookies and never reach JavaScript.
- Vault secrets are AES-256-GCM encrypted, write-only to the browser, and
  decrypted just in time inside the backend.
- Workspace settings reuse the same AES-256-GCM helper with a workspace-scoped
  AAD; SMTP credentials are verified live before they are sealed.
- Every workflow action is authorized server-side; dashboard permission checks
  are display-only.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| DB connection hangs on Windows | Use `127.0.0.1`; run `python run.py`, not bare `uvicorn` |
| `permission denied for schema public` | Run the role init and `ALTER DATABASE`/`ALTER SCHEMA` lines as `postgres` |
| Login button is hidden | Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `backend/.env`; check `GET /api/auth/config` shows `googleConfigured: true` |
| Access over Tailscale or a tunnel | Set `APP_BASE_URL` and `AUTH_COOKIE_SECURE=true`, add the origin and callback URI in Google Console, and run `tailscale serve --bg 5174` on the host |
| `/health` database `false` | Check `DATABASE_URL`, Postgres health and port `5433` |
| Dashboard 401 | Sign in with Google; `x-operator-id` is not an auth mechanism |
| Google `redirect_uri_mismatch` | Add `${APP_BASE_URL}/api/auth/google/callback` to Google Console Authorized redirect URIs; the scheme, host, port and path must match exactly |
| Telegram token rejected | Copy the full token from `@BotFather` again; CASE checks it with Telegram `getMe` within 10 seconds |
| Gmail credentials rejected | Use the mailbox address with a 16-character Google App Password and 2-Step Verification enabled; an ordinary account password never works |
| Gmail ingress does not poll | Enable IMAP in Gmail settings and check `GMAIL_IMAP_HOST=imap.gmail.com`, `GMAIL_IMAP_PORT=993`, and `INGRESS_LISTENERS_ENABLED=true` |
| `VAULT_NOT_CONFIGURED` | Set a 32-byte `VAULT_MASTER_KEY` in `backend/.env` and restart |
| AI 502 | Start Ollama and pull `OLLAMA_MODEL`; the rest of CASE still runs |
| Integration tests skipped | Start Postgres with `docker compose up -d postgres` |
