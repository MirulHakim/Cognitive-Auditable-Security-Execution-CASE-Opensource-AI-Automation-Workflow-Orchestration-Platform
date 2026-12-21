"""End-to-end ingress and outbound wiring.

The whitelist store, vault and database are in-memory fakes so these tests need
no PostgreSQL. Audit assertions use the real AuditService +
InMemoryAuditRepository, so a missing catalogue action or PII in details fails
here. Delivery network calls are mocked at the module boundary.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from langgraph.checkpoint.memory import MemorySaver
from starlette.datastructures import UploadFile

from src.ai_intent.request_flow import start_request
from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.ingress.config import IngressSettings
from src.ingress.dispatcher import IngressDispatcher, sender_identities
from src.ingress.identity import instance_id_for
from src.ingress.worker import IngressRuntime, _gmail_cycle, _telegram_cycle
from src.security.models import CurrentUser, Role
from src.security.tokens import sha256_hex
from src.security.whitelist import IngressGate, entry_matches_sender
from src.workflow.engine import WorkflowEngine
from src.workflow.errors import not_found
from src.workflow.instance_service import InstanceService
from src.workflow import attachments as attachments_module
from src.workflow import inbound_attachments as inbound_staging
from src.workflow.outbound import (
    DeliveryError,
    build_delivery_snapshot,
    deliver_terminal,
    resolve_plan,
)
from src.workflow.routes import upload_attachment
from src.workflow.config import get_workflow_settings
from src.workflow.template_service import TemplateService

WS = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"
OPERATOR_ID = "11111111-1111-4111-8111-111111111111"

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------------------
# Fixtures / fakes
# ---------------------------------------------------------------------------


def _operator(operator_id: str = OPERATOR_ID) -> dict[str, Any]:
    return {
        "operator_id": operator_id,
        "display_name": "Operator",
        "email": "operator@example.com",
        "role": "operator",
    }


def _row(
    *,
    channel: str,
    match_type: str,
    value: str,
    operator_id: str = OPERATOR_ID,
    scope: str = "PERSONAL",
) -> dict[str, Any]:
    return {
        "id": uuid4(),
        "workspace_id": WS,
        "scope": scope,
        "operator_id": operator_id if scope == "PERSONAL" else None,
        "channel": channel,
        "match_type": match_type,
        "identifier_value": value,
        "identifier_hash": sha256_hex(value),
        "label": None,
        "created_by": operator_id,
        "created_at": datetime.now(timezone.utc),
    }


class FakeWhitelistStore:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = list(rows or [])

    async def matching_rules(self, workspace_id: str, operator_id: str, channel: str):
        return [
            row
            for row in self.rows
            if row["workspace_id"] == workspace_id
            and row["channel"] == channel
            and (
                row["scope"] == "WORKSPACE"
                or (row["scope"] == "PERSONAL" and row["operator_id"] == operator_id)
            )
        ]

    async def get(self, entry_id: str, workspace_id: str):
        return next(
            (
                row
                for row in self.rows
                if str(row["id"]) == str(entry_id) and row["workspace_id"] == workspace_id
            ),
            None,
        )


def _audit() -> AuditService:
    return AuditService(InMemoryAuditRepository())


def _telegram_update(user_id: int = 555, update_id: int = 100) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 7,
            "date": int(datetime.now(timezone.utc).timestamp()),
            "chat": {"id": user_id},
            "from": {"id": user_id, "username": "tester", "first_name": "Tester"},
            "text": "please run the workflow",
        },
    }


def _gmail_message(sender: str = "finance@company.com") -> dict[str, Any]:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "ops@company.com"
    message["Subject"] = "Invoice approval"
    message["Date"] = "Mon, 30 Nov 2026 09:00:00 +0000"
    message.set_content("Please approve the invoice.")
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii").rstrip("=")
    return {"id": "msg-1", "raw": raw}


def _gmail_message_with_attachment(
    sender: str = "finance@company.com", *, content: bytes = b"Attachment secret body."
) -> dict[str, Any]:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "ops@company.com"
    message["Subject"] = "Invoice approval"
    message["Date"] = "Mon, 30 Nov 2026 09:00:00 +0000"
    message.set_content("Please approve the invoice.")
    message.add_attachment(
        content, maintype="text", subtype="plain", filename="secret.txt"
    )
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii").rstrip("=")
    return {"id": "msg-with-attachment", "raw": raw}


def _telegram_document_update(user_id: int = 555, update_id: int = 101) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 8,
            "date": int(datetime.now(timezone.utc).timestamp()),
            "chat": {"id": user_id},
            "from": {"id": user_id, "username": "tester", "first_name": "Tester"},
            "caption": "Please process this file",
            "document": {
                "file_id": "file-1",
                "file_name": "secret.txt",
                "mime_type": "text/plain",
                "file_size": 5,
            },
        },
    }


def _template(
    template_id: str = "tpl-1",
    *,
    kind: str = "trigger_telegram",
    scope: str = "ANY_WHITELISTED",
    entry_id: str = "",
    expression: str | None = None,
    trigger_mode: str | None = None,
    status: str = "APPROVED",
    active: bool = True,
    name: str = "Invoice workflow",
    purpose: str | None = None,
) -> dict[str, Any]:
    trigger_config: dict[str, Any] = {
        "senderScope": scope,
        "whitelistEntryId": entry_id,
    }
    if trigger_mode is not None:
        trigger_config["triggerMode"] = trigger_mode
    steps: list[dict[str, Any]] = [
        {
            "id": "step-1",
            "name": "Start",
            "type": kind,
            "description": "",
            "config": trigger_config,
        },
        {"id": "step-2", "name": "Review", "type": "review", "description": "", "config": {}},
    ]
    if expression is not None:
        # P3.4-C: a selection condition sits right after the starter.
        steps.insert(
            1,
            {
                "id": "selection",
                "name": "Selection",
                "type": "logic_condition",
                "description": "",
                "config": {"mode": "selection", "expression": expression},
            },
        )
    result: dict[str, Any] = {
        "templateId": template_id,
        "name": name,
        "version": 1,
        "isActive": active,
        "reviewStatus": status,
        "steps": steps,
    }
    if purpose is not None:
        result["purpose"] = purpose
    return result


def _selection_flag(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    """Turn the selection feature flag on or off for one dispatcher test."""
    monkeypatch.setattr(
        "src.ingress.dispatcher.get_workflow_settings",
        lambda: SimpleNamespace(selection_conditions_enabled=enabled),
    )


class Starter:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"instanceId": f"run-{len(self.calls)}"}


def _dispatcher(
    *,
    rows: list[dict[str, Any]],
    templates: list[dict[str, Any]],
    audit: AuditService | None = None,
    start_request: Any | None = None,
    existing_workflow: Any | None = None,
    template_selector: Any | None = None,
) -> tuple[IngressDispatcher, Starter, AuditService]:
    service = audit or _audit()
    starter = Starter()

    async def provider(_operator: dict[str, Any]) -> list[dict[str, Any]]:
        return templates

    dispatcher = IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(FakeWhitelistStore(rows), audit=service, workspace_id=WS),
        templates=provider,
        start_workflow=starter,
        start_request=start_request,
        existing_workflow=existing_workflow,
        audit=service,
        template_selector=template_selector,
    )
    return dispatcher, starter, service


# ---------------------------------------------------------------------------
# ANY_WHITELISTED
# ---------------------------------------------------------------------------


async def test_missing_existing_run_lookup_is_silent_and_real_errors_warn(caplog):
    async def flow(**kwargs: Any) -> dict[str, Any]:
        return {
            "status": "STARTED",
            "executionId": kwargs["execution_id"],
            "templateId": "tpl-ai",
        }

    lookups: list[str] = []

    async def lookup(instance_id: str):
        lookups.append(instance_id)
        if len(lookups) == 1:
            raise not_found("Workflow instance not found.")
        raise RuntimeError("lookup unavailable")

    dispatcher, _, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[],
        start_request=flow,
        existing_workflow=lookup,
    )
    with caplog.at_level(logging.WARNING, logger="src.ingress.dispatcher"):
        first = await dispatcher.handle(
            channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
        )
    assert first.triggered == ["tpl-ai"]
    assert len(lookups) == 1
    assert "ingress existing instance lookup failed" not in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="src.ingress.dispatcher"):
        second = await dispatcher.handle(
            channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
        )
    assert second.triggered == ["tpl-ai"]
    assert len(lookups) == 2
    assert "ingress existing instance lookup failed" in caplog.text


async def test_telegram_any_whitelisted_sender_triggers_the_active_workflow():
    dispatcher, starter, audit = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_template()],
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.blocked is False
    assert outcome.triggered == ["tpl-1"]
    assert len(starter.calls) == 1
    assert starter.calls[0]["source"] == "TELEGRAM"
    # The exact id stays, and the friendly name is kept beside it for display.
    case_input = starter.calls[0]["case_input"]
    assert case_input["sender"] == "tg:555"
    assert case_input["sender_name"] == "Tester"
    assert case_input["sender_username"] == "@tester"


async def test_unwhitelisted_sender_is_blocked_with_an_audited_rejection():
    audit = _audit()
    events: list[dict[str, Any]] = []

    async def capture(**kwargs: Any) -> None:
        events.append(kwargs)

    audit.log_event = capture  # type: ignore[method-assign]
    dispatcher, starter, _ = _dispatcher(rows=[], templates=[_template()], audit=audit)
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(999), operator=_operator()
    )
    assert outcome.blocked is True
    assert outcome.reason == "BLOCKED_NOT_WHITELISTED"
    assert starter.calls == []
    assert "INGRESS_REJECTED_NOT_WHITELISTED" in [event["action"] for event in events]
    assert "JOB_RECEIVED" in [event["action"] for event in events]
    # No raw Telegram id in the rejection details.
    rejection = next(e for e in events if e["action"] == "INGRESS_REJECTED_NOT_WHITELISTED")
    assert rejection["details"]["identifier_hash"] == sha256_hex("999")
    assert "sender" not in rejection["details"]


async def test_gmail_any_whitelisted_sender_triggers_an_email_workflow():
    dispatcher, starter, _ = _dispatcher(
        rows=[
            _row(
                channel="GMAIL",
                match_type="EXACT",
                value="finance@company.com",
                scope="WORKSPACE",
            )
        ],
        templates=[_template(kind="trigger_email")],
    )
    outcome = await dispatcher.handle(
        channel="GMAIL", raw=_gmail_message("Finance@Company.com"), operator=_operator()
    )
    assert outcome.blocked is False
    assert outcome.triggered == ["tpl-1"]
    assert starter.calls[0]["source"] == "GMAIL"
    assert starter.calls[0]["case_input"]["subject"] == "Invoice approval"


async def test_gmail_attachment_is_staged_without_reading_its_content(tmp_path, monkeypatch):
    root = tmp_path / "inbound"
    root.mkdir()
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: root)
    content = b"Attachment secret body."

    def fail_read(**kwargs: Any) -> dict[str, Any]:
        raise AssertionError("ingress must not read attachment content before Gate 1")

    monkeypatch.setattr("src.ai_intent.file_reader.read_upload", fail_read)
    dispatcher, starter, _ = _dispatcher(
        rows=[
            _row(
                channel="GMAIL",
                match_type="EXACT",
                value="finance@company.com",
                scope="WORKSPACE",
            )
        ],
        templates=[_template(kind="trigger_email")],
    )

    outcome = await dispatcher.handle(
        channel="GMAIL",
        raw=_gmail_message_with_attachment(content=content),
        operator=_operator(),
    )

    assert outcome.triggered == ["tpl-1"]
    refs = starter.calls[0]["attachments"]
    assert len(refs) == 1
    ref = refs[0]
    assert set(ref) == {"stagingId", "fileName", "mimeType", "bytes", "fileHash"}
    assert ref["fileName"] == "secret.txt"
    assert ref["mimeType"] == "text/plain"
    assert ref["bytes"] == len(content)
    assert ref["fileHash"] == hashlib.sha256(content).hexdigest()
    assert root.joinpath(ref["stagingId"]).read_bytes() == content


async def test_telegram_document_is_downloaded_and_staged_only_after_whitelist(
    tmp_path, monkeypatch
):
    root = tmp_path / "inbound"
    root.mkdir()
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: root)
    calls: list[tuple[str, str]] = []
    content = b"hello"

    async def fake_fetch(token: str, file_id: str) -> bytes:
        calls.append((token, file_id))
        return content

    monkeypatch.setattr("src.ingress.sources.fetch_telegram_file", fake_fetch)

    blocked_dispatcher, blocked_starter, _ = _dispatcher(
        rows=[], templates=[_template()]
    )
    blocked = await blocked_dispatcher.handle(
        channel="TELEGRAM",
        raw=_telegram_document_update(999),
        operator=_operator(),
        telegram_token="123:secret-token",
    )
    assert blocked.blocked is True
    assert calls == []
    assert blocked_starter.calls == []
    assert list(root.iterdir()) == []

    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_template()],
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_telegram_document_update(555),
        operator=_operator(),
        telegram_token="123:secret-token",
    )

    assert outcome.triggered == ["tpl-1"]
    assert calls == [("123:secret-token", "file-1")]
    refs = starter.calls[0]["attachments"]
    assert len(refs) == 1
    ref = refs[0]
    assert ref["fileName"] == "secret.txt"
    assert ref["mimeType"] == "text/plain"
    assert ref["fileHash"] == hashlib.sha256(content).hexdigest()
    assert "text" not in ref
    assert root.joinpath(ref["stagingId"]).read_bytes() == content


async def test_bare_source_upload_skips_trigger_without_intake(
    tmp_path, monkeypatch
) -> None:
    root = tmp_path / "inbound"
    root.mkdir()
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: root)
    content = b"%PDF-1.4 source"

    async def fake_fetch(token: str, file_id: str) -> bytes:
        return content

    monkeypatch.setattr("src.ingress.sources.fetch_telegram_file", fake_fetch)
    raw = _telegram_document_update(555)
    raw["message"].pop("caption")
    raw["message"]["document"].update(
        {
            "file_name": "source.pdf",
            "mime_type": "application/pdf",
            "file_size": len(content),
        }
    )
    flow_calls: list[dict[str, Any]] = []
    replies: list[dict[str, Any]] = []

    async def fake_send(**kwargs: Any) -> None:
        replies.append(kwargs)

    monkeypatch.setattr("src.integrations.telegram.send_telegram", fake_send)

    async def flow(**kwargs: Any) -> dict[str, Any]:
        flow_calls.append(kwargs)
        return {
            "status": "CLARIFICATION",
            "question": "What would you like me to do with the attached file?",
        }

    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_template()],
        start_request=flow,
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM",
        raw=raw,
        operator=_operator(),
        telegram_token="123:secret-token",
    )
    assert outcome.triggered == []
    assert outcome.skipped == ["tpl-1"]
    assert outcome.reason == "CLARIFICATION"
    assert starter.calls == []
    assert len(flow_calls) == 1
    assert flow_calls[0]["attachments"][0]["fileName"] == "source.pdf"
    assert replies[0]["text"] == outcome.clarification


async def test_bare_source_upload_uses_trigger_with_intake(
    tmp_path, monkeypatch
) -> None:
    root = tmp_path / "inbound"
    root.mkdir()
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: root)

    async def fake_fetch(token: str, file_id: str) -> bytes:
        return b"%PDF-1.4 source"

    monkeypatch.setattr("src.ingress.sources.fetch_telegram_file", fake_fetch)
    raw = _telegram_document_update(555)
    raw["message"].pop("caption")
    raw["message"]["document"].update(
        {"file_name": "source.pdf", "mime_type": "application/pdf"}
    )
    template = _template()
    template["steps"].insert(
        1,
        {
            "id": "step-intake",
            "name": "Intake",
            "type": "intake",
            "description": "",
            "config": {},
        },
    )

    async def flow(**kwargs: Any) -> dict[str, Any]:
        raise AssertionError("an intake trigger workflow owns this upload")

    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[template],
        start_request=flow,
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM",
        raw=raw,
        operator=_operator(),
        telegram_token="123:secret-token",
    )
    assert outcome.triggered == ["tpl-1"]
    assert outcome.skipped == []
    assert len(starter.calls) == 1


# ---------------------------------------------------------------------------
# SPECIFIC_WHITELISTED
# ---------------------------------------------------------------------------


async def test_specific_scope_only_triggers_for_the_chosen_contact():
    entry = _row(channel="TELEGRAM", match_type="EXACT", value="555")
    other = _row(channel="TELEGRAM", match_type="EXACT", value="666")
    dispatcher, starter, _ = _dispatcher(
        rows=[entry, other],
        templates=[_template(scope="SPECIFIC_WHITELISTED", entry_id=str(entry["id"]))],
    )

    skipped = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(666), operator=_operator()
    )
    assert skipped.blocked is False
    assert skipped.triggered == []
    assert skipped.skipped == ["tpl-1"]
    assert starter.calls == []

    triggered = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert triggered.triggered == ["tpl-1"]
    assert len(starter.calls) == 1


async def test_specific_scope_never_bypasses_the_gate():
    entry = _row(channel="TELEGRAM", match_type="EXACT", value="555")
    dispatcher, starter, _ = _dispatcher(
        rows=[entry],
        templates=[_template(scope="SPECIFIC_WHITELISTED", entry_id=str(entry["id"]))],
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(999), operator=_operator()
    )
    assert outcome.blocked is True
    assert outcome.reason == "BLOCKED_NOT_WHITELISTED"
    assert starter.calls == []


async def test_specific_scope_with_an_unknown_entry_skips_without_crashing():
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_template(scope="SPECIFIC_WHITELISTED", entry_id=str(uuid4()))],
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.blocked is False
    assert outcome.triggered == []
    assert starter.calls == []


async def test_gmail_specific_scope_skips_another_whitelisted_sender():
    chosen = _row(channel="GMAIL", match_type="EXACT", value="ops@company.com")
    allowed = _row(channel="GMAIL", match_type="EXACT", value="finance@company.com")
    dispatcher, starter, _ = _dispatcher(
        rows=[chosen, allowed],
        templates=[
            _template(
                kind="trigger_email", scope="SPECIFIC_WHITELISTED", entry_id=str(chosen["id"])
            )
        ],
    )
    outcome = await dispatcher.handle(
        channel="GMAIL", raw=_gmail_message("finance@company.com"), operator=_operator()
    )
    assert outcome.blocked is False
    assert outcome.triggered == []
    assert starter.calls == []


def test_entry_matches_sender_handles_exact_and_domain():
    exact = _row(channel="GMAIL", match_type="EXACT", value="finance@company.com")
    domain = _row(channel="GMAIL", match_type="DOMAIN", value="@company.com")
    assert entry_matches_sender(exact, "GMAIL", " Finance@Company.com ") is True
    assert entry_matches_sender(domain, "GMAIL", "someone@company.com") is True
    assert entry_matches_sender(exact, "GMAIL", "other@company.com") is False


# ---------------------------------------------------------------------------
# Outbound delivery
# ---------------------------------------------------------------------------


class FakeVault:
    def __init__(self, secrets: dict[str, str | None]) -> None:
        self.secrets = secrets
        self.calls: list[tuple[str, str]] = []

    async def decrypt_secret(self, operator_id: str, provider: str) -> str | None:
        self.calls.append((operator_id, provider))
        return self.secrets.get(provider)


class FakeSmtp:
    instances: list["FakeSmtp"] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.sent: list[EmailMessage] = []
        FakeSmtp.instances.append(self)

    async def connect(self) -> None:
        return None

    async def login(self, username: str, password: str) -> None:
        self.login_pair = (username, password)

    async def send_message(self, message: EmailMessage) -> None:
        self.sent.append(message)

    async def quit(self) -> None:
        return None


class _FakeResponse:
    status_code = 200

    def json(self) -> dict[str, Any]:
        return {"ok": True, "result": {"message_id": 42}}


class _FakeAsyncClient:
    posts: list[tuple[str, dict[str, Any]]] = []

    def __init__(self, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def post(self, url: str, json: dict[str, Any]) -> _FakeResponse:
        _FakeAsyncClient.posts.append((url, json))
        return _FakeResponse()


class _StubLlm:
    model_name = "stub-model"

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        return "stub text"

    async def generate_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    async def health(self) -> dict[str, Any]:
        return {"reachable": True, "models": ["stub-model"]}


def _terminal_state(instance_id: str, step_type: str) -> dict[str, Any]:
    if step_type == "gmail":
        config = {"emailRecipient": "finance@company.com", "subject": "Result", "body": "{{subject}}"}
    else:
        config = {"telegramChatId": "-100123456", "telegramMessage": "{{subject}}"}
    return {
        "instanceId": instance_id,
        "operatorId": OPERATOR_ID,
        "templateName": "Delivery",
        "input": {"subject": "Invoice approval"},
        "steps": [
            {"id": "review-1", "name": "Review", "type": "review", "description": "", "config": {}},
            {"id": "send-1", "name": "Send", "type": step_type, "description": "", "config": config},
        ],
        "cursor": 0,
        "outcome": "RUNNING",
        "finalStatus": None,
        "failureCode": None,
        "events": [],
    }


async def _run_to_delivery(engine: WorkflowEngine, state: dict[str, Any]) -> dict[str, Any]:
    await engine.start(state)
    await engine.resume(state["instanceId"], {"approved": True, "by": "u-1", "comments": None})
    return await engine.resume(
        state["instanceId"], {"approved": True, "by": "u-1", "comments": None}
    )


async def test_gmail_step_decrypts_the_vault_and_sends_email(monkeypatch):
    FakeSmtp.instances = []
    monkeypatch.setattr("src.workflow.outbound.aiosmtplib.SMTP", FakeSmtp)
    vault = FakeVault(
        {"gmail": '{"app_password": "abcdefghijklmnop", "email": "sender@gmail.com"}'}
    )
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=vault)

    result = await _run_to_delivery(engine, _terminal_state("run-gmail", "gmail"))

    event = next(e for e in result["events"] if e["stepType"] == "gmail")
    assert result["finalStatus"] == "DELIVERED"
    assert event["result"]["delivered"] is True
    assert event["result"]["mode"] == "live"
    assert len(event["result"]["recipientHash"]) == 64
    assert vault.calls == [(OPERATOR_ID, "gmail")]
    assert FakeSmtp.instances[0].kwargs["hostname"] == "smtp.gmail.com"
    assert FakeSmtp.instances[0].sent[0]["To"] == "finance@company.com"
    assert FakeSmtp.instances[0].sent[0].get_content().strip() == "Invoice approval"


async def test_gmail_ai_mode_attaches_a_generated_deliverable(monkeypatch, tmp_path):
    FakeSmtp.instances = []
    monkeypatch.setattr("src.workflow.outbound.aiosmtplib.SMTP", FakeSmtp)
    report = tmp_path / "case-report.pdf"
    report.write_bytes(b"%PDF-1.4 deliverable")
    monkeypatch.setattr("src.workflow.outbound.resolve_document", lambda recorded: report)
    state = _terminal_state("run-ai-gmail", "gmail")
    state["steps"][-1]["config"] = {"recipientMode": "ai"}
    state["events"] = [
        {
            "stepId": "ai-1",
            "stepType": "llm_agent",
            "status": "COMPLETED",
            "result": {
                "text": '{"to": "finance@example.com", "subject": "Final", "body": "Approved."}'
            },
        },
        {
            "stepId": "document-1",
            "stepType": "document",
            "status": "COMPLETED",
            "result": {"file": "opaque-path"},
        },
    ]
    result = await deliver_terminal(
        state["steps"][-1],
        state=state,
        vault=FakeVault(
            {"gmail": '{"app_password": "abcdefghijklmnop", "email": "sender@gmail.com"}'}
        ),
    )
    assert result["delivered"] is True
    sent = FakeSmtp.instances[0].sent[0]
    assert sent["To"] == "finance@example.com"
    assert [part.get_filename() for part in sent.iter_attachments()] == [report.name]


async def test_telegram_step_decrypts_the_vault_and_calls_send_message(monkeypatch):
    _FakeAsyncClient.posts = []
    monkeypatch.setattr("src.workflow.outbound.httpx.AsyncClient", _FakeAsyncClient)
    vault = FakeVault({"telegram": "123456:abcdefghij"})
    allowed_row = _row(
        channel="TELEGRAM",
        match_type="EXACT",
        value="-100123456",
    )
    allowed_row["workspace_id"] = str(get_workflow_settings().workspace_id)
    whitelist = FakeWhitelistStore([allowed_row])
    engine = WorkflowEngine(
        checkpointer=MemorySaver(), llm=_StubLlm(), vault=vault, whitelist=whitelist
    )
    state = _terminal_state("run-telegram", "telegram")
    await engine.start(state)
    await engine.resume(
        state["instanceId"],
        {"approved": True, "by": OPERATOR_ID, "comments": None},
    )
    plan = resolve_plan(
        state["steps"][-1],
        case_input=state["input"],
        ai_text="",
        prior_events=state["events"],
    )
    snapshot = build_delivery_snapshot(
        plan, instance_id=state["instanceId"], step_id="send-1"
    )
    result = await engine.resume(
        state["instanceId"],
        {
            "approved": True,
            "by": OPERATOR_ID,
            "comments": None,
            "deliverySnapshots": {"send-1": snapshot},
        },
    )

    event = next(e for e in result["events"] if e["stepType"] == "telegram")
    assert event["result"]["delivered"] is True
    assert event["result"]["mode"] == "live"
    assert event["result"]["integrityVerified"] is True
    assert event["result"]["snapshotHash"] == snapshot["snapshotHash"]
    assert vault.calls == [(OPERATOR_ID, "telegram")]
    url, payload = _FakeAsyncClient.posts[0]
    assert url.endswith("/bot123456:abcdefghij/sendMessage")
    assert payload == {"chat_id": "-100123456", "text": "Invoice approval"}


async def test_missing_credential_fails_instead_of_reporting_a_delivery():
    engine = WorkflowEngine(
        checkpointer=MemorySaver(), llm=_StubLlm(), vault=FakeVault({"gmail": None})
    )
    result = await _run_to_delivery(engine, _terminal_state("run-missing", "gmail"))
    assert result["finalStatus"] == "FAILED"
    assert result["failureCode"] == "INTEGRATION_NOT_CONNECTED"


# ---------------------------------------------------------------------------
# Destination mode (manual vs AI) and attachments
# ---------------------------------------------------------------------------


def test_ai_recipient_mode_reads_a_fenced_json_answer():
    step = {"type": "gmail", "config": {"recipientMode": "ai"}}
    plan = resolve_plan(
        step,
        case_input={},
        ai_text=(
            "Done.\n```json\n"
            '{"to": "reviewer@example.com", "subject": "Q3", "body": "Attached."}'
            "\n```"
        ),
    )
    assert (plan.recipient, plan.subject, plan.body) == (
        "reviewer@example.com",
        "Q3",
        "Attached.",
    )
    assert plan.mode == "ai"


def test_telegram_ai_mode_accepts_a_numeric_chat_id():
    step = {"type": "telegram", "config": {"recipientMode": "ai"}}
    plan = resolve_plan(step, case_input={}, ai_text='{"chat_id": -100123456, "text": "Ready"}')
    assert plan.recipient == "-100123456"
    assert plan.body == "Ready"


def test_ai_mode_without_a_recipient_fails_instead_of_sending():
    step = {"type": "gmail", "config": {"recipientMode": "ai"}}
    with pytest.raises(DeliveryError) as exc:
        resolve_plan(step, case_input={}, ai_text="I could not find an address.")
    assert exc.value.code == "AI_RECIPIENT_MISSING"


def test_ai_mode_does_not_fall_back_to_a_stale_manual_recipient():
    step = {
        "type": "gmail",
        "config": {"recipientMode": "ai", "emailRecipient": "old@example.com"},
    }
    with pytest.raises(DeliveryError) as exc:
        resolve_plan(step, case_input={}, ai_text='{"body": "no destination"}')
    assert exc.value.code == "AI_RECIPIENT_MISSING"


def test_gate_two_preview_uses_the_same_plan_as_the_send():
    instance = {
        "input": {"case": "x"},
        "steps": [
            {"id": "ai-1", "type": "llm_agent", "config": {}},
            {"id": "send-1", "type": "gmail", "config": {"recipientMode": "ai"}},
        ],
    }
    runs = [
        {
            "stepType": "llm_agent",
            "result": {
                "text": '{"to": "ops@example.com", "subject": "S", "body": "B"}'
            },
        }
    ]
    previews = InstanceService._delivery_preview(instance, runs)
    assert previews[0]["resolved"] is True
    assert previews[0]["recipient"] == "ops@example.com"


def test_ai_plan_includes_a_prior_generated_document(tmp_path, monkeypatch):
    output = tmp_path / "generated-report.pdf"
    output.write_bytes(b"%PDF-1.4 generated")
    monkeypatch.setattr("src.workflow.outbound.resolve_document", lambda recorded: output)
    events = [
        {
            "stepType": "document",
            "status": "COMPLETED",
            "result": {"file": "opaque"},
        }
    ]
    plan = resolve_plan(
        {"type": "gmail", "config": {"recipientMode": "ai"}},
        case_input={},
        ai_text='{"to": "ops@example.com", "subject": "Ready", "body": "See attached."}',
        prior_events=events,
    )
    assert [name for _, name, _, _ in plan.deliverables] == [output.name]


def test_gate_two_preview_lists_generated_deliverables(tmp_path, monkeypatch):
    output = tmp_path / "report.docx"
    output.write_bytes(b"PK\x03\x04")
    monkeypatch.setattr("src.workflow.outbound.resolve_document", lambda recorded: output)
    instance = {
        "input": {},
        "steps": [
            {"id": "ai-1", "type": "llm_agent", "config": {}},
            {"id": "doc-1", "type": "document", "config": {}},
            {"id": "send-1", "type": "gmail", "config": {"recipientMode": "ai"}},
        ],
    }
    runs = [
        {
            "stepType": "llm_agent",
            "result": {"text": '{"to": "ops@example.com", "subject": "S", "body": "B"}'},
        },
        {
            "stepType": "document",
            "status": "COMPLETED",
            "result": {"file": "opaque-path"},
        },
    ]
    previews = InstanceService._delivery_preview(instance, runs)
    assert previews[0]["resolved"] is True
    assert previews[0]["workflowDeliverables"] == ["report.docx"]


async def test_attachment_upload_removes_the_file_when_audit_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments_module, "attachments_root", lambda: tmp_path)
    user = CurrentUser(
        user_id=OPERATOR_ID,
        role=Role.OPERATOR,
        workspace_id=UUID(WS),
        email="operator@example.com",
        display_name="Operator",
    )

    class _FailingAudit:
        async def log_event(self, **kwargs):
            raise RuntimeError("audit unavailable")

    with pytest.raises(RuntimeError):
        await upload_attachment(
            _user=user,
            audit=_FailingAudit(),
            file=UploadFile(filename="report.pdf", file=io.BytesIO(b"%PDF-1.4")),
        )
    assert list(tmp_path.iterdir()) == []


async def test_attachment_upload_is_recorded_in_the_audit_trail(tmp_path, monkeypatch):
    # ATTACHMENT_UPLOADED is now in the catalogue, so the upload is persisted
    # (and checked against its REQUIRED_DETAILS) instead of the fallback log.
    monkeypatch.setattr(attachments_module, "attachments_root", lambda: tmp_path)
    user = CurrentUser(
        user_id=OPERATOR_ID,
        role=Role.OPERATOR,
        workspace_id=UUID(WS),
        email="operator@example.com",
        display_name="Operator",
    )
    repo = InMemoryAuditRepository()
    response = await upload_attachment(
        _user=user,
        audit=AuditService(repo),
        file=UploadFile(filename="report.pdf", file=io.BytesIO(b"%PDF-1.4")),
    )
    body = json.loads(response.body)
    assert response.status_code == 201
    assert body["attachment"]["mimeType"] == "application/pdf"
    (event,) = await repo.list_events(UUID(WS))
    assert event.action == "ATTACHMENT_UPLOADED"
    assert (event.target_type, event.target_id) == ("attachment", body["attachment"]["id"])
    # Only the opaque id, type and size are recorded, never the file name.
    assert event.details == {
        "attachment_id": body["attachment"]["id"],
        "mime_type": "application/pdf",
        "size_bytes": len(b"%PDF-1.4"),
    }
    assert "report.pdf" not in json.dumps(event.details)


def test_attachments_round_trip_and_refuse_path_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments_module, "attachments_root", lambda: tmp_path)
    stored = attachments_module.save_attachment(filename="report.pdf", data=b"%PDF-1.4")
    assert stored["mimeType"] == "application/pdf"
    items = attachments_module.attachment_items([stored])
    assert attachments_module.read_attachment(items[0]) == b"%PDF-1.4"

    with pytest.raises(attachments_module.AttachmentError):
        attachments_module.attachment_items([{"id": "../escape.pdf", "name": "x.pdf"}])


# ---------------------------------------------------------------------------
# Cursor persistence
# ---------------------------------------------------------------------------


class _Cursors:
    """The CursorStore surface the worker uses, without PostgreSQL.

    The mailbox identity is accepted and ignored: these cycles predate account
    keys, and their assertions are about position only.
    """

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], int] = {}
        self.health: list[tuple[str, str, str]] = []

    async def get(self, operator_id: str, channel: str, account_key: str = "") -> int:
        return self.values.get((operator_id, channel), 0)

    async def set(
        self, operator_id: str, channel: str, value: int, account_key: str = ""
    ) -> None:
        self.values[(operator_id, channel)] = value

    async def adopt_legacy(
        self, operator_id: str, channel: str, account_key: str
    ) -> int:
        return self.values.get((operator_id, channel), 0)

    async def record_health(
        self,
        operator_id: str,
        channel: str,
        account_key: str,
        *,
        status: str,
        error_code: str | None = None,
        polled: bool = False,
    ) -> None:
        self.health.append((operator_id, channel, status))


class _Operators:
    def __init__(self, operators: list[dict[str, Any]] | None = None) -> None:
        self.operators = operators if operators is not None else [_operator()]

    async def operators_for(self, channel: str):
        return list(self.operators)


class _RecordingDispatcher:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.template_batches: list[list[dict[str, Any]]] = []

    async def handle(
        self,
        *,
        channel: str,
        raw: dict[str, Any],
        operator: dict[str, Any],
        templates: list[dict[str, Any]] | None = None,
        claim_id: str | None = None,
    ):
        self.template_batches.append(templates or [])
        self.messages.append(raw)
        return None


async def _no_templates(operator: dict[str, Any]) -> list[dict[str, Any]]:
    return []


def _runtime(dispatcher: Any, cursors: _Cursors) -> IngressRuntime:
    return IngressRuntime(
        workspace_id=WS,
        settings=IngressSettings(True, 3, 30, 20, "imap.gmail.com", 993),
        vault=FakeVault({"telegram": "123:token", "gmail": '{"email": "a@b.com", "app_password": "x"}'}),
        dispatcher=dispatcher,
        templates=_no_templates,
        cursors=cursors,
        operators=_Operators(),
    )


async def test_telegram_cycle_persists_the_next_offset(monkeypatch):
    async def fake_updates(token: str, *, offset: int, limit: int):
        return [_telegram_update(555, 10), _telegram_update(556, 11)]

    monkeypatch.setattr("src.ingress.worker.fetch_telegram_updates", fake_updates)
    dispatcher = _RecordingDispatcher()
    cursors = _Cursors()
    await _telegram_cycle(_runtime(dispatcher, cursors))
    assert len(dispatcher.messages) == 2
    assert cursors.values[(OPERATOR_ID, "TELEGRAM")] == 12


async def test_gmail_cycle_baselines_once_then_advances_by_uid(monkeypatch):
    async def fake_latest(*, secret: str, host: str, port: int, timeout: float = 30) -> int:
        return 42

    calls: list[int] = []

    async def fake_fetch(
        *, secret: str, last_uid: int, host: str, port: int, limit: int, timeout: float = 30
    ):
        calls.append(last_uid)
        return [(43, _gmail_message())]

    monkeypatch.setattr("src.ingress.worker.gmail_latest_uid", fake_latest)
    monkeypatch.setattr("src.ingress.worker.fetch_gmail_messages", fake_fetch)
    dispatcher = _RecordingDispatcher()
    cursors = _Cursors()
    runtime = _runtime(dispatcher, cursors)

    await _gmail_cycle(runtime)
    assert cursors.values[(OPERATOR_ID, "GMAIL")] == 42
    assert calls == []

    await _gmail_cycle(runtime)
    assert calls == [42]
    assert cursors.values[(OPERATOR_ID, "GMAIL")] == 43


class _RaisingVault:
    def __init__(self, failing_operator: str) -> None:
        self.failing_operator = failing_operator

    async def decrypt_secret(self, operator_id: str, provider: str) -> str:
        if operator_id == self.failing_operator:
            raise RuntimeError("vault unavailable")
        return "123:token"


class _FlakyDispatcher(_RecordingDispatcher):
    def __init__(self) -> None:
        super().__init__()
        self.attempted: list[int] = []

    async def handle(
        self,
        *,
        channel: str,
        raw: dict[str, Any],
        operator: dict[str, Any],
        templates: list[dict[str, Any]] | None = None,
        claim_id: str | None = None,
    ):
        self.attempted.append(int(raw["update_id"]))
        if int(raw["update_id"]) == 10:
            raise RuntimeError("poisoned update")
        await super().handle(
            channel=channel, raw=raw, operator=operator, templates=templates
        )


class _SlowDispatcher(_RecordingDispatcher):
    async def handle(
        self,
        *,
        channel: str,
        raw: dict[str, Any],
        operator: dict[str, Any],
        templates: list[dict[str, Any]] | None = None,
        claim_id: str | None = None,
    ):
        import asyncio

        await asyncio.sleep(0.05)
        await super().handle(
            channel=channel, raw=raw, operator=operator, templates=templates
        )


async def test_templates_are_fetched_once_per_page_and_reused(monkeypatch):
    lookups: list[dict[str, Any]] = []

    async def provider(operator: dict[str, Any]) -> list[dict[str, Any]]:
        lookups.append(operator)
        return [{"templateId": "tpl-1"}]

    async def fake_updates(token: str, *, offset: int, limit: int):
        return [
            _telegram_update(555, 1),
            _telegram_update(555, 2),
            _telegram_update(555, 3),
        ]

    monkeypatch.setattr("src.ingress.worker.fetch_telegram_updates", fake_updates)
    dispatcher = _RecordingDispatcher()
    runtime = IngressRuntime(
        workspace_id=WS,
        settings=IngressSettings(True, 3, 30, 20, "imap.gmail.com", 993),
        vault=FakeVault({"telegram": "123:token"}),
        dispatcher=dispatcher,
        templates=provider,
        cursors=_Cursors(),
        operators=_Operators(),
    )
    await _telegram_cycle(runtime)
    assert len(lookups) == 1
    assert dispatcher.template_batches == [[{"templateId": "tpl-1"}]] * 3


async def test_one_failing_operator_does_not_stop_the_other(monkeypatch):
    async def fake_updates(token: str, *, offset: int, limit: int):
        return [_telegram_update(555, 20)]

    monkeypatch.setattr("src.ingress.worker.fetch_telegram_updates", fake_updates)
    other = _operator("22222222-2222-4222-8222-222222222222")
    dispatcher = _RecordingDispatcher()
    runtime = IngressRuntime(
        workspace_id=WS,
        settings=IngressSettings(True, 3, 30, 20, "imap.gmail.com", 993),
        vault=_RaisingVault(OPERATOR_ID),
        dispatcher=dispatcher,
        templates=_no_templates,
        cursors=_Cursors(),
        operators=_Operators([_operator(OPERATOR_ID), other]),
    )
    await _telegram_cycle(runtime)
    assert len(dispatcher.messages) == 1


async def test_one_bad_message_does_not_stop_the_page(monkeypatch):
    async def fake_updates(token: str, *, offset: int, limit: int):
        return [_telegram_update(555, 10), _telegram_update(556, 11)]

    monkeypatch.setattr("src.ingress.worker.fetch_telegram_updates", fake_updates)
    dispatcher = _FlakyDispatcher()
    cursors = _Cursors()
    await _telegram_cycle(_runtime(dispatcher, cursors))
    assert dispatcher.attempted == [10, 11]
    assert len(dispatcher.messages) == 1
    assert cursors.values[(OPERATOR_ID, "TELEGRAM")] == 12


async def test_a_hung_operator_is_timed_out_without_blocking_the_cycle(monkeypatch):
    async def fake_updates(token: str, *, offset: int, limit: int):
        return [_telegram_update(555, 30)]

    monkeypatch.setattr("src.ingress.worker.fetch_telegram_updates", fake_updates)
    monkeypatch.setattr("src.ingress.worker.OPERATOR_TIMEOUT_SECONDS", 0.01)
    runtime = IngressRuntime(
        workspace_id=WS,
        settings=IngressSettings(True, 3, 30, 20, "imap.gmail.com", 993),
        vault=FakeVault({"telegram": "123:token"}),
        dispatcher=_SlowDispatcher(),
        templates=_no_templates,
        cursors=_Cursors(),
        operators=_Operators([_operator(), _operator("22222222-2222-4222-8222-222222222222")]),
    )
    import asyncio

    await asyncio.wait_for(_telegram_cycle(runtime), timeout=1)


# ---------------------------------------------------------------------------
# Duplicate-implementation guard
# ---------------------------------------------------------------------------


async def test_outbound_audit_records_a_recipient_hash_not_the_address():
    repo = InMemoryAuditRepository()
    audit = AuditService(repo)
    service = InstanceService(
        None, None, _ReconcileInstances(), None, _StubLlm(), vault=None, audit=audit
    )
    user = CurrentUser(
        user_id=OPERATOR_ID,
        role=Role.OPERATOR,
        workspace_id=UUID(WS),
        email="operator@example.com",
        display_name="Operator",
    )
    result = {
        "events": [
            {
                "stepId": "send-1",
                "stepType": "gmail",
                "status": "COMPLETED",
                "performedBy": None,
                "result": {
                    "channel": "GMAIL",
                    "delivered": True,
                    "mode": "live",
                    "recipientMode": "ai",
                    "recipientHash": "a" * 64,
                    "attachmentCount": 2,
                    "attachmentIds": ["b" * 64, "c" * 64],
                },
            }
        ],
        "finalStatus": "DELIVERED",
        "outcome": "RUNNING",
        "cursor": 2,
        "steps": [
            {
                "id": "send-1",
                "type": "gmail",
                "config": {"recipientMode": "ai"},
            }
        ],
    }
    await service._reconcile("run-audit", result, user, set())
    events = await repo.list_events(service.settings.workspace_id)
    delivered = next(e for e in events if e.action == "JOB_DELIVERED")
    assert delivered.details["recipient_hash"] == "a" * 64
    assert delivered.details["identifier_hash"] == "a" * 64
    assert delivered.details["destination_mode"] == "AI_DECIDED"
    assert delivered.details["attachment_count"] == 2
    assert delivered.details["attachment_ids"] == ["b" * 64, "c" * 64]
    assert "finance@company.com" not in str(delivered.details)
    assert "Invoice approval" not in str(delivered.details)


async def test_failed_ai_delivery_records_channel_mode_and_error():
    repo = InMemoryAuditRepository()
    audit = AuditService(repo)
    service = InstanceService(
        None, None, _ReconcileInstances(), None, _StubLlm(), vault=None, audit=audit
    )
    user = CurrentUser(
        user_id=OPERATOR_ID,
        role=Role.OPERATOR,
        workspace_id=UUID(WS),
        email="operator@example.com",
        display_name="Operator",
    )
    result = {
        "events": [
            {
                "stepId": "send-1",
                "stepType": "gmail",
                "status": "FAILED",
                "performedBy": None,
                "result": {"reason": "AI_RECIPIENT_MISSING"},
            }
        ],
        "finalStatus": "FAILED",
        "outcome": "FAILED",
        "failureCode": "AI_RECIPIENT_MISSING",
        "cursor": 2,
        "steps": [
            {
                "id": "send-1",
                "type": "gmail",
                "config": {"recipientMode": "ai"},
            }
        ],
    }
    await service._reconcile("run-failed", result, user, set())
    events = await repo.list_events(service.settings.workspace_id)
    failed = next(e for e in events if e.action == "EXECUTION_FAILED" and e.execution_id == "run-failed")
    assert failed.details["channel"] == "GMAIL"
    assert failed.details["destination_mode"] == "AI_DECIDED"
    assert failed.details["error_code"] == "AI_RECIPIENT_MISSING"
    assert "identifier_hash" not in failed.details


async def test_ingress_events_share_a_request_ref_with_the_real_audit_service():
    repo = InMemoryAuditRepository()
    service = AuditService(repo)
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_template()],
        audit=service,
    )
    await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    events = await repo.list_events(UUID(WS))
    received = next(e for e in events if e.action == "JOB_RECEIVED")
    standardized = next(e for e in events if e.action == "MESSAGE_STANDARDIZED")
    assert starter.calls[0]["source"] == "TELEGRAM"
    assert received.details["request_ref"] == standardized.details["request_ref"]
    assert len(received.details["identifier_hash"]) == 64
    assert "555" not in str(received.details)


async def test_blocked_sender_events_share_a_request_ref():
    repo = InMemoryAuditRepository()
    service = AuditService(repo)
    dispatcher, starter, _ = _dispatcher(rows=[], templates=[_template()], audit=service)
    await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(999), operator=_operator()
    )
    events = await repo.list_events(UUID(WS))
    received = next(e for e in events if e.action == "JOB_RECEIVED")
    rejected = next(e for e in events if e.action == "INGRESS_REJECTED_NOT_WHITELISTED")
    assert starter.calls == []
    assert received.details["request_ref"] == rejected.details["request_ref"]
    assert "999" not in str(rejected.details)


# ---------------------------------------------------------------------------
# Provenance link: the run carries its own JOB_RECEIVED
# ---------------------------------------------------------------------------


async def test_dispatcher_passes_the_request_ref_to_the_run():
    repo = InMemoryAuditRepository()
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_template()],
        audit=AuditService(repo),
    )
    await dispatcher.handle(channel="TELEGRAM", raw=_telegram_update(555), operator=_operator())
    events = await repo.list_events(UUID(WS))
    received = next(e for e in events if e.action == "JOB_RECEIVED")
    standardized = next(e for e in events if e.action == "MESSAGE_STANDARDIZED")
    assert starter.calls[0]["request_ref"] == received.details["request_ref"]
    # The copy the run will record is exactly the hash Standardization logged.
    assert starter.calls[0]["std_message_output_hash"] == standardized.details["output_hash"]


class _FakeDb:
    @asynccontextmanager
    async def transaction(self):
        yield None  # InMemoryAuditRepository ignores the session


class _StartTemplates:
    async def get(self, template_id: str, **_: Any) -> dict[str, Any]:
        return {
            "templateId": template_id,
            # A run stores the lineage of the template it started from.
            "lineageId": template_id,
            "name": "Invoice workflow",
            "version": 1,
            "reviewStatus": "APPROVED",
            "isActive": True,
            "templateHash": "d" * 64,
            "steps": [{"id": "step-2", "name": "Review", "type": "review", "description": "", "config": {}}],
        }


class _StartInstances:
    def __init__(self) -> None:
        self.row: dict[str, Any] = {}

    async def create(self, **kwargs: Any) -> dict[str, Any]:
        self.row = {
            "instanceId": "run-ingress",
            "templateName": kwargs["template_name"],
            "input": kwargs["input_data"],
            "steps": kwargs["steps"],
            "status": "RUNNING",
            "cursorIndex": 0,
            "currentStep": None,
        }
        return dict(self.row)

    async def update(self, instance_id: str, **kwargs: Any) -> None:
        self.row["status"] = kwargs.get("status", self.row["status"])

    async def get(self, instance_id: str, **_: Any) -> dict[str, Any]:
        # The failure path re-reads the row with session=/for_update=.
        return dict(self.row)

    async def step_runs(self, instance_id: str) -> list[dict[str, Any]]:
        return []


class _EngineThatFailsToStart:
    async def start(self, state: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("engine down")  # the run closes FAILED and is sealed right away


def _start_service(audit: AuditService) -> InstanceService:
    return InstanceService(
        _FakeDb(), _StartTemplates(), _StartInstances(), _EngineThatFailsToStart(), _StubLlm(), audit=audit
    )


def _start_user() -> CurrentUser:
    return CurrentUser(
        user_id=OPERATOR_ID,
        role=Role.OPERATOR,
        workspace_id=UUID(WS),
        email="operator@example.com",
        display_name="Operator",
    )


async def test_ingress_run_logs_its_own_job_received_and_fills_the_objective():
    repo = InMemoryAuditRepository()
    audit = AuditService(repo)
    service = _start_service(audit)
    ref = sha256_hex("update-100")
    std_hash = sha256_hex("standardized-message")

    await service.start(
        template_id="tpl-1", case_input={"subject": "x"}, user=_start_user(),
        source="TELEGRAM", request_ref=ref, std_message_output_hash=std_hash,
    )

    workspace = UUID(str(service.settings.workspace_id))
    run_events = await repo.list_execution_events(workspace, "run-ingress")
    assert run_events, "the run logged no events"
    received = [e for e in run_events if e.action == "JOB_RECEIVED"]
    assert len(received) == 1
    assert received[0].source.value == "TELEGRAM"
    assert received[0].details == {
        "channel": "TELEGRAM", "request_ref": ref, "std_message_output_hash": std_hash,
    }
    # Logged before the template choice, so it is the first event of the run.
    assert run_events[0].action == "JOB_RECEIVED"

    record = await repo.get_provenance(workspace, "run-ingress")
    assert record is not None
    assert record.objective.source.value == "TELEGRAM"
    assert record.objective.request_ref == ref
    assert record.objective.std_message_output_hash == std_hash


async def test_web_run_does_not_log_job_received():
    repo = InMemoryAuditRepository()
    service = _start_service(AuditService(repo))
    await service.start(template_id="tpl-1", case_input={}, user=_start_user())
    workspace = UUID(str(service.settings.workspace_id))
    run_events = await repo.list_execution_events(workspace, "run-ingress")
    assert run_events, "the run logged no events"
    assert "JOB_RECEIVED" not in [e.action for e in run_events]
    record = await repo.get_provenance(workspace, "run-ingress")
    assert record is not None
    assert record.objective.request_ref is None


class _ReconcileInstances:
    def __init__(self) -> None:
        self.instance = {
            "instanceId": "run-audit",
            "status": "COMPLETED",
            "currentStep": None,
            "cursorIndex": 2,
            "steps": [],
        }

    async def record_step_run(self, **kwargs: Any) -> None:
        return None

    async def update(self, instance_id: str, **kwargs: Any) -> None:
        return None

    async def get(
        self, instance_id: str, *, session: Any = None, for_update: bool = False
    ) -> dict[str, Any]:
        return dict(self.instance)

    async def step_runs(self, instance_id: str) -> list[dict[str, Any]]:
        return []


def test_no_duplicate_crypto_whitelist_or_normalizer():
    source_root = Path(__file__).resolve().parents[2] / "src"
    text = "\n".join(
        path.read_text(encoding="utf-8") for path in source_root.rglob("*.py")
    )
    assert text.count("class SecretVault") == 1
    assert text.count("async def evaluate_ingress(") == 1
    assert text.count("async def standardize_message(") == 1


def test_package_exports_the_runtime_hooks_uvicorn_imports():
    # uvicorn imports server.py, which imports these names from `src.ingress`.
    import src.ingress as ingress

    for name in (
        "build_ingress_runtime",
        "get_ingress_settings",
        "start_ingress_workers",
        "stop_ingress_workers",
    ):
        assert callable(getattr(ingress, name)), name


# ---------------------------------------------------------------------------
# AI Intent handoff: a request with no trigger template is classified
# ---------------------------------------------------------------------------


# The AI decision is audited under the workflow settings' workspace, which is
# the one the shared AuditService writes to.
AI_WS = str(get_workflow_settings().workspace_id)


class _AiLlm:
    """Stands in for the shared Ollama client (no model is called)."""

    model_name = "qwen3.5:9b"

    def __init__(self, chosen_id: str | None) -> None:
        self._chosen = chosen_id
        self.json_calls = 0

    async def generate_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.json_calls += 1
        if self._chosen is None:
            return {"templateId": None, "confidence": "0.10"}
        return {"templateId": self._chosen, "confidence": "0.91"}


class _AiTemplates:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def list(self, filters: dict[str, str]) -> list[dict[str, Any]]:
        return list(self.rows)

    async def get(self, template_id: str) -> dict[str, Any] | None:
        return next((row for row in self.rows if row["templateId"] == template_id), None)


class _AiInstances:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def start(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"instance": {"instanceId": kwargs.get("instance_id")}}


def _ai_template(
    template_id: str = "tpl-ai",
    *,
    name: str = "Invoice payment approval",
    active: bool = True,
    status: str = "APPROVED",
) -> dict[str, Any]:
    return {
        "templateId": template_id,
        "name": name,
        "version": 1,
        "origin": "MANUAL",
        "isActive": active,
        "reviewStatus": status,
        "templateHash": "a" * 64,
        "steps": [
            {
                "id": "step-1",
                "name": "Review the invoice",
                "type": "review",
                "description": "Check the invoice",
                "config": {},
            }
        ],
    }


def _ai_dispatcher(
    *,
    rows: list[dict[str, Any]],
    templates: list[dict[str, Any]],
    llm: _AiLlm,
) -> tuple[IngressDispatcher, Starter, _AiInstances, InMemoryAuditRepository]:
    """The real `start_request` over the real `TemplateService` (no DB needed)."""
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    instances = _AiInstances()
    template_service = TemplateService(
        None, _AiTemplates(templates), llm, service  # type: ignore[arg-type]
    )
    starter = Starter()

    async def provider(_operator: dict[str, Any]) -> list[dict[str, Any]]:
        return templates

    async def request_flow(**kwargs: Any) -> dict[str, Any]:
        return await start_request(
            templates=template_service, instances=instances, **kwargs  # type: ignore[arg-type]
        )

    dispatcher = IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(FakeWhitelistStore(rows), audit=service, workspace_id=WS),
        templates=provider,
        start_workflow=starter,
        start_request=request_flow,
        audit=service,
    )
    return dispatcher, starter, instances, repository


class _WatchingSelector:
    """Wraps the real TemplateService matcher and records what it receives."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.seen: list[dict[str, Any]] = []
        self.selected: list[dict[str, Any]] = []
        self.no_matches: list[dict[str, Any]] = []

    async def match_candidates(
        self,
        request_text: str,
        templates: list[dict[str, Any]],
        *,
        selection_values: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self.seen.append(
            {
                "request_text": request_text,
                "templates": list(templates),
                "selection_values": selection_values,
            }
        )
        return await self.inner.match_candidates(
            request_text, templates, selection_values=selection_values
        )

    async def record_selected(
        self, decision: dict[str, Any], *, execution_id: str | None = None
    ) -> None:
        self.selected.append({"decision": decision, "execution_id": execution_id})
        await self.inner.record_selected(decision, execution_id=execution_id)

    async def record_no_match(
        self, decision: dict[str, Any], *, execution_id: str | None = None
    ) -> None:
        self.no_matches.append({"decision": decision, "execution_id": execution_id})
        await self.inner.record_no_match(decision, execution_id=execution_id)


def _trigger_template(
    template_id: str,
    *,
    name: str = "Invoice payment approval",
    purpose: str = "Approve supplier invoices and payment requests",
    instruction: str = "Check the invoice payment details",
    trigger_mode: str | None = None,
    status: str | None = "APPROVED",
    active: bool = True,
    expression: str | None = None,
) -> dict[str, Any]:
    config: dict[str, Any] = {"senderScope": "ANY_WHITELISTED", "whitelistEntryId": ""}
    if trigger_mode is not None:
        config["triggerMode"] = trigger_mode
    steps: list[dict[str, Any]] = [
        {
            "id": "trigger",
            "name": "Start",
            "type": "trigger_telegram",
            "description": "",
            "config": config,
        },
    ]
    if expression is not None:
        steps.append(
            {
                "id": "selection",
                "name": "Selection",
                "type": "logic_condition",
                "description": "",
                "config": {"mode": "selection", "expression": expression},
            }
        )
    steps.append(
        {
            "id": "review",
            "name": "Handle request",
            "type": "review",
            "description": instruction,
            "config": {},
        }
    )
    return {
        "templateId": template_id,
        "name": name,
        "purpose": purpose,
        "version": 1,
        "origin": "MANUAL",
        "isActive": active,
        "reviewStatus": status,
        "templateHash": "a" * 64,
        "steps": steps,
    }


def _three_telegram_workflows() -> list[dict[str, Any]]:
    return [
        _trigger_template("tpl-invoice"),
        _trigger_template(
            "tpl-leave",
            name="Staff leave application",
            purpose="Process employee leave applications",
            instruction="Review staff leave request days",
        ),
        _trigger_template(
            "tpl-maint",
            name="Building maintenance report",
            purpose="Handle building repair requests",
            instruction="Inspect building maintenance fault",
        ),
    ]


def _match_dispatcher(
    *,
    templates: list[dict[str, Any]],
    llm: Any,
    rows: list[dict[str, Any]] | None = None,
) -> tuple[IngressDispatcher, Starter, _WatchingSelector, InMemoryAuditRepository]:
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    inner = TemplateService(
        None, _AiTemplates(templates), llm, service  # type: ignore[arg-type]
    )
    selector = _WatchingSelector(inner)
    dispatcher, starter, _ = _dispatcher(
        rows=rows or [_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=templates,
        audit=service,
        template_selector=selector,
    )
    return dispatcher, starter, selector, repository


class _DownLlm:
    model_name = "qwen3.5:9b"

    def __init__(self) -> None:
        self.json_calls = 0

    async def generate_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.json_calls += 1
        from src.ai_intent.llm import LlmUnavailable

        raise LlmUnavailable("OLLAMA_UNAVAILABLE")


async def test_an_inbound_request_reaches_the_ai_intent_flow():
    llm = _AiLlm("tpl-ai")
    dispatcher, starter, instances, repository = _ai_dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_ai_template()],
        llm=llm,
    )
    # The message shares words with the template, so the model choice is
    # grounded in the request text (P3.2 F7).
    raw = _telegram_update(555)
    raw["message"]["text"] = "Please approve the invoice payment."
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )
    assert outcome.blocked is False
    assert outcome.reason is None
    assert outcome.triggered == ["tpl-ai"]
    assert starter.calls == []  # no trigger template, so no trigger start
    assert len(instances.calls) == 1
    call = instances.calls[0]
    assert call["template_id"] == "tpl-ai"
    assert call["ai_template_id"] == "tpl-ai"
    assert call["run_once"] is False
    assert call["source"] == "TELEGRAM"
    UUID(call["instance_id"])  # one execution id for the decision and the run

    events = await repository.list_events(UUID(AI_WS))
    selected = next(e for e in events if e.action == "AI_TEMPLATE_SELECTED")
    assert selected.actor_id == llm.model_name
    assert selected.actor_role == "AI"
    assert selected.source == "SYSTEM"
    assert (selected.target_type, selected.target_id) == ("template", "tpl-ai")
    assert selected.execution_id == call["instance_id"]
    assert selected.details["template_id"] == "tpl-ai"


