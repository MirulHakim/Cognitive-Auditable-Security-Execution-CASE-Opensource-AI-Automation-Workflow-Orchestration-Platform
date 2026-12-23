"""Priority 1 follow-up — failures at the run's external boundaries.

The MVP has no outbound mail client: the delivery step is simulated and always
records ``delivered: false``. The only real outbound integration is the
``http_request`` step, and the only external dependency of delivery is the
vault credential lookup. Both are exercised here:

* a failing http step must fail the run before delivery, and
* a failing credential lookup during delivery must record the attempt as
  *not delivered*, still labelled ``simulated``.

Nothing here invents a Gmail or Telegram sender.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from src.audit.catalogue import AuditAction
from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.workflow import steps as step_handlers
from src.workflow.config import get_workflow_settings
from src.workflow.engine import WorkflowEngine
from src.workflow.instance_service import InstanceService
from src.workflow.schemas import WorkflowStep

pytestmark = pytest.mark.integration

A = AuditAction


async def _approved(stack, user, steps, name: str):
    # A new template starts PENDING; a human approval makes it runnable.
    created = await stack.template_service.create(name, steps, user)
    return await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )


def _delivery_steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="send-1",
            name="Send",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


async def _delivery_audit(db, instance_id: str) -> list[dict]:
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT details FROM audit_events WHERE execution_id = %s AND action = %s",
                (instance_id, A.JOB_DELIVERED.value),
            )
            return [row[0] for row in await cur.fetchall()]


@pytest.mark.anyio
async def test_a_failing_external_http_step_fails_the_run_before_delivery(
    stack, user, audit_actions, monkeypatch
) -> None:
    # HTTP steps are off by default; turn them on for this execution only.
    monkeypatch.setattr(
        step_handlers,
        "get_workflow_settings",
        lambda: replace(get_workflow_settings(), allow_http_steps=True),
    )
    steps = [
        WorkflowStep(id="notice-1", name="Notify", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="http-1",
            name="Send to the website",
            type="http_request",
            config={"method": "POST", "endpoint": "https://127.0.0.1:1/v1/case"},
        ),
        WorkflowStep(
            id="send-1",
            name="Send",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]
    template = await _approved(stack, user, steps, "External call case")
    started = await stack.instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]

    detail = await stack.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )

    assert detail["instance"]["status"] == "FAILED"
    assert detail["instance"]["finalStatus"] == "FAILED"
    assert detail["instance"]["failureCode"] == "HTTP_REQUEST_FAILED"

    runs = {run["stepId"]: run for run in detail["stepRuns"]}
    assert runs["notice-1"]["status"] == "COMPLETED"
    assert runs["http-1"]["status"] == "FAILED"
    assert runs["http-1"]["result"]["reason"] == "HTTP_REQUEST_FAILED"
    # A broken external call never reaches the delivery connector.
    assert "send-1" not in runs

    actions = await audit_actions(instance_id)
    assert actions.count(A.EXECUTION_FAILED.value) == 1
    assert actions.count(A.EXECUTION_CLOSED.value) == 1
    assert A.JOB_DELIVERED.value not in actions


@pytest.mark.anyio
async def test_delivery_is_simulated_and_never_reports_a_sent_message(
    stack, db, user, audit_actions
) -> None:
    template = await _approved(stack, user, _delivery_steps(), "Simulated delivery case")
    started = await stack.instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]

    await stack.instance_service.respond(instance_id, approved=True, comments=None, user=user)
    detail = await stack.instance_service.respond(
        instance_id, approved=True, comments="Send it.", user=user
    )

    assert detail["instance"]["status"] == "COMPLETED"
    delivery = next(run for run in detail["stepRuns"] if run["stepId"] == "send-1")
    assert delivery["result"]["channel"] == "GMAIL"
    assert delivery["result"]["delivered"] is False
    assert delivery["result"]["mode"] == "simulated"

    # The audit records the attempt, not a send.
    details = await _delivery_audit(db, instance_id)
    assert len(details) == 1
    assert details[0]["delivered"] is False
    assert details[0]["mode"] == "simulated"


class _UnreachableVault:
    async def decrypt_secret(self, operator_id, provider):
        raise RuntimeError("the vault is unreachable")


@pytest.mark.anyio
async def test_a_failing_delivery_boundary_fails_the_run_without_sending(
    stack, db, checkpointer, user, audit_actions
) -> None:
    """The credential lookup behind delivery fails: nothing may be sent.

    develop fails the run with the delivery code instead of completing it, so a
    missing credential can never look like a simulated success.
    """
    engine = WorkflowEngine(
        checkpointer=checkpointer, llm=stack.llm, vault=_UnreachableVault()
    )
    service = InstanceService(
        db,
        stack.templates,
        stack.instances,
        engine,
        stack.llm,
        vault=_UnreachableVault(),
        audit=AuditService(PostgresAuditRepository(db)),
    )
    created = await stack.template_service.create(
        "Delivery boundary case", _delivery_steps(), user
    )
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )

    started = await service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    await service.respond(instance_id, approved=True, comments=None, user=user)
    detail = await service.respond(
        instance_id, approved=True, comments="Send it.", user=user
    )

    # develop fails the run when the credential store cannot be reached, so a
    # missing credential can never look like a simulated success.
    instance = detail["instance"]
    assert instance["status"] == "FAILED"
    assert instance["finalStatus"] == "FAILED"
    assert instance["failureCode"] == "INTEGRATION_NOT_CONNECTED"

    delivery = next(run for run in detail["stepRuns"] if run["stepId"] == "send-1")
    assert delivery["status"] == "FAILED"
    assert delivery["result"] == {"reason": "INTEGRATION_NOT_CONNECTED"}

    # No JOB_DELIVERED row exists: nothing may claim a send.
    assert await _delivery_audit(db, instance_id) == []

    actions = await audit_actions(instance_id)
    assert actions.count(A.JOB_DELIVERED.value) == 0
    assert actions.count(A.EXECUTION_FAILED.value) == 1
    assert actions.count(A.EXECUTION_CLOSED.value) == 1
