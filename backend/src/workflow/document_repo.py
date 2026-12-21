"""CASE — persistence for uploaded templates and generated documents."""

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
SELECT template_id, workspace_id, scope, operator_id, name, description, format,
       storage_path, original_filename, size_bytes, placeholders_json,
       layout_blueprint_html, created_by, created_at
  FROM document_templates
"""

GENERATED_SELECT = """
SELECT g.document_id, g.workspace_id, g.scope, g.operator_id, g.template_id,
       g.workflow_instance_id, g.name, g.format, g.mime_type, g.storage_path,
       g.size_bytes, g.created_at, t.name AS template_name
  FROM generated_documents g
  LEFT JOIN document_templates t ON t.template_id = g.template_id
"""


def _json(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value if value is not None else default


def template_to_json(row: dict[str, Any]) -> dict[str, Any]:
    schema = _json(row.get("placeholders_json"), {})
    if isinstance(schema, list):
        schema = {"placeholders": schema, "loops": [], "placeholder_count": len(schema)}
    placeholders = list(schema.get("placeholders") or [])
    return {
        "id": str(row["template_id"]),
        "name": row["name"],
        "description": row.get("description"),
        "scope": row["scope"],
        "format": row["format"],
        "sizeBytes": int(row.get("size_bytes") or 0),
        "originalFilename": row.get("original_filename"),
        "placeholders": placeholders,
        "loops": list(schema.get("loops") or []),
        "placeholderCount": int(
            schema.get("placeholder_count")
            if schema.get("placeholder_count") is not None
            else len(placeholders)
        ),
        "hasLayoutBlueprint": bool(row.get("layout_blueprint_html")),
        "layoutSource": schema.get("layout_source"),
        "layoutLimitations": list(schema.get("layout_limitations") or []),
        "ocrPages": list(schema.get("ocr_pages") or []),
        "tableCount": len(schema.get("tables") or []),
        "createdBy": row.get("created_by"),
        "createdAt": iso_utc(row.get("created_at")),
        "kind": "template",
    }


def generated_to_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["document_id"]),
        "name": row["name"],
        "scope": row["scope"],
        "format": row["format"],
        "mimeType": row["mime_type"],
        "sizeBytes": int(row.get("size_bytes") or 0),
        "templateId": str(row["template_id"]) if row.get("template_id") else None,
        "templateName": row.get("template_name"),
        "workflowInstanceId": (
            str(row["workflow_instance_id"]) if row.get("workflow_instance_id") else None
        ),
        "createdBy": row.get("operator_id"),
        "createdAt": iso_utc(row.get("created_at")),
        "kind": "generated",
    }


class DocumentRepo:
    def __init__(self, database: Database) -> None:
        self._db = database

    @property
    def database(self) -> Database:
        return self._db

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

    async def create_template(
        self,
        *,
        workspace_id: str,
        scope: str,
        operator_id: str | None,
        name: str,
        description: str | None,
        fmt: str,
        storage_path: str,
        original_filename: str,
        size_bytes: int,
        schema: dict[str, Any],
        layout_blueprint_html: str | None,
        created_by: str,
        session: AsyncConnection | None = None,
    ) -> dict[str, Any]:
        async with self._session(session) as conn:
            row = await self._one(
                conn,
                "INSERT INTO document_templates "
                "  (workspace_id, scope, operator_id, name, description, format, "
                "   storage_path, original_filename, size_bytes, placeholders_json, "
                "   layout_blueprint_html, created_by) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s) "
                "RETURNING template_id",
                (
                    workspace_id,
                    scope,
                    operator_id,
                    name,
                    description,
                    fmt,
                    storage_path,
                    original_filename,
                    size_bytes,
                    json.dumps(schema),
                    layout_blueprint_html,
                    created_by,
                ),
            )
            assert row is not None
            created = await self._one(
                conn, f"{TEMPLATE_SELECT} WHERE template_id = %s", (row["template_id"],)
            )
        assert created is not None
        return template_to_json(created)

    async def get_template(
        self, template_id: str, *, session: AsyncConnection | None = None
    ) -> dict[str, Any] | None:
        async with self._session(session) as conn:
            row = await self._one(conn, f"{TEMPLATE_SELECT} WHERE template_id = %s", (template_id,))
        return template_to_json(row) if row else None

    async def template_row(self, template_id: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            return await self._one(
                conn,
                "SELECT template_id, workspace_id, scope, operator_id, name, format, "
                "       storage_path, original_filename, size_bytes, placeholders_json, "
                "       layout_blueprint_html, created_by, created_at "
                "  FROM document_templates WHERE template_id = %s",
                (template_id,),
            )

    async def list_templates(self, *, workspace_id: str, operator_id: str) -> list[dict[str, Any]]:
        async with self._db.connection() as conn:
            rows = await self._all(
                conn,
                f"{TEMPLATE_SELECT} WHERE workspace_id = %s "
                "AND (scope = 'WORKSPACE' OR operator_id = %s) "
                "ORDER BY created_at DESC",
                (workspace_id, operator_id),
            )
        return [template_to_json(row) for row in rows]

    async def delete_template(
        self, template_id: str, *, session: AsyncConnection | None = None
    ) -> dict[str, Any] | None:
        async with self._session(session) as conn:
            row = await self._one(
                conn,
                "DELETE FROM document_templates WHERE template_id = %s "
                "RETURNING template_id, workspace_id, scope, operator_id, name, format, "
                "          storage_path, original_filename, size_bytes, created_by",
                (template_id,),
            )
        return template_to_json(row) if row else None

    async def create_generated(
        self,
        *,
        workspace_id: str,
        scope: str,
        operator_id: str,
        template_id: str | None,
        workflow_instance_id: str | None,
        name: str,
        fmt: str,
        mime_type: str,
        storage_path: str,
        size_bytes: int,
        session: AsyncConnection | None = None,
    ) -> dict[str, Any]:
        async with self._session(session) as conn:
            row = await self._one(
                conn,
                "INSERT INTO generated_documents "
                "  (workspace_id, scope, operator_id, template_id, workflow_instance_id, "
                "   name, format, mime_type, storage_path, size_bytes) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "RETURNING document_id",
                (
                    workspace_id,
                    scope,
                    operator_id,
                    template_id,
                    workflow_instance_id,
                    name,
                    fmt,
                    mime_type,
                    storage_path,
                    size_bytes,
                ),
            )
            assert row is not None
            created = await self._one(
                conn, f"{GENERATED_SELECT} WHERE g.document_id = %s", (row["document_id"],)
            )
        assert created is not None
        return generated_to_json(created)

    async def get_generated(self, document_id: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await self._one(
                conn, f"{GENERATED_SELECT} WHERE g.document_id = %s", (document_id,)
            )
        return generated_to_json(row) if row else None

    async def generated_row(self, document_id: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            return await self._one(
                conn,
                "SELECT document_id, workspace_id, scope, operator_id, template_id, "
                "       workflow_instance_id, name, format, mime_type, storage_path, "
                "       size_bytes, created_at "
                "  FROM generated_documents WHERE document_id = %s",
                (document_id,),
            )

    async def delete_generated(
        self, document_id: str, *, session: AsyncConnection | None = None
    ) -> dict[str, Any] | None:
        async with self._session(session) as conn:
            row = await self._one(
                conn,
                "DELETE FROM generated_documents WHERE document_id = %s "
                "RETURNING document_id, workspace_id, scope, operator_id, template_id, "
                "          workflow_instance_id, name, format, mime_type, storage_path, "
                "          size_bytes, created_at",
                (document_id,),
            )
        return generated_to_json(row) if row else None

    async def list_generated(self, *, workspace_id: str, operator_id: str) -> list[dict[str, Any]]:
        async with self._db.connection() as conn:
            rows = await self._all(
                conn,
                f"{GENERATED_SELECT} WHERE g.workspace_id = %s "
                "AND (g.scope = 'WORKSPACE' OR g.operator_id = %s) "
                "ORDER BY g.created_at DESC",
                (workspace_id, operator_id),
            )
        return [generated_to_json(row) for row in rows]


__all__ = ["DocumentRepo", "template_to_json", "generated_to_json"]