async def test_an_ai_started_run_carries_the_ingress_request_reference():
    dispatcher, starter, instances, repository = _ai_dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_ai_template()],
        llm=_AiLlm("tpl-ai"),
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "Please approve the invoice payment."
    await dispatcher.handle(channel="TELEGRAM", raw=raw, operator=_operator())

    events = await repository.list_events(UUID(WS))
    received = next(e for e in events if e.action == "JOB_RECEIVED")
    standardized = next(e for e in events if e.action == "MESSAGE_STANDARDIZED")
    call = instances.calls[0]
    # Exactly the values the ingress and standardization events already carry:
    # the run is not given new content to hash.
    assert call["request_ref"] == received.details["request_ref"]
    assert call["std_message_output_hash"] == standardized.details["output_hash"]


async def test_ai_matching_never_selects_an_inactive_or_pending_template():
    llm = _AiLlm("tpl-pending")
    dispatcher, starter, instances, repository = _ai_dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[
            _ai_template("tpl-inactive", active=False),
            _ai_template("tpl-pending", status="PENDING"),
        ],
        llm=llm,
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert instances.calls == []
    assert starter.calls == []
    assert outcome.triggered == []
    assert outcome.reason == "NO_MATCH"

    events = await repository.list_events(UUID(AI_WS))
    assert "AI_TEMPLATE_SELECTED" not in [e.action for e in events]
    no_match = next(e for e in events if e.action == "AI_TEMPLATE_NO_MATCH")
    assert no_match.details["reason_code"] == "NO_ACTIVE_TEMPLATES"
    assert no_match.details["candidates_checked"] == 0


