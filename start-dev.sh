#!/usr/bin/env bash
# CASE — one-command local development stack (macOS / Linux / Git Bash).
#
# Starts, in order:
#   1. PostgreSQL through Docker Compose, and waits for the health check
#   2. pending backend migrations + the LangGraph checkpoint tables
#   3. FastAPI on http://127.0.0.1:8000 with hot reload
#   4. Vite dashboard on http://localhost:5174 with hot reload
#
# Usage:
#   ./start-dev.sh
#   API_PORT=8010 WEB_PORT=5184 ./start-dev.sh    # if the defaults are taken
#
# Ctrl+C stops the backend and the dashboard together. PostgreSQL keeps
# running and keeps its data; stop it with `docker compose down`.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

API_PORT="${API_PORT:-8000}"
WEB_PORT="${WEB_PORT:-5174}"
BACKEND="$ROOT/backend"
DASHBOARD="$ROOT/dashboard"
ENV_FILE="$BACKEND/.env"

cyan() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN:\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# Read KEY=value from backend/.env without exporting the whole file, and
# tolerate quoted values.
env_value() {
    grep -E "^$1=" "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2- \
        | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}

# --- 0. tooling -------------------------------------------------------------
command -v docker >/dev/null 2>&1 \
    || die "Docker is not installed. Install Docker Desktop (or the Docker engine), then run this again."
docker compose version >/dev/null 2>&1 \
    || die "'docker compose' (Compose v2) is not available. Update Docker Desktop."
command -v npm >/dev/null 2>&1 \
    || die "npm is not installed. Install Node.js 22.12+ and reopen the terminal."

# --- 1. backend/.env --------------------------------------------------------
if [ ! -f "$ENV_FILE" ]; then
    die "backend/.env is missing.
    cp backend/.env.example backend/.env
  then set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, AUTH_JWT_SECRET and VAULT_MASTER_KEY."
fi

UNSET_KEYS=""
for key in GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET AUTH_JWT_SECRET VAULT_MASTER_KEY; do
    case "$(env_value "$key")" in
        ""|replace-with-a-long-random-string|0000000000000000000000000000000000000000000000000000000000000000)
            UNSET_KEYS="$UNSET_KEYS $key" ;;
    esac
done
if [ -n "$UNSET_KEYS" ]; then
    warn "backend/.env still has empty or placeholder values:$UNSET_KEYS
  The stack starts, but Google sign-in and the integration vault need real values."
fi

MIGRATION_URL="$(env_value CASE_MIGRATION_URL)"
[ -n "$MIGRATION_URL" ] \
    || die "CASE_MIGRATION_URL is missing from backend/.env (copy backend/.env.example)."

# --- 2. Python environment --------------------------------------------------
PYTHON_BIN=""
if [ -x "$BACKEND/.venv/Scripts/python.exe" ]; then
    PYTHON_BIN="$BACKEND/.venv/Scripts/python.exe"      # Windows (Git Bash)
elif [ -x "$BACKEND/.venv/bin/python" ]; then
    PYTHON_BIN="$BACKEND/.venv/bin/python"              # macOS / Linux
fi

if [ -z "$PYTHON_BIN" ]; then
    BOOTSTRAP_PYTHON="${PYTHON:-}"
    if [ -z "$BOOTSTRAP_PYTHON" ]; then
        if command -v python3 >/dev/null 2>&1; then
            BOOTSTRAP_PYTHON=python3
        else
            BOOTSTRAP_PYTHON=python
        fi
    fi
    command -v "$BOOTSTRAP_PYTHON" >/dev/null 2>&1 \
        || die "Python 3.11+ was not found. Install it, or use the Docker option in RUNBOOK.md."
    cyan "Creating backend/.venv ..."
    "$BOOTSTRAP_PYTHON" -m venv "$BACKEND/.venv" || die "Could not create backend/.venv."
    if [ -x "$BACKEND/.venv/Scripts/python.exe" ]; then
        PYTHON_BIN="$BACKEND/.venv/Scripts/python.exe"
    else
        PYTHON_BIN="$BACKEND/.venv/bin/python"
    fi
