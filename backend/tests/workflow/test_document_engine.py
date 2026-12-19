"""Multi-format document engine + library service tests.

These tests use real DOCX/XLSX/PDF/JSON files. No PostgreSQL is required: the
repository is an in-memory fake and the service is pointed at a temporary
managed-storage root.
"""

from __future__ import annotations

import io
import json
import sys
import types
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import docx
import pytest
from openpyxl import Workbook, load_workbook
from reportlab.pdfgen import canvas

from langgraph.checkpoint.memory import MemorySaver

from src.ai_intent.budget import estimate_tokens
from src.ai_intent.config import CONTEXT_SAFETY_TOKENS, DEFAULT_NUM_CTX
from src.ai_intent.llm import LlmUnavailable
from src.ai_intent.untrusted import UNTRUSTED_DATA_SYSTEM
from src.audit.catalogue import find_forbidden_keys
from src.security.models import CurrentUser, Role
from src.standardization.utils import sha256_hex
from src.workflow.document_engine import (
    SYNTHESIS_OUTPUT_TOKENS,
    DocumentError,
    compile_custom_document,
    compile_document,
    echoes_the_shape,
    extract_template_schema,
    format_from_filename,
    preview_document,
    store_file,
    synthesize_custom_payload,
    synthesize_payload,
)
from src.workflow.document_routes import _audit
from src.workflow.document_service import DocumentService
from src.workflow.engine import WorkflowEngine
from src.workflow.outbound import resolve_plan
from src.workflow.config import get_workflow_settings

WS = str(get_workflow_settings().workspace_id)


def _user(role: Role = Role.OPERATOR, operator_id: str = "op-1") -> CurrentUser:
    return CurrentUser(
        user_id=operator_id,
        role=role,
        workspace_id=WS,
        email=f"{operator_id}@example.com",
        display_name=operator_id,
    )


def _docx_template() -> bytes:
    document = docx.Document()
    document.add_paragraph("Customer: {{customer_name}}")
    table = document.add_table(rows=3, cols=2)
    table.rows[0].cells[0].text = "{%tr for item in items %}"
    table.rows[1].cells[0].text = "{{item.name}}"
    table.rows[1].cells[1].text = "{{item.qty}}"
    table.rows[2].cells[0].text = "{%tr endfor %}"
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _xlsx_template() -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet["A1"] = "{{customer_name}}"
    sheet["A3"] = "{{items[].name}}"
    sheet["B3"] = "{{items[].qty}}"
    sheet["C4"] = "=SUM(B3:B10)"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _pdf_template() -> bytes:
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer)
    pdf.drawString(72, 720, "Invoice {{customer_name}}")
    pdf.drawString(72, 700, "Total {{total}}")
    pdf.save()
    return buffer.getvalue()


def _json_template() -> bytes:
    return json.dumps(
        {"customer": "{{customer_name}}", "items": [{"name": "{{item_name}}"}]}
    ).encode()


def _html_template() -> bytes:
    return (
        "<!doctype html><html><body><h1>Invoice {{customer_name}}</h1>"
        "<p>Total {{total}}</p></body></html>"
    ).encode()


@pytest.fixture
def managed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = (tmp_path / "managed").resolve()
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: root)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: root)
    return root


class _Repo:
    def __init__(self) -> None:
        self.templates: dict[str, dict[str, Any]] = {}
        self.generated: dict[str, dict[str, Any]] = {}

    async def create_template(self, **kwargs: Any) -> dict[str, Any]:
        template_id = f"tpl-{len(self.templates) + 1}"
        row = {
            "template_id": template_id,
            "workspace_id": kwargs["workspace_id"],
            "scope": kwargs["scope"],
            "operator_id": kwargs["operator_id"],
            "name": kwargs["name"],
            "description": kwargs["description"],
            "format": kwargs["fmt"],
            "storage_path": kwargs["storage_path"],
            "original_filename": kwargs["original_filename"],
            "size_bytes": kwargs["size_bytes"],
            "placeholders_json": json.dumps(kwargs["schema"]),
            "layout_blueprint_html": kwargs["layout_blueprint_html"],
            "created_by": kwargs["created_by"],
            "created_at": datetime.now(timezone.utc),
        }
        self.templates[template_id] = row
        return {
            "id": template_id,
            "name": row["name"],
            "description": row["description"],
            "scope": row["scope"],
            "format": row["format"],
            "sizeBytes": row["size_bytes"],
            "originalFilename": row["original_filename"],
            "placeholders": kwargs["schema"].get("placeholders", []),
            "loops": kwargs["schema"].get("loops", []),
            "placeholderCount": kwargs["schema"].get("placeholder_count", 0),
            "hasLayoutBlueprint": bool(row["layout_blueprint_html"]),
            "createdBy": row["created_by"],
            "createdAt": "2026-01-01T00:00:00.000Z",
            "kind": "template",
        }

    async def template_row(self, template_id: str) -> dict[str, Any] | None:
        return self.templates.get(template_id)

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


