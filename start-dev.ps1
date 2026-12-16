# CASE — one-command local development stack (Windows PowerShell 5.1+).
#
# Starts, in order:
#   1. PostgreSQL through Docker Compose, and waits for the health check
#   2. pending backend migrations + the LangGraph checkpoint tables
#   3. FastAPI on http://127.0.0.1:8000 with hot reload
#   4. Vite dashboard on http://localhost:5174 with hot reload
#
# Usage:
#   .\start-dev.ps1
#   $env:API_PORT=8010; $env:WEB_PORT=5184; .\start-dev.ps1   # ports taken
#
# On a fresh clone (no backend/.env) this creates backend/.env from the
# example, generates AUTH_JWT_SECRET and VAULT_MASTER_KEY, keeps the :5174
# OAuth defaults, and asks only for GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET.
# The root admin and workspace settings are configured in the browser.
#
# Ctrl+C stops the backend and the dashboard together. PostgreSQL keeps
# running and keeps its data; stop it with: docker compose down
#
# If PowerShell refuses to run the script:
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\start-dev.ps1

$ErrorActionPreference = "Stop"

$Root      = Split-Path -Parent $MyInvocation.MyCommand.Path
$Backend   = Join-Path $Root "backend"
$Dashboard = Join-Path $Root "dashboard"
$EnvFile   = Join-Path $Backend ".env"
$ApiPort   = if ($env:API_PORT) { $env:API_PORT } else { "8000" }
$WebPort   = if ($env:WEB_PORT) { $env:WEB_PORT } else { "5174" }

Set-Location $Root

function Say([string]$Message)  { Write-Host "==> $Message" -ForegroundColor Cyan }
function Warn([string]$Message) { Write-Host "WARN: $Message" -ForegroundColor Yellow }
function Fail([string]$Message) {
    Write-Host "ERROR: $Message" -ForegroundColor Red
    exit 1
}

# backend/.env is UTF-8. Windows PowerShell 5.1's Get-Content/Select-String
# default to the ANSI code page, so any non-ASCII comment would be corrupted
# the moment it is written back. Always read and write the file as UTF-8.
$EnvEncoding = New-Object System.Text.UTF8Encoding($false)

function Read-EnvLines([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return @() }
    return [System.IO.File]::ReadAllLines($Path, $EnvEncoding)
}

# Read KEY=value from backend/.env without exporting the whole file.
function Get-EnvValue([string]$Path, [string]$Key) {
    $prefix = "$Key="
    foreach ($line in (Read-EnvLines $Path)) {
        if ($line.StartsWith($prefix, [System.StringComparison]::Ordinal)) {
            return $line.Substring($prefix.Length).Trim().Trim('"').Trim("'")
        }
    }
    return ""
}

# --- 0. tooling -------------------------------------------------------------
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Fail "Docker is not installed. Install Docker Desktop, then run this again."
}
& docker compose version *> $null
if ($LASTEXITCODE -ne 0) {
    Fail "'docker compose' (Compose v2) is not available. Update Docker Desktop."
}
if (-not (Get-Command npm -ErrorAction SilentlyContinue)) {
    Fail "npm is not installed. Install Node.js 22.12+ and reopen the terminal."
}

# Write (or replace) KEY=value in backend/.env without disturbing the rest.
function Set-EnvValue([string]$Path, [string]$Key, [string]$Value) {
    $prefix = "$Key="
    $lines = @(Read-EnvLines $Path)
    $found = $false
    $out = @()
    foreach ($line in $lines) {
        if ($line.StartsWith($prefix, [System.StringComparison]::Ordinal)) {
            $out += "$Key=$Value"
            $found = $true
        } else {
            $out += $line
        }
    }
    if (-not $found) { $out += "$Key=$Value" }
    # UTF-8 without a BOM: dotenv reads the generated file on every start.
    [System.IO.File]::WriteAllLines($Path, [string[]]$out, $EnvEncoding)
}

function New-RandomBytes([int]$Count) {
    $buffer = New-Object byte[] $Count
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($buffer) } finally { $rng.Dispose() }
    return $buffer
}

function New-RandomHex([int]$Count) {
    return (-join ((New-RandomBytes $Count) | ForEach-Object { $_.ToString("x2") }))
}

