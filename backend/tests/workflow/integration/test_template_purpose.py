"""C4.2 — template purpose against the real database.

Proves the migration, the repository SELECT/INSERT/UPDATE, the content hash and
version lineage all carry the purpose. Every write goes through the normal
service, so its audit event is the real catalogue event.
"""

from __future__ import annotations

import pytest
from psycopg.rows import dict_row

from src.workflow.schemas import UpdateTemplateRequest, WorkflowStep
from src.workflow.template_service import compute_template_hash

pytestmark = pytest.mark.integration

PURPOSE = "Handle staff leave applications and send the decision letter."


def _steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="doc-1",
            name="Write the letter",
            type="document",
            config={"title": "Decision letter"},
        ),
    ]


async def _purpose(db, template_id: str) -> str | None:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT purpose FROM workflow_templates WHERE template_id = %s",
                (template_id,),
            )
            row = await cur.fetchone()
    return row["purpose"] if row else None


@pytest.mark.anyio
async def test_purpose_is_stored_hashed_and_copied_to_a_new_version(stack, user, db):
    created = await stack.template_service.create(
        "Leave case", _steps(), user, purpose=PURPOSE
    )

    assert created["purpose"] == PURPOSE
    assert await _purpose(db, created["templateId"]) == PURPOSE
    assert created["templateHash"] == compute_template_hash(created["steps"], PURPOSE)

    # A draft may be edited. Changing only the purpose must change the hash.
    updated = await stack.template_service.update(
        created["templateId"],
        UpdateTemplateRequest(purpose="Handle staff leave applications for this office."),
        user,
    )
    assert updated["purpose"] == "Handle staff leave applications for this office."
    assert updated["templateHash"] != created["templateHash"]

    approved = await stack.template_service.approve(created["templateId"], user, "Ok.")
    version = await stack.template_service.create_version(approved["templateId"], user)

    assert version["version"] == 2
    assert version["purpose"] == "Handle staff leave applications for this office."
    assert await _purpose(db, version["templateId"]) == version["purpose"]


@pytest.mark.anyio
async def test_a_template_without_purpose_keeps_the_pre_c42_hash(stack, user):
    created = await stack.template_service.create("Plain case", _steps(), user)

    assert created["purpose"] is None
    assert created["templateHash"] == compute_template_hash(created["steps"])