class _Llm:
    model_name = "fake-doc-model"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def generate_json(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        return {
            "customer_name": "ACME",
            "items": [{"name": "Pen", "qty": 2}, {"name": "Ink", "qty": 1}],
            "total": "42",
            "item_name": "Pen",
        }


@pytest.mark.anyio
async def test_docx_schema_and_table_loop_compilation(tmp_path: Path) -> None:
    data = _docx_template()
    schema = extract_template_schema("DOCX", data, "invoice.docx")
    assert [item["key"] for item in schema["placeholders"]] == ["customer_name"]
    assert schema["loops"][0]["name"] == "items"
    assert [field["key"] for field in schema["loops"][0]["fields"]] == ["name", "qty"]

    target = tmp_path / "filled.docx"
    compile_document(
        fmt="DOCX",
        template_data=data,
        schema=schema,
        payload={
            "customer_name": "ACME",
            "items": [{"name": "Pen", "qty": 2}, {"name": "Ink", "qty": 1}],
        },
        target=target,
    )
    rendered = docx.Document(str(target))
    assert rendered.paragraphs[0].text == "Customer: ACME"
    assert [[cell.text for cell in row.cells] for row in rendered.tables[0].rows] == [
        ["Pen", "2"],
        ["Ink", "1"],
    ]


@pytest.mark.anyio
async def test_xlsx_expands_rows_and_preserves_formulas(tmp_path: Path) -> None:
    data = _xlsx_template()
    schema = extract_template_schema("XLSX", data, "invoice.xlsx")
    target = tmp_path / "filled.xlsx"
    compile_document(
        fmt="XLSX",
        template_data=data,
        schema=schema,
        payload={
            "customer_name": "ACME",
            "items": [{"name": "Pen", "qty": 2}, {"name": "Ink", "qty": 1}],
        },
        target=target,
    )
    sheet = load_workbook(target, data_only=False).active
    assert sheet["A1"].value == "ACME"
    assert [sheet["A3"].value, sheet["B3"].value] == ["Pen", 2]
    assert [sheet["A4"].value, sheet["B4"].value] == ["Ink", 1]
    assert str(sheet["C5"].value).startswith("=SUM(")


@pytest.mark.anyio
async def test_pdf_and_json_compilation(tmp_path: Path) -> None:
    pdf_data = _pdf_template()
    pdf_schema = extract_template_schema("PDF", pdf_data, "invoice.pdf")
    assert {item["key"] for item in pdf_schema["placeholders"]} == {
        "customer_name",
        "total",
    }
    pdf_target = tmp_path / "filled.pdf"
    pdf_result = compile_document(
        fmt="PDF",
        template_data=pdf_data,
        schema=pdf_schema,
        payload={"customer_name": "ACME", "total": "42"},
        target=pdf_target,
    )
    assert pdf_result.size > 0
    assert pdf_target.read_bytes().startswith(b"%PDF")

    json_data = _json_template()
    json_schema = extract_template_schema("JSON", json_data, "invoice.json")
    json_target = tmp_path / "filled.json"
    compile_document(
        fmt="JSON",
        template_data=json_data,
        schema=json_schema,
        payload={"customer_name": "ACME", "item_name": "Pen"},
        target=json_target,
    )
    assert json.loads(json_target.read_text()) == {
        "customer": "ACME",
        "items": [{"name": "Pen"}],
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("filename", "data", "fmt"),
    [
        ("invoice.docx", _docx_template(), "DOCX"),
        ("invoice.xlsx", _xlsx_template(), "XLSX"),
        ("invoice.pdf", _pdf_template(), "PDF"),
        ("invoice.json", _json_template(), "JSON"),
        ("invoice.html", _html_template(), "HTML"),
    ],
    # Short ids: the default id embeds the file bytes, which exceeds Windows'
    # environment-variable limit when pytest sets PYTEST_CURRENT_TEST.
    ids=["docx", "xlsx", "pdf", "json", "html"],
)
async def test_upload_detects_placeholders_for_every_format(
    managed: Path, filename: str, data: bytes, fmt: str
) -> None:
    repo = _Repo()
    service = DocumentService(repo, _Llm())
    record = await service.upload_template(
        _user(Role.OPERATOR),
        filename=filename,
        data=data,
        scope="PERSONAL",
    )
    assert record["format"] == fmt
    assert record["scope"] == "PERSONAL"
    assert record["placeholderCount"] >= 1


@pytest.mark.anyio
async def test_workspace_upload_requires_admin(managed: Path) -> None:
    repo = _Repo()
    service = DocumentService(repo, _Llm())
    with pytest.raises(DocumentError) as error:
        await service.upload_template(
            _user(Role.OPERATOR),
            filename="invoice.docx",
            data=_docx_template(),
            scope="WORKSPACE",
        )
    assert error.value.code == "DOCUMENT_SCOPE_FORBIDDEN"
    assert error.value.status_code == 403
    assert repo.templates == {}

    record = await service.upload_template(
        _user(Role.ADMIN),
        filename="invoice.docx",
        data=_docx_template(),
        scope="WORKSPACE",
        name="Invoice",
    )
    assert record["scope"] == "WORKSPACE"
    assert record["placeholderCount"] == 1
    assert any(managed.rglob("*.docx"))


@pytest.mark.anyio
async def test_workflow_generation_returns_attachment_compatible_artifact(
    managed: Path,
) -> None:
    repo = _Repo()
    data = _docx_template()
    storage_path = store_file(
        kind="templates", workspace_id=WS, fmt="DOCX", data=data
    )
    schema = extract_template_schema("DOCX", data, "invoice.docx")
    repo.templates["tpl-1"] = {
        "template_id": "tpl-1",
        "workspace_id": WS,
        "scope": "PERSONAL",
        "operator_id": "op-1",
        "name": "Invoice",
        "format": "DOCX",
        "storage_path": storage_path,
        "placeholders_json": json.dumps(schema),
        "layout_blueprint_html": None,
        "size_bytes": len(data),
    }
    service = DocumentService(repo, _Llm())
    result = await service.generate_for_workflow(
        template_id="tpl-1",
        state={
            "instanceId": "instance-1",
            "operatorId": "op-1",
            "operatorRole": "OPERATOR",
            "input": {"customer_name": "ACME"},
            "events": [],
        },
        output_scope="PERSONAL",
        filename_pattern="Invoice_{{customer_name}}",
        instructions="Use the supplied customer.",
    )
    assert result["format"] == "DOCX"
    assert result["fileName"] == "Invoice_ACME.docx"
    assert result["documentId"] == result["id"]
    assert Path(result["file"]).is_file()
    assert result["usedAi"] is True
    assert result["workflowInstanceId"] == "instance-1"


@pytest.mark.anyio
async def test_workspace_output_requires_admin_role(managed: Path) -> None:
    repo = _Repo()
    data = _docx_template()
    storage_path = store_file(
        kind="templates", workspace_id=WS, fmt="DOCX", data=data
    )
    repo.templates["tpl-1"] = {
        "template_id": "tpl-1",
        "workspace_id": WS,
        "scope": "PERSONAL",
        "operator_id": "op-1",
        "name": "Invoice",
        "format": "DOCX",
        "storage_path": storage_path,
        "placeholders_json": json.dumps(extract_template_schema("DOCX", data)),
        "layout_blueprint_html": None,
        "size_bytes": len(data),
    }
    service = DocumentService(repo, _Llm())
    with pytest.raises(DocumentError) as error:
        await service.generate_for_workflow(
            template_id="tpl-1",
            state={
                "instanceId": "instance-1",
                "operatorId": "op-1",
                "operatorRole": "OPERATOR",
                "input": {},
                "events": [],
            },
            output_scope="WORKSPACE",
            filename_pattern="Invoice",
            instructions=None,
        )
    assert error.value.code == "DOCUMENT_SCOPE_FORBIDDEN"


@pytest.mark.anyio
async def test_document_step_attachment_reaches_gmail_delivery(tmp_path: Path) -> None:
    output = tmp_path / "generated.docx"
    output.write_bytes(_docx_template())

    document_id = "11111111-1111-4111-8111-111111111111"

    class _Documents:
        async def generate_for_workflow(self, **_kwargs: Any) -> dict[str, Any]:
            return {
                "id": document_id,
                "documentId": document_id,
                "file": str(output),
                "fileName": "Invoice_ACME.docx",
                "mimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "format": "DOCX",
                "bytes": len(output.read_bytes()),
                "documentHash": "a" * 64,
                "sizeBytes": len(output.read_bytes()),
                "scope": "PERSONAL",
                "templateId": "tpl-1",
                "placeholderCount": 1,
            }

    class _LlmWithText(_Llm):
        async def generate_text(self, *_args: Any, **_kwargs: Any) -> str:
            return "Case summary"

    import src.workflow.outbound as outbound

    original = outbound.resolve_document
    outbound.resolve_document = lambda _path: output
    try:
        engine = WorkflowEngine(
            checkpointer=MemorySaver(),
            llm=_LlmWithText(),
            vault=None,
            document_service=_Documents(),  # type: ignore[arg-type]
        )
        state = {
            "instanceId": "instance-doc-1",
            "operatorId": "op-1",
            "operatorRole": "OPERATOR",
            "templateName": "Document delivery",
            "input": {"customer_name": "ACME"},
            "steps": [
                {"id": "doc-1", "name": "Invoice", "type": "document", "config": {"templateId": "tpl-1"}},
                {
                    "id": "send-1",
                    "name": "Send",
                    "type": "gmail",
                    "config": {
                        "recipientMode": "manual",
                        "emailRecipient": "a@example.com",
                        "attachGenerated": True,
                    },
                },
            ],
            "cursor": 0,
            "outcome": "RUNNING",
            "finalStatus": None,
            "failureCode": None,
            "events": [],
        }
        await engine.start(state)
        await engine.resume("instance-doc-1", {"approved": True, "by": "op-1"})
        delivered = await engine.resume(
            "instance-doc-1", {"approved": True, "by": "op-1"}
        )
    finally:
        outbound.resolve_document = original
    send = next(event for event in delivered["events"] if event["stepType"] == "gmail")
    assert send["status"] == "COMPLETED"
    assert send["result"]["attachmentCount"] == 1
    assert send["result"]["attachmentIds"] == [document_id]


class _Audit:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def log_event(self, **kwargs: Any) -> None:
        self.events.append(kwargs)


@pytest.mark.anyio
async def test_document_audit_details_exclude_content_and_pii() -> None:
    audit = _Audit()
    await _audit(
        audit,  # type: ignore[arg-type]
        _user(Role.ADMIN),
        "DOCUMENT_GENERATED",
        target="generated_document:doc-1",
        details={
            "document_id": "doc-1",
            "template_id": "tpl-1",
            "scope": "PERSONAL",
            "format": "DOCX",
            "size_bytes": 123,
            "placeholder_count": 2,
        },
    )
    assert len(audit.events) == 1
    details = audit.events[0]["details"]
    assert find_forbidden_keys(details) == []
    assert "ACME" not in json.dumps(details)
    assert "a@example.com" not in json.dumps(details)


@pytest.mark.anyio
async def test_generated_attachment_toggle_on_terminal_plan(tmp_path: Path) -> None:
    output = tmp_path / "generated.docx"
    output.write_bytes(_docx_template())
    events = [
        {
            "stepType": "document",
            "status": "COMPLETED",
            "result": {
                "file": str(output),
                "fileName": "Invoice_ACME.docx",
                "documentId": "doc-1",
                "format": "DOCX",
            },
        }
    ]
    import src.workflow.outbound as outbound

    original = outbound.resolve_document
    outbound.resolve_document = lambda _path: output
    try:
        attached = resolve_plan(
            {
                "type": "gmail",
                "config": {
                    "recipientMode": "manual",
                    "emailRecipient": "a@example.com",
                    "attachGenerated": True,
                },
            },
            case_input={},
            ai_text="",
            prior_events=events,
        )
        skipped = resolve_plan(
            {
                "type": "gmail",
                "config": {
                    "recipientMode": "manual",
                    "emailRecipient": "a@example.com",
                    "attachGenerated": False,
                },
            },
            case_input={},
            ai_text="",
            prior_events=events,
        )
    finally:
        outbound.resolve_document = original
    assert len(attached.deliverables) == 1
    assert attached.deliverables[0][1] == "Invoice_ACME.docx"
    assert skipped.deliverables == ()


# ---------------------------------------------------------------------------
# Custom generation (no uploaded template): the prompt asks for the case's real
# values, and an answer that copies the prompt's example is never compiled
# ---------------------------------------------------------------------------

CASE = {"complainant": "A. Rahman", "issue": "blocked drain"}


class _PayloadLlm:
    """Returns the answer a test chose, or fails like a stopped Ollama."""

    model_name = "payload-model"

    def __init__(self, payload: Any = None, *, unavailable: bool = False) -> None:
        self.payload = payload
        self.unavailable = unavailable
        self.prompts: list[str] = []

    async def generate_json(self, prompt: str, **_kwargs: Any) -> Any:
        self.prompts.append(prompt)
        if self.unavailable:
            raise LlmUnavailable("OLLAMA_UNAVAILABLE")
        return self.payload


class _SequenceLlm:
    """Returns one chosen answer per call, so a repair retry can be checked."""

    model_name = "payload-model"

    def __init__(self, payloads: list[Any]) -> None:
        self.payloads = list(payloads)
        self.prompts: list[str] = []

    async def generate_json(self, prompt: str, **_kwargs: Any) -> Any:
        self.prompts.append(prompt)
        index = len(self.prompts) - 1
        if index >= len(self.payloads):
            raise AssertionError("The model was called more times than expected.")
        return self.payloads[index]


@pytest.mark.anyio
async def test_the_custom_xlsx_prompt_asks_for_real_values() -> None:
    payload = {"title": "Complaint summary", "headers": ["Complainant"], "rows": [["A. Rahman"]]}
    llm = _PayloadLlm(payload)

    answer, used_ai, model = await synthesize_custom_payload(llm, "XLSX", {"case": CASE}, None)

    assert answer == payload
    assert used_ai is True
    assert model == "payload-model"
    prompt = llm.prompts[0]
    # A live model copied the prompt's example cells (headers ["Column"], rows
    # [["value"]]) instead of the case, so the prompt no longer shows any.
    assert '"Column"' not in prompt
    assert '"value"' not in prompt
    assert "real column name" in prompt
    assert "Never copy" in prompt
    assert "blocked drain" in prompt


@pytest.mark.anyio
async def test_the_custom_xlsx_prompt_describes_multiple_worksheets() -> None:
    payload = {
        "title": "Complaint summary",
        "sheets": [
            {
                "name": "Employees",
                "headers": ["Complainant"],
                "rows": [["A. Rahman"]],
            }
        ],
    }
    llm = _PayloadLlm(payload)

    answer, used_ai, model = await synthesize_custom_payload(
        llm, "XLSX", {"case": CASE}, "Use separate worksheets for each table."
    )

    assert answer == payload
    assert used_ai is True
    assert model == "payload-model"
    prompt = llm.prompts[0]
    assert '"sheets"' in prompt
    assert '"name": "<worksheet name>"' in prompt
    assert 'one object in "sheets" for each worksheet' in prompt
    assert "different name" in prompt
    assert "Do not return only the first worksheet." in prompt
    assert "return three objects in \"sheets\"" in prompt
    assert "Reminder: list every requested worksheet as its own object in \"sheets\"." in prompt
    assert '"Column"' not in prompt
    assert '"value"' not in prompt
    assert "Use separate worksheets for each table." in prompt


@pytest.mark.anyio
async def test_a_custom_xlsx_answer_that_copies_the_example_falls_back() -> None:
    llm = _PayloadLlm({"title": "T", "headers": ["Column"], "rows": [["value"]]})

    answer, used_ai, model = await synthesize_custom_payload(llm, "XLSX", {"case": CASE}, None)

    assert used_ai is False
    assert model is None
    assert answer["headers"] == list(CASE.keys())
    assert answer["rows"] == [list(CASE.values())]


@pytest.mark.anyio
async def test_a_multisheet_xlsx_answer_that_copies_the_example_falls_back() -> None:
    llm = _PayloadLlm(
        {
            "title": "T",
            "sheets": [
                {"name": "Employees", "headers": ["Column"], "rows": [["value"]]},
                {"name": "Summary", "headers": ["Header", "Value"], "rows": []},
            ],
        }
    )

    answer, used_ai, model = await synthesize_custom_payload(llm, "XLSX", {"case": CASE}, None)

    assert used_ai is False
    assert model is None
    assert answer["headers"] == list(CASE.keys())
    assert answer["rows"] == [list(CASE.values())]


@pytest.mark.anyio
async def test_a_missing_requested_worksheet_is_repaired_once() -> None:
    instructions = "Create three worksheets named Employees, Expenses, and Summary."
    employees = {"name": "Employees", "headers": ["Name"], "rows": [["A. Rahman"]]}
    expenses = {
        "name": "Expenses",
        "headers": ["Item", "Amount"],
        "rows": [["Travel", "50"]],
    }
    summary = {
        "name": "Summary",
        "headers": ["Label", "Value"],
        "rows": [["Total", "50"]],
    }
    first = {"title": "Report", "sheets": [employees, expenses]}
    repaired = {"title": "Report", "sheets": [employees, expenses, summary]}
    llm = _SequenceLlm([first, repaired])

    answer, used_ai, model = await synthesize_custom_payload(
        llm, "XLSX", {"case": CASE}, instructions
    )

    assert answer == repaired
    assert used_ai is True
    assert model == "payload-model"
    assert len(llm.prompts) == 2
    assert "Repair the answer" in llm.prompts[1]
    assert "Missing requested worksheet(s): Summary." in llm.prompts[1]


@pytest.mark.anyio
async def test_the_multisheet_xlsx_repair_is_bounded_before_the_fallback() -> None:
    instructions = "Create two worksheets: Employees and Summary."
    incomplete = {
        "title": "Report",
        "sheets": [{"name": "Employees", "headers": ["Name"], "rows": [["A. Rahman"]]}],
    }
    llm = _SequenceLlm([incomplete, incomplete])

    answer, used_ai, model = await synthesize_custom_payload(
        llm, "XLSX", {"case": CASE}, instructions
    )

    assert len(llm.prompts) == 2
    assert used_ai is False
    assert model is None
    assert answer["headers"] == list(CASE.keys())
    assert answer["rows"] == [list(CASE.values())]


@pytest.mark.anyio
async def test_bad_requested_sheet_headers_are_repaired_once() -> None:
    instructions = "Create two worksheets: Employees and Summary."
    bad = {
        "title": "Report",
        "sheets": [
            {"name": "Employees", "headers": "not a list", "rows": []},
            {"name": "Summary", "headers": ["Label"], "rows": [["Total"]]},
        ],
    }
    repaired = {
        "title": "Report",
        "sheets": [
            {"name": "Employees", "headers": ["Name"], "rows": [["A. Rahman"]]},
            {"name": "Summary", "headers": ["Label"], "rows": [["Total"]]},
        ],
    }
    llm = _SequenceLlm([bad, repaired])

    answer, used_ai, model = await synthesize_custom_payload(
        llm, "XLSX", {"case": CASE}, instructions
    )

    assert answer == repaired
    assert used_ai is True
    assert model == "payload-model"
    assert len(llm.prompts) == 2
    assert "Worksheet 'Employees' headers must be a list." in llm.prompts[1]


@pytest.mark.anyio
async def test_invalid_requested_sheet_row_shape_is_repaired_once() -> None:
    instructions = "Create two worksheets: Employees and Summary."
    bad = {
        "title": "Report",
        "sheets": [
            {"name": "Employees", "headers": ["Name"], "rows": ["not a row"]},
            {"name": "Summary", "headers": ["Label"], "rows": [["Total"]]},
        ],
    }
    repaired = {
        "title": "Report",
        "sheets": [
            {"name": "Employees", "headers": ["Name"], "rows": [["A. Rahman"]]},
            {"name": "Summary", "headers": ["Label"], "rows": [["Total"]]},
        ],
    }
    llm = _SequenceLlm([bad, repaired])

    answer, used_ai, model = await synthesize_custom_payload(
        llm, "XLSX", {"case": CASE}, instructions
    )

    assert answer == repaired
    assert used_ai is True
    assert model == "payload-model"
    assert len(llm.prompts) == 2
    assert "Worksheet 'Employees' row 1 must be a list of cells." in llm.prompts[1]


@pytest.mark.anyio
async def test_the_custom_document_degrades_when_the_model_is_down() -> None:
    llm = _PayloadLlm(unavailable=True)

    _, used_ai, model = await synthesize_custom_payload(llm, "XLSX", {"case": CASE}, None)

    assert used_ai is False
    assert model is None


def test_echoes_the_shape_only_matches_the_example_words() -> None:
    assert echoes_the_shape({"headers": ["Column"]}) is True
    assert echoes_the_shape({"headers": ["Column name", "Header"]}) is True
    assert echoes_the_shape({"headers": ["Complainant"]}) is False
    assert echoes_the_shape({"headers": ["Column", "Complainant"]}) is False
    assert echoes_the_shape({"headers": []}) is False
    assert echoes_the_shape({"title": "Column"}) is False
    assert echoes_the_shape({"sheets": [{"name": "One", "headers": ["Column"]}]}) is True
    assert (
        echoes_the_shape(
            {
                "sheets": [
                    {"name": "One", "headers": ["Column"], "rows": [["value"]]},
                    {"name": "Two", "headers": ["Field", "Value"], "rows": []},
                ]
            }
        )
        is True
    )
    assert (
        echoes_the_shape(
            {
                "sheets": [
                    {"name": "One", "headers": ["Column"]},
                    {"name": "Two", "headers": ["Complainant"]},
                ]
            }
        )
        is False
    )
    assert (
        echoes_the_shape(
            {
                "sheets": [
                    {"name": "One", "headers": []},
                    {"name": "Two", "headers": ["Header"]},
                ]
            }
        )
        is True
    )
    assert echoes_the_shape({"sheets": [{"name": "One"}]}) is False


def test_a_custom_docx_compiles_its_title_and_paragraphs(tmp_path: Path) -> None:
    payload = {"title": "Complaint report", "content": "A. Rahman reported a blocked drain."}
    target = tmp_path / "custom.docx"

    compiled = compile_custom_document(fmt="DOCX", payload=payload, target=target)

    document = docx.Document(str(target))
    texts = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
    assert texts[0] == "Complaint report"
    assert "A. Rahman reported a blocked drain." in texts
    assert compiled.size == target.stat().st_size


def test_a_custom_xlsx_compiles_its_headers_and_rows(tmp_path: Path) -> None:
    payload = {
        "title": "Complaint summary",
        "headers": ["Complainant", "Issue"],
        "rows": [["A. Rahman", "blocked drain"]],
    }
    target = tmp_path / "custom.xlsx"

    compile_custom_document(fmt="XLSX", payload=payload, target=target)

    sheet = load_workbook(target).active
    assert sheet.cell(row=1, column=1).value == "Complaint summary"
    assert sheet.cell(row=2, column=1).value == "Complainant"
    assert sheet.cell(row=2, column=2).value == "Issue"
    assert sheet.cell(row=3, column=1).value == "A. Rahman"
    assert sheet.cell(row=3, column=2).value == "blocked drain"


def test_a_custom_pdf_compiles_its_content_to_a_readable_pdf(tmp_path: Path) -> None:
    payload = {
        "title": "Complaint report",
        "subtitle": "A. Rahman",
        "content": "A. Rahman reported a blocked drain.",
    }
    target = tmp_path / "custom.pdf"

    compiled = compile_custom_document(fmt="PDF", payload=payload, target=target)

    data = target.read_bytes()
    assert data.startswith(b"%PDF")
    assert compiled.path == target
    assert compiled.file_name == "custom.pdf"
    assert compiled.format == "PDF"
    assert compiled.mime_type == "application/pdf"
    assert compiled.size == len(data)
    assert compiled.document_hash == sha256_hex(data)
    preview = preview_document("PDF", data)
    assert preview["format"] == "PDF"
    assert "blocked drain" in preview["text"]


def test_custom_pdf_fallback_keeps_title_when_weasyprint_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _UnavailableHtml:
        def __init__(self, *args, **kwargs) -> None:
            raise RuntimeError("WeasyPrint is unavailable")

    monkeypatch.setitem(
        sys.modules, "weasyprint", types.SimpleNamespace(HTML=_UnavailableHtml)
    )
    payload = {
        "title": "Complaint report",
        "content": "A. Rahman reported a blocked drain.",
    }
    target = tmp_path / "fallback.pdf"

    compiled = compile_custom_document(fmt="PDF", payload=payload, target=target)

    data = target.read_bytes()
    assert data.startswith(b"%PDF")
    assert compiled.document_hash == sha256_hex(data)
    text = preview_document("PDF", data)["text"]
    assert "Complaint report" in text
    assert "A. Rahman reported a blocked drain." in text


@pytest.mark.anyio
async def test_document_synthesis_uses_the_bounded_answer_and_fits_the_window() -> None:
    class _RecordingLlm:
        model_name = "recording-model"

        def __init__(self) -> None:
            self.prompts: list[str] = []
            self.options: list[dict[str, Any]] = []

        async def generate_json(self, prompt: str, **kwargs: Any) -> Any:
            self.prompts.append(prompt)
            self.options.append(kwargs)
            if "Required shape" in prompt:
                return {
                    "title": "IndAss summary",
                    "content": [{"type": "paragraph", "text": "Short summary."}],
                }
            return {"summary": "Short summary.", "_suggested_filename": "IndAss_Summary"}

    long_text = "IndAss Ethics covers academic integrity and assessment rules. " * 400
    context = {
        "case": {"course": "SSE4202-2", "intake.intake-1": long_text},
    }
    llm = _RecordingLlm()

    payload, used_ai, model = await synthesize_custom_payload(
        llm, "PDF", context, "Summarise the attached file into PDF"
    )

    assert used_ai is True
    assert model == "recording-model"
    assert payload["title"] == "IndAss summary"
    assert llm.options[0]["output_tokens"] == SYNTHESIS_OUTPUT_TOKENS
    prompt_tokens = estimate_tokens(UNTRUSTED_DATA_SYSTEM) + estimate_tokens(
        llm.prompts[0]
    )
    assert (
        prompt_tokens + SYNTHESIS_OUTPUT_TOKENS + CONTEXT_SAFETY_TOKENS
        <= DEFAULT_NUM_CTX
    )
    assert "SSE4202-2" in llm.prompts[0]

    schema = {"placeholders": [{"key": "summary"}], "loops": [], "format": "PDF"}
    llm = _RecordingLlm()
    payload, used_ai, _ = await synthesize_payload(
        llm, schema, context, "Summarise the attached file into PDF"
    )

    assert used_ai is True
    assert payload["summary"] == "Short summary."
    assert llm.options[0]["output_tokens"] == SYNTHESIS_OUTPUT_TOKENS
    prompt_tokens = estimate_tokens(UNTRUSTED_DATA_SYSTEM) + estimate_tokens(
        llm.prompts[0]
    )
    assert (
        prompt_tokens + SYNTHESIS_OUTPUT_TOKENS + CONTEXT_SAFETY_TOKENS
        <= DEFAULT_NUM_CTX
    )


@pytest.mark.anyio
async def test_long_intake_fallback_compiles_to_a_valid_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _UnavailableHtml:
        def __init__(self, *args, **kwargs) -> None:
            raise RuntimeError("WeasyPrint is unavailable")

    monkeypatch.setitem(
        sys.modules, "weasyprint", types.SimpleNamespace(HTML=_UnavailableHtml)
    )
    long_text = (
        "IndAss Ethics covers academic integrity and assessment rules. " * 60
    )[:3900].rstrip() + " END-MARKER"
    llm = _PayloadLlm(unavailable=True)

    payload, used_ai, model = await synthesize_custom_payload(
        llm,
        "PDF",
        {"case": {"intake.intake-1": long_text}},
        "Summarise the attached file into PDF",
    )

    assert used_ai is False
    assert model is None
    assert all(
        block.get("type") != "table"
        or all(len(cell) <= 400 for row in block.get("rows") or [] for cell in row)
        for block in payload["content"]
    )
    target = tmp_path / "long-intake.pdf"
    compiled = compile_custom_document(fmt="PDF", payload=payload, target=target)
    data = target.read_bytes()
    assert data.startswith(b"%PDF")
    assert compiled.size == len(data)
    preview = preview_document("PDF", data)
    assert preview["format"] == "PDF"
    assert "Case summary" in preview["text"]
    assert "IndAss Ethics" in preview["text"]
    assert "END-MARKER" in preview["text"]


def test_custom_pdf_fallback_splits_a_long_table_cell_across_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _UnavailableHtml:
        def __init__(self, *args, **kwargs) -> None:
            raise RuntimeError("WeasyPrint is unavailable")

    monkeypatch.setitem(
        sys.modules, "weasyprint", types.SimpleNamespace(HTML=_UnavailableHtml)
    )
    long_text = (
        "IndAss Ethics covers academic integrity and assessment rules. " * 60
    )[:3900].rstrip() + " END-MARKER"
    payload = {
        "title": "Case document",
        "content": [
            {"type": "heading", "level": 2, "text": "Case summary"},
            {
                "type": "table",
                "headers": ["Field", "Value"],
                "rows": [["intake.intake-1", long_text]],
            },
        ],
    }
    target = tmp_path / "long-cell.pdf"

    compiled = compile_custom_document(fmt="PDF", payload=payload, target=target)

    data = target.read_bytes()
    assert data.startswith(b"%PDF")
    assert compiled.size == len(data)
    preview = preview_document("PDF", data)
    assert "Case summary" in preview["text"]
    assert "END-MARKER" in preview["text"]


def test_a_custom_json_compiles_structured_content(tmp_path: Path) -> None:
    payload = {
        "title": "Complaint summary",
        "content": {"complainant": "A. Rahman", "issues": ["blocked drain"]},
    }
    target = tmp_path / "custom.json"

    compiled = compile_custom_document(fmt="JSON", payload=payload, target=target)

    data = target.read_bytes()
    assert json.loads(data.decode("utf-8")) == payload
    assert compiled.path == target
    assert compiled.file_name == "custom.json"
    assert compiled.format == "JSON"
    assert compiled.mime_type == "application/json"
    assert compiled.size == len(data)
    assert compiled.document_hash == sha256_hex(data)
    preview = preview_document("JSON", data)
    assert preview["format"] == "JSON"
    assert "blocked drain" in preview["text"]


_WORD_XML = (
    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    '<w:body><w:p><w:r><w:t>{{name}}</w:t></w:r></w:p></w:body></w:document>'
)


def _docx_zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("fmt", "filename", "data"),
    [
        ("DOCX", "fake.docx", b"plain text, not an Office package"),
        ("XLSX", "fake.xlsx", b"%PDF-1.4 not a workbook"),
        ("PDF", "fake.pdf", b"PK\x03\x04 not a pdf"),
        ("JSON", "fake.json", b"plain text, not json"),
        ("JSON", "binary.json", b"\x00\x01\x02"),
        ("HTML", "fake.html", b"plain text, not html"),
    ],
)
def test_upload_rejects_files_with_a_wrong_signature(
    fmt: str, filename: str, data: bytes
) -> None:
    with pytest.raises(DocumentError) as error:
        extract_template_schema(fmt, data, filename)
    assert error.value.code == "DOCUMENT_SIGNATURE_INVALID"
    assert error.value.status_code == 422