async def test_no_suitable_template_starts_nothing_and_records_the_no_match():
    dispatcher, starter, instances, repository = _ai_dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_ai_template("tpl-budget", name="Quarterly budget review")],
        llm=_AiLlm(None),
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert instances.calls == []
    assert starter.calls == []
    assert outcome.reason == "NO_MATCH"

    events = await repository.list_events(UUID(AI_WS))
    no_match = next(e for e in events if e.action == "AI_TEMPLATE_NO_MATCH")
    assert no_match.details["candidates_checked"] == 1
    assert no_match.details["reason_code"] == "NO_CONFIDENT_MATCH"


async def test_a_trigger_template_still_routes_and_is_never_classified():
    llm = _AiLlm("tpl-1")
    dispatcher, starter, instances, repository = _ai_dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_template()],
        llm=llm,
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.triggered == ["tpl-1"]
    assert len(starter.calls) == 1
    assert starter.calls[0]["source"] == "TELEGRAM"
    assert instances.calls == []
    assert llm.json_calls == 0  # the AI flow was never entered
    events = await repository.list_events(UUID(AI_WS))
    assert "AI_TEMPLATE_SELECTED" not in [e.action for e in events]


async def test_a_scoped_trigger_skip_never_falls_back_to_ai_matching():
    llm = _AiLlm("tpl-1")
    dispatcher, starter, instances, _repository = _ai_dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_template(scope="SPECIFIC_WHITELISTED", entry_id=str(uuid4()))],
        llm=llm,
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.skipped == ["tpl-1"]
    assert outcome.triggered == []
    assert starter.calls == []
    assert instances.calls == []
    assert llm.json_calls == 0  # a denied trigger is not bypassed by content


