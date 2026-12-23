"""P3.2 F4 — concurrent template version creation.

Two requests that create a version of the same approved template at the same
time must never produce two rows with the same version number. The service
serializes the work per template name with a transaction-scoped advisory lock,
then refuses a request whose source version is already stale.
"""

from __future__ import annotations

import asyncio

import pytest
from psycopg.rows import dict_row

from src.workflow.errors import WorkflowError
from src.workflow.schemas import WorkflowStep

pytestmark = pytest.mark.integration


def _steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="send-1",
            name="Send the result",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


async def _rows(db, name: str) -> list[dict]:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT version, template_id, is_active, template_hash "
                "  FROM workflow_templates WHERE name = %s ORDER BY version",
                (name,),
            )
            return await cur.fetchall()


@pytest.mark.anyio
async def test_two_concurrent_versions_produce_one_new_row_with_a_unique_number(
    stack, db, user, approver
) -> None:
    created = await stack.template_service.create("Concurrent case", _steps(), user)
    await stack.template_service.approve(created["templateId"], approver, "Approved.")

    results = await asyncio.gather(
        stack.template_service.create_version(created["templateId"], user),
        stack.template_service.create_version(created["templateId"], user),
        return_exceptions=True,
    )
    created_versions = [item for item in results if isinstance(item, dict)]
    refusals = [item for item in results if isinstance(item, WorkflowError)]

    # One request wins; the other is a clean 409, never a duplicate row or a 500.
    assert len(created_versions) == 1
    assert len(refusals) == 1
    assert refusals[0].status_code == 409
    assert refusals[0].code == "CONFLICT"

    version = created_versions[0]
    assert version["version"] == 2
    assert version["reviewStatus"] == "PENDING"
    assert version["isActive"] is False
    assert version["basedOnVersion"] == 1

    rows = await _rows(db, "Concurrent case")
    assert [row["version"] for row in rows] == [1, 2]
    assert len({row["version"] for row in rows}) == len(rows)

    # Version history is intact: v1 is still the approved, active row.
    original = await stack.template_service.get(created["templateId"])
    assert original["reviewStatus"] == "APPROVED"
    assert original["isActive"] is True
    assert original["templateHash"] == created["templateHash"]
    assert original["version"] == 1


@pytest.mark.anyio
async def test_a_stale_source_version_is_refused_instead_of_branching_history(
    stack, db, user, approver
) -> None:
    created = await stack.template_service.create("Stale source case", _steps(), user)
    await stack.template_service.approve(created["templateId"], approver, "Approved.")
    v2 = await stack.template_service.create_version(created["templateId"], user)

    # A second request still holding the v1 page must not create v3 from v1.
    with pytest.raises(WorkflowError) as refused:
        await stack.template_service.create_version(created["templateId"], user)

    assert refused.value.status_code == 409
    assert refused.value.details["latestVersion"] == v2["version"]
    rows = await _rows(db, "Stale source case")
    assert [row["version"] for row in rows] == [1, 2]
    assert v2["reviewStatus"] == "PENDING"
