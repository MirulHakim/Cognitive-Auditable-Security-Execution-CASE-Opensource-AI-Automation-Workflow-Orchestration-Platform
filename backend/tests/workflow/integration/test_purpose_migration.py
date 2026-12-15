"""C4.2 — migration 021 against the real database.

The project convention is forward-only: an applied migration is never edited and
there are no down migrations. Undoing a schema change means a new, numbered
migration. These tests therefore prove the forward behaviour, idempotency, the
constraint, and that a refused write rolls back completely.
"""

from __future__ import annotations

from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row

from src.storage.migrate import apply_migrations

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


async def _row_count(db, name: str) -> int:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT count(*) AS total FROM workflow_templates WHERE name = %s",
                (name,),
            )
            row = await cur.fetchone()
    return int(row["total"])


async def test_purpose_column_is_nullable_and_the_migration_is_idempotent(db, pg_urls):
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT is_nullable, data_type FROM information_schema.columns "
                " WHERE table_name = 'workflow_templates' AND column_name = 'purpose'"
            )
            column = await cur.fetchone()

    assert column is not None
    assert column["is_nullable"] == "YES"
    assert column["data_type"] == "text"

    # A second run applies nothing: the row is already in schema_migrations.
    assert apply_migrations(pg_urls.owner) == []


async def test_a_template_without_a_purpose_is_still_valid(db):
    name = f"Legacy purpose {uuid4().hex[:8]}"
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT INTO workflow_templates "
            "  (name, lineage_id, steps, origin, purpose) "
            "VALUES (%s, gen_random_uuid(), '[]'::jsonb, 'MANUAL', NULL)",
            (name,),
        )

    assert await _row_count(db, name) == 1


async def test_a_too_short_purpose_rolls_back_the_whole_row(db):
    name = f"Short purpose {uuid4().hex[:8]}"

    with pytest.raises(psycopg.errors.CheckViolation):
        async with db.transaction() as conn:
            await conn.execute(
                "INSERT INTO workflow_templates "
                "  (name, lineage_id, steps, origin, purpose) "
                "VALUES (%s, gen_random_uuid(), '[]'::jsonb, 'MANUAL', %s)",
                (name, "short"),
            )

    assert await _row_count(db, name) == 0
