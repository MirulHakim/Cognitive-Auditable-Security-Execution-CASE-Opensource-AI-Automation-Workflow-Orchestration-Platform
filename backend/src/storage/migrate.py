"""
CASE — Shared storage
Migration runner: applies backend/migrations/*.sql in filename order

Location: src/storage/migrate.py

Run it as the table OWNER (case_owner), never as case_app (§6 role split):

    set CASE_MIGRATION_URL=postgresql://case_owner:case_owner_dev@127.0.0.1:5432/case_dev
    python -m src.storage.migrate

Each file runs in its own transaction and is recorded in `schema_migrations`,
so running the command again only applies new files. A file that fails is
rolled back completely and the files after it are not applied.

A session advisory lock serialises concurrent runs (a dev and the Compose
backend can start at the same moment); the loser waits, then sees the winner's
rows in `schema_migrations` and applies nothing.

Never edit a migration that has already been applied; add a new numbered
file instead (e.g. 004_...sql).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import psycopg

MIGRATION_URL_ENV = "CASE_MIGRATION_URL"
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"  # backend/migrations
# Arbitrary but stable key protecting the whole apply loop.
MIGRATION_LOCK_KEY = 1128354629  # 0x43415345 == "CASE"


def apply_migrations(conninfo: str, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply the .sql files not applied yet; return their names."""
    if not directory.is_dir():
        raise SystemExit(f"Migrations directory not found: {directory}")

    applied_now: list[str] = []
    # autocommit=True so each `with conn.transaction()` below is a real BEGIN/COMMIT.
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                filename   text PRIMARY KEY,
                applied_at timestamptz NOT NULL DEFAULT now()
            )""")
        # Serialise concurrent migrators, then read the applied set *under* the
        # lock so a second run cannot apply the same file twice.
        conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
        try:
            done = {row[0] for row in conn.execute("SELECT filename FROM schema_migrations")}
            for path in sorted(directory.glob("*.sql")):
                if path.name in done:
                    continue
                with conn.transaction():
                    # No parameters: psycopg sends the file as-is, several statements allowed.
                    conn.execute(path.read_text(encoding="utf-8"))
                    conn.execute("INSERT INTO schema_migrations (filename) VALUES (%s)", (path.name,))
                applied_now.append(path.name)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
    return applied_now


def main() -> int:
    conninfo = os.environ.get(MIGRATION_URL_ENV)
    if not conninfo:
        print(f"Set {MIGRATION_URL_ENV} to the owner connection URL (see the docstring).", file=sys.stderr)
        return 2
    applied = apply_migrations(conninfo)
    print("Applied: " + ", ".join(applied) if applied else "Nothing to apply; database is up to date.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
