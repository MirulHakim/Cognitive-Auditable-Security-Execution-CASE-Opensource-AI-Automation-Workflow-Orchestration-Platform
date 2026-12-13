"""CASE — template and review persistence (async, one shared pool)."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncIterator
from uuid import uuid4

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from ..storage.database import Database
from .schemas import iso_utc

TEMPLATE_SELECT = """
SELECT t.template_id, t.lineage_id, t.name, t.purpose, t.version, t.steps, t.origin, t.is_active,
       t.template_hash, t.based_on_version, t.created_by, t.created_at, t.updated_at,
       t.archived_at, t.archived_by,
       r.status AS review_status, r.reviewed_by, r.comments AS review_comments,
       r.created_at AS reviewed_at
  FROM workflow_templates t
  LEFT JOIN LATERAL (
        SELECT status, reviewed_by, comments, created_at
          FROM template_reviews
         WHERE template_id = t.template_id
         ORDER BY created_at DESC, review_id DESC
         LIMIT 1
  ) r ON TRUE
"""


def _steps(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, str):
        return json.loads(value)
    return list(value or [])


def template_to_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "templateId": str(row["template_id"]),
        # Stable logical identity shared by every version of this workflow.
        # Falls back to the row id only for a row read before migration 019.
        "lineageId": str(row.get("lineage_id") or row["template_id"]),
        "name": row["name"],
        # C4.2: optional; NULL for every template stored before the field existed.
        "purpose": row.get("purpose"),
        "version": int(row["version"]),
        "steps": _steps(row["steps"]),
        "origin": row["origin"],
        "isActive": bool(row["is_active"]),
        "templateHash": row.get("template_hash"),
        "basedOnVersion": row.get("based_on_version"),
        # Archive is a flag, never a delete: the row and its history stay.
        "archivedAt": iso_utc(row.get("archived_at")),
        "archivedBy": row.get("archived_by"),
        "createdBy": row.get("created_by"),
        "createdAt": iso_utc(row["created_at"]),
        "updatedAt": iso_utc(row["updated_at"]),
        "reviewStatus": row.get("review_status") or "PENDING",
        "reviewedBy": row.get("reviewed_by"),
        "reviewComments": row.get("review_comments"),
        "reviewedAt": iso_utc(row.get("reviewed_at")),
    }


class TemplateRepo:
    def __init__(self, database: Database) -> None:
        self._db = database

    @asynccontextmanager
    async def _session(self, session: AsyncConnection | None) -> AsyncIterator[AsyncConnection]:
        if session is not None:
            yield session
            return
        async with self._db.connection() as conn:
            yield conn

    async def _one(self, conn: AsyncConnection, sql: str, params: Any = None) -> dict[str, Any] | None:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return await cur.fetchone()

    async def _all(self, conn: AsyncConnection, sql: str, params: Any = None) -> list[dict[str, Any]]:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return await cur.fetchall()

    async def create(
        self,
        *,
        name: str,
        steps: list[dict[str, Any]],
        purpose: str | None = None,
        origin: str,
        created_by: str | None,
        review_status: str,
        review_comments: str | None,
        template_hash: str,
        version: int = 1,
        based_on_version: int | None = None,
        lineage_id: str | None = None,
        session: AsyncConnection | None = None,
    ) -> dict[str, Any]:
        # A new independent workflow gets a new lineage; a new version passes the
        # source row's lineage. Never derived from the name.
        lineage = lineage_id or str(uuid4())
        async with self._session(session) as conn:
            row = await self._one(
                conn,
                "INSERT INTO workflow_templates "
                "  (template_id, lineage_id, name, purpose, version, steps, origin, is_active, "
                "   template_hash, based_on_version, created_by) "
                "VALUES (gen_random_uuid(), %s, %s, %s, %s, %s::jsonb, %s, FALSE, %s, %s, %s) "
                "RETURNING template_id",
                (
                    lineage,
                    name,
                    purpose,
                    version,
                    json.dumps(steps),
                    origin,
                    template_hash,
                    based_on_version,
                    created_by,
                ),
            )
            assert row is not None
            await conn.execute(
                "INSERT INTO template_reviews (template_id, status, reviewed_by, comments) "
                "VALUES (%s, %s, NULL, %s)",
                (row["template_id"], review_status, review_comments),
            )
            created = await self._one(
                conn, f"{TEMPLATE_SELECT} WHERE t.template_id = %s", (row["template_id"],)
            )
        assert created is not None
        return template_to_json(created)

    async def get(
        self, template_id: str, *, session: AsyncConnection | None = None, for_update: bool = False
    ) -> dict[str, Any] | None:
        async with self._session(session) as conn:
            suffix = " FOR UPDATE OF t" if for_update else ""
            row = await self._one(conn, f"{TEMPLATE_SELECT} WHERE t.template_id = %s{suffix}", (template_id,))
        return template_to_json(row) if row else None

    async def list(self, filters: dict[str, str]) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if filters.get("origin"):
            where.append("t.origin = %s")
            params.append(filters["origin"])
        if filters.get("is_active") in {"true", "false"}:
            where.append("t.is_active = %s")
            params.append(filters["is_active"] == "true")
        if filters.get("status"):
            where.append("COALESCE(r.status, 'PENDING') = %s")
            params.append(filters["status"])
        # The normal list hides archived workflows. `archived=true` is the
        # archived view; `archived=any` is used by callers that need every row.
        if filters.get("archived") == "true":
            where.append("t.archived_at IS NOT NULL")
        elif filters.get("archived") != "any":
            where.append("t.archived_at IS NULL")
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        async with self._db.connection() as conn:
            rows = await self._all(conn, f"{TEMPLATE_SELECT} {clause} ORDER BY t.created_at DESC", params)
        return [template_to_json(row) for row in rows]

    async def versions(self, template_id: str) -> list[dict[str, Any]]:
        """History is scoped by lineage, never by name."""
        current = await self.get(template_id)
        if current is None:
            return []
        async with self._db.connection() as conn:
            rows = await self._all(
                conn,
                f"{TEMPLATE_SELECT} WHERE t.lineage_id = %s "
                " ORDER BY t.version DESC, t.created_at DESC",
                (current["lineageId"],),
            )
        return [template_to_json(row) for row in rows]

    async def lock_versions(self, lineage_id: str, *, session: AsyncConnection) -> None:
        """Serialize every lifecycle write for one logical workflow.

        A transaction-scoped advisory lock needs no migration, is released on
        commit or rollback, and keeps MAX(version) stable for the transaction,
        so two concurrent requests cannot compute the same next version. The
        same lock is taken before the row locks by archive and permanent
        delete, which prevents a lock-order cycle between them.
        """
        await session.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (lineage_id,))

    async def lock_lineage_rows(self, lineage_id: str, *, session: AsyncConnection) -> None:
        """Lock every version row in one lineage, in a stable order."""
        await session.execute(
            "SELECT template_id FROM workflow_templates "
            " WHERE lineage_id = %s ORDER BY template_id FOR UPDATE",
            (lineage_id,),
        )

    async def active_executions(
        self, lineage_id: str, *, session: AsyncConnection
    ) -> list[dict[str, Any]]:
        """Running or paused runs that still depend on this lineage."""
        rows = await self._all(
            session,
            "SELECT instance_id, status FROM workflow_instances "
            " WHERE template_lineage_id = %s AND status IN ('RUNNING', 'PAUSED') "
            " ORDER BY created_at DESC, instance_id DESC",
            (lineage_id,),
        )
        return [dict(row) for row in rows]

    async def permanent_delete(self, lineage_id: str, *, session: AsyncConnection) -> int:
        """Physically remove every version row in one lineage.

        `template_reviews` cascades from the template row. Execution rows are
        kept by the `ON DELETE SET NULL` reference in migration 020.
        """
        cur = await session.execute(
            "DELETE FROM workflow_templates WHERE lineage_id = %s", (lineage_id,)
        )
        return int(cur.rowcount or 0)

    async def next_version(self, lineage_id: str, *, session: AsyncConnection) -> int:
        row = await self._one(
            session,
            "SELECT COALESCE(MAX(version), 0) + 1 AS next_version "
            "  FROM workflow_templates WHERE lineage_id = %s",
            (lineage_id,),
        )
        return int(row["next_version"]) if row else 1

    async def reviews(self, template_id: str) -> list[dict[str, Any]]:
        async with self._db.connection() as conn:
            rows = await self._all(
                conn,
                "SELECT review_id, template_id, status, reviewed_by, comments, created_at "
                "  FROM template_reviews WHERE template_id = %s "
                " ORDER BY created_at ASC, review_id ASC",
                (template_id,),
            )
        return [
            {
                "reviewId": str(row["review_id"]),
                "templateId": str(row["template_id"]),
                "status": row["status"],
                "reviewedBy": row["reviewed_by"],
                "comments": row["comments"],
                "createdAt": iso_utc(row["created_at"]),
            }
            for row in rows
        ]

    async def insert_review(
        self,
        template_id: str,
        *,
        status: str,
        reviewed_by: str | None,
        comments: str | None,
        session: AsyncConnection,
    ) -> None:
        await session.execute(
            "INSERT INTO template_reviews (template_id, status, reviewed_by, comments) "
            "VALUES (%s, %s, %s, %s)",
            (template_id, status, reviewed_by, comments),
        )

    async def update_fields(
        self,
        template_id: str,
        *,
        name: str,
        steps: list[dict[str, Any]],
        purpose: str | None,
        template_hash: str,
        session: AsyncConnection,
    ) -> None:
        await session.execute(
            "UPDATE workflow_templates SET name = %s, purpose = %s, steps = %s::jsonb, "
            "       template_hash = %s, updated_at = now() WHERE template_id = %s",
            (name, purpose, json.dumps(steps), template_hash, template_id),
        )

    async def set_active(
        self,
        template_id: str,
        active: bool,
        *,
        session: AsyncConnection | None = None,
    ) -> dict[str, Any] | None:
        async with self._session(session) as conn:
            row = await self._one(
                conn,
                "UPDATE workflow_templates SET is_active = %s, updated_at = now() "
                " WHERE template_id = %s RETURNING template_id",
                (active, template_id),
            )
            if row is None:
                return None
            updated = await self._one(conn, f"{TEMPLATE_SELECT} WHERE t.template_id = %s", (template_id,))
        return template_to_json(updated) if updated else None

    async def archive(
        self,
        template_id: str,
        *,
        archived_by: str | None,
        session: AsyncConnection,
    ) -> dict[str, Any] | None:
        """Archive every version of one lineage; never another workflow.

        The lineage rows are locked first, so a concurrent version creation
        cannot add an unarchived sibling between the lock and the update. No row
        is removed and no execution, checkpoint or audit row is touched.
        """
        await session.execute(
            "SELECT template_id FROM workflow_templates "
            " WHERE lineage_id = (SELECT lineage_id FROM workflow_templates "
            "                      WHERE template_id = %s) FOR UPDATE",
            (template_id,),
        )
        await session.execute(
            "UPDATE workflow_templates "
            "   SET archived_at = now(), archived_by = %s, is_active = FALSE, "
            "       updated_at = now() "
            " WHERE archived_at IS NULL "
            "   AND lineage_id = (SELECT lineage_id FROM workflow_templates "
            "                       WHERE template_id = %s)",
            (archived_by, template_id),
        )
        row = await self._one(
            session, f"{TEMPLATE_SELECT} WHERE t.template_id = %s", (template_id,)
        )
        return template_to_json(row) if row else None

    async def deactivate_siblings(
        self, *, lineage_id: str, keep_id: str, session: AsyncConnection
    ) -> None:
        """An approved version is the only active one in its lineage."""
        await session.execute(
            "UPDATE workflow_templates SET is_active = FALSE, updated_at = now() "
            " WHERE lineage_id = %s AND template_id <> %s AND is_active = TRUE",
            (lineage_id, keep_id),
        )

    async def set_hash(
        self, template_id: str, template_hash: str, *, session: AsyncConnection | None = None
    ) -> None:
        async with self._session(session) as conn:
            await conn.execute(
                "UPDATE workflow_templates SET template_hash = %s WHERE template_id = %s",
                (template_hash, template_id),
            )

    async def rows_missing_hash(self) -> list[dict[str, Any]]:
        async with self._db.connection() as conn:
            rows = await self._all(
                conn,
                "SELECT template_id, steps, purpose FROM workflow_templates "
                " WHERE template_hash IS NULL",
            )
        return [dict(row) for row in rows]


__all__ = ["TemplateRepo", "template_to_json", "TEMPLATE_SELECT"]