function New-RandomBase64Url([int]$Count) {
    return [Convert]::ToBase64String((New-RandomBytes $Count)).Replace("+", "-").Replace("/", "_").TrimEnd("=")
}

# --- 1. backend/.env --------------------------------------------------------
if (-not (Test-Path $EnvFile)) {
    Copy-Item (Join-Path $Backend ".env.example") $EnvFile
    Say "First run: created backend\.env with generated secrets."
    Set-EnvValue $EnvFile "AUTH_JWT_SECRET" (New-RandomBase64Url 48)
    Set-EnvValue $EnvFile "VAULT_MASTER_KEY" (New-RandomHex 32)
    Set-EnvValue $EnvFile "AUTH_PUBLIC_URL" "http://localhost:5174"
    Set-EnvValue $EnvFile "AUTH_GOOGLE_REDIRECT_URI" "http://localhost:5174/api/auth/google/callback"

    Write-Host ""
    Write-Host "Google OAuth is the only thing needed before sign-in." -ForegroundColor Cyan
    Write-Host "Google Cloud Console -> APIs & Services -> Credentials -> Web client."
    Write-Host "Authorized redirect URI: http://localhost:5174/api/auth/google/callback"
    $clientId = Read-Host "GOOGLE_CLIENT_ID (Enter to skip)"
    if (-not [string]::IsNullOrWhiteSpace($clientId)) {
        Set-EnvValue $EnvFile "GOOGLE_CLIENT_ID" $clientId.Trim()
    }
    $secureSecret = Read-Host "GOOGLE_CLIENT_SECRET (Enter to skip)" -AsSecureString
    $clientSecret = [System.Net.NetworkCredential]::new("", $secureSecret).Password
    if (-not [string]::IsNullOrWhiteSpace($clientSecret)) {
        Set-EnvValue $EnvFile "GOOGLE_CLIENT_SECRET" $clientSecret.Trim()
    }
    Write-Host ""
}

