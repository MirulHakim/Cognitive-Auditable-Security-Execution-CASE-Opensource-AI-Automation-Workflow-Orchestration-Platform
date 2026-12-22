"""Permanent Delete: Template Storage leaves Execution Storage intact.

These tests use the real PostgreSQL test database. They prove the physical row
delete, the full-lineage scope, the active-run guard, the historical snapshot,
and the races with start, version creation and archive.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest
from psycopg.rows import dict_row

from src.audit.catalogue import AuditAction
from src.security.models import CurrentUser
from src.workflow.document_repo import DocumentRepo
from src.workflow.errors import WorkflowError
from src.workflow.schemas import WorkflowStep

pytestmark = pytest.mark.integration

A = AuditAction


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


def _failing_steps() -> list[WorkflowStep]:
    from uuid import uuid4

    return [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="doc-1",
            name="Write the report",
            type="document",
            config={"title": "Report", "templateId": str(uuid4())},
        ),
        WorkflowStep(
            id="send-1",
            name="Send the result",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


def _intake_steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="intake-1",
            name="Read the form",
            type="intake",
            config={"acceptedFileTypes": ["pdf"], "instruction": "Read the form."},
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


async def _template_rows(db, lineage_id: str) -> list[dict]:
    return await _fetch(
        db,
        "SELECT template_id, version FROM workflow_templates "
        " WHERE lineage_id = %s ORDER BY version",
        (lineage_id,),
    )


async def _audit_rows(db, template_id: str) -> list[dict]:
    return await _fetch(
        db,
        "SELECT action, details FROM audit_events "
        " WHERE target_type = 'template' AND target_id = %s ORDER BY seq",
        (template_id,),
    )


async def _approved(
    stack, approver: CurrentUser, name: str, steps: list[WorkflowStep] | None = None
) -> dict:
    created = await stack.template_service.create(name, steps or _steps(), approver)
    return await stack.template_service.approve(
        created["templateId"], approver, "Approved for the test."
    )


@pytest.mark.anyio
async def test_admin_deletes_the_whole_lineage_and_spares_a_same_name_workflow(
    stack, db, approver
) -> None:
    name = f"Delete lineage {uuid4()}"
    target = await _approved(stack, approver, name)
    version_two = await stack.template_service.create_version(
        target["templateId"], approver
    )
    same_name = await _approved(stack, approver, name)
    before = await _audit_rows(db, target["templateId"])

    result = await stack.template_service.permanent_delete(
        target["templateId"], approver
    )

    assert result == {
        "deleted": True,
        "templateId": target["templateId"],
        "lineageId": target["lineageId"],
        "versionsDeleted": 2,
    }
    assert await _template_rows(db, target["lineageId"]) == []
    with pytest.raises(WorkflowError) as missing:
        await stack.template_service.get(version_two["templateId"])
    assert missing.value.status_code == 404
    assert (await stack.template_service.get(same_name["templateId"]))["lineageId"] == same_name["lineageId"]

    events = await _audit_rows(db, target["templateId"])
    assert len(events) == len(before) + 1
    assert events[-1]["action"] == A.TEMPLATE_DELETED.value
    assert events[-1]["details"] == {
        "template_id": target["templateId"],
        "lineage_id": target["lineageId"],
        "reason_code": "OPERATOR_PERMANENT_DELETE",
    }


@pytest.mark.anyio
async def test_operator_can_delete_an_archived_workflow(stack, db, user) -> None:
    template = await _approved(stack, user, f"Archived delete {uuid4()}")
    await stack.template_service.archive(template["templateId"], user)

    result = await stack.template_service.permanent_delete(
        template["templateId"], user
    )

    assert result["deleted"] is True
    assert await _template_rows(db, template["lineageId"]) == []
    events = await _audit_rows(db, template["templateId"])
    assert [e["action"] for e in events].count(A.TEMPLATE_DELETED.value) == 1


@pytest.mark.anyio
async def test_a_paused_gate_run_blocks_delete_and_survives_the_later_delete(
    stack, db, user, approver
) -> None:
    template = await _approved(stack, approver, f"Paused delete {uuid4()}")
    started = await stack.instance_service.start(
        template_id=template["templateId"], case_input={"complainant": "A"}, user=user
    )
    instance_id = started["instance"]["instanceId"]
    snapshot = started["instance"]["steps"]
    step_runs_before = await _fetch(
        db, "SELECT count(*) AS n FROM step_runs WHERE instance_id = %s", (instance_id,)
    )
    checkpoints_before = await _fetch(
        db, "SELECT count(*) AS n FROM checkpoints WHERE thread_id = %s", (instance_id,)
    )

    with pytest.raises(WorkflowError) as refused:
        await stack.template_service.permanent_delete(template["templateId"], approver)
    assert refused.value.status_code == 409
    assert refused.value.details["instanceStatus"] == "PAUSED"
    assert refused.value.details["activeInstanceId"] == instance_id
    assert len(await _template_rows(db, template["lineageId"])) == 1

    await stack.instance_service.cancel(instance_id, user)
    result = await stack.template_service.permanent_delete(
        template["templateId"], approver
    )
    assert result["deleted"] is True

    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["templateId"] is None
    assert detail["instance"]["historicalTemplateId"] == template["templateId"]
    assert detail["instance"]["templateLineageId"] == template["lineageId"]
    assert detail["instance"]["templateName"] == template["name"]
    assert detail["instance"]["templateVersion"] == template["version"]
    assert detail["instance"]["steps"] == snapshot

    step_runs_after = await _fetch(
        db, "SELECT count(*) AS n FROM step_runs WHERE instance_id = %s", (instance_id,)
    )
    checkpoints_after = await _fetch(
        db, "SELECT count(*) AS n FROM checkpoints WHERE thread_id = %s", (instance_id,)
    )
    assert step_runs_after == step_runs_before
    assert checkpoints_after == checkpoints_before


@pytest.mark.anyio
async def test_an_intake_waiting_run_blocks_delete(stack, user, approver) -> None:
    template = await _approved(
        stack, approver, f"Intake delete {uuid4()}", _intake_steps()
    )
    instance_id = (
        await stack.instance_service.start(
            template_id=template["templateId"],
            case_input={"complainant": "A"},
            user=user,
        )
    )["instance"]["instanceId"]
    await stack.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )

    with pytest.raises(WorkflowError) as refused:
        await stack.template_service.permanent_delete(template["templateId"], approver)
    assert refused.value.status_code == 409
    assert refused.value.details["instanceStatus"] == "PAUSED"

    await stack.instance_service.cancel(instance_id, user)
    await stack.template_service.permanent_delete(template["templateId"], approver)


@pytest.mark.anyio
async def test_a_manually_running_run_blocks_delete(stack, db, user, approver) -> None:
    template = await _approved(stack, approver, f"Running delete {uuid4()}")
    instance_id = (
        await stack.instance_service.start(
            template_id=template["templateId"],
            case_input={"complainant": "A"},
            user=user,
        )
    )["instance"]["instanceId"]
    async with db.connection() as conn:
        await conn.execute(
            "UPDATE workflow_instances SET status = 'RUNNING' WHERE instance_id = %s",
            (instance_id,),
        )

    with pytest.raises(WorkflowError) as refused:
        await stack.template_service.permanent_delete(template["templateId"], approver)
    assert refused.value.status_code == 409
    assert refused.value.details["instanceStatus"] == "RUNNING"


@pytest.mark.anyio
async def test_completed_history_step_runs_checkpoints_documents_and_audit_remain(
    stack, db, user, approver, tmp_path: Path
) -> None:
    template = await _approved(stack, approver, f"Completed delete {uuid4()}")
    instance_id = (
        await stack.instance_service.start(
            template_id=template["templateId"],
            case_input={"complainant": "A"},
            user=user,
        )
    )["instance"]["instanceId"]
    await stack.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )
    completed = await stack.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )
    assert completed["instance"]["status"] == "COMPLETED"

    document = await DocumentRepo(db).create_generated(
        workspace_id=str(user.workspace_id),
        scope="PERSONAL",
        operator_id=user.user_id,
        template_id=None,
        workflow_instance_id=instance_id,
        name="historical document",
        fmt="PDF",
        mime_type="application/pdf",
        storage_path=str(tmp_path / "historical.pdf"),
        size_bytes=12,
    )
    attachment = tmp_path / "attachment.pdf"
    attachment.write_bytes(b"attachment")
    async with db.connection() as conn:
        await conn.execute(
            "UPDATE step_runs SET result = result || %s::jsonb "
            " WHERE instance_id = %s AND step_id = 'gate_2'",
            (json.dumps({"attachmentPath": str(attachment)}), instance_id),
        )

    step_runs_before = await _fetch(
        db, "SELECT count(*) AS n FROM step_runs WHERE instance_id = %s", (instance_id,)
    )
    checkpoints_before = await _fetch(
        db, "SELECT count(*) AS n FROM checkpoints WHERE thread_id = %s", (instance_id,)
    )
    audit_before = await _fetch(
        db,
        "SELECT count(*) AS n FROM audit_events WHERE execution_id = %s",
        (instance_id,),
    )

    await stack.template_service.permanent_delete(template["templateId"], approver)

    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "COMPLETED"
    assert detail["instance"]["templateId"] is None
    assert detail["instance"]["historicalTemplateId"] == template["templateId"]
    assert detail["instance"]["steps"] == template["steps"]
    assert await DocumentRepo(db).get_generated(document["id"]) is not None
    assert attachment.read_bytes() == b"attachment"

    step_runs_after = await _fetch(
        db, "SELECT count(*) AS n FROM step_runs WHERE instance_id = %s", (instance_id,)
    )
    checkpoints_after = await _fetch(
        db, "SELECT count(*) AS n FROM checkpoints WHERE thread_id = %s", (instance_id,)
    )
    audit_after = await _fetch(
        db,
        "SELECT count(*) AS n FROM audit_events WHERE execution_id = %s",
        (instance_id,),
    )
    assert step_runs_after == step_runs_before
    assert checkpoints_after == checkpoints_before
    assert audit_after[0]["n"] == audit_before[0]["n"]
    assert [e["action"] for e in await _audit_rows(db, template["templateId"])].count(
        A.TEMPLATE_DELETED.value
    ) == 1


@pytest.mark.anyio
async def test_failed_execution_history_remains_readable(stack, db, user, approver) -> None:
    template = await _approved(
        stack, approver, f"Failed delete {uuid4()}", _failing_steps()
    )
    instance_id = (
        await stack.instance_service.start(
            template_id=template["templateId"], case_input={}, user=user
        )
    )["instance"]["instanceId"]
    failed = await stack.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )
    assert failed["instance"]["status"] == "FAILED"

    await stack.template_service.permanent_delete(template["templateId"], approver)

    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "FAILED"
    assert detail["instance"]["templateId"] is None
    assert detail["instance"]["historicalTemplateId"] == template["templateId"]
    assert detail["stepRuns"]


@pytest.mark.anyio
async def test_repeated_delete_returns_not_found(stack, approver) -> None:
    template = await _approved(stack, approver, f"Delete twice {uuid4()}")
    await stack.template_service.permanent_delete(template["templateId"], approver)

    with pytest.raises(WorkflowError) as missing:
        await stack.template_service.permanent_delete(template["templateId"], approver)
    assert missing.value.status_code == 404


@pytest.mark.anyio
async def test_concurrent_version_creation_and_delete_leave_no_orphan(
    stack, db, approver
) -> None:
    template = await _approved(stack, approver, f"Version delete race {uuid4()}")

    deleted, version = await asyncio.gather(
        stack.template_service.permanent_delete(template["templateId"], approver),
        stack.template_service.create_version(template["templateId"], approver),
        return_exceptions=True,
    )

    assert isinstance(deleted, dict)
    assert isinstance(version, (dict, WorkflowError))
    if isinstance(version, WorkflowError):
        assert version.status_code == 404
    assert await _template_rows(db, template["lineageId"]) == []


@pytest.mark.anyio
async def test_concurrent_start_and_delete_cannot_corrupt_each_other(
    stack, db, user, approver
) -> None:
    template = await _approved(stack, approver, f"Start delete race {uuid4()}")

    started, deleted = await asyncio.gather(
        stack.instance_service.start(
            template_id=template["templateId"],
            case_input={"complainant": "A"},
            user=user,
        ),
        stack.template_service.permanent_delete(template["templateId"], approver),
        return_exceptions=True,
    )

    if isinstance(started, dict):
        # The run won the race; deletion must have been refused.
        assert isinstance(deleted, WorkflowError)
        assert deleted.status_code == 409
        assert started["instance"]["status"] == "PAUSED"
        assert len(await _template_rows(db, template["lineageId"])) == 1
    else:
        # Deletion won; the start must have seen the missing template.
        assert isinstance(started, WorkflowError)
        assert started.status_code == 404
        assert isinstance(deleted, dict)
        assert await _template_rows(db, template["lineageId"]) == []


@pytest.mark.anyio
async def test_concurrent_archive_and_delete_are_consistent(stack, db, approver) -> None:
    template = await _approved(stack, approver, f"Archive delete race {uuid4()}")

    archived, deleted = await asyncio.gather(
        stack.template_service.archive(template["templateId"], approver),
        stack.template_service.permanent_delete(template["templateId"], approver),
        return_exceptions=True,
    )

    assert isinstance(deleted, dict)
    assert isinstance(archived, (dict, WorkflowError))
    if isinstance(archived, WorkflowError):
        assert archived.status_code == 404
    assert await _template_rows(db, template["lineageId"]) == []
    events = await _audit_rows(db, template["templateId"])
    assert [e["action"] for e in events].count(A.TEMPLATE_DELETED.value) == 1