@pytest.mark.parametrize(
    "filename",
    ["invoice.docm", "invoice.dotm", "invoice.xlsm", "invoice.xltm", "invoice.pptm"],
)
def test_macro_enabled_template_extensions_are_rejected(filename: str) -> None:
    with pytest.raises(DocumentError) as error:
        format_from_filename(filename)
    assert error.value.code == "DOCUMENT_MACRO_REJECTED"


def test_docx_with_a_vba_project_is_rejected() -> None:
    data = _docx_zip(
        {
            "word/document.xml": _WORD_XML.encode(),
            "word/vbaProject.bin": b"macro payload",
        }
    )
    with pytest.raises(DocumentError) as error:
        extract_template_schema("DOCX", data, "invoice.docx")
    assert error.value.code == "DOCUMENT_MACRO_REJECTED"


def test_xlsx_with_macro_enabled_content_type_is_rejected() -> None:
    data = _docx_zip(
        {
            "[Content_Types].xml": (
                b'<Types><Override PartName="/xl/workbook.xml" '
                b'ContentType="application/vnd.ms-excel.sheet.macroEnabled.main+xml"/></Types>'
            ),
            "xl/workbook.xml": b"<workbook/>",
        }
    )
    with pytest.raises(DocumentError) as error:
        extract_template_schema("XLSX", data, "invoice.xlsx")
    assert error.value.code == "DOCUMENT_MACRO_REJECTED"


