"""Real PostgreSQL fixtures for the ingress reliability tests.

Message claims, listener leases and cursor identity are *database* semantics:
`INSERT ... ON CONFLICT` under concurrency, row locks, expiry and fencing. A
dict-backed fake would prove nothing, so these tests run against a real server,
the real migrations and the real `case_app` role (the same split production
uses, so a missing GRANT fails here instead of in production).

Database: `case_test_ingress`, created once per run and dropped first. Defaults
follow docker-compose.yml (127.0.0.1:5433); a native server on 5432 is tried
next. When neither answers the tests skip with the reason instead of pretending
to pass.

Settings:
  CASE_TEST_ADMIN_URL       postgresql://postgres:postgres@127.0.0.1:5433/postgres
  CASE_TEST_OWNER_PASSWORD  case_owner_dev
  CASE_TEST_APP_PASSWORD    case_app_dev
"""

from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass
from typing import AsyncIterator

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from src.storage.database import Database
from src.storage.migrate import apply_migrations

OWNER_PASSWORD = os.environ.get("CASE_TEST_OWNER_PASSWORD", "case_owner_dev")
APP_PASSWORD = os.environ.get("CASE_TEST_APP_PASSWORD", "case_app_dev")
TEST_DB = "case_test_ingress"

CANDIDATE_ADMIN_URLS = (
    os.environ.get("CASE_TEST_ADMIN_URL"),
    "postgresql://postgres:postgres@127.0.0.1:5433/postgres",
    "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
)


@dataclass(frozen=True)
class PgUrls:
    owner: str
    app: str


@pytest.fixture(scope="session")
def pg_urls() -> PgUrls:
    admin_url = None
    for candidate in CANDIDATE_ADMIN_URLS:
        if not candidate:
            continue
        try:
            admin = psycopg.connect(candidate, autocommit=True, connect_timeout=3)
        except psycopg.OperationalError:
            continue
        admin_url = candidate
        admin.close()
        break
    else:
        pytest.skip("PostgreSQL not reachable on 5433 or 5432; start it with `docker compose up -d`")

    with psycopg.connect(admin_url, autocommit=True) as admin:
        roles = {
            row[0]
            for row in admin.execute(
                "SELECT rolname FROM pg_roles WHERE rolname IN ('case_owner', 'case_app')"
            )
        }
        if roles != {"case_owner", "case_app"}:
            pytest.skip("roles case_owner / case_app are missing: run backend/db/init/01_roles.sql as postgres")
        admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        admin.execute(f"CREATE DATABASE {TEST_DB} OWNER case_owner")

    urls = PgUrls(
        owner=make_conninfo(admin_url, dbname=TEST_DB, user="case_owner", password=OWNER_PASSWORD),
        app=make_conninfo(admin_url, dbname=TEST_DB, user="case_app", password=APP_PASSWORD),
    )
    apply_migrations(urls.owner)
    # Cursors reference operators; the two rows every test may use.
    with psycopg.connect(urls.owner, autocommit=True) as owner:
        owner.execute(
            "INSERT INTO operators (operator_id, display_name, role, email) VALUES "
            "  ('u-operator', 'Operator', 'operator', 'operator@example.com'), "
            "  ('u-other', 'Other', 'operator', 'other@example.com') "
            "ON CONFLICT (operator_id) DO NOTHING"
        )
    return urls


@pytest.fixture
def anyio_backend():
    """psycopg's async mode cannot run on Windows' default ProactorEventLoop."""
    return "asyncio", {"loop_factory": asyncio.SelectorEventLoop}


@pytest.fixture
async def db(pg_urls: PgUrls) -> AsyncIterator[Database]:
    async with Database(pg_urls.app, max_size=10) as database:
        yield database


@pytest.fixture
async def owner(pg_urls: PgUrls) -> AsyncIterator[psycopg.AsyncConnection]:
    """The owner role: used only to age rows (simulate a crashed process)."""
    async with await psycopg.AsyncConnection.connect(pg_urls.owner, autocommit=True) as conn:
        yield conn


if sys.platform == "win32":  # pragma: no cover - test-process policy
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

__all__ = ["PgUrls", "anyio_backend", "db", "owner", "pg_urls"]