# ---------------------------------------------------------------------------
# P3.4-C: trigger-first selection enforcement
# ---------------------------------------------------------------------------


async def test_trigger_without_a_selection_condition_still_starts(monkeypatch):
    _selection_flag(monkeypatch, True)
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_template()],
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.triggered == ["tpl-1"]
    assert len(starter.calls) == 1


async def test_a_true_selection_condition_starts_the_workflow(monkeypatch):
    _selection_flag(monkeypatch, True)
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_template(expression="source == 'TELEGRAM'")],
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.triggered == ["tpl-1"]
    assert len(starter.calls) == 1


async def test_a_false_selection_condition_does_not_start_the_workflow(monkeypatch):
    _selection_flag(monkeypatch, True)
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_template(expression="source == 'GMAIL'")],
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.triggered == []
    assert outcome.skipped == ["tpl-1"]
    assert starter.calls == []  # no instance, so no Gate 1


async def test_a_missing_required_field_does_not_start_the_workflow(monkeypatch):
    _selection_flag(monkeypatch, True)
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        # A Telegram message has no subject, so this field is missing.
        templates=[_template(expression="subject == 'Invoice'")],
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.triggered == []
    assert starter.calls == []


async def test_an_invalid_selection_condition_does_not_start_the_workflow(monkeypatch):
    _selection_flag(monkeypatch, True)
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_template(expression="source ~ 'TELEGRAM'")],
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.triggered == []
    assert starter.calls == []


