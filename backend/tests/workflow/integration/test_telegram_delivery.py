"""Telegram delivery through the real workflow, whitelist and document builder.

The provider network is replaced by a recording delivery service and the model
is a stub. PostgreSQL, the checkpointer, the whitelist store, the generated PDF
builder and the audit chain are real.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from src.audit.catalogue import AuditAction
from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.integrations import DeliveryError, DeliveryService
from src.security.whitelist import WhitelistStore, identifier_hash
from src.workflow.config import get_workflow_settings
from src.workflow.delivery_outbox import DeliveryOutbox
from src.workflow.engine import WorkflowEngine
from src.workflow.errors import WorkflowError
from src.workflow.instance_repo import InstanceRepo
from src.workflow.instance_service import InstanceService
from src.workflow.schemas import WorkflowStep
from src.workflow.template_repo import TemplateRepo
from src.workflow.template_service import TemplateService

pytestmark = pytest.mark.integration
A = AuditAction


@pytest.fixture(autouse=True)
def _telegram_validation(monkeypatch):
    """Keep Gate 2 getChat checks offline unless a test overrides them."""

    async def fake_validate(self, *, operator_id, destination, destination_type):
        if str(destination_type).upper() == "NUMERIC":
            return {"id": destination, "type": "private", "username": None}
        return {"id": "-100999000111", "type": "channel", "username": destination}

    monkeypatch.setattr(DeliveryService, "validate_telegram_destination", fake_validate)


class _TelegramLlm:
    model_name = "telegram-stub"

    def __init__(self, ai_answer: str) -> None:
        self.ai_answer = ai_answer
        self.prompts: list[str] = []

    async def generate_text(self, prompt: str, **kwargs: Any) -> str:
        self.prompts.append(prompt)
        if "Write the body of a formal case document" in prompt:
            return "Annual leave report body."
        return self.ai_answer

    async def generate_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    async def health(self) -> dict[str, Any]:
        return {"reachable": True, "models": [self.model_name]}


class _RecordingDelivery:
    configured = True

    def __init__(
        self,
        error: DeliveryError | None = None,
        *,
        resolved: dict[str, Any] | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.validate_calls: list[dict[str, Any]] = []
        self.error = error
        self.resolved = resolved

    async def validate_telegram_destination(
        self, *, operator_id: str, destination: str, destination_type: str
    ) -> dict[str, Any]:
        self.validate_calls.append(
            {
                "operator_id": operator_id,
                "destination": destination,
                "destination_type": destination_type,
            }
        )
        return self.resolved or {
            "id": "-100999000111",
            "type": "channel",
            "username": destination,
        }

    async def deliver(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error


def _stack(db, checkpointer, llm: _TelegramLlm, delivery: _RecordingDelivery | None = None):
    audit = AuditService(PostgresAuditRepository(db))
    templates = TemplateRepo(db)
    instances = InstanceRepo(db)
    outbox = DeliveryOutbox(db, delivery) if delivery is not None else None
    engine = WorkflowEngine(
        checkpointer=checkpointer,
        llm=llm,
        vault=None,
        delivery=delivery,
        outbox=outbox,
        whitelist=WhitelistStore(db),
    )
    template_service = TemplateService(db, templates, llm, audit)
    instance_service = InstanceService(
        db,
        templates,
        instances,
        engine,
        llm,
        vault=object(),
        audit=audit,
    )
    return template_service, instance_service


async def _add_whitelist(db, user, identifier: str) -> None:
    workspace_id = str(get_workflow_settings().workspace_id)
    async with db.transaction() as tx:
        await tx.execute(
            "INSERT INTO ingress_whitelist_entries "
            "  (workspace_id, scope, operator_id, channel, match_type, "
            "   identifier_value, identifier_hash, label, created_by) "
            "VALUES (%s, 'PERSONAL', %s, 'TELEGRAM', 'EXACT', %s, %s, %s, %s)",
            (
                workspace_id,
                user.user_id,
                identifier,
                identifier_hash("TELEGRAM", identifier),
                "Telegram test recipient",
                user.user_id,
            ),
        )


async def _remove_whitelist(db, identifier: str) -> None:
    workspace_id = str(get_workflow_settings().workspace_id)
    async with db.transaction() as tx:
        await tx.execute(
            "DELETE FROM ingress_whitelist_entries "
            "WHERE workspace_id = %s AND channel = 'TELEGRAM' "
            "  AND identifier_value = %s",
            (workspace_id, identifier),
        )


async def _audit_rows(db, execution_id: str) -> list[tuple[str, Any]]:
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT action, details FROM audit_events "
                "WHERE execution_id = %s ORDER BY seq",
                (execution_id,),
            )
            return list(await cur.fetchall())


async def _approved(template_service, user, name: str, steps: list[WorkflowStep]) -> dict:
    created = await template_service.create(name, steps, user)
    return await template_service.approve(
        created["templateId"], user, "Approved for the test."
    )


def _telegram_steps(*, ai_answer: bool = True, chat_id: str = "") -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="ai-1",
            name="Summarise",
            type="llm_agent",
            config={"instruction": "Write the annual leave report."},
        ),
        WorkflowStep(
            id="doc-1",
            name="Write the report",
            type="document",
            config={"title": "Annual leave report", "templateFormat": "PDF"},
        ),
        WorkflowStep(
            id="send-1",
            name="Send Telegram",
            type="telegram",
            config={
                "recipientMode": "ai" if ai_answer else "manual",
                "telegramChatId": chat_id,
                "telegramMessage": "",
                "attachments": [],
                "attachGenerated": True,
            },
        ),
    ]


@pytest.mark.anyio
async def test_generated_pdf_is_sent_to_a_whitelisted_telegram_recipient(
    db, checkpointer, user
) -> None:
    recipient = "-100777123456"
    await _add_whitelist(db, user, recipient)
    path: Path | None = None
    try:
        llm = _TelegramLlm(
            json.dumps(
                {
                    "chat_id": "-999999999",
                    "text": "Annual leave report attached.",
                }
            )
        )
        delivery = _RecordingDelivery()
        template_service, instance_service = _stack(db, checkpointer, llm, delivery)
        template = await _approved(
            template_service, user, "Telegram report case", _telegram_steps()
        )
        started = await instance_service.start(
            template_id=template["templateId"],
            case_input={"complainant": "A. Rahman"},
            user=user,
        )
        instance_id = started["instance"]["instanceId"]

        paused = await instance_service.respond(
            instance_id, approved=True, comments=None, user=user
        )
        assert paused["instance"]["status"] == "PAUSED"
        assert paused["pendingApproval"]["step"]["id"] == "gate_2"
        immediate_preview = paused["pendingApproval"]["deliveries"][0]
        assert immediate_preview["allowed"] is True
        assert immediate_preview["resolvedDestination"] == {
            "id": recipient,
            "type": "private",
            "username": None,
        }
        document_run = next(run for run in paused["stepRuns"] if run["stepId"] == "doc-1")
        path = Path(document_run["result"]["file"])
        assert path.is_file() and path.suffix == ".pdf"

        preview = (await instance_service.detail(instance_id, user=user))[
            "pendingApproval"
        ]["deliveries"][0]
        assert preview["resolved"] is True
        assert preview["recipient"] == recipient
        assert preview["recipientSource"] == "WHITELIST"
        assert preview["destinationType"] == "NUMERIC"
        assert preview["resolvedDestination"] == {
            "id": recipient,
            "type": "private",
            "username": None,
        }
        assert preview["allowed"] is True
        assert preview["workflowDeliverables"] == [path.name]
        assert preview["deliveryType"] == "TEXT_AND_DOCUMENT"
        assert preview["executionId"] == instance_id
        # Awaiting approval: nothing has been sent yet.
        assert delivery.calls == []

        delivered = await instance_service.respond(
            instance_id, approved=True, comments="Send it.", user=user
        )
        assert delivered["instance"]["status"] == "COMPLETED"
        assert delivered["instance"]["finalStatus"] == "DELIVERED"

        send_run = next(
            run for run in delivered["stepRuns"] if run["stepId"] == "send-1"
        )
        assert send_run["status"] == "COMPLETED"
        assert send_run["result"]["destinationMode"] == "WHITELIST"
        assert send_run["result"]["recipientSource"] == "WHITELIST"
        assert send_run["result"]["recipientHash"] == identifier_hash(
            "TELEGRAM", recipient
        )
        assert send_run["result"]["attachmentCount"] == 1
        assert send_run["result"]["integrityVerified"] is True
        assert len(send_run["result"]["snapshotHash"]) == 64

        assert len(delivery.calls) == 1
        call = delivery.calls[0]
        assert call["provider"] == "telegram"
        assert call["recipient"] == recipient
        assert call["body"] == "Annual leave report attached."
        assert len(call["attachments"]) == 1
        name, mime_type, data = call["attachments"][0]
        assert name.endswith(".pdf")
        assert mime_type == "application/pdf"
        assert data.startswith(b"%PDF")

        rows = await _audit_rows(db, instance_id)
        actions = [action for action, _ in rows]
        assert A.JOB_DELIVERED.value in actions
        gate2_details = next(
            details for action, details in rows if action == A.GATE2_APPROVED.value
        )
        assert gate2_details["destination_mode"] == "WHITELIST"
        approved_snapshot = gate2_details["delivery_snapshots"][0]
        assert approved_snapshot["resolved"] is True
        assert approved_snapshot["destination_type"] == "NUMERIC"
        assert len(approved_snapshot["resolved_destination_hash"]) == 64
        assert approved_snapshot["delivery_type"] == "TEXT_AND_DOCUMENT"
        assert approved_snapshot["snapshot_hash"] == send_run["result"]["snapshotHash"]
        assert approved_snapshot["recipient_hash"] == identifier_hash(
            "TELEGRAM", recipient
        )
        delivered_details = next(
            details for action, details in rows if action == A.JOB_DELIVERED.value
        )
        assert delivered_details["destination_mode"] == "WHITELIST"
        assert delivered_details["integrity_verified"] is True
        assert delivered_details["snapshot_hash"] == approved_snapshot["snapshot_hash"]
        rendered = json.dumps([details for _, details in rows], default=str)
        assert recipient not in rendered
        assert "Annual leave report attached." not in rendered
    finally:
        await _remove_whitelist(db, recipient)
        if path is not None and path.is_file():
            path.unlink()


@pytest.mark.anyio
async def test_gate2_rejects_a_non_whitelisted_telegram_recipient(
    db, checkpointer, user, audit_actions
) -> None:
    recipient = "-100888999777"
    await _remove_whitelist(db, recipient)
    llm = _TelegramLlm(json.dumps({"text": "Hello"}))
    template_service, instance_service = _stack(db, checkpointer, llm)
    template = await _approved(
        template_service,
        user,
        "Telegram blocked recipient case",
        _telegram_steps(ai_answer=False, chat_id=recipient),
    )
    started = await instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A. Rahman"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    await instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )

    preview = (await instance_service.detail(instance_id, user=user))[
        "pendingApproval"
    ]["deliveries"][0]
    assert preview["allowed"] is False
    assert preview["reasonCode"] == "BLOCKED_NOT_WHITELISTED"

    with pytest.raises(WorkflowError) as refused:
        await instance_service.respond(
            instance_id, approved=True, comments="Send it.", user=user
        )

    assert refused.value.status_code == 422
    assert refused.value.details["stepId"] == "send-1"
    assert refused.value.details["source"] == "TEMPLATE"

    detail = await instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "PAUSED"
    assert detail["pendingApproval"]["step"]["id"] == "gate_2"
    actions = await audit_actions(instance_id)
    assert A.GATE2_APPROVED.value not in actions
    assert A.JOB_DELIVERED.value not in actions


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("TELEGRAM_CHAT_NOT_FOUND", "Telegram could not find this chat."),
        (
            "TELEGRAM_CHAT_INACCESSIBLE",
            "The bot cannot access this Telegram chat.",
        ),
    ],
)
@pytest.mark.anyio
async def test_gate2_rejects_a_missing_or_inaccessible_numeric_chat(
    db, checkpointer, user, audit_actions, monkeypatch, code: str, message: str
) -> None:
    recipient = "-100777123499"

    async def fake_validate(self, *, operator_id, destination, destination_type):
        assert destination_type == "NUMERIC"
        raise DeliveryError(code, message)

    monkeypatch.setattr(DeliveryService, "validate_telegram_destination", fake_validate)
    await _remove_whitelist(db, recipient)
    await _add_whitelist(db, user, recipient)
    path: Path | None = None
    try:
        llm = _TelegramLlm(json.dumps({"text": "Annual leave report attached."}))
        delivery = _RecordingDelivery()
        template_service, instance_service = _stack(db, checkpointer, llm, delivery)
        template = await _approved(
            template_service, user, "Telegram numeric validation case", _telegram_steps()
        )
        started = await instance_service.start(
            template_id=template["templateId"],
            case_input={"complainant": "A. Rahman"},
            user=user,
        )
        instance_id = started["instance"]["instanceId"]
        paused = await instance_service.respond(
            instance_id, approved=True, comments=None, user=user
        )
        document_run = next(run for run in paused["stepRuns"] if run["stepId"] == "doc-1")
        path = Path(document_run["result"]["file"])

        preview = (await instance_service.detail(instance_id, user=user))[
            "pendingApproval"
        ]["deliveries"][0]
        assert preview["resolved"] is True
        assert preview["destinationType"] == "NUMERIC"
        assert preview["resolvedDestination"] is None
        assert preview["allowed"] is False
        assert preview["reasonCode"] == code
        assert preview["error"] == message

        with pytest.raises(WorkflowError) as refused:
            await instance_service.respond(
                instance_id, approved=True, comments="Send it.", user=user
            )

        assert refused.value.status_code == 422
        assert refused.value.details["stepId"] == "send-1"
        assert refused.value.details["reasonCode"] == code
        assert refused.value.details["source"] == "WHITELIST"
        assert delivery.calls == []
        actions = await audit_actions(instance_id)
        assert A.GATE2_APPROVED.value not in actions
        assert A.JOB_DELIVERED.value not in actions
    finally:
        await _remove_whitelist(db, recipient)
        if path is not None and path.is_file():
            path.unlink()


@pytest.mark.anyio
async def test_gate2_preview_requires_a_bot_for_a_numeric_chat(
    db, checkpointer, user, audit_actions
) -> None:
    recipient = "-100777123463"
    await _add_whitelist(db, user, recipient)
    path: Path | None = None
    try:
        llm = _TelegramLlm(json.dumps({"text": "Annual leave report attached."}))
        template_service, instance_service = _stack(db, checkpointer, llm)
        instance_service._vault = None
        template = await _approved(
            template_service,
            user,
            "Telegram missing bot numeric case",
            _telegram_steps(),
        )
        started = await instance_service.start(
            template_id=template["templateId"],
            case_input={"complainant": "A. Rahman"},
            user=user,
        )
        instance_id = started["instance"]["instanceId"]
        paused = await instance_service.respond(
            instance_id, approved=True, comments=None, user=user
        )
        document_run = next(run for run in paused["stepRuns"] if run["stepId"] == "doc-1")
        path = Path(document_run["result"]["file"])

        preview = (await instance_service.detail(instance_id, user=user))[
            "pendingApproval"
        ]["deliveries"][0]
        assert preview["destinationType"] == "NUMERIC"
        assert preview["allowed"] is False
        assert preview["reasonCode"] == "TELEGRAM_BOT_REQUIRED"
        assert preview["resolvedDestination"] is None
        assert "username" not in preview["error"].lower()

        with pytest.raises(WorkflowError) as refused:
            await instance_service.respond(
                instance_id, approved=True, comments="Send it.", user=user
            )
        assert refused.value.status_code == 422
        assert refused.value.details["stepId"] == "send-1"
        assert refused.value.details["reasonCode"] == "TELEGRAM_BOT_REQUIRED"
        assert refused.value.details["source"] == "WHITELIST"
        actions = await audit_actions(instance_id)
        assert A.GATE2_APPROVED.value not in actions
        assert A.JOB_DELIVERED.value not in actions
    finally:
        await _remove_whitelist(db, recipient)
        if path is not None and path.is_file():
            path.unlink()


@pytest.mark.anyio
async def test_public_channel_username_is_sent_as_at_username(
    db, checkpointer, user, audit_actions, monkeypatch
) -> None:
    username = "public_channel"
    destination = "@public_channel"
    resolved = {"id": "-100987654321", "type": "channel", "username": destination}

    async def fake_validate(self, *, operator_id, destination, destination_type):
        assert destination_type == "USERNAME"
        return resolved

    monkeypatch.setattr(DeliveryService, "validate_telegram_destination", fake_validate)
    await _remove_whitelist(db, username)
    await _add_whitelist(db, user, username)
    path: Path | None = None
    try:
        llm = _TelegramLlm(json.dumps({"text": "Annual leave report attached."}))
        delivery = _RecordingDelivery(resolved=resolved)
        template_service, instance_service = _stack(db, checkpointer, llm, delivery)
        template = await _approved(
            template_service, user, "Telegram public username case", _telegram_steps()
        )
        started = await instance_service.start(
            template_id=template["templateId"],
            case_input={"complainant": "A. Rahman"},
            user=user,
        )
        instance_id = started["instance"]["instanceId"]
        paused = await instance_service.respond(
            instance_id, approved=True, comments=None, user=user
        )
        document_run = next(run for run in paused["stepRuns"] if run["stepId"] == "doc-1")
        path = Path(document_run["result"]["file"])

        preview = (await instance_service.detail(instance_id, user=user))[
            "pendingApproval"
        ]["deliveries"][0]
        assert preview["resolved"] is True
        assert preview["recipient"] == destination
        assert preview["destinationType"] == "USERNAME"
        assert preview["resolvedDestination"] == resolved
        assert preview["allowed"] is True
        assert delivery.calls == []

        delivered = await instance_service.respond(
            instance_id, approved=True, comments="Send it.", user=user
        )
        assert delivered["instance"]["status"] == "COMPLETED"
        assert delivered["instance"]["finalStatus"] == "DELIVERED"
        assert len(delivery.calls) == 1
        assert delivery.calls[0]["recipient"] == destination
        assert delivery.validate_calls == [
            {
                "operator_id": user.user_id,
                "destination": destination,
                "destination_type": "USERNAME",
            }
        ]

        rows = await _audit_rows(db, instance_id)
        gate2_details = next(
            details for action, details in rows if action == A.GATE2_APPROVED.value
        )
        approved_snapshot = gate2_details["delivery_snapshots"][0]
        assert approved_snapshot["destination_type"] == "USERNAME"
        assert len(approved_snapshot["resolved_destination_hash"]) == 64
        rendered = json.dumps([details for _, details in rows], default=str)
        assert destination not in rendered
    finally:
        await _remove_whitelist(db, username)
        if path is not None and path.is_file():
            path.unlink()


@pytest.mark.anyio
async def test_gate2_rejects_a_private_telegram_username(
    db, checkpointer, user, audit_actions, monkeypatch
) -> None:
    username = "private_user"

    async def fake_validate(self, *, operator_id, destination, destination_type):
        raise DeliveryError(
            "TELEGRAM_USERNAME_PRIVATE",
            "This username belongs to a private chat. The person must start the bot, then use their numeric chat ID.",
        )

    monkeypatch.setattr(DeliveryService, "validate_telegram_destination", fake_validate)
    await _remove_whitelist(db, username)
    await _add_whitelist(db, user, username)
    path: Path | None = None
    try:
        llm = _TelegramLlm(json.dumps({"text": "Annual leave report attached."}))
        delivery = _RecordingDelivery()
        template_service, instance_service = _stack(db, checkpointer, llm, delivery)
        template = await _approved(
            template_service, user, "Telegram private username case", _telegram_steps()
        )
        started = await instance_service.start(
            template_id=template["templateId"],
            case_input={"complainant": "A. Rahman"},
            user=user,
        )
        instance_id = started["instance"]["instanceId"]
        paused = await instance_service.respond(
            instance_id, approved=True, comments=None, user=user
        )
        document_run = next(run for run in paused["stepRuns"] if run["stepId"] == "doc-1")
        path = Path(document_run["result"]["file"])

        preview = (await instance_service.detail(instance_id, user=user))[
            "pendingApproval"
        ]["deliveries"][0]
        assert preview["resolved"] is True
        assert preview["destinationType"] == "USERNAME"
        assert preview["allowed"] is False
        assert preview["reasonCode"] == "TELEGRAM_USERNAME_PRIVATE"
        assert "numeric chat ID" in preview["error"]

        with pytest.raises(WorkflowError) as refused:
            await instance_service.respond(
                instance_id, approved=True, comments="Send it.", user=user
            )

        assert refused.value.status_code == 422
        assert refused.value.details["stepId"] == "send-1"
        assert refused.value.details["reasonCode"] == "TELEGRAM_USERNAME_PRIVATE"
        assert refused.value.details["source"] == "WHITELIST"
        assert delivery.calls == []
        actions = await audit_actions(instance_id)
        assert A.GATE2_APPROVED.value not in actions
        assert A.JOB_DELIVERED.value not in actions
    finally:
        await _remove_whitelist(db, username)
        if path is not None and path.is_file():
            path.unlink()


@pytest.mark.anyio
async def test_reviewer_can_select_username_when_numeric_id_preference_exists(
    db, checkpointer, user, monkeypatch
) -> None:
    numeric = "-100777123460"
    username = "public_channel"
    destination = "@public_channel"
    resolved = {"id": "-100987654321", "type": "channel", "username": destination}

    async def fake_validate(self, *, operator_id, destination, destination_type):
        return resolved

    monkeypatch.setattr(DeliveryService, "validate_telegram_destination", fake_validate)
    for entry in (numeric, username):
        await _remove_whitelist(db, entry)
        await _add_whitelist(db, user, entry)
    path: Path | None = None
    try:
        llm = _TelegramLlm(json.dumps({"text": "Annual leave report attached."}))
        delivery = _RecordingDelivery(resolved=resolved)
        template_service, instance_service = _stack(db, checkpointer, llm, delivery)
        template = await _approved(
            template_service, user, "Telegram username selection case", _telegram_steps()
        )
        started = await instance_service.start(
            template_id=template["templateId"],
            case_input={"complainant": "A. Rahman"},
            user=user,
        )
        instance_id = started["instance"]["instanceId"]
        paused = await instance_service.respond(
            instance_id, approved=True, comments=None, user=user
        )
        document_run = next(run for run in paused["stepRuns"] if run["stepId"] == "doc-1")
        path = Path(document_run["result"]["file"])

        preview = (await instance_service.detail(instance_id, user=user))[
            "pendingApproval"
        ]["deliveries"][0]
        assert preview["recipient"] == numeric
        assert preview["destinationType"] == "NUMERIC"

        delivered = await instance_service.respond(
            instance_id,
            approved=True,
            comments="Send to the channel.",
            # A bare stored handle is normalized to @username.
            deliveries={"send-1": username},
            user=user,
        )
        assert delivered["instance"]["finalStatus"] == "DELIVERED"
        assert len(delivery.calls) == 1
        assert delivery.calls[0]["recipient"] == destination
    finally:
        for entry in (numeric, username):
            await _remove_whitelist(db, entry)
        if path is not None and path.is_file():
            path.unlink()


@pytest.mark.anyio
async def test_gate2_requires_a_choice_when_multiple_numeric_ids_exist(
    db, checkpointer, user, audit_actions
) -> None:
    first = "-100777123461"
    second = "-100777123462"
    for entry in (first, second):
        await _remove_whitelist(db, entry)
        await _add_whitelist(db, user, entry)
    path: Path | None = None
    try:
        llm = _TelegramLlm(json.dumps({"text": "Annual leave report attached."}))
        delivery = _RecordingDelivery()
        template_service, instance_service = _stack(db, checkpointer, llm, delivery)
        template = await _approved(
            template_service, user, "Telegram multiple ids case", _telegram_steps()
        )
        started = await instance_service.start(
            template_id=template["templateId"],
            case_input={"complainant": "A. Rahman"},
            user=user,
        )
        instance_id = started["instance"]["instanceId"]
        paused = await instance_service.respond(
            instance_id, approved=True, comments=None, user=user
        )
        document_run = next(run for run in paused["stepRuns"] if run["stepId"] == "doc-1")
        path = Path(document_run["result"]["file"])

        preview = (await instance_service.detail(instance_id, user=user))[
            "pendingApproval"
        ]["deliveries"][0]
        assert preview["resolved"] is False
        assert preview["reasonCode"] == "TELEGRAM_RECIPIENT_MISSING"
        assert "Select one" in preview["error"]

        with pytest.raises(WorkflowError) as refused:
            await instance_service.respond(
                instance_id, approved=True, comments="Send it.", user=user
            )
        assert refused.value.status_code == 422
        assert refused.value.details["stepId"] == "send-1"
        assert refused.value.details["reasonCode"] == "TELEGRAM_RECIPIENT_MISSING"
        assert refused.value.details["source"] == "WHITELIST"
        assert delivery.calls == []
        actions = await audit_actions(instance_id)
        assert A.GATE2_APPROVED.value not in actions
        assert A.JOB_DELIVERED.value not in actions

        delivered = await instance_service.respond(
            instance_id,
            approved=True,
            comments="Send to the second chat.",
            deliveries={"send-1": second},
            user=user,
        )
        assert delivered["instance"]["finalStatus"] == "DELIVERED"
        assert len(delivery.calls) == 1
        assert delivery.calls[0]["recipient"] == second
    finally:
        for entry in (first, second):
            await _remove_whitelist(db, entry)
        if path is not None and path.is_file():
            path.unlink()


@pytest.mark.anyio
async def test_missing_telegram_recipient_fails_with_a_deterministic_error(
    db, checkpointer, approver, audit_actions
) -> None:
    # The approver has no personal Telegram rule; no Telegram workspace rule is
    # seeded by the shared fixtures, so there is no authorised recipient yet.
    llm = _TelegramLlm(json.dumps({"text": "Annual leave report attached."}))
    template_service, instance_service = _stack(db, checkpointer, llm)
    template = await _approved(
        template_service,
        approver,
        "Telegram missing recipient case",
        _telegram_steps(),
    )
    started = await instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A. Rahman"},
        user=approver,
    )
    instance_id = started["instance"]["instanceId"]
    await instance_service.respond(
        instance_id, approved=True, comments=None, user=approver
    )

    failed = await instance_service.respond(
        instance_id, approved=True, comments="Send it.", user=approver
    )
    assert failed["instance"]["status"] == "FAILED"
    assert failed["instance"]["failureCode"] == "TELEGRAM_RECIPIENT_MISSING"
    send_run = next(run for run in failed["stepRuns"] if run["stepId"] == "send-1")
    assert send_run["status"] == "FAILED"
    assert send_run["result"]["reason"] == "TELEGRAM_RECIPIENT_MISSING"

    actions = await audit_actions(instance_id)
    assert actions.count(A.EXECUTION_FAILED.value) == 1
    assert actions.count(A.EXECUTION_CLOSED.value) == 1
    assert A.JOB_DELIVERED.value not in actions


@pytest.mark.anyio
async def test_human_rejection_cancels_telegram_without_sending(
    db, checkpointer, user, audit_actions
) -> None:
    recipient = "-100777123458"
    await _add_whitelist(db, user, recipient)
    path: Path | None = None
    try:
        llm = _TelegramLlm(json.dumps({"text": "Annual leave report attached."}))
        delivery = _RecordingDelivery()
        template_service, instance_service = _stack(db, checkpointer, llm, delivery)
        template = await _approved(
            template_service, user, "Telegram rejected case", _telegram_steps()
        )
        started = await instance_service.start(
            template_id=template["templateId"],
            case_input={"complainant": "A. Rahman"},
            user=user,
        )
        instance_id = started["instance"]["instanceId"]
        paused = await instance_service.respond(
            instance_id, approved=True, comments=None, user=user
        )
        document_run = next(run for run in paused["stepRuns"] if run["stepId"] == "doc-1")
        path = Path(document_run["result"]["file"])
        assert delivery.calls == []

        rejected = await instance_service.respond(
            instance_id, approved=False, comments="Do not send.", user=user
        )
        assert rejected["instance"]["status"] == "REJECTED"
        assert rejected["instance"]["finalStatus"] == "REJECTED_GATE2"
        assert delivery.calls == []
        actions = await audit_actions(instance_id)
        assert A.GATE2_REJECTED.value in actions
        assert A.JOB_DELIVERED.value not in actions
    finally:
        await _remove_whitelist(db, recipient)
        if path is not None and path.is_file():
            path.unlink()


@pytest.mark.anyio
async def test_telegram_api_failure_is_reported_without_success_record(
    db, checkpointer, user, audit_actions
) -> None:
    recipient = "-100777123459"
    await _add_whitelist(db, user, recipient)
    path: Path | None = None
    try:
        llm = _TelegramLlm(json.dumps({"text": "Annual leave report attached."}))
        delivery = _RecordingDelivery(
            DeliveryError(
                "TELEGRAM_DELIVERY_FAILED",
                "Telegram did not accept the message.",
                retryable=False,
            )
        )
        template_service, instance_service = _stack(db, checkpointer, llm, delivery)
        template = await _approved(
            template_service, user, "Telegram API failure case", _telegram_steps()
        )
        started = await instance_service.start(
            template_id=template["templateId"],
            case_input={"complainant": "A. Rahman"},
            user=user,
        )
        instance_id = started["instance"]["instanceId"]
        paused = await instance_service.respond(
            instance_id, approved=True, comments=None, user=user
        )
        document_run = next(run for run in paused["stepRuns"] if run["stepId"] == "doc-1")
        path = Path(document_run["result"]["file"])
        assert delivery.calls == []

        failed = await instance_service.respond(
            instance_id, approved=True, comments="Send it.", user=user
        )
        assert failed["instance"]["status"] == "FAILED"
        assert failed["instance"]["finalStatus"] == "FAILED"
        assert failed["instance"]["failureCode"] == "TELEGRAM_DELIVERY_FAILED"
        send_run = next(
            run for run in failed["stepRuns"] if run["stepId"] == "send-1"
        )
        assert send_run["status"] == "FAILED"
        assert send_run["result"]["reason"] == "TELEGRAM_DELIVERY_FAILED"
        assert send_run["result"]["integrityVerified"] is True
        assert len(delivery.calls) == 1

        rows = await _audit_rows(db, instance_id)
        actions = [action for action, _ in rows]
        assert A.JOB_DELIVERED.value not in actions
        failure_details = next(
            details for action, details in rows if action == A.EXECUTION_FAILED.value
        )
        assert failure_details["integrity_verified"] is True
        assert failure_details["error_code"] == "TELEGRAM_DELIVERY_FAILED"
        async with db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT status, last_error FROM workflow_deliveries "
                    "WHERE instance_id = %s AND step_id = 'send-1'",
                    (instance_id,),
                )
                ledger = await cur.fetchone()
        assert ledger == ("FAILED", "TELEGRAM_DELIVERY_FAILED")
    finally:
        await _remove_whitelist(db, recipient)
        if path is not None and path.is_file():
            path.unlink()
