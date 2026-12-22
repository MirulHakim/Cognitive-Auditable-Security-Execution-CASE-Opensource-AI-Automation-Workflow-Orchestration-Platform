"""Gmail ingress with an approved purpose-bearing workflow (real PostgreSQL).

The approved template carries a purpose, so its template hash covers both
steps and purpose. The run working copy stores the steps it executes. This
test proves that a whitelisted Gmail request still passes the Gate 1 integrity
check and reaches COMPLETED through the real dispatcher, whitelist and database.
"""

from __future__ import annotations

import base64
import json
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
from src.workflow import inbound_attachments as inbound_staging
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


ATTACHMENT_CONTENT = b"Attachment secret body marker."
ATTACHMENT_NAME = "secret-name.txt"


def _raw_gmail(subject: str, *, attachment: bytes | None = None) -> dict:
    message = EmailMessage()
    message["From"] = SENDER
    message["To"] = "ops@example.com"
    message["Subject"] = subject
    message["Date"] = format_datetime(datetime.now(timezone.utc))
    message.set_content("Please process my leave application.")
    if attachment is not None:
        message.add_attachment(
            attachment,
            maintype="text",
            subtype="plain",
            filename=ATTACHMENT_NAME,
        )
    encoded = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii").rstrip("=")
    return {"id": f"gmail-{uuid4()}", "raw": encoded}


def _steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="trigger-1", name="Email arrives", type="trigger_email"),
        WorkflowStep(id="notice-1", name="Notify the officer", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="send-1",
            name="Send the decision",
            type="gmail",
            config={"emailRecipient": SENDER},
        ),
    ]


def _intake_steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="trigger-1", name="Email arrives", type="trigger_email"),
        WorkflowStep(
            id="intake-1",
            name="Read the attached file",
            type="intake",
            config={"acceptedFileTypes": ["txt"], "instruction": ""},
        ),
        WorkflowStep(id="notice-1", name="Notify the officer", type="logic_condition", config={"expression": "subject != ''"}),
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


async def _instance_count(db, template_id: str) -> int:
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT count(*) FROM workflow_instances WHERE template_id = %s",
                (template_id,),
            )
            return int((await cur.fetchone())[0])


@pytest.mark.anyio
async def test_gmail_multiple_templates_use_real_matcher_and_start_one(
    stack, db, user
) -> None:
    workspace = str(user.workspace_id)
    invoice = await stack.template_service.approve(
        (
            await stack.template_service.create(
                "Invoice payment approval", _steps(), user
            )
        )["templateId"],
        user,
        "Approved for the test.",
    )
    repair = await stack.template_service.approve(
        (
            await stack.template_service.create(
                "Dormitory repair complaint", _steps(), user
            )
        )["templateId"],
        user,
        "Approved for the test.",
    )
    audit = AuditService(PostgresAuditRepository(db))
    dispatcher = IngressDispatcher(
        workspace_id=workspace,
        gate=IngressGate(WhitelistStore(db), audit=audit, workspace_id=workspace),
        templates=lambda _operator: [],
        start_workflow=stack.instance_service.start,
        existing_workflow=stack.instance_service.detail,
        audit=audit,
        template_selector=stack.template_service,
    )
    raw = _raw_gmail("Invoice payment approval")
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

    outcome = await dispatcher.handle(
        channel="GMAIL",
        raw=raw,
        operator=OPERATOR,
        templates=[invoice, repair],
        claim_id=claim.claim_id,
    )
    assert outcome.triggered == [invoice["templateId"]]
    assert len(outcome.executions) == 1
    run_id = outcome.executions[0]
    assert await _instance_count(db, invoice["templateId"]) == 1
    assert await _instance_count(db, repair["templateId"]) == 0
    detail = await stack.instance_service.detail(run_id)
    assert detail["pendingApproval"]["step"]["id"] == "gate_1"
    actions = await _actions(db, run_id)
    assert "AI_TEMPLATE_SELECTED" in actions
    assert "GATE1_SUBMITTED" in actions


@pytest.mark.anyio
async def test_gmail_attachment_is_read_after_gate1_and_audited_without_names(
    stack, db, user, monkeypatch, tmp_path
) -> None:
    root = tmp_path / "inbound_attachments"
    root.mkdir()
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: root)
    workspace = str(user.workspace_id)
    created = await stack.template_service.create(
        "Gmail attachment case", _intake_steps(), user
    )
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )

    audit = AuditService(PostgresAuditRepository(db))
    dispatcher = IngressDispatcher(
        workspace_id=workspace,
        gate=IngressGate(WhitelistStore(db), audit=audit, workspace_id=workspace),
        templates=lambda _operator: [],
        start_workflow=stack.instance_service.start,
        existing_workflow=stack.instance_service.detail,
        audit=audit,
    )
    raw = _raw_gmail("Leave application", attachment=ATTACHMENT_CONTENT)
    claims = ClaimStore(db, stale_seconds=60, max_attempts=3)
    identity = message_identity("GMAIL", raw)
    request_ref = sha256_hex(f"GMAIL:{OPERATOR['operator_id']}:{identity.key}")
    claim = await claims.acquire(
        workspace_id=workspace,
        operator_id=OPERATOR["operator_id"],
        channel="GMAIL",
        account_key=f"gmail:{SENDER}",
        message_key=identity.key,
        message_kind=identity.kind,
        request_ref=request_ref,
    )
    assert claim.acquired is True

    outcome = await dispatcher.handle(
        channel="GMAIL",
        raw=raw,
        operator=OPERATOR,
        templates=[template],
        claim_id=claim.claim_id,
    )
    assert outcome.triggered == [template["templateId"]]
    run_id = outcome.executions[0]

    # Before Gate 1 the raw bytes are only staged, not read or audited.
    before = await _actions(db, run_id)
    assert "GATE1_APPROVED" not in before
    assert "ATTACHMENT_EXTRACTED" not in before
    assert len(list(root.iterdir())) == 1

    paused = await stack.instance_service.respond(
        run_id, approved=True, comments=None, user=user
    )
    assert paused["instance"]["status"] == "PAUSED"
    assert paused["pendingApproval"]["step"]["id"] == "gate_2"
    assert list(root.iterdir()) == []

    actions = await _actions(db, run_id)
    assert actions.index("GATE1_APPROVED") < actions.index("ATTACHMENT_EXTRACTED")
    intake = next(run for run in paused["stepRuns"] if run["stepId"] == "intake-1")
    assert intake["result"]["source"] == "INBOUND"
    assert ATTACHMENT_CONTENT.decode() in intake["result"]["text"]

    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT details FROM audit_events "
                "WHERE execution_id = %s AND action = %s",
                (run_id, "ATTACHMENT_EXTRACTED"),
            )
            rows = await cur.fetchall()
    assert len(rows) == 1
    details = rows[0]["details"]
    assert set(details) == {
        "attachment_count",
        "file_hashes",
        "extracted_chars",
    }
    assert details["attachment_count"] == 1
    assert details["file_hashes"] == [sha256_hex(ATTACHMENT_CONTENT)]
    assert details["extracted_chars"] > 0
    rendered = json.dumps(details)
    assert ATTACHMENT_NAME not in rendered
    assert ATTACHMENT_CONTENT.decode() not in rendered