async def test_only_the_passing_candidate_starts_when_one_is_declined(monkeypatch):
    _selection_flag(monkeypatch, True)
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[
            _template("tpl-no", expression="source == 'GMAIL'"),
            _template("tpl-yes", expression="source == 'TELEGRAM'"),
        ],
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.triggered == ["tpl-yes"]
    assert outcome.skipped == ["tpl-no"]
    assert [call["template_id"] for call in starter.calls] == ["tpl-yes"]


async def test_explicit_multi_trigger_starts_every_passing_candidate(monkeypatch):
    _selection_flag(monkeypatch, True)
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[
            _template("tpl-a", expression="source == 'TELEGRAM'", trigger_mode="MULTI"),
            _template("tpl-b", expression="body != ''", trigger_mode="MULTI"),
        ],
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.triggered == ["tpl-a", "tpl-b"]
    assert [call["template_id"] for call in starter.calls] == ["tpl-a", "tpl-b"]


async def test_all_candidates_declined_emits_no_selection_match(monkeypatch):
    _selection_flag(monkeypatch, True)
    audit = _audit()
    events: list[dict[str, Any]] = []

    async def capture(**kwargs: Any) -> None:
        events.append(kwargs)

    audit.log_event = capture  # type: ignore[method-assign]
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[
            _template("tpl-a", expression="subject == 'Invoice'"),
            _template("tpl-b", expression="source == 'GMAIL'"),
        ],
        audit=audit,
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.triggered == []
    assert outcome.skipped == ["tpl-a", "tpl-b"]
    assert starter.calls == []  # no instance, so no Gate 1
    no_match = next(e for e in events if e["action"] == "WORKFLOW_TRIGGER_NO_MATCH")
    assert no_match["details"]["reason_code"] == "NO_SELECTION_MATCH"
    # No message content, subject, body or expression in the event.
    written = json.dumps(no_match["details"])
    assert "Please run the workflow" not in written
    assert "Invoice" not in written
    assert "source ==" not in written


