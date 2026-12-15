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

## Quick start

See **[RUNBOOK.md](RUNBOOK.md)** for the complete setup. Short version:

```bash
# One command: creates backend/.env (generated secrets), starts Postgres,
# migrates, then runs FastAPI (:8000, reload) and Vite (:5174, HMR)
./start-dev.sh                     # Windows: .\start-dev.ps1
```

The launcher asks only for `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET` before
sign-in. The first Google account on an admin-less database becomes root admin
and finishes Ollama + SMTP in the browser at `/setup` — no SQL and no terminal
email entry. Everything is editable later in Settings → Workspace & System
Settings.

Or run everything in Docker:

```bash
cp backend/.env.example backend/.env   # once; add Google + generated secrets (RUNBOOK 1.3)
docker compose up -d --build
```

Health check:

```bash
curl http://127.0.0.1:8000/health
```

---

## Configuration

`backend/.env` (never committed) holds:

| Group | Keys |
|---|---|
| Database | `DATABASE_URL` (app), `CASE_MIGRATION_URL` (owner) |
| Workspace | `CASE_WORKSPACE_ID` |
| Sessions | `AUTH_JWT_SECRET`, `AUTH_*` cookie/TTL settings |
| Google | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `AUTH_GOOGLE_REDIRECT_URI` |
| Vault | `VAULT_MASTER_KEY` (32 bytes, hex) |
| Invitations | `SMTP_*`, `AUTH_DEV_LOG_MAGIC_LINKS` |
| AI | `OLLAMA_BASE_URL`, `OLLAMA_MODEL`, `OLLAMA_TIMEOUT_MS` |
| First admin | `INITIAL_ADMIN_EMAIL` (optional allow-list) |
| CORS | `CORS_ORIGINS` |

Ollama and the platform SMTP mailbox are normally stored in
`workspace_settings` from the Setup Wizard, with secrets AES-256-GCM encrypted.
The `.env` values are pre-setup/fallback defaults.

Use `127.0.0.1`, not `localhost`, in database URLs. On Windows `localhost`
resolves to IPv6 first and psycopg's async connect can hang.

---

## Tests

```bash
cd backend
python -m pytest tests -q
```

The suite runs against the isolated PostgreSQL test database (set
`CASE_TEST_ADMIN_URL`); Ollama and external delivery are mocked, while audit writes are
real. After the `origin/develop` merge (`6fe62e52`) the backend suite has **1158 passing
tests** (Audit subset: 566), including the 132 PostgreSQL-backed integration tests. A live
provider send, live Ollama generation and OCR are still not part of the suite.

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
| `/health` database `false` | Check `DATABASE_URL`, Postgres health and port `5433` |
| Dashboard 401 | Sign in with Google; `x-operator-id` is not an auth mechanism |
| Google `redirect_uri_mismatch` | Callback must exactly match `AUTH_GOOGLE_REDIRECT_URI` |
| AI 502 | Start Ollama and pull `OLLAMA_MODEL`; the rest of CASE still runs |
| Integration tests skipped | Start Postgres with `docker compose up -d postgres` |
