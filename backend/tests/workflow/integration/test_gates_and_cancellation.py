"""Priority 1B, 1C and 1E — the two fixed gates, delivery and cancellation.

These run the real InstanceService against a real PostgreSQL database: the step
runs, the audit trail and the checkpoint all have to agree after every decision.
"""

from __future__ import annotations

import asyncio

import pytest

from src.audit.catalogue import AuditAction
from src.workflow.errors import WorkflowError

pytestmark = pytest.mark.integration

A = AuditAction


async def _start(stack, template, user):
    detail = await stack.instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    return detail["instance"]["instanceId"]


@pytest.mark.anyio
async def test_gate1_approval_runs_the_steps_then_pauses_at_gate2(
    stack, user, approved_template, audit_actions
) -> None:
    instance_id = await _start(stack, approved_template, user)

    detail = await stack.instance_service.respond(
        instance_id, approved=True, comments="The plan is fine.", user=user
    )

    assert detail["instance"]["status"] == "PAUSED"
    assert detail["pendingApproval"]["step"]["id"] == "gate_2"
    runs = {run["stepId"]: run["status"] for run in detail["stepRuns"]}
    assert runs["gate_1"] == "APPROVED"
    assert runs["review-1"] == "COMPLETED"
    assert runs["ai-1"] == "COMPLETED"

    actions = await audit_actions(instance_id)
    assert actions.count(A.GATE1_APPROVED.value) == 1
    assert actions.count(A.EXECUTION_STARTED.value) == 1
    # Nothing is delivered before Gate 2.
    assert A.JOB_DELIVERED.value not in actions


@pytest.mark.anyio
async def test_gate1_rejection_runs_no_step_at_all(
    stack, user, approved_template, audit_actions
) -> None:
    instance_id = await _start(stack, approved_template, user)

    detail = await stack.instance_service.respond(
        instance_id, approved=False, comments="Not this plan.", user=user
    )

    assert detail["instance"]["status"] == "REJECTED"
    assert detail["instance"]["finalStatus"] == "REJECTED_GATE1"
    assert [run["stepId"] for run in detail["stepRuns"]] == ["gate_1"]
    assert stack.llm.calls == 0

    actions = await audit_actions(instance_id)
    assert A.GATE1_REJECTED.value in actions
    assert A.EXECUTION_STARTED.value not in actions
    assert A.JOB_DELIVERED.value not in actions
    assert actions.count(A.EXECUTION_CLOSED.value) == 1


@pytest.mark.anyio
async def test_gate2_approval_delivers_and_records_the_simulated_mode(
    stack, user, approved_template, audit_actions
) -> None:
    instance_id = await _start(stack, approved_template, user)
    await stack.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )

    detail = await stack.instance_service.respond(
        instance_id, approved=True, comments="Send it.", user=user
    )

    assert detail["instance"]["status"] == "COMPLETED"
    assert detail["instance"]["finalStatus"] == "DELIVERED"
    delivery = next(
        run for run in detail["stepRuns"] if run["stepId"] == "send-1"
    )
    # Delivery is simulated: no credential and no real message is invented here.
    assert delivery["result"]["delivered"] is False
    assert delivery["result"]["mode"] == "simulated"

    actions = await audit_actions(instance_id)
    assert actions.count(A.GATE2_APPROVED.value) == 1
    assert actions.count(A.JOB_DELIVERED.value) == 1
    assert actions.count(A.EXECUTION_CLOSED.value) == 1


@pytest.mark.anyio
async def test_gate2_rejection_prevents_delivery(
    stack, user, approved_template, audit_actions
) -> None:
    instance_id = await _start(stack, approved_template, user)
    await stack.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )

    detail = await stack.instance_service.respond(
        instance_id, approved=False, comments="Do not send.", user=user
    )

    assert detail["instance"]["status"] == "REJECTED"
    assert detail["instance"]["finalStatus"] == "REJECTED_GATE2"
    assert "send-1" not in {run["stepId"] for run in detail["stepRuns"]}

    actions = await audit_actions(instance_id)
    assert actions.count(A.GATE2_REJECTED.value) == 1
    assert A.JOB_DELIVERED.value not in actions


@pytest.mark.anyio
async def test_two_concurrent_decisions_on_one_gate_apply_once(
    stack, user, approved_template, audit_actions
) -> None:
    instance_id = await _start(stack, approved_template, user)

    results = await asyncio.gather(
        stack.instance_service.respond(
            instance_id, approved=True, comments="one", user=user
        ),
        stack.instance_service.respond(
            instance_id, approved=True, comments="two", user=user
        ),
        return_exceptions=True,
    )

    # Either the second decision waits for the claim and is refused, or it sees
    # the next gate. What must never happen is Gate 1 being approved twice.
    for item in results:
        if isinstance(item, WorkflowError):
            assert item.status_code == 409

    actions = await audit_actions(instance_id)
    assert actions.count(A.GATE1_APPROVED.value) == 1
    assert actions.count(A.EXECUTION_STARTED.value) == 1
    assert stack.llm.calls == 1


@pytest.mark.anyio
async def test_cancelling_at_gate1_prevents_any_resume(
    stack, user, approved_template, audit_actions
) -> None:
    instance_id = await _start(stack, approved_template, user)

    cancelled = await stack.instance_service.cancel(instance_id, user)
    assert cancelled["instance"]["status"] == "CANCELLED"
    assert cancelled["instance"]["finalStatus"] == "CANCELLED"

    with pytest.raises(WorkflowError) as failure:
        await stack.instance_service.respond(
            instance_id, approved=True, comments="Too late.", user=user
        )
    assert failure.value.status_code == 409

    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "CANCELLED"
    # Cancelling a pending gate records no step run: no step ever ran.
    assert detail["stepRuns"] == []
    assert stack.llm.calls == 0

    actions = await audit_actions(instance_id)
    assert actions.count(A.EXECUTION_CANCELLED.value) == 1
    assert actions.count(A.EXECUTION_CLOSED.value) == 1
    assert A.JOB_DELIVERED.value not in actions


@pytest.mark.anyio
async def test_cancelling_at_gate2_prevents_delivery(
    stack, user, approved_template, audit_actions
) -> None:
    instance_id = await _start(stack, approved_template, user)
    await stack.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )

    cancelled = await stack.instance_service.cancel(instance_id, user)
    assert cancelled["instance"]["status"] == "CANCELLED"

    with pytest.raises(WorkflowError):
        await stack.instance_service.respond(
            instance_id, approved=True, comments="Deliver anyway.", user=user
        )

    actions = await audit_actions(instance_id)
    assert A.JOB_DELIVERED.value not in actions
    assert actions.count(A.EXECUTION_CLOSED.value) == 1


@pytest.mark.anyio
async def test_an_ai_selected_template_is_not_attributed_to_the_operator(
    stack, user, approved_template, audit_actions
) -> None:
    detail = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
        ai_template_id=approved_template["templateId"],
    )
    instance_id = detail["instance"]["instanceId"]

    actions = await audit_actions(instance_id)
    # Provenance: the AI chose this template, so the operator did not switch it.
    assert A.TEMPLATE_MANUALLY_SELECTED.value not in actions
    assert A.TEMPLATE_INSTANTIATED.value in actions


@pytest.mark.anyio
async def test_an_operator_chosen_template_is_recorded_as_a_manual_choice(
    stack, user, approved_template, audit_actions
) -> None:
    instance_id = await _start(stack, approved_template, user)

    actions = await audit_actions(instance_id)
    assert A.TEMPLATE_MANUALLY_SELECTED.value in actions