async def test_no_trigger_candidate_keeps_the_no_matching_trigger_reason(monkeypatch):
    _selection_flag(monkeypatch, True)
    audit = _audit()
    events: list[dict[str, Any]] = []

    async def capture(**kwargs: Any) -> None:
        events.append(kwargs)

    audit.log_event = capture  # type: ignore[method-assign]
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_template(kind="trigger_email")],
        audit=audit,
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.triggered == []
    assert starter.calls == []
    no_match = next(e for e in events if e["action"] == "WORKFLOW_TRIGGER_NO_MATCH")
    assert no_match["details"]["reason_code"] == "NO_MATCHING_TRIGGER"


async def test_the_flag_off_ignores_selection_conditions(monkeypatch):
    _selection_flag(monkeypatch, False)
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_template(expression="source == 'GMAIL'")],
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.triggered == ["tpl-1"]
    assert len(starter.calls) == 1


async def test_sender_scope_is_checked_before_the_selection_condition(monkeypatch):
    _selection_flag(monkeypatch, True)
    audit = _audit()
    events: list[dict[str, Any]] = []

    async def capture(**kwargs: Any) -> None:
        events.append(kwargs)

    audit.log_event = capture  # type: ignore[method-assign]
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[
            _template(
                scope="SPECIFIC_WHITELISTED",
                entry_id=str(uuid4()),
                expression="source == 'GMAIL'",
            )
        ],
        audit=audit,
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.skipped == ["tpl-1"]
    assert outcome.triggered == []
    assert starter.calls == []
    actions = [e["action"] for e in events]
    # The existing scope event keeps its meaning; it is not reused for selection.
    assert "WORKFLOW_TRIGGER_SCOPE_SKIPPED" in actions
    no_match = next(e for e in events if e["action"] == "WORKFLOW_TRIGGER_NO_MATCH")
    assert no_match["details"]["reason_code"] == "NO_MATCHING_TRIGGER"


async def test_three_telegram_workflows_start_only_the_clear_best_match():
    llm = _AiLlm("tpl-invoice")
    dispatcher, starter, selector, _ = _match_dispatcher(
        templates=_three_telegram_workflows(), llm=llm
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "Please approve the invoice payment"
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )
    assert outcome.triggered == ["tpl-invoice"]
    assert [call["template_id"] for call in starter.calls] == ["tpl-invoice"]
    assert len(selector.seen) == 1
    assert sorted(item["templateId"] for item in selector.seen[0]["templates"]) == [
        "tpl-invoice",
        "tpl-leave",
        "tpl-maint",
    ]
    assert llm.json_calls == 1
    assert starter.calls[0]["ai_template_id"] == "tpl-invoice"
    assert starter.calls[0]["ai_decision"]["confidence"]


async def test_different_purposes_start_the_relevant_workflow():
    llm = _AiLlm("tpl-leave")
    dispatcher, starter, _, _ = _match_dispatcher(
        templates=_three_telegram_workflows(), llm=llm
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "I need staff leave for three days"
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )
    assert outcome.triggered == ["tpl-leave"]
    assert [call["template_id"] for call in starter.calls] == ["tpl-leave"]


async def test_similar_candidates_are_ambiguous_and_start_nothing():
    templates = [_trigger_template("tpl-a"), _trigger_template("tpl-b")]
    llm = _AiLlm("tpl-a")
    dispatcher, starter, selector, repository = _match_dispatcher(
        templates=templates, llm=llm
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "Please approve the invoice payment"
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )
    assert outcome.triggered == []
    assert outcome.reason == "NO_MATCH"
    assert starter.calls == []
    assert selector.selected == []
    assert selector.no_matches
    assert selector.no_matches[0]["decision"]["reason"] == "AMBIGUOUS_MATCH"
    events = await repository.list_events(
        UUID(str(get_workflow_settings().workspace_id))
    )
    ai_no_match = next(e for e in events if e.action == "AI_TEMPLATE_NO_MATCH")
    assert ai_no_match.details["reason_code"] == "AMBIGUOUS_MATCH"
    assert isinstance(ai_no_match.details["candidates_checked"], int)
    routing = await repository.list_events(UUID(WS))
    no_match = next(e for e in routing if e.action == "WORKFLOW_TRIGGER_NO_MATCH")
    assert no_match.details["reason_code"] == "AMBIGUOUS_MATCH"


async def test_unrelated_message_starts_no_workflow():
    llm = _AiLlm("tpl-invoice")
    dispatcher, starter, selector, _ = _match_dispatcher(
        templates=_three_telegram_workflows(), llm=llm
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "the weather is sunny today"
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )
    assert outcome.triggered == []
    assert outcome.reason == "NO_MATCH"
    assert starter.calls == []
    assert selector.selected == []
    assert selector.no_matches


async def test_selection_disabled_still_uses_single_best_matching(monkeypatch):
    _selection_flag(monkeypatch, False)
    llm = _AiLlm("tpl-invoice")
    templates = _three_telegram_workflows()
    templates[0]["steps"].insert(
        1,
        {
            "id": "selection",
            "name": "Selection",
            "type": "logic_condition",
            "description": "",
            "config": {"mode": "selection", "expression": "source == 'GMAIL'"},
        },
    )
    dispatcher, starter, selector, _ = _match_dispatcher(
        templates=templates, llm=llm
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "Please approve the invoice payment"
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )
    assert outcome.triggered == ["tpl-invoice"]
    assert len(selector.seen) == 1
    assert len(selector.seen[0]["templates"]) == 3
    assert [call["template_id"] for call in starter.calls] == ["tpl-invoice"]


async def test_selection_enabled_excludes_declined_candidates_before_matching(monkeypatch):
    _selection_flag(monkeypatch, True)
    llm = _AiLlm("tpl-invoice")
    templates = _three_telegram_workflows()
    templates[0]["steps"].insert(
        1,
        {
            "id": "selection",
            "name": "Selection",
            "type": "logic_condition",
            "description": "",
            "config": {"mode": "selection", "expression": "source == 'GMAIL'"},
        },
    )
    dispatcher, starter, selector, _ = _match_dispatcher(
        templates=templates, llm=llm
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "Please approve the invoice payment"
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )
    assert outcome.skipped == ["tpl-invoice"]
    assert outcome.triggered == []
    assert starter.calls == []
    assert len(selector.seen) == 1
    assert sorted(item["templateId"] for item in selector.seen[0]["templates"]) == [
        "tpl-leave",
        "tpl-maint",
    ]


async def test_one_eligible_candidate_starts_without_ai_matching():
    llm = _AiLlm("tpl-invoice")
    dispatcher, starter, selector, _ = _match_dispatcher(
        templates=[_trigger_template("tpl-invoice")], llm=llm
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "Please approve the invoice payment"
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )
    assert outcome.triggered == ["tpl-invoice"]
    assert [call["template_id"] for call in starter.calls] == ["tpl-invoice"]
    assert selector.seen == []
    assert llm.json_calls == 0


async def test_ollama_unavailable_uses_the_existing_deterministic_fallback():
    llm = _DownLlm()
    dispatcher, starter, selector, _ = _match_dispatcher(
        templates=_three_telegram_workflows(), llm=llm
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "Please approve the invoice payment"
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )
    assert outcome.triggered == ["tpl-invoice"]
    assert [call["template_id"] for call in starter.calls] == ["tpl-invoice"]
    assert selector.selected
    assert llm.json_calls == 1
    assert starter.calls[0]["ai_decision"]["fallbackReason"] == "OLLAMA_UNAVAILABLE"


async def test_inactive_template_cannot_be_selected():
    llm = _AiLlm("tpl-invoice")
    templates = [
        _trigger_template("tpl-inactive", active=False),
        *_three_telegram_workflows()[0:2],
    ]
    dispatcher, starter, selector, _ = _match_dispatcher(
        templates=templates, llm=llm
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "Please approve the invoice payment"
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )
    assert outcome.skipped == ["tpl-inactive"]
    assert outcome.triggered == ["tpl-invoice"]
    assert [call["template_id"] for call in starter.calls] == ["tpl-invoice"]
    assert llm.json_calls == 1
    assert sorted(item["templateId"] for item in selector.seen[0]["templates"]) == [
        "tpl-invoice",
        "tpl-leave",
    ]


@pytest.mark.parametrize("status", ["PENDING", "REJECTED", None])
async def test_pending_or_unapproved_template_cannot_be_selected(status):
    llm = _AiLlm("tpl-invoice")
    templates = [
        _trigger_template("tpl-pending", status=status),
        *_three_telegram_workflows()[0:2],
    ]
    dispatcher, starter, selector, _ = _match_dispatcher(
        templates=templates, llm=llm
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "Please approve the invoice payment"
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )
    assert outcome.skipped == ["tpl-pending"]
    assert outcome.triggered == ["tpl-invoice"]
    assert [call["template_id"] for call in starter.calls] == ["tpl-invoice"]
    assert llm.json_calls == 1
    assert sorted(item["templateId"] for item in selector.seen[0]["templates"]) == [
        "tpl-invoice",
        "tpl-leave",
    ]


async def test_sender_scope_filters_candidates_before_matching():
    llm = _AiLlm("tpl-invoice")
    other_entry = str(uuid4())
    rows = [
        _row(channel="TELEGRAM", match_type="EXACT", value="555"),
        _row(channel="TELEGRAM", match_type="EXACT", value="999"),
    ]
    scoped = _trigger_template("tpl-scoped")
    scoped["steps"][0]["config"]["senderScope"] = "SPECIFIC_WHITELISTED"
    scoped["steps"][0]["config"]["whitelistEntryId"] = other_entry
    templates = [scoped, *_three_telegram_workflows()[0:2]]
    dispatcher, starter, selector, _ = _match_dispatcher(
        templates=templates, llm=llm, rows=rows
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "Please approve the invoice payment"
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )
    assert outcome.skipped == ["tpl-scoped"]
    assert outcome.triggered == ["tpl-invoice"]
    assert [call["template_id"] for call in starter.calls] == ["tpl-invoice"]
    assert llm.json_calls == 1
    assert sorted(item["templateId"] for item in selector.seen[0]["templates"]) == [
        "tpl-invoice",
        "tpl-leave",
    ]


