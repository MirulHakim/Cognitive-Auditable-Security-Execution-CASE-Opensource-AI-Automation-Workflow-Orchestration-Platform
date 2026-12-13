"""CASE — install the checkpoint fence (Phase 1)

Attaches the three checkpoint triggers and gives every open run a lapsed
lease. Run ONCE per database, as the table owner, in the same maintenance
window in which WORKFLOW_FENCE_ENABLED is turned on:

    set CASE_MIGRATION_URL=postgresql://case_owner:...@127.0.0.1:5433/case_workflow_db
    python -m src.storage.fence_setup

Why a separate command: while the flag is off the app writes checkpoints
without a lease token, so an active trigger would reject every run. The fence
and the flag must be switched together (see PROGRESS / Phase 1 rollout).

`checkpoint_setup` must have run first: the triggers attach to LangGraph's
own tables, which only the owner may create.

Rollout order (the fence and the flag are not independent):

1. stop every workflow worker;
2. apply migration 016/017 and run this command;
3. set WORKFLOW_FENCE_ENABLED=true;
4. start the workers.

The backfill gives every RUNNING or PAUSED run a lapsed generation-1 lease, so
the worker that was mid-run no longer owns it and must take over (generation 2)
after the restart. That is why the workers stop first: a fence attached under a
flag-off worker would reject that worker's next checkpoint write.

Deletion is not part of the contract: the triggers reject DELETE on all three
checkpoint tables, and `FencedPostgresSaver.adelete_thread` / `aprune` refuse to
reach SQL. Checkpoint history is never erased behind the fence.
"""

from __future__ import annotations

import os
import sys

import psycopg

MIGRATION_URL_ENV = "CASE_MIGRATION_URL"


def _conninfo() -> str:
    conninfo = os.environ.get(MIGRATION_URL_ENV)
    if not conninfo:
        raise SystemExit(
            f"Set {MIGRATION_URL_ENV} to the owner connection URL, e.g. "
            "postgresql://case_owner:...@127.0.0.1:5433/case_workflow_db"
        )
    return conninfo


def ensure_fence(conninfo: str) -> dict[str, int]:
    """Attach the triggers and backfill open runs; repeatable."""
    with psycopg.connect(conninfo, autocommit=True) as conn:
        row = conn.execute(
            "SELECT triggers_installed, leases_backfilled "
            "  FROM case_install_checkpoint_fence()"
        ).fetchone()
    assert row is not None
    return {"triggersInstalled": int(row[0]), "leasesBackfilled": int(row[1])}


def main() -> int:
    try:
        result = ensure_fence(_conninfo())
    except psycopg.Error as exc:
        print(f"Fence installation failed: {exc}", file=sys.stderr)
        return 1
    print(
        "Checkpoint fence installed: "
        f"{result['triggersInstalled']} triggers, "
        f"{result['leasesBackfilled']} open runs backfilled."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["ensure_fence", "main"]
