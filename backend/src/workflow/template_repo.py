"""CASE — template and review persistence (async, one shared pool)."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncIterator

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from ..storage.database import Database
from .schemas import iso_utc

TEMPLATE_SELECT = """
SELECT t.template_id, t.name, t.version, t.steps, t.origin, t.is_active,
       t.template_hash, t.based_on_version, t.created_by, t.created_at, t.updated_at,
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
        "name": row["name"],
        "version": int(row["version"]),
        "steps": _steps(row["steps"]),
        "origin": row["origin"],
        "isActive": bool(row["is_active"]),
        "templateHash": row.get("template_hash"),
        "basedOnVersion": row.get("based_on_version"),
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
        origin: str,
        created_by: str | None,
        review_status: str,
        review_comments: str | None,
        template_hash: str,
        version: int = 1,
        based_on_version: int | None = None,
        session: AsyncConnection | None = None,
    ) -> dict[str, Any]:
        async with self._session(session) as conn:
            row = await self._one(
                conn,
                "INSERT INTO workflow_templates "
                "  (name, version, steps, origin, is_active, template_hash, based_on_version, created_by) "
                "VALUES (%s, %s, %s::jsonb, %s, FALSE, %s, %s, %s) "
                "RETURNING template_id",
                (name, version, json.dumps(steps), origin, template_hash, based_on_version, created_by),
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
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        async with self._db.connection() as conn:
            rows = await self._all(conn, f"{TEMPLATE_SELECT} {clause} ORDER BY t.created_at DESC", params)
        return [template_to_json(row) for row in rows]

    async def versions(self, template_id: str) -> list[dict[str, Any]]:
        current = await self.get(template_id)
        if current is None:
            return []
        async with self._db.connection() as conn:
            rows = await self._all(
                conn,
                f"{TEMPLATE_SELECT} WHERE t.name = %s ORDER BY t.version DESC, t.created_at DESC",
                (current["name"],),
            )
        return [template_to_json(row) for row in rows]

    async def lock_versions(self, name: str, *, session: AsyncConnection) -> None:
        """Serialize version creation for one template name.

        A transaction-scoped advisory lock needs no migration, is released on
        commit or rollback, and keeps MAX(version) stable for the transaction,
        so two concurrent requests cannot compute the same next version.
        """
        await session.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (name,))

    async def next_version(self, name: str, *, session: AsyncConnection) -> int:
        row = await self._one(
            session,
            "SELECT COALESCE(MAX(version), 0) + 1 AS next_version "
            "  FROM workflow_templates WHERE name = %s",
            (name,),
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
        template_hash: str,
        session: AsyncConnection,
    ) -> None:
        await session.execute(
            "UPDATE workflow_templates SET name = %s, steps = %s::jsonb, template_hash = %s, "
            "       updated_at = now() WHERE template_id = %s",
            (name, json.dumps(steps), template_hash, template_id),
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

    async def deactivate_siblings(
        self, *, name: str, keep_id: str, session: AsyncConnection
    ) -> None:
        """An approved version is the only active one with its name."""
        await session.execute(
            "UPDATE workflow_templates SET is_active = FALSE, updated_at = now() "
            " WHERE name = %s AND template_id <> %s AND is_active = TRUE",
            (name, keep_id),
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
                "SELECT template_id, steps FROM workflow_templates WHERE template_hash IS NULL",
            )
        return [dict(row) for row in rows]


__all__ = ["TemplateRepo", "template_to_json", "TEMPLATE_SELECT"]
