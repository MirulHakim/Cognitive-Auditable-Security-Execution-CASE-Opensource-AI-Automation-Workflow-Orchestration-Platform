"""Strict user-requested output format enforcement.

These tests cover the single precedence resolver, active-request format
changes, clarification answers, source/output separation, web-form output
metadata, actual artifact validation, workflow persistence and delivery.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pymupdf
import pytest
from docx import Document
from langgraph.checkpoint.memory import MemorySaver
from openpyxl import load_workbook
from pptx import Presentation

from src.ai_intent.document_request import (
    AMBIGUOUS_FORMAT_MESSAGE,
    FORMAT_SOURCE_AI_INFERENCE,
    FORMAT_SOURCE_CLARIFICATION_ANSWER,
    FORMAT_SOURCE_CONFIRMED_REQUEST,
    FORMAT_SOURCE_CURRENT_INSTRUCTION,
    FORMAT_SOURCE_DEFAULT,
    FORMAT_SOURCE_TEMPLATE,
    SUPPORTED_FORMATS_QUESTION,
    UNSUPPORTED_FORMAT_MESSAGE,
    detect_document_format,
    input_document_format,
    parse_document_request,
    parse_format_change,
    parse_format_choice,
    resolve_requested_format,
)
from src.ai_intent.request_flow import start_request
from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.ingress.clarifications import PendingClarifications
from src.ingress.dispatcher import IngressDispatcher
from src.security.models import CurrentUser, Role
from src.security.whitelist import IngressGate
from src.standardization.schemas import MessageSource
from src.workflow.config import get_workflow_settings
from src.workflow.document_engine import (
    EXTENSION_BY_FORMAT,
    MIME_BY_FORMAT,
    DocumentError,
    compile_custom_document,
    compile_document,
    extract_template_schema,
)
from src.workflow.document_formats import validate_generated_document
from src.workflow.document_service import DocumentService
from src.workflow.engine import WorkflowEngine
from src.workflow.outbound import (
    DeliveryError,
    build_delivery_snapshot,
    deliver_terminal,
    resolve_plan,
)
from src.workflow.rules import validate_ai_draft, validate_business_rules
from src.workflow.schemas import CreateTemplateRequest
from src.workflow.steps import execute_step

pytestmark = pytest.mark.anyio

WS = str(get_workflow_settings().workspace_id)
OPERATOR_ID = "11111111-1111-4111-8111-111111111111"

REQUESTS = {
    "PDF": "Generate a PDF report containing a title, summary, sections, a table and an image.",
    "XLSX": (
        "Create an Excel workbook containing employee information, expenses "
        "and a summary in separate worksheets."
    ),
    "DOCX": (
        "Create a Word document containing a title, headings, paragraphs, "
        "a table, bullet points and an image."
    ),
    "CSV": "Generate a CSV containing employee names, departments and salaries.",
    "PPTX": (
        "Generate a PowerPoint presentation with three slides containing "
        "titles, text, a table and images."
    ),
    "HTML": (
        "Generate an HTML document with headings, paragraphs, tables, "
        "images and custom CSS styling."
    ),
    "JSON": (
        "Generate a JSON document containing customer information, orders "
        "and nested records."
    ),
}

NATURAL_FORMAT_PHRASES = {
    "PDF": "Summarise this into PDF.",
    "DOCX": "Return this as a Word document.",
    "XLSX": "Put the results into an Excel spreadsheet.",
    "CSV": "Export this as CSV.",
    "PPTX": "Turn this into a PowerPoint presentation.",
    "HTML": "Generate an HTML document.",
    "JSON": "Return the information as JSON.",
}


def _user() -> CurrentUser:
    return CurrentUser(
        user_id=OPERATOR_ID,
        role=Role.OPERATOR,
        workspace_id=WS,
        email="operator@example.com",
        display_name="Operator",
    )


def _message(
    text: str,
    *,
    attachments: list[dict[str, Any]] | None = None,
    metadata: dict[str, Any] | None = None,
) -> Any:
    return SimpleNamespace(
        source=MessageSource.TELEGRAM,
        subject="",
        body_text=text,
        attachments=list(attachments or []),
        metadata=dict(metadata or {}),
        sender=SimpleNamespace(id="777001", display_name="Sam"),
    )


def _attachment(filename: str, mime: str = "application/octet-stream") -> dict[str, Any]:
    return {"filename": filename, "mime_type": mime, "size_bytes": 100}


class _NoLlm:
    model_name = "stub"

    async def generate_json(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("The grounded document path must not call the LLM")

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        raise AssertionError("The grounded document path must not call the LLM")


class _SuggestingLlm:
    """A model that tries to suggest another format."""

    model_name = "suggesting-model"

    def __init__(self) -> None:
        self.calls = 0

    async def generate_json(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        return {
            "format": "XLSX",
            "title": "Wrong suggestion",
            "slides": [{"title": "Wrong", "items": ["Wrong"]}],
        }

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        self.calls += 1
        return "XLSX"


class _Templates:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.last_draft: dict[str, Any] | None = None

    async def select(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if self.rows:
            return {
                "matched": True,
                "templateId": self.rows[0]["templateId"],
                "reason": "Matched.",
                "confidence": "0.95",
                "explanation": "Matched.",
                "candidatesChecked": len(self.rows),
            }
        return {
            "matched": False,
            "reason": "NO_MATCH",
            "explanation": "No template.",
            "confidence": "0.00",
            "candidatesChecked": 0,
        }

    async def get(self, template_id: str) -> dict[str, Any] | None:
        return next(
            (row for row in self.rows if row["templateId"] == template_id),
            None,
        )

    async def record_selected(
        self, decision: dict[str, Any], *, execution_id: str | None = None
    ) -> None:
        return None

    async def record_no_match(
        self, decision: dict[str, Any], *, execution_id: str | None = None
    ) -> None:
        return None

    async def generate_ai_draft(
        self,
        draft: dict[str, Any],
        prompt: str,
        user: CurrentUser,
        *,
        execution_id: str | None = None,
    ) -> dict[str, Any]:
        self.last_draft = draft
        request = CreateTemplateRequest.model_validate(draft)
        assert validate_ai_draft(request.name, request.steps, prompt) == []
        assert validate_business_rules(request.name, request.steps) == []
        return {
            "template": {
                "templateId": "draft-document",
                "reviewStatus": "PENDING",
                "isActive": False,
                "steps": [step.model_dump() for step in request.steps],
            },
            "reason": draft.get("reason") or "Drafted.",
        }


class _Instances:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def start(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"instance": {"instanceId": kwargs.get("instance_id")}}


class _MapLlm:
    model_name = "map-model"

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    async def generate_json(self, *args: Any, **kwargs: Any) -> Any:
        return self.payload

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        return ""


class _Repo:
    def __init__(self) -> None:
        self.generated: dict[str, dict[str, Any]] = {}
        self.templates: dict[str, dict[str, Any]] = {}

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
            "mime_type": kwargs["mime_type"],
            "workspace_id": kwargs["workspace_id"],
            "operator_id": kwargs["operator_id"],
            "storage_path": kwargs["storage_path"],
        }
        return record

    async def template_row(self, template_id: str) -> dict[str, Any] | None:
        return self.templates.get(template_id)

    async def generated_row(self, document_id: str) -> dict[str, Any] | None:
        return self.generated.get(document_id)


@pytest.fixture
def managed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = (tmp_path / "managed").resolve()
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: root)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: root)
    return root


def _inspect_generated(fmt: str, path: Path) -> None:
    data = path.read_bytes()
    validate_generated_document(fmt, data)
    if fmt == "PDF":
        assert data.startswith(b"%PDF-")
        document = pymupdf.open(stream=data, filetype="pdf")
        try:
            assert document.page_count >= 1
        finally:
            document.close()
    elif fmt == "DOCX":
        assert Document(str(path)).paragraphs
    elif fmt == "XLSX":
        workbook = load_workbook(path)
        try:
            assert workbook.sheetnames
        finally:
            workbook.close()
    elif fmt == "CSV":
        with path.open(encoding="utf-8", newline="") as handle:
            assert list(csv.reader(handle))
    elif fmt == "PPTX":
        assert len(Presentation(str(path)).slides) >= 1
    elif fmt == "HTML":
        assert path.read_text(encoding="utf-8").lower().startswith("<!doctype html>")
    elif fmt == "JSON":
        assert isinstance(json.loads(path.read_text(encoding="utf-8")), dict)


# ---------------------------------------------------------------------------
# A. Format precedence
# ---------------------------------------------------------------------------


def test_precedence_resolver_implements_the_fixed_hierarchy() -> None:
    current_wins = resolve_requested_format(
        current_formats=["PDF"], confirmed_format="XLSX"
    )
    assert current_wins.format == "PDF"
    assert current_wins.source == FORMAT_SOURCE_CURRENT_INSTRUCTION

    changed = resolve_requested_format(
        current_formats=["DOCX"], confirmed_format="PDF"
    )
    assert changed.format == "DOCX"

    clarified = resolve_requested_format(
        clarification_answer="PDF", clarification_status="supported"
    )
    assert clarified.format == "PDF"
    assert clarified.source == FORMAT_SOURCE_CLARIFICATION_ANSWER

    confirmed = resolve_requested_format(confirmed_format="XLSX")
    assert confirmed.format == "XLSX"
    assert confirmed.source == FORMAT_SOURCE_CONFIRMED_REQUEST

    template = resolve_requested_format(template_format="PDF")
    assert template.format == "PDF"
    assert template.source == FORMAT_SOURCE_TEMPLATE

    default = resolve_requested_format(default_format="DOCX")
    assert default.format == "DOCX"
    assert default.source == FORMAT_SOURCE_DEFAULT

    inferred = resolve_requested_format(ai_format="XLSX")
    assert inferred.format == "XLSX"
    assert inferred.source == FORMAT_SOURCE_AI_INFERENCE

    explicit_beats_ai = resolve_requested_format(
        current_formats=["PDF"], ai_format="XLSX"
    )
    assert explicit_beats_ai.format == "PDF"
    assert explicit_beats_ai.source == FORMAT_SOURCE_CURRENT_INSTRUCTION


def test_precedence_resolver_handles_conflicts_and_unsupported_formats() -> None:
    ambiguous = resolve_requested_format(current_formats=["PDF", "XLSX"])
    assert ambiguous.format is None
    assert ambiguous.needs_clarification is True
    assert ambiguous.error_code == "DOCUMENT_FORMAT_AMBIGUOUS"
    assert ambiguous.question == AMBIGUOUS_FORMAT_MESSAGE

    unsupported = resolve_requested_format(unsupported=True)
    assert unsupported.format is None
    assert unsupported.unsupported is True
    assert unsupported.error_code == "UNSUPPORTED_DOCUMENT_FORMAT"
    assert unsupported.question == UNSUPPORTED_FORMAT_MESSAGE

    missing = resolve_requested_format()
    assert missing.format is None
    assert missing.needs_clarification is True
    assert missing.question == SUPPORTED_FORMATS_QUESTION

    assert parse_format_choice("ODF") == ("unsupported", None)
    assert parse_format_choice("PDF and DOCX") == ("ambiguous", None)
    parsed = parse_document_request("Create a PDF and XLSX report about expenses")
    assert parsed.error_code == "DOCUMENT_FORMAT_AMBIGUOUS"


def test_natural_language_format_phrases_select_each_generator_format() -> None:
    for fmt, phrase in NATURAL_FORMAT_PHRASES.items():
        assert detect_document_format(phrase) == fmt, phrase
        parsed = parse_document_request(phrase)
        assert parsed.intent is True, phrase
        assert parsed.format == fmt, phrase


async def test_unsupported_format_is_reported_and_never_substituted() -> None:
    for text in ("Convert into ODF.", "Generate a Markdown file about expenses."):
        parsed = parse_document_request(text)
        assert parsed.error_code == "UNSUPPORTED_DOCUMENT_FORMAT"
        result = await start_request(
            templates=_Templates(),
            instances=_Instances(),
            message=_message(text),
            user=_user(),
            request_llm=None,
        )
        assert result["status"] == "UNSUPPORTED"
        assert result["error"]["code"] == "UNSUPPORTED_DOCUMENT_FORMAT"
        assert result["message"] == UNSUPPORTED_FORMAT_MESSAGE


async def test_llm_format_suggestion_never_overrides_an_explicit_user_format() -> None:
    llm = _SuggestingLlm()
    instances = _Instances()
    result = await start_request(
        templates=_Templates(),
        instances=instances,
        message=_message(REQUESTS["PDF"]),
        user=_user(),
        request_llm=llm,
    )
    assert result["status"] == "STARTED"
    assert result["format"] == "PDF"
    assert llm.calls == 0
    run_input = instances.calls[0]["case_input"]
    assert run_input["_document_format"] == "PDF"
    payload = run_input["_document_payload"]
    assert "slides" not in payload
    assert isinstance(payload["content"], list)


# ---------------------------------------------------------------------------
# B. Format enforcement through real generators for every supported format
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", list(REQUESTS))
async def test_each_supported_format_routes_generates_validates_and_downloads(
    fmt: str, managed: Path
) -> None:
    parsed = parse_document_request(REQUESTS[fmt])
    assert parsed.complete and parsed.payload is not None

    instances = _Instances()
    result = await start_request(
        templates=_Templates(),
        instances=instances,
        message=_message(REQUESTS[fmt]),
        user=_user(),
        request_llm=_NoLlm(),
    )
    assert result["status"] == "STARTED"
    assert result["format"] == fmt

    repo = _Repo()
    service = DocumentService(repo, _NoLlm(), None)
    state = {
        "instanceId": f"strict-{fmt.lower()}",
        "operatorId": OPERATOR_ID,
        "operatorRole": "OPERATOR",
        "input": instances.calls[0]["case_input"],
        "events": [],
    }
    document = await service.generate_custom_for_workflow(
        state=state,
        output_format=fmt,
        output_scope="PERSONAL",
        filename_pattern="",
        instructions=None,
    )
    path = Path(document["file"])
    assert document["format"] == fmt
    assert document["mimeType"] == MIME_BY_FORMAT[fmt]
    assert document["fileName"].lower().endswith(f".{EXTENSION_BY_FORMAT[fmt]}")
    assert path.suffix.lower() == f".{EXTENSION_BY_FORMAT[fmt]}"
    _inspect_generated(fmt, path)

    download_path, download_name, download_mime = service.generated_download(
        repo.generated[document["id"]], _user()
    )
    assert download_path == path
    assert download_name.lower().endswith(f".{EXTENSION_BY_FORMAT[fmt]}")
    assert download_mime == MIME_BY_FORMAT[fmt]


# ---------------------------------------------------------------------------
# C. Source format / requested output format separation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source_file", "source_mime", "instruction", "expected_input", "expected_output"),
    [
        (
            "IndAss Ethics.pdf",
            "application/pdf",
            "Generate a PDF report about expenses from the attached PDF file.",
            "PDF",
            "PDF",
        ),
        (
            "IndAss Ethics.pdf",
            "application/pdf",
            "Generate a DOCX report about expenses from the attached PDF file.",
            "PDF",
            "DOCX",
        ),
        (
            "IndAss Ethics.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "Generate a PDF report about expenses from the attached DOCX file.",
            "DOCX",
            "PDF",
        ),
        (
            "IndAss Ethics.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "Create an Excel workbook containing employee information and expenses "
            "in separate worksheets based on the attached DOCX file.",
            "DOCX",
            "XLSX",
        ),
        (
            "IndAss Ethics.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "Generate a PDF report about expenses from the attached XLSX file.",
            "XLSX",
            "PDF",
        ),
        (
            "IndAss Ethics.pdf",
            "application/pdf",
            "Create an Excel workbook with columns Name, Age and rows: Ali, 30 "
            "from the attached PDF file.",
            "PDF",
            "XLSX",
        ),
    ],
)
async def test_uploaded_source_format_never_overrides_requested_output_format(
    source_file: str,
    source_mime: str,
    instruction: str,
    expected_input: str,
    expected_output: str,
    managed: Path,
) -> None:
    attachments = [_attachment(source_file, source_mime)]
    assert input_document_format(attachments) == expected_input
    parsed = parse_document_request(instruction)
    assert parsed.complete and parsed.format == expected_output

    instances = _Instances()
    result = await start_request(
        templates=_Templates(),
        instances=instances,
        message=_message(instruction, attachments=attachments),
        user=_user(),
        request_llm=_NoLlm(),
    )
    assert result["status"] == "STARTED"
    assert result["format"] == expected_output
    run_input = instances.calls[0]["case_input"]
    assert run_input["_document_format"] == expected_output
    assert run_input["_input_document_format"] == expected_input

    repo = _Repo()
    service = DocumentService(repo, _NoLlm(), None)
    state = {
        "instanceId": f"source-{expected_input.lower()}-{expected_output.lower()}",
        "operatorId": OPERATOR_ID,
        "operatorRole": "OPERATOR",
        "input": run_input,
        "events": [],
    }
    document = await service.generate_custom_for_workflow(
        state=state,
        output_format=expected_output,
        output_scope="PERSONAL",
        filename_pattern="",
        instructions=None,
    )
    path = Path(document["file"])
    assert document["format"] == expected_output
    assert path.suffix.lower() == f".{EXTENSION_BY_FORMAT[expected_output]}"
    _inspect_generated(expected_output, path)


# ---------------------------------------------------------------------------
# Web form explicit output metadata and source helper
# ---------------------------------------------------------------------------


async def test_web_form_requested_output_is_used_as_explicit_format() -> None:
    instances = _Instances()
    result = await start_request(
        templates=_Templates(),
        instances=instances,
        message=_message(
            "Summarise the quarterly expenses into a report.",
            metadata={"requested_output": "PDF"},
        ),
        user=_user(),
        request_llm=_NoLlm(),
    )
    assert result["status"] == "STARTED"
    assert result["format"] == "PDF"
    assert instances.calls[0]["case_input"]["_document_format"] == "PDF"

    conflict = await start_request(
        templates=_Templates(),
        instances=_Instances(),
        message=_message(
            "Generate a DOCX report about expenses.",
            metadata={"requested_output": "PDF"},
        ),
        user=_user(),
        request_llm=_NoLlm(),
    )
    assert conflict["status"] == "CLARIFICATION"
    assert conflict["reason"] == "DOCUMENT_FORMAT_AMBIGUOUS"
    assert conflict["question"] == AMBIGUOUS_FORMAT_MESSAGE

    unsupported = await start_request(
        templates=_Templates(),
        instances=_Instances(),
        message=_message(
            "Generate a report about expenses.",
            metadata={"requested_output": "ODF"},
        ),
        user=_user(),
        request_llm=_NoLlm(),
    )
    assert unsupported["status"] == "UNSUPPORTED"
    assert unsupported["error"]["code"] == "UNSUPPORTED_DOCUMENT_FORMAT"

    ambiguous_body = await start_request(
        templates=_Templates(),
        instances=_Instances(),
        message=_message(
            "Generate a PDF and DOCX report about expenses.",
            metadata={"requested_output": "PDF"},
        ),
        user=_user(),
        request_llm=_NoLlm(),
    )
    assert ambiguous_body["status"] == "CLARIFICATION"
    assert ambiguous_body["reason"] == "DOCUMENT_FORMAT_AMBIGUOUS"


def test_input_document_format_reads_only_attachment_metadata() -> None:
    assert input_document_format([_attachment("source.pdf", "application/pdf")]) == "PDF"
    assert (
        input_document_format(
            [_attachment("source.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")]
        )
        == "DOCX"
    )
    assert input_document_format([_attachment("source.xlsx")]) == "XLSX"
    assert input_document_format([]) is None
    assert input_document_format([_attachment("notes.txt", "text/plain")]) == "TXT"


# ---------------------------------------------------------------------------
# Active request format changes, clarification answers and new requests
# ---------------------------------------------------------------------------


def _operator() -> dict[str, Any]:
    return {
        "operator_id": OPERATOR_ID,
        "display_name": "Operator",
        "email": "operator@example.com",
        "role": "operator",
    }


def _update(text: str, *, update_id: int, user_id: int = 777001) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": int(datetime.now(timezone.utc).timestamp()),
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id, "username": "samorynn", "first_name": "Sam"},
            "text": text,
        },
    }


class _WhitelistStore:
    def __init__(self, user_ids: tuple[int, ...] = (777001,)) -> None:
        self.rows = [
            {
                "id": uuid4(),
                "workspace_id": WS,
                "scope": "PERSONAL",
                "operator_id": OPERATOR_ID,
                "channel": "TELEGRAM",
                "match_type": "EXACT",
                "identifier_value": str(user_id),
                "identifier_hash": hashlib.sha256(
                    str(user_id).encode()
                ).hexdigest(),
                "label": None,
                "created_by": OPERATOR_ID,
                "created_at": datetime.now(timezone.utc),
            }
            for user_id in user_ids
        ]

    async def matching_rules(self, workspace_id: str, operator_id: str, channel: str):
        return [
            row
            for row in self.rows
            if row["workspace_id"] == workspace_id and row["channel"] == channel
        ]

    async def get(self, entry_id: str, workspace_id: str):
        return None


class _FormatFlow:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, **kwargs: Any) -> dict[str, Any]:
        body = str(kwargs["message"].body_text or "")
        self.calls.append(body)
        parsed = parse_document_request(body)
        if parsed.error_code == "DOCUMENT_FORMAT_AMBIGUOUS":
            return {
                "status": "CLARIFICATION",
                "executionId": kwargs["execution_id"],
                "question": parsed.question,
            }
        if parsed.intent and parsed.complete:
            fmt = parsed.format
            return {
                "status": "STARTED",
                "executionId": kwargs["execution_id"],
                "instanceId": kwargs["execution_id"],
                "templateId": f"tpl-{str(fmt).lower()}",
                "format": fmt,
            }
        if parsed.intent:
            return {
                "status": "CLARIFICATION",
                "executionId": kwargs["execution_id"],
                "question": parsed.question,
                "format": parsed.format,
            }
        return {"status": "NO_MATCH", "reason": "NO_MATCH"}


def _dispatcher(
    flow: _FormatFlow, pending: PendingClarifications
) -> IngressDispatcher:
    audit = AuditService(InMemoryAuditRepository())
    return IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(
            _WhitelistStore(), audit=audit, workspace_id=WS
        ),
        templates=lambda _operator: [],
        start_workflow=lambda **kwargs: None,
        start_request=flow,
        audit=audit,
        pending_clarifications=pending,
    )


async def test_active_request_format_change_updates_existing_request_and_keeps_content() -> None:
    flow = _FormatFlow()
    pending = PendingClarifications(ttl_seconds=60)
    dispatcher = _dispatcher(flow, pending)

    first = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("Generate a PDF.", update_id=1),
        operator=_operator(),
        templates=[],
    )
    assert first.reason == "CLARIFICATION"
    assert "PDF" in (first.clarification or "")

    changed = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("Actually, make it a Word document instead", update_id=2),
        operator=_operator(),
        templates=[],
    )
    assert changed.reason == "CLARIFICATION"
    assert "Word" in (changed.clarification or "")
    stored = pending.get((WS, OPERATOR_ID, "TELEGRAM", "777001"))
    assert stored is not None
    assert "Use DOCX format." in stored.text
    assert "PDF" not in stored.text

    completed = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("Quarterly expenses with totals.", update_id=3),
        operator=_operator(),
        templates=[],
    )
    assert completed.reason is None
    assert completed.triggered == ["tpl-docx"]
    assert len(flow.calls) == 3
    final_request = flow.calls[-1]
    assert "Use DOCX format." in final_request
    assert "Quarterly expenses" in final_request
    assert "PDF" not in final_request
    assert pending.get((WS, OPERATOR_ID, "TELEGRAM", "777001")) is None


async def test_changed_output_wording_updates_active_request_to_excel() -> None:
    flow = _FormatFlow()
    pending = PendingClarifications(ttl_seconds=60)
    dispatcher = _dispatcher(flow, pending)
    first = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("Generate a PDF report about quarterly expenses.", update_id=1),
        operator=_operator(),
        templates=[],
    )
    assert first.triggered == ["tpl-pdf"]

    # A new request with a pending context does not inherit the old PDF format.
    await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("Generate a PDF.", update_id=2),
        operator=_operator(),
        templates=[],
    )
    changed = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("Change the output to Excel", update_id=3),
        operator=_operator(),
        templates=[],
    )
    assert changed.reason == "CLARIFICATION"
    assert "Excel" in (changed.clarification or "")
    stored = pending.get((WS, OPERATOR_ID, "TELEGRAM", "777001"))
    assert stored is not None and "Use XLSX format." in stored.text
    assert "PDF" not in stored.text


async def test_clarification_answer_resolves_the_active_conflict_request() -> None:
    flow = _FormatFlow()
    pending = PendingClarifications(ttl_seconds=60)
    dispatcher = _dispatcher(flow, pending)
    first = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update(
            "Create a PDF and DOCX workbook with columns Name, Age "
            "and rows: Ali, 30",
            update_id=1,
        ),
        operator=_operator(),
        templates=[],
    )
    assert first.reason == "CLARIFICATION"
    assert first.clarification == AMBIGUOUS_FORMAT_MESSAGE

    resolved = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("Change the output to Excel", update_id=2),
        operator=_operator(),
        templates=[],
    )
    assert resolved.reason is None
    assert resolved.triggered == ["tpl-xlsx"]
    assert len(flow.calls) == 2
    sent = flow.calls[-1]
    assert "columns Name, Age" in sent
    assert "Use XLSX format." in sent
    assert parse_document_request(sent).format == "XLSX"
    assert pending.get((WS, OPERATOR_ID, "TELEGRAM", "777001")) is None


async def test_format_change_retry_keeps_pending_and_does_not_duplicate_format() -> None:
    class _FailOnceFlow(_FormatFlow):
        def __init__(self) -> None:
            super().__init__()
            self.failed = False

        async def __call__(self, **kwargs: Any) -> dict[str, Any]:
            body = str(kwargs["message"].body_text or "")
            if "Use DOCX format." in body and not self.failed:
                self.failed = True
                raise RuntimeError("transient failure")
            return await super().__call__(**kwargs)

    flow = _FailOnceFlow()
    pending = PendingClarifications(ttl_seconds=60)
    dispatcher = _dispatcher(flow, pending)
    key = (WS, OPERATOR_ID, "TELEGRAM", "777001")
    await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("Generate a PDF.", update_id=1),
        operator=_operator(),
        templates=[],
    )
    raw_change = _update("Actually, make it a Word instead of PDF", update_id=2)
    with pytest.raises(RuntimeError):
        await dispatcher.handle(
            channel="TELEGRAM",
            raw=raw_change,
            operator=_operator(),
            templates=[],
        )
    stored = pending.get(key)
    assert stored is not None
    assert stored.text == "Generate a PDF."

    retried = await dispatcher.handle(
        channel="TELEGRAM",
        raw=raw_change,
        operator=_operator(),
        templates=[],
    )
    assert retried.reason == "CLARIFICATION"
    stored = pending.get(key)
    assert stored is not None
    assert stored.text.count("Use DOCX format.") == 1
    assert "PDF" not in stored.text


async def test_new_independent_request_does_not_inherit_previous_format_or_pending() -> None:
    flow = _FormatFlow()
    pending = PendingClarifications(ttl_seconds=60)
    dispatcher = _dispatcher(flow, pending)
    first = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("Create an Excel sheet.", update_id=1),
        operator=_operator(),
        templates=[],
    )
    assert first.reason == "CLARIFICATION"
    assert "XLSX" not in flow.calls[-1] or "Excel" in flow.calls[-1]

    new_request = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("Create a PDF report about quarterly expenses.", update_id=2),
        operator=_operator(),
        templates=[],
    )
    assert new_request.reason is None
    assert new_request.triggered == ["tpl-pdf"]
    assert len(flow.calls) == 2
    assert flow.calls[-1] == "Create a PDF report about quarterly expenses."
    assert "Excel" not in flow.calls[-1]
    assert pending.get((WS, OPERATOR_ID, "TELEGRAM", "777001")) is None


# ---------------------------------------------------------------------------
# D. Workflow persistence, checkpoint restoration, resumption and retries
# ---------------------------------------------------------------------------


async def test_format_survives_gates_checkpoint_resumption_and_retry(
    managed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed = parse_document_request(REQUESTS["PDF"])
    assert parsed.complete and parsed.payload is not None
    repo = _Repo()
    service = DocumentService(repo, _NoLlm(), None)
    saver = MemorySaver()

    document_step = {
        "id": "doc-1",
        "name": "Generate PDF",
        "type": "document",
        "config": {
            "templateId": "CUSTOM_FORMAT",
            "outputFormat": "PDF",
            "outputScope": "PERSONAL",
            "filenamePattern": "",
            "title": "PDF Report",
            "instructions": "",
        },
    }
    send_step = {
        "id": "send-1",
        "name": "Send email",
        "type": "gmail",
        "config": {
            "recipientMode": "manual",
            "emailRecipient": "requester@example.com",
            "subject": "Your report",
            "body": "Your document is attached.",
            "attachments": [],
            "attachGenerated": True,
        },
    }
    steps = [
        {"id": "notice-1", "name": "Notify", "type": "notification", "config": {}},
        document_step,
        send_step,
    ]
    state = {
        "instanceId": "run-strict-pdf",
        "operatorId": OPERATOR_ID,
        "operatorRole": "OPERATOR",
        "templateName": "Strict PDF request",
        "input": {
            "sender": "777001",
            "source": "TELEGRAM",
            "_document_format": "PDF",
            "_document_payload": parsed.payload,
        },
        "steps": steps,
        "cursor": 0,
        "outcome": "RUNNING",
        "finalStatus": None,
        "failureCode": None,
        "events": [],
        "deliveryChoices": {},
        "resolvedDeliveries": {},
        "deliverySnapshots": {},
        "deliveryApprovedBy": "",
        "inboundAttachments": [],
    }

    class _RecordingDelivery:
        configured = True

        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def deliver(self, **kwargs: Any) -> None:
            self.calls.append(kwargs)

    delivery = _RecordingDelivery()
    monkeypatch.setattr(
        "src.workflow.outbound.resolve_document",
        lambda recorded: Path(recorded) if recorded and Path(recorded).is_file() else None,
    )

    first_engine = WorkflowEngine(
        checkpointer=saver,
        llm=_NoLlm(),
        vault=None,
        document_service=service,
        delivery=delivery,
    )
    started = await first_engine.start(state)
    assert (WorkflowEngine.interrupt_of(started) or {}).get("gate") == 1

    # A fresh engine over the same checkpoint restores the requested format.
    second_engine = WorkflowEngine(
        checkpointer=saver,
        llm=_NoLlm(),
        vault=None,
        document_service=service,
        delivery=delivery,
    )
    after_gate1 = await second_engine.resume(
        "run-strict-pdf",
        {"approved": True, "by": OPERATOR_ID, "comments": "The plan is fine."},
    )
    assert (WorkflowEngine.interrupt_of(after_gate1) or {}).get("gate") == 2
    assert after_gate1["input"]["_document_format"] == "PDF"
    document_event = next(
        event for event in after_gate1["events"] if event.get("stepType") == "document"
    )
    assert document_event["status"] == "COMPLETED"
    assert document_event["result"]["format"] == "PDF"
    generated_path = Path(document_event["result"]["file"])
    assert generated_path.suffix.lower() == ".pdf"
    _inspect_generated("PDF", generated_path)

    # A retry from JSON-persisted execution state keeps the same format.
    retry_state = json.loads(
        json.dumps(
            {
                "instanceId": "run-strict-pdf-retry",
                "operatorId": OPERATOR_ID,
                "operatorRole": "OPERATOR",
                "input": after_gate1["input"],
                "events": [],
            }
        )
    )
    retried = await execute_step(
        document_step,
        retry_state,
        llm=_NoLlm(),
        document_service=service,
    )
    assert retried["status"] == "COMPLETED"
    assert retried["result"]["format"] == "PDF"
    _inspect_generated("PDF", Path(retried["result"]["file"]))

    third_engine = WorkflowEngine(
        checkpointer=saver,
        llm=_NoLlm(),
        vault=None,
        document_service=service,
        delivery=delivery,
    )
    delivered = await third_engine.resume(
        "run-strict-pdf",
        {"approved": True, "by": OPERATOR_ID, "comments": "Send it."},
    )
    assert delivered["finalStatus"] == "DELIVERED"
    assert delivered["input"]["_document_format"] == "PDF"
    assert len(delivery.calls) == 1
    call = delivery.calls[0]
    assert call["provider"] == "gmail"
    name, mime, data = call["attachments"][0]
    assert name.lower().endswith(".pdf")
    assert mime == "application/pdf"
    assert data == generated_path.read_bytes()


# ---------------------------------------------------------------------------
# E. Artifact validation catches a generator that produced the wrong bytes
# ---------------------------------------------------------------------------


def test_managed_json_array_template_compiles_valid_artifact(tmp_path: Path) -> None:
    template = b'[{"name": "{{name}}"}]'
    schema = extract_template_schema("JSON", template, "items.json")
    target = tmp_path / "items.json"
    compiled = compile_document(
        fmt="JSON",
        template_data=template,
        schema=schema,
        payload={"name": "Ali"},
        target=target,
    )
    assert compiled.format == "JSON"
    assert json.loads(target.read_text(encoding="utf-8")) == [{"name": "Ali"}]


def test_managed_template_compile_validates_actual_artifact_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_compile(data: bytes, schema: dict[str, Any], payload: dict[str, Any], target: Path) -> None:
        target.write_bytes(b"not a real document")

    monkeypatch.setattr("src.workflow.document_engine._json_compile", broken_compile)
    with pytest.raises(DocumentError) as failure:
        compile_document(
            fmt="JSON",
            template_data=b'{"value": "{{value}}"}',
            schema={"placeholders": []},
            payload={"value": "x"},
            target=tmp_path / "broken.json",
        )
    assert failure.value.code in {"JSON_INVALID", "DOCUMENT_INVALID"}


# ---------------------------------------------------------------------------
# F. Telegram, email and web delivery
# ---------------------------------------------------------------------------


async def _authorise(_reviewer: str, _channel: str, _recipient: str) -> bool:
    return True


class _RecordingDelivery:
    configured = True

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def deliver(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


@pytest.mark.parametrize("fmt", list(REQUESTS))
async def test_telegram_and_email_deliver_the_actual_generated_attachment(
    fmt: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed = parse_document_request(REQUESTS[fmt])
    assert parsed.complete and parsed.payload is not None
    target = tmp_path / f"strict.{EXTENSION_BY_FORMAT[fmt]}"
    compile_custom_document(fmt=fmt, payload=parsed.payload, target=target)
    monkeypatch.setattr(
        "src.workflow.outbound.resolve_document", lambda _recorded: target
    )

    event = {
        "stepId": "doc-1",
        "stepType": "document",
        "status": "COMPLETED",
        "result": {
            "file": str(target),
            "fileName": target.name,
            "format": fmt,
            "documentId": "11111111-1111-4111-8111-111111111111",
        },
    }
    case_input = {
        "sender": "777001",
        "source": "TELEGRAM",
        "_document_format": fmt,
    }
    expected_mime = MIME_BY_FORMAT[fmt].split(";", 1)[0].strip()

    for channel in ("gmail", "telegram"):
        if channel == "gmail":
            step = {
                "id": "send-1",
                "type": "gmail",
                "config": {
                    "recipientMode": "manual",
                    "emailRecipient": "requester@example.com",
                    "subject": "Your document",
                    "body": "Attached.",
                    "attachments": [],
                    "attachGenerated": True,
                },
            }
        else:
            step = {
                "id": "send-1",
                "type": "telegram",
                "config": {
                    "recipientMode": "manual",
                    "telegramChatId": "777001",
                    "telegramMessage": "Your document is attached.",
                    "attachments": [],
                    "attachGenerated": True,
                },
            }
        state = {
            "instanceId": f"run-{fmt.lower()}-{channel}",
            "operatorId": OPERATOR_ID,
            "input": case_input,
            "events": [event],
        }
        plan = resolve_plan(
            step,
            case_input=case_input,
            ai_text="",
            prior_events=[event],
        )
        assert len(plan.deliverables) == 1
        assert plan.deliverables[0][1] == target.name
        assert plan.deliverables[0][2] == expected_mime

        snapshot = None
        if channel == "telegram":
            snapshot = build_delivery_snapshot(
                plan, instance_id=state["instanceId"], step_id="send-1"
            )
            assert snapshot["attachmentCount"] == 1
        delivery = _RecordingDelivery()
        result = await deliver_terminal(
            step,
            state=state,
            delivery=delivery,
            outbox=None,
            approved_snapshot=snapshot,
            approved_by=OPERATOR_ID if snapshot else None,
            authorise_recipient=_authorise if snapshot else None,
        )
        assert result["delivered"] is True
        assert len(delivery.calls) == 1
        assert delivery.calls[0]["provider"] == channel
        name, mime, data = delivery.calls[0]["attachments"][0]
        assert name == target.name
        assert mime == expected_mime
        assert data == target.read_bytes()
        _inspect_generated(fmt, target)


def test_delivery_refuses_a_format_different_from_the_requested_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed = parse_document_request(REQUESTS["PDF"])
    assert parsed.complete and parsed.payload is not None
    target = tmp_path / "strict.pdf"
    compile_custom_document(fmt="PDF", payload=parsed.payload, target=target)
    monkeypatch.setattr(
        "src.workflow.outbound.resolve_document", lambda _recorded: target
    )
    step = {
        "id": "send-1",
        "type": "telegram",
        "config": {
            "recipientMode": "manual",
            "telegramChatId": "777001",
            "telegramMessage": "Attached.",
            "attachGenerated": True,
        },
    }
    with pytest.raises(DeliveryError) as invalid:
        resolve_plan(
            step,
            case_input={"_document_format": "DOCX"},
            ai_text="",
            prior_events=[
                {
                    "stepId": "doc-1",
                    "stepType": "document",
                    "status": "COMPLETED",
                    "result": {
                        "file": str(target),
                        "fileName": target.name,
                        "format": "PDF",
                    },
                }
            ],
        )
    assert invalid.value.code == "DELIVERABLE_INVALID"
