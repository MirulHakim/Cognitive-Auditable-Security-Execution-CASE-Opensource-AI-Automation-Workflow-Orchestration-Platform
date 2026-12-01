"""CASE — ingress persistence: listener cursors and connected operators.

Only cursor values live here. Message content, senders and tokens stay in the
vault (encrypted) or in memory for the duration of one cycle.
"""

from __future__ import annotations

from typing import Any

from psycopg.rows import dict_row

from ..storage.database import Database

OPERATOR_CHANNELS = ("TELEGRAM", "GMAIL")


class CursorStore:
    def __init__(self, database: Database) -> None:
        self._db = database

    async def get(self, operator_id: str, channel: str) -> int:
        async with self._db.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT cursor_value FROM ingress_listener_cursors "
                    " WHERE operator_id = %s AND channel = %s",
                    (operator_id, channel),
                )
                row = await cur.fetchone()
        return int(row["cursor_value"]) if row else 0

    async def set(self, operator_id: str, channel: str, value: int) -> None:
        """Advance a cursor; it never moves backwards after a restart race."""
        async with self._db.connection() as conn:
            await conn.execute(
                "INSERT INTO ingress_listener_cursors (operator_id, channel, cursor_value) "
                "VALUES (%s, %s, %s) "
                "ON CONFLICT (operator_id, channel) DO UPDATE "
                "   SET cursor_value = GREATEST(ingress_listener_cursors.cursor_value, EXCLUDED.cursor_value), "
                "       updated_at = now()",
                (operator_id, channel, max(int(value), 0)),
            )


class IngressOperatorStore:
    """Operators with a connected credential for one channel."""

    def __init__(self, database: Database) -> None:
        self._db = database

    async def operators_for(self, channel: str) -> list[dict[str, Any]]:
        if channel not in OPERATOR_CHANNELS:
            return []
        provider = channel.lower()
        async with self._db.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT o.operator_id, o.display_name, o.email, o.role "
                    "  FROM operators o "
                    "  JOIN auth_vault_secrets v ON v.operator_id = o.operator_id "
                    " WHERE v.provider = %s AND o.revoked_at IS NULL "
                    "   AND o.role IN ('admin', 'operator') "
                    " ORDER BY o.operator_id",
                    (provider,),
                )
                rows = await cur.fetchall()
        return [dict(row) for row in rows]


__all__ = ["CursorStore", "IngressOperatorStore", "OPERATOR_CHANNELS"]