def test_pptx_with_a_vba_project_is_rejected() -> None:
    data = _docx_zip({"ppt/vbaProject.bin": b"macro payload"})
    with pytest.raises(DocumentError) as error:
        extract_template_schema("PPTX", data, "slides.pptx")
    assert error.value.code == "DOCUMENT_MACRO_REJECTED"


def test_pptx_archive_expansion_limit_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.workflow.document_engine.MAX_UNPACKED_BYTES", 1024)
    data = _docx_zip({"ppt/slides/slide1.xml": b"<p>" + b"A" * 1500 + b"</p>"})
    with pytest.raises(DocumentError) as error:
        extract_template_schema("PPTX", data, "slides.pptx")
    assert error.value.code == "DOCUMENT_ARCHIVE_TOO_LARGE"
    assert error.value.status_code == 413


def test_archive_with_too_many_parts_is_rejected() -> None:
    entries = {"word/document.xml": _WORD_XML.encode()}
    for index in range(2000):
        entries[f"word/extra{index}.xml"] = b"<x/>"
    data = _docx_zip(entries)
    with pytest.raises(DocumentError) as error:
        extract_template_schema("DOCX", data, "invoice.docx")
    assert error.value.code == "DOCUMENT_ARCHIVE_TOO_MANY_FILES"


