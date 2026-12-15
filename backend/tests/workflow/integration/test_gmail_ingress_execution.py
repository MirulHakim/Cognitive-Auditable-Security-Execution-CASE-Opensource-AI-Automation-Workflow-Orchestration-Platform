"""Gmail ingress with an approved purpose-bearing workflow (real PostgreSQL).

The approved template carries a purpose, so its template hash covers both
steps and purpose. The run working copy stores the steps it executes. This
test proves that a whitelisted Gmail request still passes the Gate 1 integrity
check and reaches COMPLETED through the real dispatcher, whitelist and database.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from uuid import uuid4

import pytest
from psycopg.rows import dict_row

from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.ingress.dispatcher import IngressDispatcher
from src.ingress.identity import message_identity
from src.ingress.state import ClaimStore
from src.security.whitelist import IngressGate, WhitelistStore
from src.standardization.utils import sha256_hex
from src.workflow.schemas import WorkflowStep
from src.workflow.template_service import compute_template_hash

pytestmark = pytest.mark.integration

SENDER = "a@example.com"  # seeded in the workspace whitelist by conftest
PURPOSE = "Handle staff leave applications and send the decision letter."
OPERATOR = {
    "operator_id": "u-operator",
    "role": "operator",
    "email": "operator@example.com",
}


def _raw_gmail(subject: str) -> dict:
    message = EmailMessage()
    message["From"] = SENDER
    message["To"] = "ops@example.com"
    message["Subject"] = subject
    message["Date"] = format_datetime(datetime.now(timezone.utc))
    message.set_content("Please process my leave application.")
    encoded = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii").rstrip("=")
    return {"id": f"gmail-{uuid4()}", "raw": encoded}


def _steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="trigger-1", name="Email arrives", type="trigger_email"),
        WorkflowStep(id="review-1", name="Review the request", type="review"),
        WorkflowStep(
            id="send-1",
            name="Send the decision",
            type="gmail",
            config={"emailRecipient": SENDER},
        ),
    ]


async def _actions(db, execution_id: str) -> list[str]:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT action FROM audit_events WHERE execution_id = %s ORDER BY seq",
                (execution_id,),
            )
            return [row["action"] for row in await cur.fetchall()]


@pytest.mark.anyio
async def test_gmail_ingress_approved_purpose_workflow_reaches_completed(
    stack, db, user
) -> None:
    workspace = str(user.workspace_id)
    created = await stack.template_service.create(
        "Gmail leave request", _steps(), user, purpose=PURPOSE
    )
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    assert template["templateHash"] == compute_template_hash(template["steps"], PURPOSE)

    audit = AuditService(PostgresAuditRepository(db))
    dispatcher = IngressDispatcher(
        workspace_id=workspace,
        gate=IngressGate(WhitelistStore(db), audit=audit, workspace_id=workspace),
        templates=lambda _operator: [],
        start_workflow=stack.instance_service.start,
        existing_workflow=stack.instance_service.detail,
        audit=audit,
    )
    raw = _raw_gmail("Leave application")
    claims = ClaimStore(db, stale_seconds=60, max_attempts=3)
    identity = message_identity("GMAIL", raw)
    claim = await claims.acquire(
        workspace_id=workspace,
        operator_id=OPERATOR["operator_id"],
        channel="GMAIL",
        account_key=f"gmail:{SENDER}",
        message_key=identity.key,
        message_kind=identity.kind,
        request_ref=sha256_hex(f"GMAIL:{OPERATOR['operator_id']}:{identity.key}"),
    )
    assert claim.acquired is True

    outcome = await dispatcher.handle(
        channel="GMAIL",
        raw=raw,
        operator=OPERATOR,
        templates=[template],
        claim_id=claim.claim_id,
    )
    assert outcome.blocked is False
    assert outcome.triggered == [template["templateId"]]
    assert len(outcome.executions) == 1
    run_id = outcome.executions[0]

    detail = await stack.instance_service.detail(run_id)
    assert detail["instance"]["status"] == "PAUSED"
    assert detail["instance"]["source"] == "GMAIL"
    assert detail["pendingApproval"]["step"]["id"] == "gate_1"
    actions = await _actions(db, run_id)
    for action in (
        "JOB_RECEIVED",
        "TEMPLATE_MANUALLY_SELECTED",
        "TEMPLATE_INSTANTIATED",
        "GATE1_SUBMITTED",
    ):
        assert action in actions

    paused = await stack.instance_service.respond(
        run_id, approved=True, comments=None, user=user
    )
    assert paused["instance"]["status"] == "PAUSED"
    assert paused["pendingApproval"]["step"]["id"] == "gate_2"
    actions = await _actions(db, run_id)
    assert actions.count("EXECUTION_STARTED") == 1
    assert "EXECUTION_TEMPLATE_MODIFY_REJECTED" not in actions

    done = await stack.instance_service.respond(
        run_id, approved=True, comments=None, user=user
    )
    assert done["instance"]["status"] == "COMPLETED"
    assert done["instance"]["finalStatus"] == "DELIVERED"
    actions = await _actions(db, run_id)
    assert "EXECUTION_TEMPLATE_MODIFY_REJECTED" not in actions
    assert "JOB_DELIVERED" in actions
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT count(*) FROM provenance_records WHERE execution_id = %s",
                (run_id,),
            )
            assert (await cur.fetchone())[0] == 1
