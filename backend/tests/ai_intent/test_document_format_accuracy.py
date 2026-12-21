"""Document format accuracy tests for the CASE Document Generator.

The generation tests write real files and inspect them with the matching
library (PyMuPDF, openpyxl, python-docx, csv, python-pptx, HTMLParser, json).
The request-flow tests use doubles for persistence only; provider network
delivery is not claimed here.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pymupdf
import pytest
from docx import Document
from openpyxl import load_workbook, Workbook
from pptx import Presentation
from reportlab.pdfgen import canvas

from src.ai_intent.document_request import (
    AMBIGUOUS_FORMAT_MESSAGE,
    SUPPORTED_FORMATS_QUESTION,
    UNSUPPORTED_FORMAT_MESSAGE,
    detect_document_format,
    detect_document_formats,
    parse_document_request,
    with_selected_format,
)
from src.ai_intent.llm import LlmUnavailable
from src.ai_intent.request_flow import start_request
from langgraph.checkpoint.memory import MemorySaver

from src.security.models import CurrentUser, Role
from src.standardization.schemas import MessageSource
from src.workflow.config import get_workflow_settings
from src.workflow.document_engine import (
    EXTENSION_BY_FORMAT,
    MIME_BY_FORMAT,
    TEMPLATE_FORMATS,
    DocumentError,
    compile_custom_document,
    extract_template_schema,
    remove_stored_file,
    store_file,
    synthesize_custom_payload,
)
from src.workflow.document_formats import validate_generated_document
from src.workflow.document_service import DocumentService
from src.workflow.outbound import (
    build_delivery_snapshot,
    deliver_terminal,
    resolve_plan,
)
from src.workflow.rules import validate_ai_draft, validate_business_rules
from src.workflow.schemas import CreateTemplateRequest
from src.workflow.engine import WorkflowEngine
from src.workflow.steps import StepFailure, execute_step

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


def _user() -> CurrentUser:
    return CurrentUser(
        user_id=OPERATOR_ID,
        role=Role.OPERATOR,
        workspace_id=WS,
        email="operator@example.com",
        display_name="Operator",
    )


def _message(text: str, attachments: list[dict[str, Any]] | None = None) -> Any:
    return SimpleNamespace(
        source=MessageSource.TELEGRAM,
        subject="",
        body_text=text,
        attachments=list(attachments or []),
    )


class _NoLlm:
    model_name = "stub"

    async def generate_json(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("The grounded document path must not call the LLM")

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        raise AssertionError("The grounded document path must not call the LLM")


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


# ---------------------------------------------------------------------------
# Request recognition and propagation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", list(REQUESTS))
def test_explicit_format_request_is_recognized_and_started_without_llm(fmt: str) -> None:
    parsed = parse_document_request(REQUESTS[fmt])
    assert parsed.intent is True
    assert parsed.complete is True
    assert parsed.format == fmt
    assert parsed.payload is not None
    assert parsed.title

    templates = _Templates()
    instances = _Instances()
    result = __import__("asyncio").run(
        start_request(
            templates=templates,
            instances=instances,
            message=_message(REQUESTS[fmt]),
            user=_user(),
            request_llm=_NoLlm(),
        )
    )
    assert result["status"] == "STARTED"
    assert result["drafted"] is True
    assert instances.calls
    run_input = instances.calls[0]["case_input"]
    assert run_input["_document_payload"] == parsed.payload
    assert run_input["_document_format"] == fmt
    steps = instances.calls[0]["template_id"]
    assert steps == "draft-document"


def test_document_request_recognizes_realistic_sample_data() -> None:
    csv_request = parse_document_request(
        "Generate a CSV with columns Name, Department, Salary and rows: "
        "Ali, IT, 5000; Siti, Finance, 6000"
    )
    assert csv_request.complete and csv_request.format == "CSV"
    assert csv_request.payload == {
        "title": "CSV Data",
        "headers": ["Name", "Department", "Salary"],
        "rows": [["Ali", "IT", 5000], ["Siti", "Finance", 6000]],
    }

    docx_request = parse_document_request(
        "Create a Word document with columns Item, Price and rows: "
        "Pen, 2.50; Book, 5.00"
    )
    assert docx_request.complete and docx_request.payload is not None
    table = next(
        block
        for block in docx_request.payload["content"]
        if block.get("type") == "table"
    )
    assert table["headers"] == ["Item", "Price"]
    assert table["rows"] == [["Pen", 2.5], ["Book", 5]]

    json_request = parse_document_request(
        'Generate a JSON document with data: {"customer": {"name": "A. Rahman"}, '
        '"orders": [{"id": 1, "items": [{"name": "Pen"}]}]}'
    )
    assert json_request.complete and json_request.payload is not None
    assert json_request.payload["content"]["orders"][0]["items"][0]["name"] == "Pen"


def test_ambiguous_missing_unsupported_and_source_format_requests() -> None:
    ambiguous = parse_document_request("Generate a PDF and DOCX report")
    assert ambiguous.intent is True
    assert ambiguous.complete is False
    assert ambiguous.error_code == "DOCUMENT_FORMAT_AMBIGUOUS"
    assert ambiguous.question == AMBIGUOUS_FORMAT_MESSAGE

    missing = parse_document_request("Generate a file about expenses")
    assert missing.intent is True
    assert missing.complete is False
    assert missing.error_code == "DOCUMENT_FORMAT_REQUIRED"
    assert missing.question == SUPPORTED_FORMATS_QUESTION

    report = parse_document_request("Generate a report about expenses")
    assert report.intent is True
    assert report.complete is True
    assert report.format == "DOCX"
    assert report.payload is not None

    unsupported = parse_document_request("Generate a Markdown file about expenses")
    assert unsupported.intent is True
    assert unsupported.complete is False
    assert unsupported.error_code == "UNSUPPORTED_DOCUMENT_FORMAT"
    assert unsupported.question == UNSUPPORTED_FORMAT_MESSAGE

    for text, expected_format in (
        ("Generate a PDF report from the attached TXT file", "PDF"),
        ("Generate a PDF report from the attached CSV file", "PDF"),
        ("Convert the attached Word document to PDF", "PDF"),
        ("Create a CSV from the attached Excel file", "CSV"),
        ("Create an Excel workbook from the attached CSV file", "XLSX"),
        ("Generate a PPTX from the attached CSV file", "PPTX"),
        ("Generate HTML from the attached DOCX file", "HTML"),
        ("Generate a JSON file from the attached CSV file", "JSON"),
    ):
        source = parse_document_request(text)
        assert source.format == expected_format, text
        assert source.error_code != "DOCUMENT_FORMAT_AMBIGUOUS", text


def test_output_format_wording_with_using_in_or_as_a_detects_that_format() -> None:
    cases = (
        ("PDF", "PDF"),
        ("Word", "DOCX"),
        ("Excel", "XLSX"),
        ("CSV", "CSV"),
        ("PowerPoint", "PPTX"),
        ("HTML", "HTML"),
        ("JSON", "JSON"),
    )
    for word, expected_format in cases:
        for prefix in ("using", "in", "as a"):
            text = f"Create a report {prefix} {word} format about expenses"
            assert detect_document_formats(text) == [expected_format], text
            assert parse_document_request(text).format == expected_format, text


def test_bare_using_format_names_output_but_attached_using_source_is_ignored() -> None:
    for text, expected_format in (
        ("convert using Word", "DOCX"),
        ("Create a report using PowerPoint", "PPTX"),
        ("create a PDF using a template", "PDF"),
        ("Create a PDF using the attached Excel workbook", "PDF"),
        ("Create a PDF using Excel", "PDF"),
    ):
        assert detect_document_formats(text) == [expected_format], text
    assert parse_document_request("convert using Word").format == "DOCX"


@pytest.mark.parametrize(
    ("filename", "mime_type", "instruction", "expected_format"),
    [
        ("IndAss Ethics.pdf", "application/pdf", "Summarise into PDF", "PDF"),
        ("IndAss Ethics.pdf", "application/pdf", "Convert into DOCX", "DOCX"),
        (
            "IndAss Ethics.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "Summarise into PDF",
            "PDF",
        ),
        (
            "IndAss Ethics.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "Summarise into PDF",
            "PDF",
        ),
        ("IndAss Ethics.pdf", "application/pdf", "Extract data into Excel", "XLSX"),
        ("IndAss Ethics.pdf", "application/pdf", "Summarise this for me", None),
    ],
)
def test_uploaded_source_format_never_becomes_the_output_format(
    filename: str, mime_type: str, instruction: str, expected_format: str | None
) -> None:
    message = _message(
        instruction,
        attachments=[
            {"filename": filename, "mime_type": mime_type, "size_bytes": 100}
        ],
    )
    instances = _Instances()
    result = __import__("asyncio").run(
        start_request(
            templates=_Templates(),
            instances=instances,
            message=message,
            user=_user(),
            request_llm=None,
        )
    )
    if expected_format is None:
        assert result["status"] == "CLARIFICATION"
        assert result["question"] == SUPPORTED_FORMATS_QUESTION
        assert instances.calls == []
        return
    assert result["status"] == "STARTED", instruction
    assert result["format"] == expected_format, instruction
    call = instances.calls[0]
    assert call["case_input"]["_document_format"] == expected_format, instruction
    assert "_document_payload" not in call["case_input"], instruction


def test_source_document_request_bypasses_text_matched_template() -> None:
    template = {
        "templateId": "tpl-pdf",
        "name": "PDF report",
        "steps": [
            {
                "id": "doc-1",
                "name": "Generate report",
                "type": "document",
                "config": {
                    "templateId": "CUSTOM_FORMAT",
                    "outputFormat": "PDF",
                    "outputScope": "PERSONAL",
                },
            }
        ],
    }
    instances = _Instances()
    templates = _Templates([template])
    result = __import__("asyncio").run(
        start_request(
            templates=templates,
            instances=instances,
            message=_message(
                "Summarise the attached PDF into PDF",
                attachments=[
                    {
                        "filename": "IndAss Ethics.pdf",
                        "mime_type": "application/pdf",
                        "size_bytes": 100,
                    }
                ],
            ),
            user=_user(),
            request_llm=_NoLlm(),
        )
    )
    assert result["status"] == "STARTED"
    assert result["drafted"] is True
    assert result["templateId"] == "draft-document"
    call = instances.calls[0]
    assert call["template_id"] == "draft-document"
    assert templates.last_draft is not None
    assert [step["type"] for step in templates.last_draft["steps"]] == [
        "trigger_telegram",
        "intake",
        "document",
        "telegram",
    ]
    assert call["case_input"]["_document_format"] == "PDF"
    assert "_document_payload" not in call["case_input"]


def test_with_selected_format_keeps_source_mentions_and_removes_conflicts() -> None:
    updated = with_selected_format(
        "Summarise the attached PDF and create a DOCX and PDF report about expenses",
        "PDF",
    )
    assert "attached PDF" in updated
    assert "DOCX" not in updated
    assert "Use PDF format." in updated
    parsed = parse_document_request(updated)
    assert parsed.format == "PDF"
    assert parsed.error_code != "DOCUMENT_FORMAT_AMBIGUOUS"


def test_malformed_json_requests_clarification_instead_of_inventing_fields() -> None:
    for text in (
        'Generate JSON with data: {"name": }',
        'Generate JSON with data: {"name": "Ali"',
    ):
        parsed = parse_document_request(text)
        assert parsed.intent is True
        assert parsed.format == "JSON"
        assert parsed.complete is False
        assert parsed.payload is None
        assert parsed.question and "JSON" in parsed.question


def test_pdf_request_with_attached_excel_source_routes_to_pdf_not_xlsx() -> None:
    message = _message(
        "Create a PDF report from the attached Excel workbook about expenses.",
        attachments=[
            {
                "filename": "expenses.xlsx",
                "mime_type": (
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                ),
                "size_bytes": 100,
            }
        ],
    )
    instances = _Instances()
    result = __import__("asyncio").run(
        start_request(
            templates=_Templates(),
            instances=instances,
            message=message,
            user=_user(),
            request_llm=_NoLlm(),
        )
    )
    assert result["status"] == "STARTED"
    assert result["format"] == "PDF"
    call = instances.calls[0]
    assert call["case_input"]["_document_format"] == "PDF"
    assert call["case_input"]["_document_payload"]
    assert "_xlsx_payload" not in call["case_input"]
    assert call["template_id"] == "draft-document"


def test_start_request_returns_structured_unsupported_and_clarification_statuses() -> None:
    unsupported = __import__("asyncio").run(
        start_request(
            templates=_Templates(),
            instances=_Instances(),
            message=_message("Generate a Markdown file about expenses"),
            user=_user(),
            request_llm=None,
        )
    )
    assert unsupported["status"] == "UNSUPPORTED"
    assert unsupported["error"]["code"] == "UNSUPPORTED_DOCUMENT_FORMAT"
    assert unsupported["message"] == UNSUPPORTED_FORMAT_MESSAGE

    missing = __import__("asyncio").run(
        start_request(
            templates=_Templates(),
            instances=_Instances(),
            message=_message("Generate a file about expenses"),
            user=_user(),
            request_llm=None,
        )
    )
    assert missing["status"] == "CLARIFICATION"
    assert missing["question"] == SUPPORTED_FORMATS_QUESTION


def test_matched_template_format_conflict_is_rejected() -> None:
    template = {
        "templateId": "tpl-docx",
        "name": "DOCX report",
        "steps": [
            {
                "id": "doc-1",
                "name": "Generate report",
                "type": "document",
                "config": {
                    "templateId": "CUSTOM_FORMAT",
                    "outputFormat": "DOCX",
                    "outputScope": "PERSONAL",
                },
            }
        ],
    }
    instances = _Instances()
    result = __import__("asyncio").run(
        start_request(
            templates=_Templates([template]),
            instances=instances,
            message=_message(REQUESTS["PDF"]),
            user=_user(),
            request_llm=None,
        )
    )
    assert result["status"] == "UNSUPPORTED"
    assert result["reason"] == "DOCUMENT_FORMAT_CONFLICT"
    assert result["error"]["code"] == "DOCUMENT_FORMAT_CONFLICT"
    assert "DOCX" in result["message"] and "PDF" in result["message"]
    assert instances.calls == []


def test_matched_template_with_same_format_receives_grounded_payload() -> None:
    template = {
        "templateId": "tpl-pdf",
        "name": "PDF report",
        "steps": [
            {
                "id": "doc-1",
                "name": "Generate report",
                "type": "document",
                "config": {
                    "templateId": "CUSTOM_FORMAT",
                    "outputFormat": "PDF",
                    "outputScope": "PERSONAL",
                },
            }
        ],
    }
    instances = _Instances()
    result = __import__("asyncio").run(
        start_request(
            templates=_Templates([template]),
            instances=instances,
            message=_message(REQUESTS["PDF"]),
            user=_user(),
            request_llm=None,
        )
    )
    assert result["status"] == "STARTED"
    assert instances.calls
    assert instances.calls[0]["case_input"]["_document_format"] == "PDF"
    assert instances.calls[0]["case_input"]["_document_payload"]


@pytest.mark.parametrize(
    ("text", "fmt"),
    [
        ("doc", "DOCX"),
        ("docs", "DOCX"),
        ("document", "DOCX"),
        ("word", "DOCX"),
        ("word document", "DOCX"),
        ("WORD DOCUMENT", "DOCX"),
        ("report", "DOCX"),
        ("PDF", "PDF"),
        ("pdf", "PDF"),
        ("Portable Document", "PDF"),
        ("PDF report", "PDF"),
        ("excel", "XLSX"),
        ("EXCEL SHEET", "XLSX"),
        ("spreadsheet", "XLSX"),
        ("Workbook", "XLSX"),
        ("xlsx", "XLSX"),
        ("csv", "CSV"),
        ("CSV file", "CSV"),
        ("Comma-Separated Values", "CSV"),
        ("comma separated values", "CSV"),
        ("powerpoint", "PPTX"),
        ("PowerPoint", "PPTX"),
        ("power point", "PPTX"),
        ("ppt", "PPTX"),
        ("pptx", "PPTX"),
        ("presentation", "PPTX"),
        ("slides", "PPTX"),
        ("slide show", "PPTX"),
        ("slideshow", "PPTX"),
        ("html", "HTML"),
        ("HTML document", "HTML"),
        ("webpage", "HTML"),
        ("web page", "HTML"),
        ("json", "JSON"),
        ("JSON file", "JSON"),
        ("structured JSON data", "JSON"),
    ],
)
def test_keyword_detection_maps_every_format_keyword_and_variation(
    text: str, fmt: str
) -> None:
    assert detect_document_formats(text) == [fmt]
    assert detect_document_format(text) == fmt


@pytest.mark.parametrize(
    ("text", "fmt"),
    [
        ("Create an Excel sheet for employee records.", "XLSX"),
        ("Generate a PDF report.", "PDF"),
        ("Prepare a Word document.", "DOCX"),
        ("Make a PowerPoint presentation.", "PPTX"),
        ("Export this information as CSV.", "CSV"),
        ("Create an HTML document.", "HTML"),
        ("Put these details into a JSON file.", "JSON"),
        ("CREATE A SPREADSHEET ABOUT THE BUDGET", "XLSX"),
        ("Generate a Portable Document about the budget", "PDF"),
        ("Make a Slide Show about the budget", "PPTX"),
        ("Create a Web Page about the budget", "HTML"),
    ],
)
def test_natural_language_requests_recognise_the_requested_format(
    text: str, fmt: str
) -> None:
    parsed = parse_document_request(text)
    assert parsed.intent is True
    assert parsed.format == fmt


@pytest.mark.parametrize(
    "text",
    [
        "Excellent work on the review.",
        "The door slides open slowly.",
        "Please document the incident.",
        "A resident reports a blocked drain.",
        "I excel at mathematics.",
        "Please repeat that word for word.",
        "Attend the presentation tomorrow.",
        "The presentation is ready.",
        "The slides are ready.",
        "Send me the report.",
        "Please review the attached document.",
        "The word is missing from the page.",
    ],
)
def test_keyword_detection_avoids_unrelated_words(text: str) -> None:
    assert detect_document_formats(text) == []
    assert parse_document_request(text).intent is False


@pytest.mark.parametrize(
    "text",
    [
        "Generate a PDF and DOCX report about expenses.",
        "Create an Excel sheet and a PDF for expenses.",
        "Make a PowerPoint presentation and a Word document.",
        "Export CSV and JSON files for the report.",
        "Create an HTML document and a PDF report.",
    ],
)
def test_multiple_explicit_formats_are_ambiguous_and_not_arbitrarily_chosen(
    text: str,
) -> None:
    assert len(detect_document_formats(text)) > 1
    parsed = parse_document_request(text)
    assert parsed.intent is True
    assert parsed.complete is False
    assert parsed.error_code == "DOCUMENT_FORMAT_AMBIGUOUS"
    assert parsed.question == AMBIGUOUS_FORMAT_MESSAGE

    instances = _Instances()
    result = __import__("asyncio").run(
        start_request(
            templates=_Templates(),
            instances=instances,
            message=_message(text),
            user=_user(),
            request_llm=None,
        )
    )
    assert result["status"] == "CLARIFICATION"
    assert result["error"]["code"] == "DOCUMENT_FORMAT_AMBIGUOUS"
    assert instances.calls == []


@pytest.mark.parametrize(
    ("text", "fmt"),
    [
        ("Generate a PDF report.", "PDF"),
        ("Create an HTML document.", "HTML"),
        ("Create a JSON document.", "JSON"),
        ("Create a CSV document.", "CSV"),
        ("Create a Word report.", "DOCX"),
    ],
)
def test_explicit_format_beats_generic_report_or_document_word(
    text: str, fmt: str
) -> None:
    assert detect_document_formats(text) == [fmt]
    parsed = parse_document_request(text)
    assert parsed.intent is True
    assert parsed.format == fmt
    assert parsed.error_code != "DOCUMENT_FORMAT_AMBIGUOUS"


def test_unsupported_no_format_and_old_abbreviation_handling() -> None:
    for text in (
        "Generate a Markdown file about expenses",
        "Create a TXT document about expenses",
        "Generate an XLS file about expenses",
    ):
        parsed = parse_document_request(text)
        assert parsed.intent is True
        assert parsed.format is None
        assert parsed.complete is False
        assert parsed.error_code == "UNSUPPORTED_DOCUMENT_FORMAT"

    for text, fmt in (
        ("Generate a DOC file", "DOCX"),
        ("Generate a PPT file", "PPTX"),
    ):
        parsed = parse_document_request(text)
        assert parsed.intent is True
        assert parsed.complete is False
        assert parsed.format == fmt


@pytest.mark.parametrize(
    ("text", "fmt"),
    [
        ("Create an Excel sheet.", "XLSX"),
        ("Generate a PDF.", "PDF"),
        ("Make a PowerPoint presentation.", "PPTX"),
        ("Create a Word document.", "DOCX"),
        ("Generate a CSV.", "CSV"),
        ("Create an HTML document.", "HTML"),
        ("Put these details into a JSON file.", "JSON"),
    ],
)
def test_missing_content_requests_clarification_and_keep_format(text: str, fmt: str) -> None:
    parsed = parse_document_request(text)
    assert parsed.intent is True
    assert parsed.complete is False
    assert parsed.format == fmt
    assert parsed.payload is None
    assert parsed.question
    if fmt == "XLSX":
        assert "columns" in parsed.question.lower()
        assert "data" in parsed.question.lower()

    # Even a matched LLM-only template cannot bypass the content clarification.
    llm_only = {
        "templateId": "tpl-chat",
        "name": "Chat",
        "steps": [
            {
                "id": "ai-1",
                "name": "Answer",
                "type": "llm_agent",
                "config": {"instruction": "Answer the sender."},
            }
        ],
    }
    instances = _Instances()
    result = __import__("asyncio").run(
        start_request(
            templates=_Templates([llm_only]),
            instances=instances,
            message=_message(text),
            user=_user(),
            request_llm=None,
        )
    )
    assert result["status"] == "CLARIFICATION"
    assert result["format"] == fmt
    assert result["reason"] == "CLARIFICATION_REQUIRED"
    assert result["question"]
    assert instances.calls == []


@pytest.mark.parametrize(
    ("initial", "followup", "fmt", "payload_key"),
    [
        (
            "Create an Excel sheet.",
            "Columns: Name, Age. Rows: Ali, 30; Siti, 25",
            "XLSX",
            "_xlsx_payload",
        ),
        (
            "Generate a PDF.",
            "About quarterly expenses with totals.",
            "PDF",
            "_document_payload",
        ),
        (
            "Make a PowerPoint presentation.",
            "Three slides about safety, training and equipment.",
            "PPTX",
            "_document_payload",
        ),
        (
            "Create a Word document.",
            "Title: Meeting notes. Discuss the budget.",
            "DOCX",
            "_document_payload",
        ),
    ],
)
def test_format_survives_clarification_followup(
    initial: str, followup: str, fmt: str, payload_key: str
) -> None:
    combined = f"{initial}\n{followup}"
    parsed = parse_document_request(combined)
    assert parsed.intent is True
    assert parsed.complete is True
    assert parsed.format == fmt and parsed.payload is not None

    instances = _Instances()
    result = __import__("asyncio").run(
        start_request(
            templates=_Templates(),
            instances=instances,
            message=_message(combined),
            user=_user(),
            request_llm=None,
        )
    )
    assert result["status"] == "STARTED"
    assert result["drafted"] is True
    assert result["format"] == fmt
    run_input = instances.calls[0]["case_input"]
    assert run_input["_document_format"] == fmt
    assert run_input[payload_key] == parsed.payload


def test_engine_does_not_deliver_a_requested_document_without_a_generated_file() -> None:
    import asyncio

    class _ChatOnlyLlm:
        model_name = "chat-only"

        async def generate_text(self, *args: Any, **kwargs: Any) -> str:
            return "I created the PDF report for you."

        async def generate_json(self, *args: Any, **kwargs: Any) -> Any:
            return {}

    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_ChatOnlyLlm(), vault=None)
    state = {
        "instanceId": "run-doc-guard",
        "operatorId": OPERATOR_ID,
        "templateName": "Chat-only template",
        "input": {"_document_format": "PDF"},
        "steps": [
            {
                "id": "ai-1",
                "name": "Answer",
                "type": "llm_agent",
                "config": {"instruction": "Create the PDF report."},
            },
            {
                "id": "send-1",
                "name": "Send",
                "type": "gmail",
                "config": {},
            },
        ],
        "cursor": 0,
        "outcome": "RUNNING",
        "finalStatus": None,
        "failureCode": None,
        "events": [],
    }

    async def _run() -> dict[str, Any]:
        await engine.start(state)
        await engine.resume(
            "run-doc-guard",
            {"approved": True, "by": "u-1", "comments": "ok"},
        )
        return await engine.resume(
            "run-doc-guard",
            {"approved": True, "by": "u-1", "comments": "send"},
        )

    result = asyncio.run(_run())
    assert result["finalStatus"] == "FAILED"
    assert result["failureCode"] == "DOCUMENT_GENERATION_REQUIRED"
    gmail_events = [
        event for event in result["events"] if event.get("stepType") == "gmail"
    ]
    assert gmail_events
    assert all(event["status"] == "FAILED" for event in gmail_events)
    assert all(
        event["result"]["reason"] == "DOCUMENT_GENERATION_REQUIRED"
        for event in gmail_events
    )


def test_matched_llm_only_template_falls_back_to_grounded_document_draft() -> None:
    llm_only = {
        "templateId": "tpl-chat",
        "name": "Chat",
        "steps": [
            {
                "id": "ai-1",
                "name": "Answer",
                "type": "llm_agent",
                "config": {"instruction": "Answer the sender."},
            },
            {
                "id": "send-1",
                "name": "Send",
                "type": "telegram",
                "config": {
                    "recipientMode": "manual",
                    "telegramChatId": "{{sender}}",
                    "attachGenerated": True,
                },
            },
        ],
    }
    instances = _Instances()
    result = __import__("asyncio").run(
        start_request(
            templates=_Templates([llm_only]),
            instances=instances,
            message=_message(REQUESTS["PDF"]),
            user=_user(),
            request_llm=None,
        )
    )
    assert result["status"] == "STARTED"
    assert result["drafted"] is True
    assert result["templateId"] == "draft-document"
    assert result["format"] == "PDF"
    call = instances.calls[0]
    assert call["template_id"] == "draft-document"
    assert call["case_input"]["_document_format"] == "PDF"
    assert call["case_input"]["_document_payload"]


# ---------------------------------------------------------------------------
# Real file generation and inspection
# ---------------------------------------------------------------------------


def _compile_request(fmt: str, tmp_path: Path) -> Path:
    parsed = parse_document_request(REQUESTS[fmt])
    assert parsed.complete and parsed.payload is not None
    target = tmp_path / f"accuracy.{EXTENSION_BY_FORMAT[fmt]}"
    compiled = compile_custom_document(fmt=fmt, payload=parsed.payload, target=target)
    assert compiled.format == fmt
    assert compiled.mime_type == MIME_BY_FORMAT[fmt]
    assert compiled.path == target
    assert compiled.size == target.stat().st_size > 0
    assert target.suffix.lower() == f".{EXTENSION_BY_FORMAT[fmt]}"
    return target


def test_pdf_request_generates_valid_pdf_with_structure_table_and_image(
    tmp_path: Path,
) -> None:
    target = _compile_request("PDF", tmp_path)
    data = target.read_bytes()
    assert data.startswith(b"%PDF-")
    document = pymupdf.open(stream=data, filetype="pdf")
    try:
        assert document.page_count >= 1
        text = "\n".join(page.get_text() for page in document)
        assert "PDF Report" in text
        assert "Summary" in text
        assert "Sections" in text
        assert "Overview" in text and "Details" in text
        assert "Section" in text and "Details" in text
        assert any(page.get_images() for page in document)
    finally:
        document.close()


def test_multipage_pdf_request_generates_multiple_pages_with_structure(
    tmp_path: Path,
) -> None:
    parsed = parse_document_request(
        "Generate a multi-page PDF report with a title, summary, sections and a table."
    )
    assert parsed.complete and parsed.payload is not None
    target = tmp_path / "multipage.pdf"
    compile_custom_document(fmt="PDF", payload=parsed.payload, target=target)
    document = pymupdf.open(stream=target.read_bytes(), filetype="pdf")
    try:
        assert document.page_count >= 2
        text = "\n".join(page.get_text() for page in document)
        assert "Summary" in text and "Sections" in text
        assert document[1].get_text().strip()
    finally:
        document.close()


def test_xlsx_request_generates_real_workbook_with_all_named_worksheets(
    tmp_path: Path,
) -> None:
    target = _compile_request("XLSX", tmp_path)
    workbook = load_workbook(target)
    try:
        assert workbook.sheetnames == ["Employee Information", "Expenses", "Summary"]
        for name in workbook.sheetnames:
            sheet = workbook[name]
            assert sheet.cell(row=1, column=1).value == "Item"
            assert sheet.cell(row=1, column=2).value == "Details"
            assert sheet.cell(row=2, column=1).value == name
            assert sheet.cell(row=2, column=2).value == "Not provided"
    finally:
        workbook.close()


def test_docx_request_generates_real_word_document_with_table_list_and_image(
    tmp_path: Path,
) -> None:
    target = _compile_request("DOCX", tmp_path)
    document = Document(str(target))
    texts = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
    assert "Word Document" in texts
    assert "Summary" in texts and "Sections" in texts
    assert any(paragraph.style.name.startswith("Heading") for paragraph in document.paragraphs)
    assert any(paragraph.style.name == "List Bullet" for paragraph in document.paragraphs)
    assert document.tables
    assert document.tables[0].rows[0].cells[0].text == "Section"
    assert len(document.inline_shapes) >= 1


def test_csv_request_generates_real_csv_with_correct_headers_and_records(
    tmp_path: Path,
) -> None:
    target = _compile_request("CSV", tmp_path)
    with target.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == ["Employee Name", "Department", "Salary"]
    assert rows[1] == ["Not provided", "Not provided", "Not provided"]


def test_csv_escaping_and_unicode_are_preserved(tmp_path: Path) -> None:
    payload = {
        "title": "Employee data",
        "headers": ["Name", "Note", "Salary"],
        "rows": [
            ["A, B", 'He said "hi"\nnext line', 5000],
            ["Siti Nurhaliza", "Aduan kerosakan jalan — Kuala Lumpur", 6000],
        ],
    }
    target = tmp_path / "escaped.csv"
    compile_custom_document(fmt="CSV", payload=payload, target=target)
    with target.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == ["Name", "Note", "Salary"]
    assert rows[1] == ["A, B", 'He said "hi"\nnext line', "5000"]
    assert rows[2] == ["Siti Nurhaliza", "Aduan kerosakan jalan — Kuala Lumpur", "6000"]


def test_pptx_request_generates_three_slides_with_table_and_images(
    tmp_path: Path,
) -> None:
    target = _compile_request("PPTX", tmp_path)
    presentation = Presentation(str(target))
    assert len(presentation.slides) == 3
    assert any(
        shape.has_table
        for slide in presentation.slides
        for shape in slide.shapes
    )
    assert any(
        shape.shape_type == 13
        for slide in presentation.slides
        for shape in slide.shapes
    )
    titles = []
    for slide in presentation.slides:
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text_frame.text.strip():
                titles.append(shape.text_frame.text.strip().splitlines()[0])
    assert "PowerPoint Presentation" in titles
    assert "Section 2" in titles and "Section 3" in titles


def test_html_request_generates_safe_html_with_css_table_and_embedded_image(
    tmp_path: Path,
) -> None:
    target = _compile_request("HTML", tmp_path)
    markup = target.read_text(encoding="utf-8")
    assert markup.lower().startswith("<!doctype html>")
    assert "body{color:#1f2937" in markup
    assert "<table>" in markup
    assert "data:image/png;base64," in markup
    assert "HTML Document" in markup
    assert "<script" not in markup.lower()
    assert "onerror=" not in markup.lower()


def test_html_payload_escapes_scripts_and_rejects_unsafe_css(
    tmp_path: Path,
) -> None:
    target = tmp_path / "safe.html"
    compile_custom_document(
        fmt="HTML",
        payload={
            "title": "Unsafe <script>alert(1)</script>",
            "content": [
                {
                    "type": "paragraph",
                    "text": "<script>alert(1)</script><img src=x onerror=alert(1)>",
                }
            ],
        },
        target=target,
    )
    markup = target.read_text(encoding="utf-8").lower()
    assert "<script" not in markup
    assert "<img src=x" not in markup
    assert "&lt;img src=x onerror=alert(1)&gt;" in markup

    with pytest.raises(DocumentError) as error:
        compile_custom_document(
            fmt="HTML",
            payload={
                "title": "Bad CSS",
                "content": [{"type": "paragraph", "text": "Hello"}],
                "css": "body{background:url(javascript:alert(1))}",
            },
            target=tmp_path / "bad.html",
        )
    assert error.value.code == "HTML_UNSAFE_CONTENT"


def test_json_request_generates_valid_nested_json(tmp_path: Path) -> None:
    target = _compile_request("JSON", tmp_path)
    value = json.loads(target.read_text(encoding="utf-8"))
    assert value["title"] == "JSON Document"
    content = value["content"]
    assert isinstance(content, dict)
    assert content["customer"]["contact"]["email"] == "Not provided"
    assert content["orders"][0]["items"][0]["name"] == "Not provided"
    assert content["records"][0]["details"]["nested"]["tags"] == []
    assert content["nested"]["records"]


def _managed_template_bytes(fmt: str) -> bytes:
    if fmt == "DOCX":
        document = Document()
        document.add_paragraph("Customer: {{customer_name}}")
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()
    if fmt == "XLSX":
        workbook = Workbook()
        workbook.active["A1"] = "{{customer_name}}"
        buffer = io.BytesIO()
        workbook.save(buffer)
        workbook.close()
        return buffer.getvalue()
    if fmt == "PDF":
        buffer = io.BytesIO()
        pdf = canvas.Canvas(buffer)
        pdf.drawString(72, 720, "Customer: {{customer_name}}")
        pdf.save()
        return buffer.getvalue()
    if fmt == "JSON":
        return json.dumps({"customer": "{{customer_name}}"}).encode("utf-8")
    if fmt == "HTML":
        return (
            "<!doctype html><html><body><h1>Invoice</h1>"
            "<p>Customer: {{customer_name}}</p></body></html>"
        ).encode("utf-8")
    raise AssertionError(f"No managed template fixture for {fmt}")


def _store_managed_template(repo: _Repo, fmt: str) -> tuple[str, str]:
    data = _managed_template_bytes(fmt)
    storage_path = store_file(
        kind="templates", workspace_id=WS, fmt=fmt, data=data
    )
    schema = extract_template_schema(
        fmt, data, f"invoice.{EXTENSION_BY_FORMAT[fmt]}"
    )
    assert any(
        item.get("key") == "customer_name"
        for item in schema.get("placeholders") or []
    )
    template_id = f"tpl-{fmt.lower()}"
    repo.templates[template_id] = {
        "template_id": template_id,
        "workspace_id": WS,
        "scope": "PERSONAL",
        "operator_id": OPERATOR_ID,
        "name": f"Invoice {fmt}",
        "format": fmt,
        "storage_path": storage_path,
        "placeholders_json": json.dumps(schema),
        "layout_blueprint_html": schema.get("layout_blueprint_html"),
        "size_bytes": len(data),
    }
    return template_id, storage_path


@pytest.mark.parametrize("fmt", list(TEMPLATE_FORMATS))
def test_managed_template_generation_and_conflicts_for_every_supported_format(
    fmt: str, managed: Path
) -> None:
    repo = _Repo()
    template_id, storage_path = _store_managed_template(repo, fmt)
    try:
        state = {
            "instanceId": f"instance-managed-{fmt.lower()}",
            "operatorId": OPERATOR_ID,
            "operatorRole": "OPERATOR",
            "input": {"customer_name": "ACME"},
            "events": [],
        }
        service = DocumentService(repo, _MapLlm({"customer_name": "ACME"}), None)

        generated = __import__("asyncio").run(
            service.generate_for_workflow(
                template_id=template_id,
                state=state,
                output_scope="PERSONAL",
                filename_pattern=f"Invoice_{{{{customer_name}}}}",
                instructions=None,
                requested_format=fmt,
            )
        )
        assert generated["format"] == fmt
        assert generated["templateId"] == template_id
        assert generated["fileName"] == f"Invoice_ACME.{EXTENSION_BY_FORMAT[fmt]}"
        assert generated["mimeType"] == MIME_BY_FORMAT[fmt]
        path = Path(generated["file"])
        assert path.suffix.lower() == f".{EXTENSION_BY_FORMAT[fmt]}"
        assert path.is_file() and path.stat().st_size > 0
        raw = path.read_bytes()
        validate_generated_document(fmt, raw)
        if fmt == "DOCX":
            document = Document(str(path))
            assert "Customer: ACME" in [p.text for p in document.paragraphs]
        elif fmt == "XLSX":
            workbook = load_workbook(path)
            try:
                assert workbook.active["A1"].value == "ACME"
            finally:
                workbook.close()
        elif fmt == "PDF":
            document = pymupdf.open(stream=raw, filetype="pdf")
            try:
                text = "\n".join(page.get_text() for page in document)
                assert "ACME" in text and "{{customer_name}}" not in text
            finally:
                document.close()
        elif fmt == "JSON":
            assert json.loads(raw.decode("utf-8"))["customer"] == "ACME"
        elif fmt == "HTML":
            markup = raw.decode("utf-8")
            assert "ACME" in markup and "{{customer_name}}" not in markup

        for other in REQUESTS:
            if other == fmt:
                continue
            with pytest.raises(DocumentError) as conflict:
                __import__("asyncio").run(
                    service.generate_for_workflow(
                        template_id=template_id,
                        state=state,
                        output_scope="PERSONAL",
                        filename_pattern=f"Invoice_{{{{customer_name}}}}",
                        instructions=None,
                        requested_format=other,
                    )
                )
            assert conflict.value.code == "DOCUMENT_FORMAT_CONFLICT"
            assert conflict.value.status_code == 422
        assert len(repo.generated) == 1
        remove_stored_file(generated["storagePath"])
    finally:
        remove_stored_file(storage_path)


def test_matched_managed_template_receives_requested_format_for_downstream_check() -> None:
    template = {
        "templateId": "tpl-managed-pdf",
        "name": "Managed document workflow",
        "steps": [
            {
                "id": "doc-1",
                "name": "Generate document",
                "type": "document",
                "config": {
                    "templateId": "managed-template-id",
                    "outputFormat": "",
                    "outputScope": "PERSONAL",
                },
            }
        ],
    }
    instances = _Instances()
    result = __import__("asyncio").run(
        start_request(
            templates=_Templates([template]),
            instances=instances,
            message=_message(REQUESTS["PDF"]),
            user=_user(),
            request_llm=None,
        )
    )
    assert result["status"] == "STARTED"
    run_input = instances.calls[0]["case_input"]
    assert run_input["_document_format"] == "PDF"
    assert "_document_payload" not in run_input


def test_managed_document_step_rejects_conflicting_requested_format(
    managed: Path,
) -> None:
    repo = _Repo()
    template_id, storage_path = _store_managed_template(repo, "DOCX")
    try:
        service = DocumentService(repo, _MapLlm({"customer_name": "ACME"}), None)
        step = {
            "id": "doc-1",
            "name": "Generate document",
            "type": "document",
            "config": {
                "templateId": template_id,
                "outputFormat": "",
                "outputScope": "PERSONAL",
                "filenamePattern": "",
            },
        }
        state = {
            "instanceId": "instance-managed-step",
            "operatorId": OPERATOR_ID,
            "operatorRole": "OPERATOR",
            "input": {
                "customer_name": "ACME",
                "_document_format": "PDF",
            },
            "events": [],
        }
        with pytest.raises(StepFailure) as conflict:
            __import__("asyncio").run(
                execute_step(
                    step,
                    state,
                    llm=_MapLlm({"customer_name": "ACME"}),
                    document_service=service,
                )
            )
        assert conflict.value.code == "DOCUMENT_FORMAT_CONFLICT"
        assert repo.generated == {}

        state["input"]["_document_format"] = "DOCX"
        event = __import__("asyncio").run(
            execute_step(
                step,
                state,
                llm=_MapLlm({"customer_name": "ACME"}),
                document_service=service,
            )
        )
        assert event["status"] == "COMPLETED"
        assert event["result"]["format"] == "DOCX"
        assert event["result"]["fileName"].endswith(".docx")
        remove_stored_file(event["result"]["storagePath"])
    finally:
        remove_stored_file(storage_path)


# ---------------------------------------------------------------------------
# Service propagation, metadata, failure and delivery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", list(REQUESTS))
def test_document_service_uses_grounded_payload_and_correct_metadata(
    fmt: str, managed: Path
) -> None:
    parsed = parse_document_request(REQUESTS[fmt])
    assert parsed.payload is not None
    repo = _Repo()
    service = DocumentService(repo, _NoLlm(), None)
    state = {
        "instanceId": f"instance-{fmt.lower()}",
        "operatorId": OPERATOR_ID,
        "operatorRole": "OPERATOR",
        "input": {
            "_document_payload": parsed.payload,
            "_document_format": fmt,
            "title": parsed.title,
        },
        "events": [],
    }
    document = __import__("asyncio").run(
        service.generate_custom_for_workflow(
            state=state,
            output_format=fmt,
            output_scope="PERSONAL",
            filename_pattern="",
            instructions=None,
        )
    )
    path = Path(document["file"])
    assert document["format"] == fmt
    assert document["mimeType"] == MIME_BY_FORMAT[fmt]
    assert document["fileName"].lower().endswith(f".{EXTENSION_BY_FORMAT[fmt]}")
    assert path.suffix.lower() == f".{EXTENSION_BY_FORMAT[fmt]}"
    assert path.is_file() and path.stat().st_size > 0
    assert repo.generated[document["id"]]["format"] == fmt
    assert repo.generated[document["id"]]["mimeType"] == MIME_BY_FORMAT[fmt]
    assert document["usedAi"] is False
    validate_generated_document(fmt, path.read_bytes())


@pytest.mark.parametrize("fmt", list(REQUESTS))
def test_outbound_delivery_includes_and_validates_every_format(
    fmt: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _compile_request(fmt, tmp_path)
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
    step = {
        "id": "send-1",
        "type": "telegram",
        "config": {
            "recipientMode": "manual",
            "telegramChatId": "777001",
            "telegramMessage": "Your document is attached.",
            "attachGenerated": True,
        },
    }
    plan = resolve_plan(
        step,
        case_input={"sender": "tg:777001"},
        ai_text="",
        prior_events=[event],
    )
    assert len(plan.deliverables) == 1
    assert plan.deliverables[0][1] == target.name
    assert plan.deliverables[0][2] == MIME_BY_FORMAT[fmt].split(";", 1)[0]
    snapshot = build_delivery_snapshot(
        plan, instance_id="instance-1", step_id="send-1"
    )
    assert snapshot["attachmentCount"] == 1
    assert snapshot["deliveryType"] in {"DOCUMENT", "TEXT_AND_DOCUMENT"}


def test_outbound_rejects_content_that_does_not_match_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "not_really.pdf"
    fake.write_bytes(b"Name,Department\nAli,IT\n")
    monkeypatch.setattr(
        "src.workflow.outbound.resolve_document", lambda _recorded: fake
    )
    event = {
        "stepId": "doc-1",
        "stepType": "document",
        "status": "COMPLETED",
        "result": {
            "file": str(fake),
            "fileName": fake.name,
            "format": "PDF",
            "documentId": "11111111-1111-4111-8111-111111111111",
        },
    }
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
    plan = resolve_plan(
        step,
        case_input={"sender": "tg:777001"},
        ai_text="",
        prior_events=[event],
    )
    from src.integrations import DeliveryError

    with pytest.raises(DeliveryError) as invalid:
        build_delivery_snapshot(plan, instance_id="instance-1", step_id="send-1")
    assert invalid.value.code == "DELIVERABLE_INVALID"


class _RecordingDelivery:
    configured = True

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def deliver(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


class _Outbox:
    def __init__(self) -> None:
        self.delivered: list[tuple[str, str, int]] = []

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

    async def mark_delivered(
        self, instance_id: str, step_id: str, attempts: int
    ) -> dict[str, Any]:
        self.delivered.append((instance_id, step_id, attempts))
        return {
            "delivery_id": "delivery-1",
            "status": "DELIVERED",
            "attempts": attempts,
        }

    async def mark_failed(
        self, instance_id: str, step_id: str, attempts: int, code: str
    ) -> dict[str, Any]:
        return {"delivery_id": "delivery-1", "status": "FAILED"}

    async def mark_uncertain(
        self, instance_id: str, step_id: str, attempts: int, code: str
    ) -> None:
        return None

    async def mark_retryable(
        self, instance_id: str, step_id: str, attempts: int, code: str
    ) -> None:
        return None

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
            "telegramMessage": "Your document is attached.",
            "attachments": [],
            "attachGenerated": True,
        },
    }


@pytest.mark.parametrize("fmt", ["CSV", "PPTX"])
def test_new_formats_reach_telegram_delivery_as_actual_files(
    fmt: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _compile_request(fmt, tmp_path)
    monkeypatch.setattr(
        "src.workflow.outbound.resolve_document", lambda _recorded: target
    )
    step = _telegram_step()
    state = {
        "instanceId": f"exec-{fmt.lower()}-1",
        "operatorId": OPERATOR_ID,
        "input": {"sender": "tg:777001", "source": "TELEGRAM"},
        "events": [
            {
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
        ],
    }
    plan = resolve_plan(
        step,
        case_input=state["input"],
        ai_text="",
        prior_events=state["events"],
    )
    snapshot = build_delivery_snapshot(
        plan, instance_id=state["instanceId"], step_id="send-1"
    )
    delivery = _RecordingDelivery()
    outbox = _Outbox()
    result = __import__("asyncio").run(
        deliver_terminal(
            step,
            state=state,
            delivery=delivery,
            outbox=outbox,
            approved_snapshot=snapshot,
            approved_by="u-approver",
            authorise_recipient=_authorise,
        )
    )
    assert result["delivered"] is True
    assert outbox.delivered == [(state["instanceId"], "send-1", 1)]
    assert len(delivery.calls) == 1
    name, mime_type, data = delivery.calls[0]["attachments"][0]
    assert name == target.name
    assert mime_type == MIME_BY_FORMAT[fmt].split(";", 1)[0]
    assert data == target.read_bytes()


def test_compile_requires_a_supported_format_and_matching_extension(
    tmp_path: Path,
) -> None:
    payload = {"title": "T", "content": "Body"}
    with pytest.raises(DocumentError) as missing:
        compile_custom_document(fmt="", payload=payload, target=tmp_path / "x.docx")
    assert missing.value.code == "DOCUMENT_FORMAT_REQUIRED"

    with pytest.raises(DocumentError) as mismatch:
        compile_custom_document(
            fmt="PDF", payload=payload, target=tmp_path / "x.docx"
        )
    assert mismatch.value.code == "DOCUMENT_FORMAT_MISMATCH"

    with pytest.raises(DocumentError) as unsupported:
        compile_custom_document(
            fmt="EXE", payload=payload, target=tmp_path / "x.exe"
        )
    assert unsupported.value.code == "UNSUPPORTED_DOCUMENT_FORMAT"


def test_invalid_json_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "bad.json"
    with pytest.raises(DocumentError) as invalid:
        compile_custom_document(
            fmt="JSON",
            payload={"title": "T", "content": {"value": float("nan")}},
            target=target,
        )
    assert invalid.value.code == "DOCUMENT_PAYLOAD_INVALID"
    assert not target.exists()

    with pytest.raises(DocumentError):
        validate_generated_document("JSON", b'{"title":"T","content":NaN}')


def test_synthesis_prompt_requests_rich_structure_for_each_format() -> None:
    # Use a tiny fake model that returns a valid payload and records the prompt.
    class _CaptureLlm:
        model_name = "capture-model"

        def __init__(self, payload: Any) -> None:
            self.payload = payload
            self.prompts: list[str] = []

        async def generate_json(self, prompt: str, **kwargs: Any) -> Any:
            self.prompts.append(prompt)
            return self.payload

        async def generate_text(self, *args: Any, **kwargs: Any) -> str:
            return ""

    answers = {
        "DOCX": {"title": "T", "content": "Body"},
        "PDF": {"title": "T", "content": "Body"},
        "HTML": {"title": "T", "content": "Body"},
        "PPTX": {"title": "T", "slides": [{"title": "S", "items": ["P"]}]},
        "JSON": {"title": "T", "content": {"a": 1}},
    }
    for fmt, payload in answers.items():
        llm = _CaptureLlm(payload)
        __import__("asyncio").run(
            synthesize_custom_payload(llm, fmt, {"case": {"a": "b"}}, None)
        )
        prompt = llm.prompts[0]
        assert "Preserve requested structure" in prompt
        assert "Do not change or substitute the requested output format" in prompt
        if fmt in {"DOCX", "PDF", "HTML"}:
            assert '"type": "table"' in prompt
            assert '"type": "image"' in prompt
        if fmt == "PPTX":
            assert '"table": {' in prompt
            assert '"image": {' in prompt
        if fmt == "JSON":
            assert "nested JSON object" in prompt


def test_generation_failure_propagates_instead_of_reporting_success() -> None:
    # A broken payload must raise, not be written as a successful document.
    with pytest.raises(DocumentError) as failure:
        compile_custom_document(
            fmt="CSV",
            payload={"headers": [], "rows": []},
            target=Path("unused.csv"),
        )
    assert failure.value.code == "CSV_INVALID"