fi

# Install only when requirements.txt is newer than the last successful install.
STAMP="$BACKEND/.venv/.requirements.stamp"
if [ ! -f "$STAMP" ] || [ "$BACKEND/requirements.txt" -nt "$STAMP" ]; then
    cyan "Installing backend dependencies ..."
    "$PYTHON_BIN" -m pip install -q --disable-pip-version-check -r "$BACKEND/requirements.txt" \
        || die "pip install failed. Run it by hand: $PYTHON_BIN -m pip install -r backend/requirements.txt"
    touch "$STAMP"
fi

# --- 3. dashboard dependencies ---------------------------------------------
if [ ! -d "$DASHBOARD/node_modules" ]; then
    cyan "Installing dashboard dependencies (npm ci) ..."
    (cd "$DASHBOARD" && npm ci) || die "npm ci failed in dashboard/."
fi

# --- 4. PostgreSQL ----------------------------------------------------------
cyan "Starting PostgreSQL (docker compose up -d postgres) ..."
docker compose up -d postgres || die "Could not start the postgres service."

cyan "Waiting for PostgreSQL to report healthy ..."
STATUS=""
for _ in $(seq 1 60); do
    CONTAINER_ID="$(docker compose ps -q postgres 2>/dev/null || true)"
    STATUS=""
    if [ -n "$CONTAINER_ID" ]; then
        STATUS="$(docker inspect \
            -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
            "$CONTAINER_ID" 2>/dev/null || true)"
    fi
    [ "$STATUS" = "healthy" ] && break
    [ "$STATUS" = "unhealthy" ] \
        && die "The Postgres container is unhealthy. Inspect it with: docker compose logs postgres"
    sleep 1
done
[ "$STATUS" = "healthy" ] \
    || die "PostgreSQL did not become healthy within 60s. Inspect it with: docker compose logs postgres"

# --- 5. migrations ----------------------------------------------------------
cyan "Applying migrations (already-applied files are skipped) ..."
(cd "$BACKEND" && CASE_MIGRATION_URL="$MIGRATION_URL" "$PYTHON_BIN" -m src.storage.migrate) \
    || die "Migrations failed. Fix the error above, then rerun this script."

cyan "Ensuring the LangGraph checkpoint tables ..."
(cd "$BACKEND" && CASE_MIGRATION_URL="$MIGRATION_URL" "$PYTHON_BIN" -m src.storage.checkpoint_setup) \
    || die "Checkpoint setup failed. Fix the error above, then rerun this script."

# --- 6. backend + dashboard -------------------------------------------------
cyan "Backend   -> http://127.0.0.1:$API_PORT  (hot reload)"
cyan "Dashboard -> http://localhost:$WEB_PORT  (hot reload)"
cyan "Ctrl+C stops both. PostgreSQL keeps running: docker compose down"

(
    cd "$BACKEND"
    HOST=127.0.0.1 PORT="$API_PORT" RELOAD=true "$PYTHON_BIN" run.py
) &
BACKEND_PID=$!

cleanup() {
    EXIT_STATUS=$?
    trap - EXIT INT TERM
    if kill -0 "$BACKEND_PID" 2>/dev/null; then
        kill "$BACKEND_PID" 2>/dev/null || true
        wait "$BACKEND_PID" 2>/dev/null || true
    fi
    exit "$EXIT_STATUS"
}
trap cleanup EXIT INT TERM

# strictPort: fail loudly instead of silently moving to another port, because
# the Google OAuth redirect URI is pinned to this one.
cd "$DASHBOARD"
VITE_API_PROXY="http://127.0.0.1:$API_PORT" npm run dev -- --port "$WEB_PORT" --strictPort
