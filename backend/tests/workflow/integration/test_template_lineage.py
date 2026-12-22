"""Stable logical identity: `lineage_id`, never the workflow name.

These tests use the real PostgreSQL test database, so the unique constraint,
the row locks and the lineage-scoped queries are the real ones.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest

from src.workflow.errors import WorkflowError
from src.workflow.schemas import UpdateTemplateRequest, WorkflowStep

pytestmark = pytest.mark.integration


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


async def _approved(stack, owner, name: str) -> dict:
    created = await stack.template_service.create(name, _steps(), owner)
    return await stack.template_service.approve(
        created["templateId"], owner, "Approved for the test."
    )


@pytest.mark.anyio
async def test_two_independent_workflows_with_one_name_get_different_lineages(
    stack, user, approver
) -> None:
    name = f"Same name {uuid4()}"
    first = await _approved(stack, user, name)
    second = await _approved(stack, approver, name)

    assert first["lineageId"] != second["lineageId"]
    listed = await stack.template_service.list({})
    listed_ids = {item["templateId"] for item in listed}
    assert {first["templateId"], second["templateId"]} <= listed_ids


@pytest.mark.anyio
async def test_a_new_version_inherits_the_lineage_and_history_stays_scoped(
    stack, user, approver
) -> None:
    name = f"Versioned {uuid4()}"
    first = await _approved(stack, approver, name)
    stranger = await _approved(stack, approver, name)

    version_two = await stack.template_service.create_version(first["templateId"], approver)

    assert version_two["lineageId"] == first["lineageId"]
    assert version_two["version"] == 2
    assert version_two["basedOnVersion"] == 1

    history = await stack.template_service.versions(first["templateId"])
    assert [item["version"] for item in history] == [2, 1]
    assert stranger["templateId"] not in {item["templateId"] for item in history}
    assert {item["lineageId"] for item in history} == {first["lineageId"]}


@pytest.mark.anyio
async def test_renaming_a_draft_keeps_its_lineage(stack, user) -> None:
    name = f"Before rename {uuid4()}"
    created = await stack.template_service.create(name, _steps(), user)

    renamed = await stack.template_service.update(
        created["templateId"], UpdateTemplateRequest(name=f"After rename {uuid4()}"), user
    )

    assert renamed["lineageId"] == created["lineageId"]
    assert renamed["name"] != created["name"]
    history = await stack.template_service.versions(created["templateId"])
    assert [item["templateId"] for item in history] == [created["templateId"]]


@pytest.mark.anyio
async def test_archiving_one_lineage_leaves_the_same_name_workflow_alone(
    stack, user, approver
) -> None:
    name = f"Archive one {uuid4()}"
    archived_target = await _approved(stack, approver, name)
    kept = await _approved(stack, approver, name)

    await stack.template_service.archive(archived_target["templateId"], approver)

    stored_kept = await stack.template_service.get(kept["templateId"])
    stored_archived = await stack.template_service.get(archived_target["templateId"])
    assert stored_archived["archivedAt"] is not None
    assert stored_kept["archivedAt"] is None
    assert stored_kept["isActive"] is True

    normal = await stack.template_service.list({})
    normal_ids = {item["templateId"] for item in normal}
    assert kept["templateId"] in normal_ids
    assert archived_target["templateId"] not in normal_ids


@pytest.mark.anyio
async def test_deactivating_one_lineage_does_not_touch_the_other(
    stack, user, approver
) -> None:
    name = f"Deactivate one {uuid4()}"
    first = await _approved(stack, approver, name)
    second = await _approved(stack, approver, name)

    await stack.template_service.deactivate(first["templateId"], approver)

    assert (await stack.template_service.get(first["templateId"]))["isActive"] is False
    assert (await stack.template_service.get(second["templateId"]))["isActive"] is True


@pytest.mark.anyio
async def test_every_template_row_has_a_lineage(db) -> None:
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT count(*) FROM workflow_templates WHERE lineage_id IS NULL"
            )
            row = await cur.fetchone()
    assert row is not None and row[0] == 0


@pytest.mark.anyio
async def test_archiving_after_a_new_version_covers_the_whole_lineage(
    stack, user, approver
) -> None:
    name = f"Archive chain {uuid4()}"
    first = await _approved(stack, approver, name)
    second = await stack.template_service.create_version(first["templateId"], approver)

    await stack.template_service.archive(first["templateId"], approver)

    for template_id in (first["templateId"], second["templateId"]):
        stored = await stack.template_service.get(template_id)
        assert stored["archivedAt"] is not None
        assert stored["isActive"] is False


@pytest.mark.anyio
async def test_archive_and_version_creation_race_leave_a_consistent_lineage(
    stack, approver
) -> None:
    """A version cannot appear after archive, and archive cannot miss it.

    Both requests lock the selected row first. If version creation wins, the
    archive waits and then covers the new row. If archive wins, the version
    creation sees the archived row and returns 409. Either result is valid; a
    row left unarchived in this lineage, or a second version number, is not.
    """
    name = f"Archive race {uuid4()}"
    target = await _approved(stack, approver, name)
    same_name = await _approved(stack, approver, name)

    archived, version = await asyncio.gather(
        stack.template_service.archive(target["templateId"], approver),
        stack.template_service.create_version(target["templateId"], approver),
        return_exceptions=True,
    )

    assert isinstance(archived, dict)
    assert isinstance(version, (dict, WorkflowError))
    if isinstance(version, WorkflowError):
        assert version.status_code == 409

    rows = await stack.template_service.versions(target["templateId"])
    assert len(rows) in {1, 2}
    assert all(row["lineageId"] == target["lineageId"] for row in rows)
    assert all(row["archivedAt"] is not None for row in rows)
    assert len({row["version"] for row in rows}) == len(rows)

    if isinstance(version, dict):
        stored_version = await stack.template_service.get(version["templateId"])
        assert stored_version["archivedAt"] is not None
        assert stored_version["version"] == 2

    # The same-name workflow is a different lineage and stays untouched.
    stored_same_name = await stack.template_service.get(same_name["templateId"])
    assert stored_same_name["lineageId"] != target["lineageId"]
    assert stored_same_name["archivedAt"] is None
    assert stored_same_name["isActive"] is True
