"""End-to-end ingress and outbound wiring.

The whitelist store, vault and database are in-memory fakes so these tests need
no PostgreSQL. Audit assertions use the real AuditService +
InMemoryAuditRepository, so a missing catalogue action or PII in details fails
here. Delivery network calls are mocked at the module boundary.
"""

from __future__ import annotations

import base64
import io
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from langgraph.checkpoint.memory import MemorySaver
from starlette.datastructures import UploadFile

from src.audit.port import MemoryAuditLogger
from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.ingress.config import IngressSettings
from src.ingress.dispatcher import IngressDispatcher
from src.ingress.worker import IngressRuntime, _gmail_cycle, _telegram_cycle
from src.security.models import CurrentUser, Role
from src.security.tokens import sha256_hex
from src.security.whitelist import IngressGate, entry_matches_sender
from src.workflow.engine import WorkflowEngine
from src.workflow.instance_service import InstanceService
from src.workflow import attachments as attachments_module
from src.workflow.outbound import DeliveryError, deliver_terminal, resolve_plan
from src.workflow.routes import upload_attachment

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


def _template(
    template_id: str = "tpl-1",
    *,
    kind: str = "trigger_telegram",
    scope: str = "ANY_WHITELISTED",
    entry_id: str = "",
) -> dict[str, Any]:
    return {
        "templateId": template_id,
        "name": "Invoice workflow",
        "version": 1,
        "isActive": True,
        "steps": [
            {
                "id": "step-1",
                "name": "Start",
                "type": kind,
                "description": "",
                "config": {"senderScope": scope, "whitelistEntryId": entry_id},
            },
            {"id": "step-2", "name": "Review", "type": "review", "description": "", "config": {}},
        ],
    }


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
        audit=service,
    )
    return dispatcher, starter, service


# ---------------------------------------------------------------------------
# ANY_WHITELISTED
# ---------------------------------------------------------------------------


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
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=vault)

    result = await _run_to_delivery(engine, _terminal_state("run-telegram", "telegram"))

    event = next(e for e in result["events"] if e["stepType"] == "telegram")
    assert event["result"]["delivered"] is True
    assert event["result"]["mode"] == "live"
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


async def test_attachment_upload_uses_the_catalogue_gap_fallback(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(attachments_module, "attachments_root", lambda: tmp_path)
    user = CurrentUser(
        user_id=OPERATOR_ID,
        role=Role.OPERATOR,
        workspace_id=UUID(WS),
        email="operator@example.com",
        display_name="Operator",
    )
    caplog.set_level(logging.WARNING)
    response = await upload_attachment(
        _user=user,
        audit=MemoryAuditLogger(),
        file=UploadFile(filename="report.pdf", file=io.BytesIO(b"%PDF-1.4")),
    )
    body = json.loads(response.body)
    assert response.status_code == 201
    assert body["attachment"]["mimeType"] == "application/pdf"
    assert "ATTACHMENT_UPLOADED" in caplog.text
    # The fallback records the opaque id, type and size, never the file name.
    assert body["attachment"]["id"] in caplog.text
    assert "report.pdf" not in caplog.text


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
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], int] = {}

    async def get(self, operator_id: str, channel: str) -> int:
        return self.values.get((operator_id, channel), 0)

    async def set(self, operator_id: str, channel: str, value: int) -> None:
        self.values[(operator_id, channel)] = value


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
    async def fake_latest(*, secret: str, host: str, port: int) -> int:
        return 42

    calls: list[int] = []

    async def fake_fetch(*, secret: str, last_uid: int, host: str, port: int, limit: int):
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

    async def get(self, instance_id: str) -> dict[str, Any]:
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

    async def get(self, instance_id: str) -> dict[str, Any]:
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