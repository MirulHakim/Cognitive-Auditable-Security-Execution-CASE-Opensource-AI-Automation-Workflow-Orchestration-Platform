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
# On a fresh clone (no backend/.env) this creates backend/.env from the
# example, generates AUTH_JWT_SECRET and VAULT_MASTER_KEY, keeps the :5174
# OAuth defaults, and asks only for GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET.
# The root admin and workspace settings are configured in the browser.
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

# Replace (or append) KEY=value while preserving every other line.
set_env_value() {
    local key="$1" value="$2" tmp
    tmp="$(mktemp)"
    awk -v key="$key" -v value="$value" '
        BEGIN { done = 0 }
        index($0, key "=") == 1 { print key "=" value; done = 1; next }
        { print }
        END { if (!done) print key "=" value }
    ' "$ENV_FILE" > "$tmp"
    mv "$tmp" "$ENV_FILE"
}

random_hex() {
    if command -v openssl >/dev/null 2>&1; then
        # Windows OpenSSL emits CRLF; strip both so .env values stay clean.
        openssl rand -hex "$1" | tr -d '\r\n'
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c 'import secrets,sys; print(secrets.token_hex(int(sys.argv[1])))' "$1"
    else
        od -An -N"$1" -tx1 /dev/urandom | tr -d ' \n'
    fi
}

random_base64url() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -base64 "$1" | tr -d '\r\n' | tr '+/' '-_' | tr -d '='
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c 'import secrets,sys; print(secrets.token_urlsafe(int(sys.argv[1])))' "$1"
    else
        random_hex "$1"
    fi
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
    cp "$BACKEND/.env.example" "$ENV_FILE"
    cyan "First run: created backend/.env with generated secrets."
    set_env_value AUTH_JWT_SECRET "$(random_base64url 48)"
    set_env_value VAULT_MASTER_KEY "$(random_hex 32)"
    set_env_value AUTH_PUBLIC_URL "http://localhost:5174"
    set_env_value AUTH_GOOGLE_REDIRECT_URI "http://localhost:5174/api/auth/google/callback"

    printf '\nGoogle OAuth is the only thing needed before sign-in.\n'
    printf 'Google Cloud Console -> APIs & Services -> Credentials -> Web client.\n'
    printf 'Authorized redirect URI: http://localhost:5174/api/auth/google/callback\n'
    if [ -t 0 ]; then
        read -r -p "GOOGLE_CLIENT_ID (Enter to skip): " google_client_id || true
        if [ -n "${google_client_id:-}" ]; then
            set_env_value GOOGLE_CLIENT_ID "$google_client_id"
        fi
        read -r -s -p "GOOGLE_CLIENT_SECRET (Enter to skip): " google_client_secret || true
        printf '\n'
        if [ -n "${google_client_secret:-}" ]; then
            set_env_value GOOGLE_CLIENT_SECRET "$google_client_secret"
        fi
    else
        warn "No interactive terminal: skipping the Google OAuth prompt. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in backend/.env before signing in."
    fi
    printf '\n'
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
# Check the vite binary, not the folder: an empty or leftover node_modules
# passes -d and the run then fails on a missing vite.
if [ ! -x "$DASHBOARD/node_modules/.bin/vite" ]; then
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