def test_archive_that_unpacks_beyond_the_size_limit_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.workflow.document_engine.MAX_UNPACKED_BYTES", 1024)
    data = _docx_zip({"word/document.xml": (_WORD_XML + " " + "A" * 1500).encode()})
    with pytest.raises(DocumentError) as error:
        extract_template_schema("DOCX", data, "invoice.docx")
    assert error.value.code == "DOCUMENT_ARCHIVE_TOO_LARGE"
    assert error.value.status_code == 413


def test_archive_with_an_unsafe_compression_ratio_is_rejected() -> None:
    data = _docx_zip({"word/document.xml": b"{{name}}" + b"A" * 200_000})
    with pytest.raises(DocumentError) as error:
        extract_template_schema("DOCX", data, "invoice.docx")
    assert error.value.code == "DOCUMENT_ARCHIVE_COMPRESSION_RATIO"


class _FakeInfo:
    def __init__(self, real: zipfile.ZipInfo) -> None:
        self.filename = real.filename
        self.file_size = 1
        self.compress_size = real.compress_size
        self._directory = real.is_dir()

    def is_dir(self) -> bool:
        return self._directory


class _HeaderLyingArchive:
    """Wraps a real ZIP and reports tiny sizes in its headers."""

    def __init__(self, inner: zipfile.ZipFile) -> None:
        self._inner = inner
        self._real = {info.filename: info for info in inner.infolist()}

    def __enter__(self) -> "_HeaderLyingArchive":
        return self

    def __exit__(self, *_exc: object) -> bool:
        self._inner.close()
        return False

    def infolist(self) -> list[_FakeInfo]:
        return [_FakeInfo(info) for info in self._inner.infolist()]

    def open(self, item: str | zipfile.ZipInfo) -> Any:
        name = item if isinstance(item, str) else item.filename
        return self._inner.open(self._real[name])

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _lie_about_zip_sizes(monkeypatch: pytest.MonkeyPatch) -> None:
    original = zipfile.ZipFile

    def factory(*args: Any, **kwargs: Any) -> _HeaderLyingArchive:
        return _HeaderLyingArchive(original(*args, **kwargs))

    monkeypatch.setattr("src.workflow.document_engine.zipfile.ZipFile", factory)