async def test_explicit_multi_trigger_cannot_bypass_approval():
    templates = [
        _trigger_template("tpl-pending", trigger_mode="MULTI", status="PENDING"),
        _trigger_template("tpl-ok", trigger_mode="MULTI"),
    ]
    dispatcher, starter, selector, _ = _match_dispatcher(
        templates=templates, llm=_AiLlm(None)
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_telegram_update(555),
        operator=_operator(),
    )
    assert outcome.skipped == ["tpl-pending"]
    assert outcome.triggered == ["tpl-ok"]
    assert [call["template_id"] for call in starter.calls] == ["tpl-ok"]
    assert selector.seen == []


async def test_explicit_multi_trigger_is_still_blocked_by_scope():
    scoped = _template(
        "tpl-scoped",
        trigger_mode="MULTI",
        scope="SPECIFIC_WHITELISTED",
        entry_id=str(uuid4()),
    )
    dispatcher, starter, selector, _ = _match_dispatcher(
        templates=[scoped], llm=_AiLlm(None)
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_telegram_update(555),
        operator=_operator(),
    )
    assert outcome.skipped == ["tpl-scoped"]
    assert outcome.triggered == []
    assert starter.calls == []
    assert selector.seen == []


async def test_explicit_multi_and_single_best_workflows_combine():
    announcement = _trigger_template(
        "tpl-announce",
        name="Daily announcement",
        purpose="Broadcast a company announcement to staff",
        instruction="Send the requested announcement",
        trigger_mode="MULTI",
    )
    templates = [announcement, *_three_telegram_workflows()[0:2]]
    llm = _AiLlm("tpl-invoice")
    dispatcher, starter, selector, _ = _match_dispatcher(
        templates=templates, llm=llm
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "Please approve the invoice payment"
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )
    assert outcome.triggered == ["tpl-announce", "tpl-invoice"]
    assert [call["template_id"] for call in starter.calls] == [
        "tpl-announce",
        "tpl-invoice",
    ]
    assert llm.json_calls == 1
    assert sorted(item["templateId"] for item in selector.seen[0]["templates"]) == [
        "tpl-invoice",
        "tpl-leave",
    ]


async def test_gmail_fan_out_behaviour_is_unchanged():
    llm = _AiLlm("tpl-email-1")
    templates = [
        _template("tpl-email-1", kind="trigger_email"),
        _template("tpl-email-2", kind="trigger_email"),
    ]
    dispatcher, starter, selector, _ = _match_dispatcher(
        templates=templates,
        llm=llm,
        rows=[
            _row(
                channel="GMAIL",
                match_type="EXACT",
                value="finance@company.com",
            )
        ],
    )
    outcome = await dispatcher.handle(
        channel="GMAIL", raw=_gmail_message(), operator=_operator()
    )
    assert outcome.triggered == ["tpl-email-1", "tpl-email-2"]
    assert [call["template_id"] for call in starter.calls] == [
        "tpl-email-1",
        "tpl-email-2",
    ]
    assert selector.seen == []
    assert llm.json_calls == 0


async def test_telegram_replay_reuses_the_selected_execution():
    templates = _three_telegram_workflows()
    llm = _AiLlm("tpl-invoice")
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    inner = TemplateService(
        None, _AiTemplates(templates), llm, service  # type: ignore[arg-type]
    )
    selector = _WatchingSelector(inner)

    class _ClaimStarter:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.rows: dict[str, dict[str, Any]] = {}

        async def __call__(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(kwargs)
            instance_id = kwargs.get("instance_id") or f"run-{len(self.calls)}"
            self.rows[instance_id] = {
                "instance": {
                    "instanceId": instance_id,
                    "templateId": kwargs["template_id"],
                    "source": "TELEGRAM",
                    "input": kwargs["case_input"],
                }
            }
            return {"instance": {"instanceId": instance_id}}

    starter = _ClaimStarter()

    async def existing(instance_id: str) -> dict[str, Any]:
        if instance_id in starter.rows:
            return starter.rows[instance_id]
        raise not_found("missing run")

    async def provider(_operator: dict[str, Any]) -> list[dict[str, Any]]:
        return templates

    dispatcher = IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(FakeWhitelistStore([_row(channel="TELEGRAM", match_type="EXACT", value="555")]), audit=service, workspace_id=WS),
        templates=provider,
        start_workflow=starter,
        existing_workflow=existing,
        audit=service,
        template_selector=selector,
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "Please approve the invoice payment"
    first = await dispatcher.handle(
        channel="TELEGRAM",
        raw=raw,
        operator=_operator(),
        claim_id="claim-1",
    )
    expected = instance_id_for("claim-1", "tpl-invoice")
    assert first.triggered == ["tpl-invoice"]
    assert first.executions == [expected]
    assert llm.json_calls == 1
    assert len(starter.calls) == 1
    events = await repository.list_events(
        UUID(str(get_workflow_settings().workspace_id))
    )
    selected = next(e for e in events if e.action == "AI_TEMPLATE_SELECTED")
    assert selected.execution_id == expected

    replay = await dispatcher.handle(
        channel="TELEGRAM",
        raw=raw,
        operator=_operator(),
        claim_id="claim-1",
    )
    assert replay.triggered == ["tpl-invoice"]
    assert replay.executions == [expected]
    assert llm.json_calls == 1
    assert len(starter.calls) == 1
    assert len(selector.seen) == 1


async def test_a_template_the_engine_refuses_propagates_to_the_worker(monkeypatch):
    _selection_flag(monkeypatch, True)

    class _RefusingStarter:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def __call__(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(kwargs)
            # InstanceService.start still checks APPROVED + active.
            raise RuntimeError("only APPROVED and active templates can run")

    async def provider(_operator: dict[str, Any]) -> list[dict[str, Any]]:
        return [_template("tpl-pending")]

    service = _audit()
    refusing = _RefusingStarter()
    dispatcher = IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(
            FakeWhitelistStore(
                [_row(channel="TELEGRAM", match_type="EXACT", value="555")]
            ),
            audit=service,
            workspace_id=WS,
        ),
        templates=provider,
        start_workflow=refusing,
        audit=service,
    )
    # A genuine start failure is not a "skip": it must reach the worker so the
    # message is retried, never reported as handled with no run behind it.
    with pytest.raises(RuntimeError):
        await dispatcher.handle(
            channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
        )


async def test_a_declined_candidate_and_a_started_one_emit_no_no_match_event(monkeypatch):
    """C.4 Test A: mixed success is not reported as a no-match."""
    _selection_flag(monkeypatch, True)
    audit = _audit()
    events: list[dict[str, Any]] = []

    async def capture(**kwargs: Any) -> None:
        events.append(kwargs)

    audit.log_event = capture  # type: ignore[method-assign]
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[
            _template("tpl-no", expression="source == 'GMAIL'"),
            _template("tpl-yes", expression="source == 'TELEGRAM'"),
        ],
        audit=audit,
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.triggered == ["tpl-yes"]
    assert outcome.skipped == ["tpl-no"]
    assert [call["template_id"] for call in starter.calls] == ["tpl-yes"]
    assert "WORKFLOW_TRIGGER_NO_MATCH" not in [e["action"] for e in events]


async def test_a_declined_candidate_and_an_engine_refusal_propagate_the_failure(
    monkeypatch,
):
    """C.4 Test B: the refusal reaches the worker and is not a no-selection match."""
    _selection_flag(monkeypatch, True)

    class _RefusingStarter:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def __call__(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(kwargs)
            # InstanceService.start refuses a template that is not APPROVED + active.
            raise RuntimeError("only APPROVED and active templates can run")

    async def provider(_operator: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            _template("tpl-no", expression="source == 'GMAIL'"),
            _template("tpl-pass"),
        ]

    audit = _audit()
    events: list[dict[str, Any]] = []

    async def capture(**kwargs: Any) -> None:
        events.append(kwargs)

    audit.log_event = capture  # type: ignore[method-assign]
    refusing = _RefusingStarter()
    dispatcher = IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(
            FakeWhitelistStore(
                [_row(channel="TELEGRAM", match_type="EXACT", value="555")]
            ),
            audit=audit,
            workspace_id=WS,
        ),
        templates=provider,
        start_workflow=refusing,
        audit=audit,
    )
    with pytest.raises(RuntimeError):
        await dispatcher.handle(
            channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
        )
    # Only the candidate that passed selection reached the engine, and it failed.
    assert [call["template_id"] for call in refusing.calls] == ["tpl-pass"]
    # No instance, no Gate 1 submission and no falsely reported no-match.
    assert "GATE1_SUBMITTED" not in [e["action"] for e in events]
    assert "WORKFLOW_TRIGGER_NO_MATCH" not in [e["action"] for e in events]


async def test_all_candidates_declined_persists_no_selection_match(monkeypatch):
    """C.4 Test C + F2: multiple declines persist through the real audit service."""
    _selection_flag(monkeypatch, True)
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    dispatcher, starter, _ = _dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[
            _template("tpl-a", expression="subject == 'Invoice'"),
            _template("tpl-b", expression="source == 'GMAIL'"),
            _template("tpl-c", expression="body == 'not this message'"),
        ],
        audit=service,
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )
    assert outcome.triggered == []
    assert outcome.skipped == ["tpl-a", "tpl-b", "tpl-c"]
    assert starter.calls == []  # no instance, so no Gate 1

    # The event is written by AuditService and validated by the catalogue.
    events = await repository.list_events(UUID(WS))
    no_match = next(e for e in events if e.action == "WORKFLOW_TRIGGER_NO_MATCH")
    assert no_match.details["reason_code"] == "NO_SELECTION_MATCH"
    assert set(no_match.details) == {
        "channel",
        "identifier_hash",
        "reason_code",
        "request_ref",
    }
    assert "GATE1_SUBMITTED" not in [e.action for e in events]


async def test_an_unclear_request_is_reported_without_starting_a_run():
    dispatcher, starter, instances, repository = _ai_dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_ai_template("tpl-ai", name="Payroll expense")],
        llm=_AiLlm(None),
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "hello there"
    outcome = await dispatcher.handle(channel="TELEGRAM", raw=raw, operator=_operator())
    assert outcome.blocked is False
    assert outcome.reason == "NO_MATCH"
    assert instances.calls == []
    assert starter.calls == []
    events = await repository.list_events(UUID(AI_WS))
    assert "AI_TEMPLATE_NO_MATCH" in [e.action for e in events]
    assert "AI_TEMPLATE_SELECTED" not in [e.action for e in events]


async def test_ai_events_never_expose_the_request_text_or_a_sender():
    dispatcher, _starter, _instances, repository = _ai_dispatcher(
        rows=[_row(channel="TELEGRAM", match_type="EXACT", value="555")],
        templates=[_ai_template()],
        llm=_AiLlm("tpl-ai"),
    )
    raw = _telegram_update(555)
    raw["message"]["text"] = "Please approve the invoice payment."
    await dispatcher.handle(channel="TELEGRAM", raw=raw, operator=_operator())
    events = await repository.list_events(UUID(AI_WS))
    selected = next(e for e in events if e.action == "AI_TEMPLATE_SELECTED")
    assert set(selected.details) <= {
        "template_id",
        "template_version",
        "source_template_hash",
        "confidence",
        "intent_label",
    }
    assert "Please approve the invoice payment." not in str(selected.details)
    assert "555" not in str(selected.details)


class _FakeDatabase:
    pass


def test_build_ingress_runtime_passes_the_ai_request_flow_through():
    from src.ingress.worker import build_ingress_runtime

    async def flow(**kwargs: Any) -> dict[str, Any]:
        return {"status": "NO_MATCH"}

    runtime = build_ingress_runtime(
        database=_FakeDatabase(),  # type: ignore[arg-type]
        vault=object(),  # type: ignore[arg-type]
        audit=_audit(),
        templates=lambda _operator: [],
        start_workflow=Starter(),
        start_request=flow,
        workspace_id=WS,
        settings=IngressSettings(
            enabled=False,
            telegram_interval_seconds=3,
            gmail_interval_seconds=30,
            batch_size=20,
            imap_host="imap.gmail.com",
            imap_port=993,
        ),
    )
    assert runtime.dispatcher._request_flow is flow


# ---------------------------------------------------------------------------
# Fail-closed enforcement: no sender reaches a workflow without the gate
# ---------------------------------------------------------------------------


class _ExplodingWhitelistStore(FakeWhitelistStore):
    """A whitelist lookup that always fails, like a database outage."""

    async def matching_rules(self, workspace_id: str, operator_id: str, channel: str):
        raise RuntimeError("whitelist lookup failed")


