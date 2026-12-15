"""
CASE — LangGraph checkpoint setup

Creates the four tables AsyncPostgresSaver needs and grants them to the
application role. Run ONCE per database, as the table owner:

    set CASE_MIGRATION_URL=postgresql://case_owner:...@127.0.0.1:5433/case_workflow_db
    python -m src.storage.checkpoint_setup

Why a separate command: the checkpointer needs autocommit + dict_row, so it has
its own connection to the same database (UNIFICATION_PLAN §3 rule 2 exception).
Its DDL must run as case_owner; the app connects as case_app and cannot create
tables.
"""

from __future__ import annotations

import asyncio
import os
import sys

import psycopg

MIGRATION_URL_ENV = "CASE_MIGRATION_URL"
CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations")


def _conninfo() -> str:
    conninfo = os.environ.get(MIGRATION_URL_ENV)
    if not conninfo:
        raise SystemExit(
            f"Set {MIGRATION_URL_ENV} to the owner connection URL, e.g. "
            "postgresql://case_owner:...@127.0.0.1:5433/case_workflow_db"
        )
    return conninfo


def grant_to_app(conninfo: str) -> None:
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute(
            """
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'case_app') THEN
                    EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON '
                        || 'checkpoints, checkpoint_blobs, checkpoint_writes, checkpoint_migrations '
                        || 'TO case_app';
                END IF;
            END $$;
            """
        )


async def create_tables(conninfo: str) -> None:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    async with AsyncPostgresSaver.from_conn_string(conninfo) as saver:
        await saver.setup()


def main() -> int:
    if sys.platform == "win32":
        # psycopg's async mode cannot run on the default ProactorEventLoop.
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    conninfo = _conninfo()
    asyncio.run(create_tables(conninfo))
    grant_to_app(conninfo)
    print("LangGraph checkpoint tables created and granted to case_app.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
