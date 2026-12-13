"""CASE — manual-start duplicate guard (Start Node design revision 4, §2 and §4).

Option B: one active manual run per operator per template.

* ``RUNNING`` and ``PAUSED`` block. Every terminal status lets a new start in.
* ``closed_at IS NULL`` is only an extra consistency check. ``status`` decides,
  because ``closed_at`` was added later without a backfill.
* A transaction-scoped advisory lock serialises starts for one operator and
  template. The lock, the lookup and the insert share one transaction, so
  under READ COMMITTED the lookup sees the previous holder's committed row.
* The predicate filters ``source = 'WEB_APP'``, so ingress channels are never
  blocked and never block a manual start.

This module raises a refusal with no audit event and no state change, as the
design states in §9.
"""

from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from .errors import conflict

MANUAL_SOURCE = "WEB_APP"
ACTIVE_STATUSES = ("RUNNING", "PAUSED")


def _lock_key(template_id: str, created_by: str) -> str:
    """Namespaced, so this key never shares a meaning with the audit or name locks."""
    return f"start:{template_id}:{created_by}"


async def lock_manual_start(
    conn: AsyncConnection, *, template_id: str, created_by: str
) -> None:
    """Take the transaction-scoped advisory lock for one operator and template.

    ``hashtextextended`` returns a 64-bit key, the same choice the workspace
    audit lock uses. A hash collision can only make two unrelated starts wait;
    the lookup below still runs, so it cannot allow a duplicate.
    """
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0))",
        (_lock_key(template_id, created_by),),
    )


async def active_manual_runs(
    conn: AsyncConnection, *, template_id: str, created_by: str
) -> list[dict[str, Any]]:
    """Matching active rows, newest first, read in the caller's transaction.

    `status` is the lifecycle decision (design §2). `closed_at IS NULL` is only
    an extra consistency check: the column has no backfill, so it must never
    decide on its own. The placeholders come from `ACTIVE_STATUSES`, so the
    status list exists in one place only.
    """
    placeholders = ", ".join(["%s"] * len(ACTIVE_STATUSES))
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT instance_id, status FROM workflow_instances "
            " WHERE template_id = %s AND created_by = %s AND source = %s "
            f"   AND status IN ({placeholders}) AND closed_at IS NULL "
            " ORDER BY created_at DESC, instance_id DESC",
            (template_id, created_by, MANUAL_SOURCE, *ACTIVE_STATUSES),
        )
        return list(await cur.fetchall())


async def refuse_active_manual_start(
    conn: AsyncConnection, *, template_id: str, created_by: str
) -> None:
    """Lock, then refuse when this operator already has an active run.

    Must be called inside the same transaction as ``InstanceRepo.create``.
    """
    await lock_manual_start(conn, template_id=template_id, created_by=created_by)
    rows = await active_manual_runs(conn, template_id=template_id, created_by=created_by)
    if not rows:
        return
    newest = rows[0]
    raise conflict(
        "This operator already has an active run of this workflow. "
        "Open it or cancel it before starting another.",
        {
            "activeInstanceId": str(newest["instance_id"]),
            "activeCount": len(rows),
            "instanceStatus": newest["status"],
            "templateId": template_id,
        },
    )


__all__ = [
    "ACTIVE_STATUSES",
    "MANUAL_SOURCE",
    "active_manual_runs",
    "lock_manual_start",
    "refuse_active_manual_start",
]