$unsetKeys = @()
foreach ($key in @("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "AUTH_JWT_SECRET", "VAULT_MASTER_KEY")) {
    $value = Get-EnvValue $EnvFile $key
    if ($value -eq "" -or
        $value -eq "replace-with-a-long-random-string" -or
        $value -match "^0{64}$") {
        $unsetKeys += $key
    }
}
if ($unsetKeys.Count -gt 0) {
    Warn "backend/.env still has empty or placeholder values: $($unsetKeys -join ', ')"
    Warn "The stack starts, but Google sign-in and the integration vault need real values."
}

$MigrationUrl = Get-EnvValue $EnvFile "CASE_MIGRATION_URL"
if (-not $MigrationUrl) {
    Fail "CASE_MIGRATION_URL is missing from backend/.env (copy backend/.env.example)."
}

# --- 2. Python environment --------------------------------------------------
$Python = $null
foreach ($candidate in @((Join-Path $Backend ".venv\Scripts\python.exe"),
                         (Join-Path $Backend ".venv\bin\python"))) {
    if (Test-Path $candidate) { $Python = $candidate; break }
}

if (-not $Python) {
    $bootstrap = $env:PYTHON
    $useLauncher = $false
    if (-not $bootstrap) {
        $cmd = Get-Command python -ErrorAction SilentlyContinue
        if ($cmd) { $bootstrap = $cmd.Source }
    }
    if (-not $bootstrap -and (Get-Command py -ErrorAction SilentlyContinue)) {
        $bootstrap = "py"
        $useLauncher = $true
    }
    if (-not $bootstrap) {
        Fail "Python 3.11+ was not found. Install it, or use the Docker option in RUNBOOK.md."
    }

    Say "Creating backend\.venv ..."
    if ($useLauncher) {
        & py -3 -m venv (Join-Path $Backend ".venv")
    } else {
        & $bootstrap -m venv (Join-Path $Backend ".venv")
    }
    if ($LASTEXITCODE -ne 0) { Fail "Could not create backend\.venv." }

    $Python = Join-Path $Backend ".venv\Scripts\python.exe"
    if (-not (Test-Path $Python)) { $Python = Join-Path $Backend ".venv\bin\python" }
}

# Install only when requirements.txt is newer than the last successful install.
$stamp = Join-Path $Backend ".venv\.requirements.stamp"
$requirements = Join-Path $Backend "requirements.txt"
$needsInstall = -not (Test-Path $stamp)
if (-not $needsInstall) {
    $needsInstall = (Get-Item $requirements).LastWriteTime -gt (Get-Item $stamp).LastWriteTime
}
if ($needsInstall) {
    Say "Installing backend dependencies ..."
    & $Python -m pip install -q --disable-pip-version-check -r $requirements
    if ($LASTEXITCODE -ne 0) {
        Fail "pip install failed. Run it by hand: $Python -m pip install -r backend\requirements.txt"
    }
    New-Item -ItemType File -Path $stamp -Force | Out-Null
}

# --- 3. dashboard dependencies ---------------------------------------------
# Check the vite binary, not the folder: an empty or leftover node_modules
# reports True and the run then fails on a missing .bin\vite.cmd.
if (-not (Test-Path (Join-Path $Dashboard "node_modules\.bin\vite.cmd"))) {
    Say "Installing dashboard dependencies (npm ci) ..."
    Push-Location $Dashboard
    try { & npm ci } finally { Pop-Location }
    if ($LASTEXITCODE -ne 0) { Fail "npm ci failed in dashboard\." }
}

# --- 4. PostgreSQL ----------------------------------------------------------
Say "Starting PostgreSQL (docker compose up -d postgres) ..."
& docker compose up -d postgres
if ($LASTEXITCODE -ne 0) { Fail "Could not start the postgres service." }

Say "Waiting for PostgreSQL to report healthy ..."
$status = ""
$deadline = (Get-Date).AddSeconds(60)
while ((Get-Date) -lt $deadline) {
    $containerId = (& docker compose ps -q postgres 2>$null | Select-Object -First 1)
    if ($containerId) {
        $status = (& docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' $containerId 2>$null)
    }
    if ($status -eq "healthy") { break }
    if ($status -eq "unhealthy") {
        Fail "The Postgres container is unhealthy. Inspect it with: docker compose logs postgres"
    }
    Start-Sleep -Seconds 1
}
if ($status -ne "healthy") {
    Fail "PostgreSQL did not become healthy within 60s. Inspect it with: docker compose logs postgres"
}

# --- 5. migrations ----------------------------------------------------------
Say "Applying migrations (already-applied files are skipped) ..."
Push-Location $Backend
try {
    $env:CASE_MIGRATION_URL = $MigrationUrl
    & $Python -m src.storage.migrate
    if ($LASTEXITCODE -ne 0) { Fail "Migrations failed. Fix the error above, then rerun this script." }

    Say "Ensuring the LangGraph checkpoint tables ..."
    & $Python -m src.storage.checkpoint_setup
    if ($LASTEXITCODE -ne 0) { Fail "Checkpoint setup failed. Fix the error above, then rerun this script." }
} finally {
    Pop-Location
}

# --- 6. backend + dashboard -------------------------------------------------
Say "Backend   -> http://127.0.0.1:$ApiPort  (hot reload)"
Say "Dashboard -> http://localhost:$WebPort  (hot reload)"
Say "Ctrl+C stops both. PostgreSQL keeps running: docker compose down"

$env:HOST = "127.0.0.1"
$env:PORT = $ApiPort
$env:RELOAD = "true"

$backendProcess = Start-Process -FilePath $Python `
    -ArgumentList "run.py" `
    -WorkingDirectory $Backend `
    -NoNewWindow `
    -PassThru

try {
    Push-Location $Dashboard
    $env:VITE_API_PROXY = "http://127.0.0.1:$ApiPort"
    # strictPort: fail loudly instead of silently moving to another port,
    # because the Google OAuth redirect URI is pinned to this one.
    & .\node_modules\.bin\vite.cmd --host 127.0.0.1 --port $WebPort --strictPort
} finally {
    Pop-Location
    if ($backendProcess -and -not $backendProcess.HasExited) {
        Stop-Process -Id $backendProcess.Id -Force -ErrorAction SilentlyContinue
    }
}
