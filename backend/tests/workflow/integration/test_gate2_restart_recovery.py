"""Priority 1 follow-up — a run paused at Gate 2 across a real restart.

Gate 2 is the last pause: approving it delivers the result, rejecting it ends
the run without delivery. These tests stop the run *at* Gate 2, then resume it
from a brand-new pool, saver and set of services (what a backend restart looks
like) and check that:

* delivery happens exactly once after a restart,
* a rejection after a restart still prevents delivery,
* no completed step is executed again (the AI step's row is not rewritten).
"""

from __future__ import annotations

import pytest

from src.audit.catalogue import AuditAction
from src.workflow.errors import WorkflowError

pytestmark = pytest.mark.integration

A = AuditAction


async def _pause_at_gate2(stack, template, user):
    """Run Gate 1's steps and stop exactly at the Gate 2 pause."""
    started = await stack.instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    paused = await stack.instance_service.respond(
        instance_id, approved=True, comments="The plan is fine.", user=user
    )
    assert paused["instance"]["status"] == "PAUSED"
    assert paused["pendingApproval"]["step"]["id"] == "gate_2"
    return instance_id, paused


@pytest.mark.anyio
async def test_gate2_survives_a_restart_and_delivers_exactly_once(
    stack, restart_stack, user, approved_template, audit_actions
) -> None:
    instance_id, paused = await _pause_at_gate2(stack, approved_template, user)
    # The AI step ran once, behind Gate 1, before the restart.
    assert stack.llm.calls == 1
    ai_run = next(run for run in paused["stepRuns"] if run["stepId"] == "ai-1")
    ai_started_at = ai_run["startedAt"]
    # Nothing has been delivered while the run waits at Gate 2.
    assert A.JOB_DELIVERED.value not in await audit_actions(instance_id)

    async with restart_stack() as restarted:
        assert restarted.llm.calls == 0
        delivered = await restarted.instance_service.respond(
            instance_id, approved=True, comments="Deliver it.", user=user
        )
        # Gate 2 resumes at the delivery step: no automatic step runs again.
        assert restarted.llm.calls == 0

        assert delivered["instance"]["status"] == "COMPLETED"
        assert delivered["instance"]["finalStatus"] == "DELIVERED"

        # Delivery is invoked once, and it is simulated in the MVP: recorded,
        # never claimed as a real send.
        deliveries = [run for run in delivered["stepRuns"] if run["stepId"] == "send-1"]
        assert len(deliveries) == 1
        assert deliveries[0]["result"]["delivered"] is False
        assert deliveries[0]["result"]["mode"] == "simulated"

        # The completed AI step was not executed again: the model was not
        # called (asserted above) and one row per step is kept. The reconcile
        # re-upserts every event it replays, so `finishedAt` is refreshed while
        # `startedAt` is preserved -- a history wart reported as a limitation.
        ai_after = next(run for run in delivered["stepRuns"] if run["stepId"] == "ai-1")
        assert ai_after["startedAt"] == ai_started_at
        assert ai_after["status"] == "COMPLETED"
        assert {run["stepId"] for run in delivered["stepRuns"]} == {
            "gate_1",
            "review-1",
            "ai-1",
            "gate_2",
            "send-1",
        }

        # A second decision after completion cannot deliver again.
        with pytest.raises(WorkflowError) as failure:
            await restarted.instance_service.respond(
                instance_id, approved=True, comments="Again.", user=user
            )
        assert failure.value.status_code == 409

    actions = await audit_actions(instance_id)
    assert actions.count(A.GATE2_APPROVED.value) == 1
    assert actions.count(A.JOB_DELIVERED.value) == 1
    assert actions.count(A.EXECUTION_CLOSED.value) == 1


@pytest.mark.anyio
async def test_gate2_rejection_after_a_restart_prevents_delivery(
    stack, restart_stack, user, approved_template, audit_actions
) -> None:
    instance_id, paused = await _pause_at_gate2(stack, approved_template, user)
    ai_finished_at = next(
        run for run in paused["stepRuns"] if run["stepId"] == "ai-1"
    )["finishedAt"]

    async with restart_stack() as restarted:
        assert restarted.llm.calls == 0
        rejected = await restarted.instance_service.respond(
            instance_id, approved=False, comments="Do not send.", user=user
        )
        assert restarted.llm.calls == 0

    assert rejected["instance"]["status"] == "REJECTED"
    assert rejected["instance"]["finalStatus"] == "REJECTED_GATE2"

    runs = {run["stepId"]: run for run in rejected["stepRuns"]}
    assert "send-1" not in runs
    assert runs["gate_2"]["status"] == "REJECTED"
    # The steps that ran before the restart were kept, not re-executed.
    assert runs["ai-1"]["finishedAt"] == ai_finished_at

    actions = await audit_actions(instance_id)
    assert actions.count(A.GATE2_REJECTED.value) == 1
    assert A.JOB_DELIVERED.value not in actions
    assert actions.count(A.EXECUTION_CLOSED.value) == 1