def test_actual_compressed_bytes_reject_a_forged_docx_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _lie_about_zip_sizes(monkeypatch)
    data = _docx_zip({"word/document.xml": b"{{name}}" + b"A" * 200_000})
    with pytest.raises(DocumentError) as error:
        extract_template_schema("DOCX", data, "invoice.docx")
    assert error.value.code == "DOCUMENT_ARCHIVE_COMPRESSION_RATIO"


def test_directory_like_part_with_payload_is_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _lie_about_zip_sizes(monkeypatch)
    data = _docx_zip(
        {
            "word/document.xml": _WORD_XML.encode(),
            "word/": b"A" * 200_000,
        }
    )
    with pytest.raises(DocumentError) as error:
        extract_template_schema("DOCX", data, "invoice.docx")
    assert error.value.code == "DOCUMENT_ARCHIVE_COMPRESSION_RATIO"


def test_actual_unpacked_bytes_reject_a_forged_xlsx_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.workflow.document_engine.MAX_UNPACKED_BYTES", 1024)
    _lie_about_zip_sizes(monkeypatch)
    workbook = Workbook()
    workbook.active["A1"] = "x" * 50
    buffer = io.BytesIO()
    workbook.save(buffer)
    with pytest.raises(DocumentError) as error:
        extract_template_schema("XLSX", buffer.getvalue(), "invoice.xlsx")
    assert error.value.code == "DOCUMENT_ARCHIVE_TOO_LARGE"
    assert error.value.status_code == 413


