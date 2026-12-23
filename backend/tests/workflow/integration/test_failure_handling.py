"""Priority 1D — failure handling, against a real PostgreSQL database.

Every failure must be recorded once, must stop the run, and must never leave an
instance that looks deliverable. Audit writes are part of the pattern: a run does
not advance past a decision it could not record.
"""

from __future__ import annotations

import pytest

from src.audit.catalogue import AuditAction
from src.workflow.errors import WorkflowError
from src.workflow.schemas import WorkflowStep

pytestmark = pytest.mark.integration

A = AuditAction


async def _approved(stack, user, steps, name="Failure case"):
    created = await stack.template_service.create(name, steps, user)
    return await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )


def _failing_steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="doc-1",
            name="Write the report",
            type="document",
            config={
                "title": "Report",
                "templateId": "00000000-0000-0000-0000-000000000001",
            },
        ),
        WorkflowStep(
            id="send-1",
            name="Send",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


@pytest.mark.anyio
async def test_a_failing_step_fails_the_run_and_is_logged_once(
    stack, user, audit_actions
) -> None:
    template = await _approved(stack, user, _failing_steps())
    started = await stack.instance_service.start(
        template_id=template["templateId"],
        case_input={"subject": "A complaint with no complainant field"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]

    detail = await stack.instance_service.respond(
        instance_id, approved=True, comments="Run it.", user=user
    )

    assert detail["instance"]["status"] == "FAILED"
    assert detail["instance"]["finalStatus"] == "FAILED"
    assert detail["instance"]["failureCode"] == "DOCUMENT_SERVICE_UNAVAILABLE"
    runs = {run["stepId"]: run["status"] for run in detail["stepRuns"]}
    assert runs["notice-1"] == "COMPLETED"
    assert runs["doc-1"] == "FAILED"
    # A failed step never reaches the terminal connector.
    assert "send-1" not in runs

    actions = await audit_actions(instance_id)
    # One failed step, one EXECUTION_FAILED row -- not one per failed event plus
    # a run-level duplicate.
    assert actions.count(A.EXECUTION_FAILED.value) == 1
    assert actions.count(A.EXECUTION_CLOSED.value) == 1
    assert A.JOB_DELIVERED.value not in actions


@pytest.mark.anyio
async def test_a_checkpointer_failure_fails_the_run(
    stack, user, approved_template, audit_actions, monkeypatch
) -> None:
    async def unavailable(*args, **kwargs):
        raise RuntimeError("the checkpointer cannot save this run")

    monkeypatch.setattr(stack.engine, "start", unavailable)

    detail = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = detail["instance"]["instanceId"]

    assert detail["instance"]["status"] == "FAILED"
    assert detail["instance"]["failureCode"] == "ENGINE_START_FAILED"

    actions = await audit_actions(instance_id)
    assert actions.count(A.EXECUTION_FAILED.value) == 1
    assert actions.count(A.EXECUTION_CLOSED.value) == 1
    assert A.EXECUTION_STARTED.value not in actions


@pytest.mark.anyio
async def test_a_failed_audit_write_prevents_the_run_from_moving(
    stack, user, approved_template, monkeypatch
) -> None:
    audit = stack.instance_service._audit
    original = audit.log_event

    async def refuse_started(*args, **kwargs):
        if kwargs.get("action") == A.EXECUTION_STARTED.value:
            raise RuntimeError("audit is unavailable")
        return await original(*args, **kwargs)

    monkeypatch.setattr(audit, "log_event", refuse_started)
    started = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]

    with pytest.raises(RuntimeError):
        await stack.instance_service.respond(
            instance_id, approved=True, comments=None, user=user
        )

    # Pattern B: the claim and the OpenAI start event share one transaction, so
    # the gate stays PAUSED and no step ran.
    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "PAUSED"
    assert detail["pendingApproval"]["step"]["id"] == "gate_1"
    assert stack.llm.calls == 0


@pytest.mark.anyio
async def test_a_late_reconcile_cannot_overwrite_a_cancellation(
    stack, user, approved_template
) -> None:
    started = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    await stack.instance_service.cancel(instance_id, user)

    # A resume that was already in flight finishes late: its reconcile must not
    # turn a cancelled run back into a delivered one.
    wrote = await stack.instances.update(
        instance_id,
        status="COMPLETED",
        current_step=None,
        cursor=3,
        final_status="DELIVERED",
        closed=True,
        if_open=True,
    )

    assert wrote is False
    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "CANCELLED"
    assert detail["instance"]["finalStatus"] == "CANCELLED"


@pytest.mark.anyio
async def test_a_cancelled_run_cannot_be_decided(stack, user, approved_template) -> None:
    started = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    await stack.instance_service.cancel(instance_id, user)

    with pytest.raises(WorkflowError) as failure:
        await stack.instance_service.cancel(instance_id, user)
    assert failure.value.status_code == 409