def _gate_dispatcher(
    store: Any,
    *,
    templates: list[dict[str, Any]],
    service: AuditService,
    starter: Starter,
) -> IngressDispatcher:
    async def provider(_operator: dict[str, Any]) -> list[dict[str, Any]]:
        return templates

    return IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(store, audit=service, workspace_id=WS),
        templates=provider,
        start_workflow=starter,
        audit=service,
    )


async def test_an_unlisted_gmail_sender_is_blocked_before_any_workflow_starts():
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    starter = Starter()
    dispatcher = _gate_dispatcher(
        FakeWhitelistStore(
            [
                _row(
                    channel="GMAIL",
                    match_type="EXACT",
                    value="ops@company.com",
                    scope="WORKSPACE",
                )
            ]
        ),
        templates=[_template(kind="trigger_email")],
        service=service,
        starter=starter,
    )

    outcome = await dispatcher.handle(
        channel="GMAIL",
        raw=_gmail_message("intruder@outside.com"),
        operator=_operator(),
    )

    assert outcome.blocked is True
    assert outcome.reason == "BLOCKED_NOT_WHITELISTED"
    assert starter.calls == []

    events = await repository.list_events(UUID(WS))
    actions = [event.action for event in events]
    assert "INGRESS_REJECTED_NOT_WHITELISTED" in actions
    # The message was never standardized, so no trigger template could see it.
    assert "MESSAGE_STANDARDIZED" not in actions
    assert "WORKFLOW_TRIGGER_NO_MATCH" not in actions

    rejected = next(e for e in events if e.action == "INGRESS_REJECTED_NOT_WHITELISTED")
    assert rejected.details["channel"] == "GMAIL"
    assert rejected.details["reason_code"] == "BLOCKED_NOT_WHITELISTED"
    assert rejected.details["matched_scope"] is None
    assert rejected.details["identifier_hash"] == sha256_hex("intruder@outside.com")
    assert rejected.details["request_ref"]
    dumped = json.dumps(rejected.details)
    assert "intruder@outside.com" not in dumped
    assert "Invoice approval" not in dumped
    assert "Please approve the invoice." not in dumped


async def test_a_whitelist_lookup_error_fails_closed_without_starting_a_workflow():
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    starter = Starter()
    dispatcher = _gate_dispatcher(
        _ExplodingWhitelistStore(),
        templates=[_template()],
        service=service,
        starter=starter,
    )

    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_update(555), operator=_operator()
    )

    assert outcome.blocked is True
    assert outcome.reason == "BLOCKED_GATE_ERROR"
    assert starter.calls == []

    events = await repository.list_events(UUID(WS))
    rejected = next(e for e in events if e.action == "INGRESS_REJECTED_NOT_WHITELISTED")
    assert rejected.details["reason_code"] == "BLOCKED_GATE_ERROR"
    assert rejected.details["identifier_hash"] == sha256_hex("555")
    assert rejected.details["matched_scope"] is None
    # The lookup error text never reaches the audit trail.
    assert "whitelist lookup failed" not in json.dumps(rejected.details)
    assert "555" not in json.dumps(rejected.details)


async def test_a_message_without_a_sender_fails_closed_through_the_gate():
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    starter = Starter()
    dispatcher = _gate_dispatcher(
        FakeWhitelistStore([_row(channel="TELEGRAM", match_type="EXACT", value="555")]),
        templates=[_template()],
        service=service,
        starter=starter,
    )
    raw = _telegram_update(555)
    del raw["message"]["from"]

    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )

    assert outcome.blocked is True
    assert outcome.reason == "BLOCKED_INVALID_SENDER"
    assert starter.calls == []

    events = await repository.list_events(UUID(WS))
    rejected = next(e for e in events if e.action == "INGRESS_REJECTED_NOT_WHITELISTED")
    assert rejected.details["reason_code"] == "BLOCKED_INVALID_SENDER"
    assert rejected.details["identifier_hash"] == sha256_hex("")


# ---------------------------------------------------------------------------
# Telegram sender identity: the numeric id and the optional username
# ---------------------------------------------------------------------------

OTHER_OPERATOR = "22222222-2222-4222-8222-222222222222"
OTHER_WORKSPACE = "9c0d1e2f-1111-4111-8111-000000000000"


def _telegram_from(
    user_id: Any = 555, username: Any = None, update_id: int = 100
) -> dict[str, Any]:
    """A real-shaped Telegram update; `None` leaves the field out."""
    sender: dict[str, Any] = {"first_name": "Tester"}
    if user_id is not None:
        sender["id"] = user_id
    if username is not None:
        sender["username"] = username
    return {
        "update_id": update_id,
        "message": {
            "message_id": 7,
            "date": int(datetime.now(timezone.utc).timestamp()),
            "chat": {"id": 555},
            "from": sender,
            "text": "please run the workflow",
        },
    }


def test_extracts_the_numeric_id_first_and_then_the_username():
    # The numeric id is item 0: it is the primary identity audit hashes.
    assert sender_identities("TELEGRAM", _telegram_from(555, "Samorynn")) == (
        "555",
        "samorynn",
    )


def test_a_sender_without_a_username_keeps_the_numeric_id():
    assert sender_identities("TELEGRAM", _telegram_from(555)) == ("555",)


def test_a_username_without_a_numeric_id_is_still_readable():
    raw = _telegram_from(None, "@Samorynn")
    assert sender_identities("TELEGRAM", raw) == ("samorynn",)


def test_an_update_without_a_message_has_no_identity():
    assert sender_identities("TELEGRAM", {"update_id": 1}) == ()


def test_a_message_without_from_has_no_identity():
    raw = _telegram_from(555, "tester")
    del raw["message"]["from"]
    assert sender_identities("TELEGRAM", raw) == ()


def test_a_malformed_sender_object_is_ignored():
    raw = _telegram_from(555, "tester")
    raw["message"]["from"] = "555"
    assert sender_identities("TELEGRAM", raw) == ()
    raw["message"]["from"] = {"id": True, "username": 7}
    assert sender_identities("TELEGRAM", raw) == ()


def test_a_bare_message_still_yields_both_identities():
    raw = _telegram_from(555, "tester")["message"]
    assert sender_identities("TELEGRAM", raw) == ("555", "tester")


def test_the_bot_itself_is_never_the_sender_identity():
    raw = _telegram_from(None)
    raw["bot"] = {"id": 424242, "username": "case_bot"}
    raw["botUsername"] = "case_bot"
    raw["message"]["chat"]["username"] = "case_bot"
    # Nothing in the payload can lend the bot's or the chat's identity.
    assert sender_identities("TELEGRAM", raw) == ()


def test_a_numeric_looking_username_is_not_treated_as_an_id():
    raw = _telegram_from(555, "123456789")
    assert sender_identities("TELEGRAM", raw) == ("555",)


def test_a_group_chat_id_is_an_extra_identity_after_the_sender():
    raw = _telegram_from(555, "tester")
    raw["message"]["chat"] = {"id": -100123456, "type": "supergroup"}
    assert sender_identities("TELEGRAM", raw) == (
        "555",
        "tester",
        "-100123456",
    )


def test_a_private_chat_id_is_not_added_as_an_identity():
    raw = _telegram_from(555, "tester")
    raw["message"]["chat"] = {"id": 999, "type": "private"}
    assert sender_identities("TELEGRAM", raw) == ("555", "tester")


async def test_a_username_personal_rule_authorises_the_real_ingress_message():
    """The acceptance case: a stored @samorynn rule and a message from @samorynn."""
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    starter = Starter()
    entry = _row(channel="TELEGRAM", match_type="EXACT", value="samorynn")
    dispatcher = _gate_dispatcher(
        FakeWhitelistStore([entry]), templates=[_template()], service=service, starter=starter
    )

    outcome = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_telegram_from(777001, "@Samorynn"),
        operator=_operator(),
    )

    assert outcome.blocked is False
    assert outcome.triggered == ["tpl-1"]
    assert len(starter.calls) == 1

    events = await repository.list_events(UUID(WS))
    received = next(e for e in events if e.action == "JOB_RECEIVED")
    # Audit hashes the primary (numeric) identity only, never the username.
    assert received.details["identifier_hash"] == sha256_hex("777001")
    assert "samorynn" not in json.dumps(received.details).lower()
    assert "777001" not in json.dumps(received.details)


async def test_a_numeric_rule_still_matches_when_a_username_is_present():
    entry = _row(channel="TELEGRAM", match_type="EXACT", value="555")
    dispatcher, starter, _ = _dispatcher(rows=[entry], templates=[_template()])
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_from(555, "tester"), operator=_operator()
    )
    assert outcome.triggered == ["tpl-1"]
    assert len(starter.calls) == 1


async def test_a_numeric_rule_matches_a_sender_without_a_username():
    entry = _row(channel="TELEGRAM", match_type="EXACT", value="555")
    dispatcher, starter, _ = _dispatcher(rows=[entry], templates=[_template()])
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_from(555), operator=_operator()
    )
    assert outcome.triggered == ["tpl-1"]
    assert len(starter.calls) == 1


async def test_a_group_chat_id_rule_authorises_the_real_ingress_message():
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    entry = _row(channel="TELEGRAM", match_type="EXACT", value="-100123456")
    dispatcher, starter, _ = _dispatcher(
        rows=[entry], templates=[_template()], audit=service
    )
    raw = _telegram_from(555, "tester")
    raw["message"]["chat"] = {"id": -100123456, "type": "supergroup"}

    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator()
    )

    assert outcome.blocked is False
    assert outcome.triggered == ["tpl-1"]
    assert len(starter.calls) == 1
    events = await repository.list_events(UUID(WS))
    received = next(e for e in events if e.action == "JOB_RECEIVED")
    # The sender's numeric id stays the primary audit identity.
    assert received.details["identifier_hash"] == sha256_hex("555")


async def test_an_unrelated_id_and_username_are_both_blocked():
    rows = [
        _row(channel="TELEGRAM", match_type="EXACT", value="777"),
        _row(channel="TELEGRAM", match_type="EXACT", value="someone_else"),
    ]
    dispatcher, starter, _ = _dispatcher(rows=rows, templates=[_template()])
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_from(555, "tester"), operator=_operator()
    )
    assert outcome.blocked is True
    assert outcome.reason == "BLOCKED_NOT_WHITELISTED"
    assert starter.calls == []


async def test_another_operators_personal_rule_cannot_authorise_the_sender():
    entry = _row(
        channel="TELEGRAM", match_type="EXACT", value="tester", operator_id=OTHER_OPERATOR
    )
    dispatcher, starter, _ = _dispatcher(rows=[entry], templates=[_template()])
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_from(555, "tester"), operator=_operator()
    )
    assert outcome.blocked is True
    assert starter.calls == []


async def test_a_workspace_username_rule_authorises_an_eligible_operator():
    entry = _row(channel="TELEGRAM", match_type="EXACT", value="tester", scope="WORKSPACE")
    dispatcher, starter, _ = _dispatcher(rows=[entry], templates=[_template()])
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_from(555, "tester"), operator=_operator()
    )
    assert outcome.triggered == ["tpl-1"]
    assert len(starter.calls) == 1


async def test_a_rule_in_another_workspace_cannot_authorise_the_sender():
    entry = {
        **_row(channel="TELEGRAM", match_type="EXACT", value="tester", scope="WORKSPACE"),
        "workspace_id": OTHER_WORKSPACE,
    }
    dispatcher, starter, _ = _dispatcher(rows=[entry], templates=[_template()])
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_from(555, "tester"), operator=_operator()
    )
    assert outcome.blocked is True
    assert starter.calls == []


async def test_two_matching_rules_still_start_one_workflow():
    """The id rule and the username rule both match: one message, one run."""
    rows = [
        _row(channel="TELEGRAM", match_type="EXACT", value="555"),
        _row(channel="TELEGRAM", match_type="EXACT", value="tester"),
    ]
    dispatcher, starter, _ = _dispatcher(rows=rows, templates=[_template()])
    outcome = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_from(555, "tester"), operator=_operator()
    )
    assert outcome.triggered == ["tpl-1"]
    assert len(starter.calls) == 1


async def test_specific_scope_can_choose_the_username_entry():
    chosen = _row(channel="TELEGRAM", match_type="EXACT", value="tester")
    other = _row(channel="TELEGRAM", match_type="EXACT", value="555")
    dispatcher, starter, _ = _dispatcher(
        rows=[chosen, other],
        templates=[_template(scope="SPECIFIC_WHITELISTED", entry_id=str(chosen["id"]))],
    )

    triggered = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_from(555, "tester"), operator=_operator()
    )
    assert triggered.triggered == ["tpl-1"]
    assert len(starter.calls) == 1

    skipped = await dispatcher.handle(
        channel="TELEGRAM", raw=_telegram_from(555, "another_name"), operator=_operator()
    )
    assert skipped.blocked is False
    assert skipped.triggered == []
    assert skipped.skipped == ["tpl-1"]
    assert len(starter.calls) == 1