def test_actual_compressed_bytes_reject_a_forged_xlsx_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _lie_about_zip_sizes(monkeypatch)
    data = _docx_zip({"xl/worksheets/sheet1.xml": b"<x>" + b"A" * 200_000})
    with pytest.raises(DocumentError) as error:
        extract_template_schema("XLSX", data, "invoice.xlsx")
    assert error.value.code == "DOCUMENT_ARCHIVE_COMPRESSION_RATIO"


@pytest.mark.parametrize(
    ("fmt", "filename"),
    [("DOCX", "corrupt.docx"), ("XLSX", "corrupt.xlsx")],
)
def test_corrupt_office_package_returns_an_invalid_error(
    fmt: str, filename: str
) -> None:
    data = b"PK\x03\x04" + b"not a readable zip central directory"
    with pytest.raises(DocumentError) as error:
        extract_template_schema(fmt, data, filename)
    assert error.value.code == f"{fmt}_INVALID"
    assert error.value.status_code == 422


@pytest.mark.anyio
async def test_rejected_template_upload_stores_nothing(managed: Path) -> None:
    repo = _Repo()
    service = DocumentService(repo, _Llm())
    for filename, data in (
        ("invoice.docm", b"PK\x03\x04macro"),
        ("invoice.docx", b"not an office package"),
    ):
        with pytest.raises(DocumentError):
            await service.upload_template(
                _user(), filename=filename, data=data, scope="PERSONAL"
            )
    assert repo.templates == {}
    assert [path for path in managed.rglob("*") if path.is_file()] == []
