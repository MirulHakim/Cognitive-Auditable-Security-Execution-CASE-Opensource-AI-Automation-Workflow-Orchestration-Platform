"""Telegram Excel request flow tests (mocked Telegram network).

These tests cover the deterministic spreadsheet request path, the existing
custom XLSX compiler/storage, the outbound Telegram document plan and the
inbound clarification continuation.  Provider network calls are mocked; no
real Telegram delivery is claimed here.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from openpyxl import load_workbook

from src.ai_intent.file_reader import FileReadError, read_upload
from src.ai_intent.request_flow import start_request
from src.ai_intent.spreadsheet import (
    build_spreadsheet_draft,
    parse_spreadsheet_request,
    spreadsheet_source_attachment_names,
)
from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.ingress.dispatcher import IngressDispatcher
from src.integrations import DeliveryError
from src.integrations.telegram import send_telegram
from src.security.models import CurrentUser, Role
from src.security.whitelist import IngressGate
from src.standardization.schemas import MessageSource
from src.workflow.config import get_workflow_settings
from src.workflow.document_engine import compile_custom_document
from src.workflow.document_service import DocumentService
from src.workflow.outbound import (
    build_delivery_snapshot,
    deliver_terminal,
    resolve_plan,
)
from src.workflow.rules import validate_ai_draft, validate_business_rules
from src.workflow.schemas import CreateTemplateRequest, WorkflowStep
from src.workflow.template_service import TemplateService

pytestmark = pytest.mark.anyio

WS = str(get_workflow_settings().workspace_id)
OPERATOR_ID = "11111111-1111-4111-8111-111111111111"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _user() -> CurrentUser:
    return CurrentUser(
        user_id=OPERATOR_ID,
        role=Role.OPERATOR,
        workspace_id=WS,
        email="operator@example.com",
        display_name="Operator",
    )


def _operator() -> dict[str, Any]:
    return {
        "operator_id": OPERATOR_ID,
        "display_name": "Operator",
        "email": "operator@example.com",
        "role": "operator",
    }


def _telegram_update(text: str, *, user_id: int = 777001, update_id: int = 1) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": int(datetime.now(timezone.utc).timestamp()),
            "chat": {"id": user_id, "type": "private"},
            "from": {
                "id": user_id,
                "username": "samorynn",
                "first_name": "Sam",
            },
            "text": text,
        },
    }


# ---------------------------------------------------------------------------
# Scenario A: missing spreadsheet requirements
# ---------------------------------------------------------------------------


def test_missing_spreadsheet_content_asks_for_columns_and_data() -> None:
    parsed = parse_spreadsheet_request("Create an Excel sheet")
    assert parsed.intent is True
    assert parsed.complete is False
    assert parsed.payload is None
    assert parsed.question
    assert "columns" in parsed.question.lower()
    assert "data" in parsed.question.lower()


# ---------------------------------------------------------------------------
# Scenario B: complete request -> genuine XLSX
# ---------------------------------------------------------------------------


def test_complete_single_sheet_request_builds_grounded_payload() -> None:
    parsed = parse_spreadsheet_request(
        "Create an Excel sheet with columns Name, Age, Department and rows: "
        "Ali, 30, IT; Siti, 25, Finance"
    )
    assert parsed.intent is True
    assert parsed.complete is True
    assert parsed.payload is not None
    sheet = parsed.payload["sheets"][0]
    assert sheet["headers"] == ["Name", "Age", "Department"]
    assert sheet["rows"] == [["Ali", 30, "IT"], ["Siti", 25, "Finance"]]


def test_complete_multi_sheet_request_compiles_real_workbook(tmp_path: Path) -> None:
    parsed = parse_spreadsheet_request(
        "Create an Excel workbook with two worksheets named Sales and Expenses. "
        "Sales columns: Product, Amount; rows: Widget, 100; Gadget, 200. "
        "Expenses columns: Item, Cost; rows: Rent, 500."
    )
    assert parsed.complete is True
    assert parsed.payload is not None
    target = tmp_path / "report.xlsx"
    compiled = compile_custom_document(fmt="XLSX", payload=parsed.payload, target=target)
    assert compiled.mime_type == XLSX_MIME
    workbook = load_workbook(target)
    try:
        assert workbook.sheetnames == ["Sales", "Expenses"]
        sales = workbook["Sales"]
        assert [sales.cell(row=1, column=i).value for i in (1, 2)] == [
            "Product",
            "Amount",
        ]
        assert [sales.cell(row=2, column=i).value for i in (1, 2)] == ["Widget", 100]
        assert [sales.cell(row=3, column=i).value for i in (1, 2)] == ["Gadget", 200]
        expenses = workbook["Expenses"]
        assert [expenses.cell(row=1, column=i).value for i in (1, 2)] == [
            "Item",
            "Cost",
        ]
        assert [expenses.cell(row=2, column=i).value for i in (1, 2)] == ["Rent", 500]
    finally:
        workbook.close()


def test_spreadsheet_attachment_draft_has_intake_before_document() -> None:
    parsed = parse_spreadsheet_request("Convert the attached file to an Excel workbook")
    assert parsed.intent is True
    assert parsed.complete is False
    draft = build_spreadsheet_draft(parsed, source="TELEGRAM", from_attachment=True)
    request = CreateTemplateRequest.model_validate(draft)
    assert validate_ai_draft(request.name, request.steps, "Convert the attached file") == []
    assert validate_business_rules(request.name, request.steps) == []
    assert [step.type for step in request.steps] == [
        "trigger_telegram",
        "intake",
        "document",
        "telegram",
    ]
    intake = request.steps[1]
    assert intake.config["acceptedFileTypes"] == ["csv", "xlsx"]
    assert intake.config["spreadsheetSource"] is True
    assert request.steps[2].config["outputFormat"] == "XLSX"


def test_spreadsheet_source_attachment_detection_uses_metadata_only() -> None:
    attachments = [
        SimpleNamespace(filename="sales.csv", mime_type="text/csv"),
        SimpleNamespace(filename="notes.pdf", mime_type="application/pdf"),
        SimpleNamespace(filename="report", mime_type=XLSX_MIME),
    ]
    assert spreadsheet_source_attachment_names(attachments) == (
        "sales.csv",
        "report.xlsx",
    )


def test_read_upload_returns_structured_csv_and_xlsx_source() -> None:
    csv_reading = read_upload(
        file_name="sales.csv",
        mime_type="text/csv",
        data=b"Name,Age\nAli,30\nSiti,25\n",
        accepted=["csv", "xlsx"],
        include_spreadsheet=True,
    )
    csv_sheet = csv_reading["spreadsheet"]["sheets"][0]
    assert csv_sheet["name"] == "sales"
    assert csv_sheet["headers"] == ["Name", "Age"]
    assert csv_sheet["rows"] == [["Ali", 30], ["Siti", 25]]

    from io import BytesIO

    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Sales Data"
    sheet.append(["Product", "Amount"])
    sheet.append(["Widget", 100])
    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()
    xlsx_reading = read_upload(
        file_name="sales.xlsx",
        mime_type=XLSX_MIME,
        data=buffer.getvalue(),
        accepted=["csv", "xlsx"],
        include_spreadsheet=True,
    )
    xlsx_sheet = xlsx_reading["spreadsheet"]["sheets"][0]
    assert xlsx_sheet["name"] == "Sales Data"
    assert xlsx_sheet["headers"] == ["Product", "Amount"]
    assert xlsx_sheet["rows"] == [["Widget", 100]]

    with pytest.raises(FileReadError) as mismatch:
        read_upload(
            file_name="fake.csv",
            mime_type="text/csv",
            data=b"\x00\x01not text",
            accepted=["csv", "xlsx"],
            include_spreadsheet=True,
        )
    assert mismatch.value.code == "FILE_SIGNATURE_MISMATCH"


def test_csv_source_keeps_oversized_numbers_as_text() -> None:
    huge = "9" * 5000
    decimal_inf = "1" * 400 + ".5"
    reading = read_upload(
        file_name="numbers.csv",
        mime_type="text/csv",
        data=f"Value\n{huge}\n{decimal_inf}\n".encode("utf-8"),
        accepted=["csv", "xlsx"],
        include_spreadsheet=True,
    )
    sheet = reading["spreadsheet"]["sheets"][0]
    assert sheet["rows"] == [[huge], [decimal_inf]]


def test_spreadsheet_draft_passes_real_template_validation() -> None:
    parsed = parse_spreadsheet_request(
        "Create an Excel sheet with columns Name, Age and rows: Ali, 30; Siti, 25"
    )
    assert parsed.complete is True
    draft = build_spreadsheet_draft(parsed, source="TELEGRAM")
    request = CreateTemplateRequest.model_validate(draft)
    assert validate_ai_draft(request.name, request.steps, "Create an Excel sheet") == []
    assert validate_business_rules(request.name, request.steps) == []
    assert [step.type for step in request.steps] == [
        "trigger_telegram",
        "document",
        "telegram",
    ]
    document = request.steps[1]
    assert document.config["templateId"] == "CUSTOM_FORMAT"
    assert document.config["outputFormat"] == "XLSX"
    telegram = request.steps[2]
    assert telegram.config["telegramChatId"] == "{{sender}}"
    assert telegram.config["attachGenerated"] is True


class _Repo:
    def __init__(self) -> None:
        self.generated: dict[str, dict[str, Any]] = {}

    async def create_generated(self, **kwargs: Any) -> dict[str, Any]:
        document_id = f"doc-{len(self.generated) + 1}"
        record = {
            "id": document_id,
            "scope": kwargs["scope"],
            "name": kwargs["name"],
            "format": kwargs["fmt"],
            "mimeType": kwargs["mime_type"],
            "sizeBytes": kwargs["size_bytes"],
            "templateId": kwargs["template_id"],
            "workflowInstanceId": kwargs["workflow_instance_id"],
            "kind": "generated",
        }
        self.generated[document_id] = {
            **record,
            "workspace_id": kwargs["workspace_id"],
            "operator_id": kwargs["operator_id"],
            "storage_path": kwargs["storage_path"],
        }
        return record


class _NoLlm:
    model_name = "should-not-be-called"

    async def generate_json(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("deterministic spreadsheet payload must not call the LLM")

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        raise AssertionError("deterministic spreadsheet payload must not call the LLM")


class _SelectorLlm:
    """Only answers template selection/classification with a no-match."""

    model_name = "selector-stub"

    async def generate_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"templateId": None, "confidence": "0.10"}

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        return "stub text"


@pytest.fixture
def managed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = (tmp_path / "managed").resolve()
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: root)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: root)
    return root


async def test_custom_document_service_generates_and_stores_xlsx(managed: Path) -> None:
    parsed = parse_spreadsheet_request(
        "Create an Excel sheet named 'Monthly Report' with columns: Name, Sales, Region "
        "and data: Alice, 1000, North; Bob, 1500, South"
    )
    assert parsed.complete is True and parsed.payload is not None
    repo = _Repo()
    service = DocumentService(repo, _NoLlm())  # type: ignore[arg-type]
    document = await service.generate_custom_for_workflow(
        state={
            "instanceId": "instance-xlsx-1",
            "operatorId": OPERATOR_ID,
            "operatorRole": "OPERATOR",
            "input": {
                "subject": "Excel request",
                "message": "Create an Excel sheet",
                "source": "TELEGRAM",
                "sender": "tg:777001",
                "_xlsx_payload": parsed.payload,
            },
            "events": [],
        },
        output_format="XLSX",
        output_scope="PERSONAL",
        filename_pattern="",
        instructions=None,
        fallback_name="Excel workbook",
    )
    path = Path(document["file"])
    assert path.is_file()
    assert path.suffix == ".xlsx"
    assert document["fileName"].endswith(".xlsx")
    assert document["mimeType"] == XLSX_MIME
    assert document["documentId"] == document["id"]
    assert document["storagePath"]
    assert document["usedAi"] is False
    workbook = load_workbook(path)
    try:
        assert workbook.sheetnames == ["Monthly Report"]
        sheet = workbook["Monthly Report"]
        assert sheet.cell(row=1, column=1).value == "Monthly Report"
        assert [sheet.cell(row=2, column=i).value for i in (1, 2, 3)] == [
            "Name",
            "Sales",
            "Region",
        ]
        assert [sheet.cell(row=3, column=i).value for i in (1, 2, 3)] == [
            "Alice",
            1000,
            "North",
        ]
        assert [sheet.cell(row=4, column=i).value for i in (1, 2, 3)] == [
            "Bob",
            1500,
            "South",
        ]
    finally:
        workbook.close()


# ---------------------------------------------------------------------------
# Scenario C/D: Telegram document delivery and failure handling
# ---------------------------------------------------------------------------


class _RecordingDelivery:
    configured = True

    def __init__(self, error: DeliveryError | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error = error

    async def deliver(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error


class _Outbox:
    def __init__(self) -> None:
        self.delivered: list[tuple[str, str, int]] = []
        self.failed: list[tuple[str, str, int, str]] = []
        self.uncertain: list[tuple[str, str, int, str]] = []
        self.retryable: list[tuple[str, str, int, str]] = []

    async def prepare(self, **kwargs: Any) -> dict[str, Any]:
        return {
            "delivery_id": "delivery-1",
            "status": "PENDING",
            "attempts": 0,
            "max_attempts": 3,
        }

    async def claim(self, instance_id: str, step_id: str) -> dict[str, Any]:
        return {
            "delivery_id": "delivery-1",
            "status": "ATTEMPTING",
            "attempts": 1,
            "max_attempts": 3,
        }

    async def mark_delivered(self, instance_id: str, step_id: str, attempts: int) -> dict[str, Any]:
        self.delivered.append((instance_id, step_id, attempts))
        return {"delivery_id": "delivery-1", "status": "DELIVERED", "attempts": attempts}

    async def mark_failed(self, instance_id: str, step_id: str, attempts: int, code: str) -> dict[str, Any]:
        self.failed.append((instance_id, step_id, attempts, code))
        return {"delivery_id": "delivery-1", "status": "FAILED", "attempts": attempts}

    async def mark_uncertain(self, instance_id: str, step_id: str, attempts: int, code: str) -> None:
        self.uncertain.append((instance_id, step_id, attempts, code))

    async def mark_retryable(self, instance_id: str, step_id: str, attempts: int, code: str) -> None:
        self.retryable.append((instance_id, step_id, attempts, code))

    async def get(self, instance_id: str, step_id: str) -> dict[str, Any] | None:
        return None


async def _authorise(_reviewer: str, _channel: str, _recipient: str) -> bool:
    return True


def _telegram_step() -> dict[str, Any]:
    return {
        "id": "send-1",
        "type": "telegram",
        "config": {
            "recipientMode": "manual",
            "telegramChatId": "{{sender}}",
            "telegramMessage": "Your Excel workbook is attached.",
            "attachments": [],
            "attachGenerated": True,
        },
    }


async def test_generated_xlsx_reaches_telegram_document_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed = parse_spreadsheet_request(
        "Create an Excel sheet with columns Name, Age and rows: Ali, 30; Siti, 25"
    )
    assert parsed.payload is not None
    path = tmp_path / "workbook.xlsx"
    compile_custom_document(fmt="XLSX", payload=parsed.payload, target=path)
    monkeypatch.setattr("src.workflow.outbound.resolve_document", lambda _recorded: path)

    step = _telegram_step()
    state = {
        "instanceId": "exec-xlsx-1",
        "operatorId": OPERATOR_ID,
        "input": {"sender": "tg:777001", "source": "TELEGRAM"},
        "events": [
            {
                "stepId": "doc-1",
                "stepType": "document",
                "status": "COMPLETED",
                "result": {
                    "file": str(path),
                    "fileName": "workbook.xlsx",
                    "documentId": "11111111-1111-4111-8111-111111111111",
                },
            }
        ],
    }
    plan = resolve_plan(
        step,
        case_input=state["input"],
        ai_text="",
        prior_events=state["events"],
    )
    assert plan.recipient == "777001"
    assert plan.body == "Your Excel workbook is attached."
    assert len(plan.deliverables) == 1
    assert plan.deliverables[0][1] == "workbook.xlsx"
    assert plan.deliverables[0][2] == XLSX_MIME

    snapshot = build_delivery_snapshot(plan, instance_id=state["instanceId"], step_id="send-1")
    delivery = _RecordingDelivery()
    outbox = _Outbox()
    result = await deliver_terminal(
        step,
        state=state,
        delivery=delivery,
        outbox=outbox,
        approved_snapshot=snapshot,
        approved_by="u-approver",
        authorise_recipient=_authorise,
    )
    assert result["delivered"] is True
    assert outbox.delivered == [("exec-xlsx-1", "send-1", 1)]
    assert outbox.failed == []
    assert len(delivery.calls) == 1
    call = delivery.calls[0]
    assert call["provider"] == "telegram"
    assert call["recipient"] == "777001"
    assert call["body"] == "Your Excel workbook is attached."
    name, mime_type, data = call["attachments"][0]
    assert name == "workbook.xlsx"
    assert mime_type == XLSX_MIME
    workbook = load_workbook(path)
    try:
        assert workbook.sheetnames == ["Sheet1"]
        assert workbook["Sheet1"].cell(row=2, column=1).value == "Name"
    finally:
        workbook.close()
    assert data == path.read_bytes()


async def test_telegram_upload_failure_is_not_recorded_as_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed = parse_spreadsheet_request(
        "Create an Excel sheet with columns Name, Age and rows: Ali, 30"
    )
    assert parsed.payload is not None
    path = tmp_path / "workbook.xlsx"
    compile_custom_document(fmt="XLSX", payload=parsed.payload, target=path)
    monkeypatch.setattr("src.workflow.outbound.resolve_document", lambda _recorded: path)
    step = _telegram_step()
    state = {
        "instanceId": "exec-xlsx-fail",
        "operatorId": OPERATOR_ID,
        "input": {"sender": "tg:777001"},
        "events": [
            {
                "stepId": "doc-1",
                "stepType": "document",
                "status": "COMPLETED",
                "result": {"file": str(path), "fileName": "workbook.xlsx"},
            }
        ],
    }
    plan = resolve_plan(step, case_input=state["input"], ai_text="", prior_events=state["events"])
    snapshot = build_delivery_snapshot(plan, instance_id=state["instanceId"], step_id="send-1")
    delivery = _RecordingDelivery(
        DeliveryError("TELEGRAM_DELIVERY_FAILED", "Telegram refused the message.")
    )
    outbox = _Outbox()
    with pytest.raises(DeliveryError) as error:
        await deliver_terminal(
            step,
            state=state,
            delivery=delivery,
            outbox=outbox,
            approved_snapshot=snapshot,
            approved_by="u-approver",
            authorise_recipient=_authorise,
        )
    assert error.value.code == "TELEGRAM_DELIVERY_FAILED"
    assert outbox.delivered == []
    assert outbox.failed == [
        ("exec-xlsx-fail", "send-1", 1, "TELEGRAM_DELIVERY_FAILED")
    ]


async def test_missing_generated_file_fails_before_telegram_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.workflow.outbound.resolve_document", lambda _recorded: None)
    step = _telegram_step()
    state = {
        "instanceId": "exec-missing",
        "operatorId": OPERATOR_ID,
        "input": {"sender": "tg:777001"},
        "events": [
            {
                "stepId": "doc-1",
                "stepType": "document",
                "status": "COMPLETED",
                "result": {"file": "/missing/generated.xlsx", "fileName": "generated.xlsx"},
            }
        ],
    }
    with pytest.raises(DeliveryError) as error:
        resolve_plan(step, case_input=state["input"], ai_text="", prior_events=state["events"])
    assert error.value.code == "DELIVERABLE_UNAVAILABLE"


async def test_invalid_workbook_fails_before_telegram_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "fake.xlsx"
    path.write_bytes(b"not an Excel workbook")
    monkeypatch.setattr("src.workflow.outbound.resolve_document", lambda _recorded: path)
    step = _telegram_step()
    state = {
        "instanceId": "exec-invalid",
        "operatorId": OPERATOR_ID,
        "input": {"sender": "tg:777001"},
        "events": [
            {
                "stepId": "doc-1",
                "stepType": "document",
                "status": "COMPLETED",
                "result": {"file": str(path), "fileName": "fake.xlsx"},
            }
        ],
    }
    plan = resolve_plan(step, case_input=state["input"], ai_text="", prior_events=state["events"])
    with pytest.raises(DeliveryError) as error:
        build_delivery_snapshot(plan, instance_id=state["instanceId"], step_id="send-1")
    assert error.value.code == "DELIVERABLE_INVALID"


async def test_send_telegram_uses_send_document_with_xlsx_mime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posts: list[tuple[str, dict[str, Any]]] = []

    class _Response:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"ok": True}

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

        async def post(self, url: str, **kwargs: Any) -> _Response:
            posts.append((url, kwargs))
            return _Response()

    monkeypatch.setattr("src.integrations.telegram.httpx.AsyncClient", _Client)
    data = b"PK\x03\x04fake-xlsx-bytes"
    await send_telegram(
        secret="123:token",
        chat_id="777001",
        text="Your Excel workbook is attached.",
        attachments=[("workbook.xlsx", XLSX_MIME, data)],
    )
    assert len(posts) == 1
    url, kwargs = posts[0]
    assert url.endswith("/sendDocument")
    assert kwargs["data"] == {
        "chat_id": "777001",
        "caption": "Your Excel workbook is attached.",
    }
    assert kwargs["files"]["document"] == ("workbook.xlsx", data, XLSX_MIME)


# ---------------------------------------------------------------------------
# Scenario E: Telegram trigger -> clarification -> workflow start
# ---------------------------------------------------------------------------


class _WhitelistStore:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def matching_rules(self, workspace_id: str, operator_id: str, channel: str):
        return [
            row
            for row in self.rows
            if row["workspace_id"] == workspace_id and row["channel"] == channel
        ]

    async def get(self, entry_id: str, workspace_id: str):
        return None


class _FakeTemplates:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def list(self, filters: dict[str, str]) -> list[dict[str, Any]]:
        return list(self.rows)

    async def get(self, template_id: str) -> dict[str, Any] | None:
        return None


class _FakeInstances:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def start(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"instance": {"instanceId": kwargs.get("instance_id")}}


async def test_telegram_clarification_then_continuation_starts_xlsx_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit = AuditService(InMemoryAuditRepository())
    llm = _SelectorLlm()
    templates = TemplateService(None, _FakeTemplates(), llm, audit)  # type: ignore[arg-type]
    instances = _FakeInstances()
    captured: dict[str, Any] = {}

    async def fake_generate_ai_draft(
        self: TemplateService,
        draft: dict[str, Any],
        prompt: str,
        user: CurrentUser,
        *,
        execution_id: str | None = None,
    ) -> dict[str, Any]:
        captured["draft"] = draft
        captured["prompt"] = prompt
        return {
            "template": {
                "templateId": "tpl-xlsx-1",
                "reviewStatus": "PENDING",
                "isActive": False,
                "steps": draft["steps"],
            },
            "reason": draft.get("reason"),
        }

    monkeypatch.setattr(TemplateService, "generate_ai_draft", fake_generate_ai_draft)
    sent: list[dict[str, Any]] = []

    async def fake_send_telegram(**kwargs: Any) -> None:
        sent.append(kwargs)

    monkeypatch.setattr("src.integrations.telegram.send_telegram", fake_send_telegram)

    async def request_flow(**kwargs: Any) -> dict[str, Any]:
        return await start_request(
            templates=templates,
            instances=instances,
            request_llm=llm,  # type: ignore[arg-type]
            **kwargs,
        )

    row = {
        "id": uuid4(),
        "workspace_id": WS,
        "scope": "PERSONAL",
        "operator_id": OPERATOR_ID,
        "channel": "TELEGRAM",
        "match_type": "EXACT",
        "identifier_value": "777001",
        "identifier_hash": "a" * 64,
        "label": None,
        "created_by": OPERATOR_ID,
        "created_at": datetime.now(timezone.utc),
    }
    dispatcher = IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(_WhitelistStore([row]), audit=audit, workspace_id=WS),
        templates=lambda _operator: _empty_templates(),
        start_workflow=lambda **kwargs: None,
        start_request=request_flow,
        audit=audit,
    )

    first = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_telegram_update("Create an Excel sheet", update_id=1),
        operator=_operator(),
        templates=[],
        telegram_token="123:token",
    )
    assert first.reason == "CLARIFICATION"
    assert first.triggered == []
    assert first.replied is True
    assert first.clarification and "columns" in first.clarification.lower()
    assert sent and sent[0]["chat_id"] == "777001"
    assert "columns" in sent[0]["text"].lower()
    assert instances.calls == []

    second = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_telegram_update(
            "Columns: Name, Age. Rows: Ali, 30; Siti, 25",
            update_id=2,
        ),
        operator=_operator(),
        templates=[],
        telegram_token="123:token",
    )
    assert second.reason is None
    assert second.triggered == ["tpl-xlsx-1"]
    assert len(instances.calls) == 1
    call = instances.calls[0]
    assert call["template_id"] == "tpl-xlsx-1"
    assert call["run_once"] is True
    assert call["source"] == "TELEGRAM"
    assert call["case_input"]["sender"] == "tg:777001"
    assert call["case_input"]["telegram_chat_id"] == "777001"
    payload = call["case_input"]["_xlsx_payload"]
    assert payload["sheets"][0]["headers"] == ["Name", "Age"]
    assert payload["sheets"][0]["rows"] == [["Ali", 30], ["Siti", 25]]
    assert captured["draft"]["steps"][1]["config"]["outputFormat"] == "XLSX"
    assert captured["draft"]["steps"][2]["config"]["telegramChatId"] == "{{sender}}"
    # Only the clarification was sent; starting the run did not send a message.
    assert len(sent) == 1


async def _empty_templates() -> list[dict[str, Any]]:
    return []


async def test_document_request_bypasses_chat_only_telegram_trigger() -> None:
    audit = AuditService(InMemoryAuditRepository())
    requested: list[dict[str, Any]] = []
    started: list[dict[str, Any]] = []

    async def request_flow(**kwargs: Any) -> dict[str, Any]:
        requested.append(kwargs)
        return {
            "status": "CLARIFICATION",
            "executionId": kwargs["execution_id"],
            "reason": "CLARIFICATION_REQUIRED",
            "question": "What columns and data should the spreadsheet include?",
            "format": "XLSX",
        }

    async def start_workflow(**kwargs: Any) -> dict[str, Any]:
        started.append(kwargs)
        return {"instance": {"instanceId": "unexpected"}}

    row = {
        "id": uuid4(),
        "workspace_id": WS,
        "scope": "PERSONAL",
        "operator_id": OPERATOR_ID,
        "channel": "TELEGRAM",
        "match_type": "EXACT",
        "identifier_value": "777001",
        "identifier_hash": "a" * 64,
        "label": None,
        "created_by": OPERATOR_ID,
        "created_at": datetime.now(timezone.utc),
    }
    chat_template = {
        "templateId": "tpl-chat-only",
        "template_id": "tpl-chat-only",
        "name": "Telegram chat",
        "isActive": True,
        "reviewStatus": "APPROVED",
        "steps": [
            {
                "id": "trigger-1",
                "name": "Telegram request",
                "type": "trigger_telegram",
                "config": {"senderScope": "ANY_WHITELISTED", "whitelistEntryId": ""},
            },
            {
                "id": "ai-1",
                "name": "Answer",
                "type": "llm_agent",
                "config": {"instruction": "Create the requested spreadsheet."},
            },
        ],
    }
    dispatcher = IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(_WhitelistStore([row]), audit=audit, workspace_id=WS),
        templates=lambda _operator: _empty_templates(),
        start_workflow=start_workflow,
        start_request=request_flow,
        audit=audit,
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_telegram_update("Create an Excel sheet.", update_id=7),
        operator=_operator(),
        templates=[chat_template],
    )
    assert outcome.triggered == []
    assert outcome.reason == "CLARIFICATION"
    assert started == []
    assert len(requested) == 1
    assert requested[0]["message"].body_text == "Create an Excel sheet."


async def test_telegram_document_trigger_receives_requested_format_and_payload() -> None:
    audit = AuditService(InMemoryAuditRepository())
    started: list[dict[str, Any]] = []

    async def request_flow(**kwargs: Any) -> dict[str, Any]:
        raise AssertionError("A compatible document trigger must handle the request")

    async def start_workflow(**kwargs: Any) -> dict[str, Any]:
        started.append(kwargs)
        return {"instance": {"instanceId": "run-doc-trigger"}}

    row = {
        "id": uuid4(),
        "workspace_id": WS,
        "scope": "PERSONAL",
        "operator_id": OPERATOR_ID,
        "channel": "TELEGRAM",
        "match_type": "EXACT",
        "identifier_value": "777001",
        "identifier_hash": "a" * 64,
        "label": None,
        "created_by": OPERATOR_ID,
        "created_at": datetime.now(timezone.utc),
    }
    document_template = {
        "templateId": "tpl-excel-trigger",
        "template_id": "tpl-excel-trigger",
        "name": "Excel workflow",
        "isActive": True,
        "reviewStatus": "APPROVED",
        "steps": [
            {
                "id": "trigger-1",
                "name": "Telegram request",
                "type": "trigger_telegram",
                "config": {"senderScope": "ANY_WHITELISTED", "whitelistEntryId": ""},
            },
            {
                "id": "doc-1",
                "name": "Generate Excel workbook",
                "type": "document",
                "config": {
                    "templateId": "CUSTOM_FORMAT",
                    "outputFormat": "XLSX",
                    "outputScope": "PERSONAL",
                },
            },
        ],
    }
    dispatcher = IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(_WhitelistStore([row]), audit=audit, workspace_id=WS),
        templates=lambda _operator: _empty_templates(),
        start_workflow=start_workflow,
        start_request=request_flow,
        audit=audit,
    )
    outcome = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_telegram_update(
            "Create an Excel sheet with columns Name, Age and rows: Ali, 30",
            update_id=8,
        ),
        operator=_operator(),
        templates=[document_template],
    )
    assert outcome.triggered == ["tpl-excel-trigger"]
    assert len(started) == 1
    case_input = started[0]["case_input"]
    assert case_input["_document_format"] == "XLSX"
    assert case_input["_document_payload"]["sheets"][0]["headers"] == ["Name", "Age"]
