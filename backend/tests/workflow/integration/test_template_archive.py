"""Archive is a state, not a delete (Workflow template lifecycle fix).

These tests run on the real PostgreSQL test database. They prove the parts a
mock cannot: the row and every version stay, the run and its checkpoint rows
stay, the audit chain keeps its reference, and no new run can start.
"""

from __future__ import annotations

import pytest
from psycopg.rows import dict_row

from src.audit.catalogue import AuditAction
from src.workflow.errors import WorkflowError
from src.workflow.schemas import UpdateTemplateRequest, WorkflowStep

pytestmark = pytest.mark.integration

A = AuditAction


def _steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="doc-1",
            name="Write the letter",
            type="document",
            config={"title": "Decision letter"},
        ),
        WorkflowStep(
            id="send-1",
            name="Send the result",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


async def _fetch(db, sql: str, params=()) -> list[dict]:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return await cur.fetchall()


async def _actions(db, template_id: str) -> list[dict]:
    return await _fetch(
        db,
        "SELECT action, details FROM audit_events "
        " WHERE target_type = 'template' AND target_id = %s ORDER BY seq",
        (template_id,),
    )


async def _approved(stack, approver, name: str = "Archive case") -> dict:
    created = await stack.template_service.create(name, _steps(), approver)
    return await stack.template_service.approve(
        created["templateId"], approver, "Approved for the test."
    )


@pytest.mark.anyio
async def test_archive_keeps_the_template_its_versions_and_the_run(stack, db, user, approver) -> None:
    template = await _approved(stack, approver)
    template_id = template["templateId"]

    started = await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=user
    )
    instance_id = started["instance"]["instanceId"]
    snapshot = started["instance"]["steps"]
    checkpoints_before = await _fetch(
        db, "SELECT count(*) AS n FROM checkpoints WHERE thread_id = %s", (instance_id,)
    )
    reviews_before = await _fetch(
        db, "SELECT count(*) AS n FROM template_reviews WHERE template_id = %s", (template_id,)
    )

    archived = await stack.template_service.archive(template_id, approver)

    assert archived["archivedAt"] is not None
    assert archived["archivedBy"] == approver.user_id
    assert archived["isActive"] is False
    # Archive does not rewrite the review outcome or the content.
    assert archived["reviewStatus"] == "APPROVED"
    assert archived["steps"] == template["steps"]

    # The row and the review history are still there.
    rows = await _fetch(
        db, "SELECT template_id FROM workflow_templates WHERE template_id = %s", (template_id,)
    )
    assert len(rows) == 1
    reviews_after = await _fetch(
        db, "SELECT count(*) AS n FROM template_reviews WHERE template_id = %s", (template_id,)
    )
    assert reviews_after[0]["n"] == reviews_before[0]["n"]

    # The paused run keeps its snapshot and its checkpoint rows.
    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "PAUSED"
    assert detail["instance"]["steps"] == snapshot
    assert detail["instance"]["templateId"] == template_id
    checkpoints_after = await _fetch(
        db, "SELECT count(*) AS n FROM checkpoints WHERE thread_id = %s", (instance_id,)
    )
    assert checkpoints_after[0]["n"] == checkpoints_before[0]["n"]

    # Only the lifecycle flag changed; the audit action is the existing one.
    events = await _actions(db, template_id)
    assert events[-1]["action"] == A.TEMPLATE_DEACTIVATED.value
    assert events[-1]["details"]["reason_code"] == "OPERATOR_ARCHIVED"


@pytest.mark.anyio
async def test_an_archived_workflow_cannot_start_be_edited_or_reactivated(
    stack, user, approver
) -> None:
    template = await _approved(stack, approver, "Archived and frozen")
    template_id = template["templateId"]
    await stack.template_service.archive(template_id, approver)

    with pytest.raises(WorkflowError) as start_refused:
        await stack.instance_service.start(
            template_id=template_id, case_input={"complainant": "B"}, user=user
        )
    assert start_refused.value.status_code == 409
    assert start_refused.value.details["archived"] is True

    with pytest.raises(WorkflowError) as edit_refused:
        await stack.template_service.update(
            template_id, UpdateTemplateRequest(name="Renamed after archive"), user
        )
    assert edit_refused.value.status_code == 409

    with pytest.raises(WorkflowError) as activate_refused:
        await stack.template_service.activate(template_id, approver)
    assert activate_refused.value.status_code == 409

    with pytest.raises(WorkflowError) as version_refused:
        await stack.template_service.create_version(template_id, approver)
    assert version_refused.value.status_code == 409

    with pytest.raises(WorkflowError) as deactivate_refused:
        await stack.template_service.deactivate(template_id, approver)
    assert deactivate_refused.value.status_code == 409


@pytest.mark.anyio
async def test_a_repeated_archive_is_idempotent_and_writes_no_second_event(
    stack, db, approver
) -> None:
    template = await _approved(stack, approver, "Archived twice")
    template_id = template["templateId"]

    first = await stack.template_service.archive(template_id, approver)
    second = await stack.template_service.archive(template_id, approver)

    assert second["archivedAt"] == first["archivedAt"]
    deactivated = [e for e in await _actions(db, template_id) if e["action"] == A.TEMPLATE_DEACTIVATED.value]
    assert len(deactivated) == 1


@pytest.mark.anyio
async def test_archive_covers_every_version_of_the_logical_workflow(
    stack, db, approver
) -> None:
    template = await _approved(stack, approver, "Versioned archive")
    template_id = template["templateId"]
    created_version = await stack.template_service.create_version(template_id, approver)
    assert created_version["version"] == 2
    assert created_version["reviewStatus"] == "PENDING"

    await stack.template_service.archive(template_id, approver)

    rows = await _fetch(
        db,
        "SELECT template_id, version, archived_at, is_active FROM workflow_templates "
        " WHERE name = %s ORDER BY version",
        ("Versioned archive",),
    )
    assert [row["version"] for row in rows] == [1, 2]
    assert all(row["archived_at"] is not None for row in rows)
    assert all(row["is_active"] is False for row in rows)


@pytest.mark.anyio
async def test_the_normal_list_hides_archived_workflows(stack, approver) -> None:
    kept = await _approved(stack, approver, "Still in the list")
    gone = await _approved(stack, approver, "Moved to the archive")
    await stack.template_service.archive(gone["templateId"], approver)

    listed = await stack.template_service.list({})
    listed_ids = {item["templateId"] for item in listed}
    assert kept["templateId"] in listed_ids
    assert gone["templateId"] not in listed_ids

    archived = await stack.template_service.list({"archived": "true"})
    archived_ids = {item["templateId"] for item in archived}
    # The database is shared by the test session, so older archived rows exist;
    # the assertions name this test's rows only.
    assert gone["templateId"] in archived_ids
    assert kept["templateId"] not in archived_ids


@pytest.mark.anyio
async def test_a_pending_draft_cannot_be_archived(stack, user) -> None:
    created = await stack.template_service.create("Draft archive", _steps(), user)

    with pytest.raises(WorkflowError) as refused:
        await stack.template_service.archive(created["templateId"], user)
    assert refused.value.status_code == 409
    assert refused.value.details["reviewStatus"] == "PENDING"


@pytest.mark.anyio
async def test_deactivate_still_keeps_the_workflow_in_the_normal_list(stack, approver) -> None:
    template = await _approved(stack, approver, "Deactivated not archived")

    deactivated = await stack.template_service.deactivate(template["templateId"], approver)

    assert deactivated["isActive"] is False
    assert deactivated.get("archivedAt") is None
    listed = await stack.template_service.list({})
    assert template["templateId"] in {item["templateId"] for item in listed}
