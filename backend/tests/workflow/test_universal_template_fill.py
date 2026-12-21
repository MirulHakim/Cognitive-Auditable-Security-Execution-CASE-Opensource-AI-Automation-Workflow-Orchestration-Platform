"""Universal AI template filling: formats, conventions, mapping and safety.

These tests use real DOCX/XLSX/PDF/CSV/PPTX/HTML/JSON bytes and the existing
document engine compilers. The model is a deterministic stub of the shared
LlmClient; no network calls are made.
"""

from __future__ import annotations

import base64
import csv
import io
import json
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import docx
import pymupdf
import pytest
from docx.shared import Inches, Pt, RGBColor
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor as PptxRGBColor
from pptx.util import Inches as PptxInches
from pptx.util import Pt as PptxPt

from types import SimpleNamespace

from src.ai_intent.llm import LlmUnavailable
from src.ai_intent.request_flow import start_request
from src.ai_intent.template_fill import (
    TEMPLATE_FILL_MARKER,
    has_template_fill_intent,
    looks_like_template_fill,
    resolve_referenced_template,
)
from src.ingress import attachments as ingress_attachments
from src.ingress import dispatcher as dispatcher_module
from src.ingress.dispatcher import IngressDispatcher
from src.security.models import CurrentUser, Role
from src.standardization.schemas import (
    AttachmentMeta,
    MessageSource,
    Sender,
    StandardMessage,
    VerificationMethod,
)
from src.workflow import inbound_attachments as inbound_staging
from src.workflow.config import get_workflow_settings
from src.workflow.document_engine import (
    store_file,
    resolve_stored_path,
    DocumentError,
    compile_document,
    extract_template_schema,
    understand_and_map_template,
)
from src.workflow.document_service import DocumentService
from src.workflow.outbound import _files as delivery_files
from src.workflow.outbound import resolve_plan
from src.workflow.template_fields import detect_placeholders, render_text


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (12, 12), (20, 120, 220)).save(buffer, format="PNG")
    return buffer.getvalue()


def _docx_template() -> bytes:
    document = docx.Document()
    document.sections[0].header.paragraphs[0].text = "Header ${program_name}"
    document.sections[0].footer.paragraphs[0].text = "Footer [PROGRAM NAME]"
    heading = document.add_paragraph()
    run = heading.add_run("PROGRAMME LETTER")
    run.bold = True
    run.font.size = Pt(18)
    run.font.color.rgb = RGBColor(10, 20, 30)
    body = document.add_paragraph("Rujukan: {{rujukan_kami}}")
    body.add_run("  ")
    ital = body.add_run("Program: ${program_name}")
    ital.italic = True
    document.add_paragraph("Tarikh: __________")
    document.add_paragraph("Venue: [PROGRAM VENUE]")
    document.add_paragraph("Ordinary note [Note] stays as written.")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Programme"
    table.cell(0, 1).text = "{{program_name}}"
    table.cell(1, 0).text = "Date"
    table.cell(1, 1).text = "{{program_date}}"
    table.cell(0, 0).paragraphs[0].runs[0].bold = True
    document.add_picture(io.BytesIO(_png()), width=Inches(0.4))
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _xlsx_template() -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Programme Form"
    sheet["A1"] = "Programme Name"
    sheet["B1"] = None
    sheet["A2"] = "Programme Date"
    sheet["B2"] = "${program_date}"
    sheet["A3"] = "Total"
    sheet["B3"] = "=1+1"
    sheet["A1"].font = Font(bold=True, color="112233")
    sheet["B1"].fill = PatternFill("solid", fgColor="FFF2CC")
    buffer = io.BytesIO()
    workbook.save(buffer)
    workbook.close()
    return buffer.getvalue()


def _pdf_template() -> bytes:
    document = pymupdf.open()
    try:
        page = document.new_page()
        page.insert_text((72, 72), "PROGRAMME LETTER")
        page.insert_text((72, 100), "Reference: {{rujukan_kami}}")
        page.insert_text((72, 124), "Programme: ${program_name}")
        page.insert_text((72, 148), "Venue: [PROGRAM VENUE]")
        return document.tobytes()
    finally:
        document.close()


def _csv_template() -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Programme", "Venue", "Date"])
    writer.writerow(["{{program_name}}", "", "{{program_date}}"])
    return buffer.getvalue().encode("utf-8")


def _pptx_template() -> bytes:
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = "{{program_name}}"
    body = slide.placeholders[1].text_frame
    body.text = "Venue: ${program_venue}"
    run = body.paragraphs[0].runs[0]
    run.font.bold = True
    run.font.size = PptxPt(20)
    run.font.color.rgb = PptxRGBColor(200, 10, 10)
    slide.shapes.add_picture(
        io.BytesIO(_png()), PptxInches(6), PptxInches(5), width=PptxInches(0.5)
    )
    table = slide.shapes.add_table(
        2, 2, PptxInches(1), PptxInches(4), PptxInches(4), PptxInches(1)
    ).table
    table.cell(0, 0).text = "Date"
    table.cell(0, 1).text = "[PROGRAM DATE]"
    table.cell(1, 0).text = "Director"
    table.cell(1, 1).text = "{{director_name}}"
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def _html_template() -> bytes:
    return (
        '<!doctype html><html><head><style>.title{color:#123456}</style></head>'
        '<body><h1 class="title">${program_name}</h1>'
        "<p>Venue: [PROGRAM VENUE]</p><p>Tarikh: __________</p>"
        "<p>Plain [Note] stays.</p></body></html>"
    ).encode("utf-8")


def _json_template() -> bytes:
    return json.dumps(
        {
            "programme": "${program_name}",
            "venue": "[PROGRAM VENUE]",
            "date": "{{program_date}}",
            "nested": {"keep": "ordinary text", "reference": "{{rujukan_kami}}"},
        },
        ensure_ascii=False,
    ).encode("utf-8")


def _fixture(fmt: str) -> bytes:
    return {
        "DOCX": _docx_template,
        "XLSX": _xlsx_template,
        "PDF": _pdf_template,
        "CSV": _csv_template,
        "PPTX": _pptx_template,
        "HTML": _html_template,
        "JSON": _json_template,
    }[fmt]()


class _MappingLlm:
    model_name = "stub-universal-template"

    def __init__(self, values: dict[str, str] | None = None) -> None:
        self.values = values or {}
        self.prompts: list[str] = []

    async def generate_json(self, prompt: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        if "Placeholder fields (JSON)" in prompt:
            return {"purpose": "Programme letter", "fields": [], "values": self.values, "missing": []}
        return {"templateId": None, "confidence": "0.10"}

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        return "stub"

    async def health(self) -> dict[str, Any]:
        return {"reachable": True, "models": [self.model_name]}


def test_placeholder_conventions_recognised_and_ordinary_text_left_alone() -> None:
    text = (
        "{{nama_program}} ${program_name} [PROGRAM NAME] [Insert date here] "
        "Tarikh: __________ __________ [Note] ordinary heading"
    )
    fields = detect_placeholders(text)
    keys = [field["key"] for field in fields]
    assert "program_name" in keys
    assert "insert_date" in keys or "date" in keys
    assert "tarikh" in keys
    assert any(field["style"] == "blank" for field in fields)
    assert "note" not in keys
    rendered = render_text(
        text,
        {
            "nama_program": "First Aid",
            "program_name": "First Aid",
            "date": "20 January 2027",
            "tarikh": "20 Januari 2027",
            "blank_field_1": "Extra",
        },
    )
    assert "{{nama_program}}" not in rendered
    assert "First Aid" in rendered
    assert "[Insert date here]" not in rendered
    assert "[Note]" in rendered
    assert "ordinary heading" in rendered


@pytest.mark.parametrize("fmt", ["DOCX", "XLSX", "PDF", "CSV", "PPTX", "HTML", "JSON"])
@pytest.mark.anyio
async def test_every_format_is_understood_and_compiled_without_losing_structure(
    fmt: str, tmp_path: Path
) -> None:
    data = _fixture(fmt)
    schema = extract_template_schema(fmt, data, f"programme.{fmt.lower()}")
    keys = {item["key"] for item in schema["placeholders"]}
    assert keys, fmt
    # All formats recognise at least one placeholder convention.
    assert any(
        key in keys
        for key in ("program_name", "nama_program", "rujukan_kami", "program_date")
    ) or fmt in {"CSV", "XLSX"}
    llm = _MappingLlm(
        {
            "program_name": "First Aid Awareness Programme",
            "programme_name": "First Aid Awareness Programme",
            "rujukan_kami": "CASE/2027/001",
            "program_date": "20 January 2027",
            "program_venue": "Kolej Empat Belas",
            "director_name": "Aina",
            "venue": "Kolej Empat Belas",
            "tarikh": "20 January 2027",
            "date": "20 January 2027",
        }
    )
    request = (
        "Please fill in this template. Programme name: First Aid Awareness Programme. "
        "Rujukan: CASE/2027/001. Date: 20 January 2027. Venue: Kolej Empat Belas. "
        "Director: Aina."
    )
    result = await understand_and_map_template(
        llm,
        schema,
        template_text="Programme template",
        source_text=request,
        instructions=request,
    )
    assert not result["missing"], fmt
    target = tmp_path / f"completed.{fmt.lower()}"
    compiled = compile_document(
        fmt=fmt,
        template_data=data,
        schema=result["schema"],
        payload=result["payload"],
        target=target,
    )
    raw = target.read_bytes()
    assert compiled.size == len(raw) > 0

    if fmt == "DOCX":
        document = docx.Document(str(target))
        text = "\n".join(p.text for p in document.paragraphs)
        assert "First Aid Awareness Programme" in text
        assert "CASE/2027/001" in text
        assert "Tarikh: 20 January 2027" in text
        assert "Venue: Kolej Empat Belas" in text
        assert "[Note] stays as written." in text
        assert "{{" not in text and "${" not in text and "[PROGRAM" not in text
        assert document.paragraphs[0].runs[0].bold is True
        assert document.paragraphs[0].runs[0].font.size == Pt(18)
        assert document.paragraphs[0].runs[0].font.color.rgb == RGBColor(10, 20, 30)
        assert len(document.tables) == 1
        assert document.tables[0].cell(0, 0).paragraphs[0].runs[0].bold is True
        assert "Header First Aid Awareness Programme" in document.sections[0].header.paragraphs[0].text
        assert "Footer First Aid Awareness Programme" in document.sections[0].footer.paragraphs[0].text
        assert len(document.inline_shapes) == 1
    elif fmt == "XLSX":
        workbook = load_workbook(target)
        try:
            sheet = workbook["Programme Form"]
            assert sheet["A1"].value == "Programme Name"
            assert sheet["B1"].value == "First Aid Awareness Programme"
            assert sheet["B2"].value == "20 January 2027"
            assert sheet["B3"].value == "=1+1"
            assert sheet["A1"].font.bold is True
            assert sheet["A1"].font.color.rgb == "00112233"
            assert sheet["B1"].fill.fgColor.rgb == "00FFF2CC"
        finally:
            workbook.close()
    elif fmt == "PDF":
        pdf = pymupdf.open(stream=raw, filetype="pdf")
        try:
            text = "\n".join(page.get_text() for page in pdf)
        finally:
            pdf.close()
        assert "First Aid Awareness Programme" in text
        assert "CASE/2027/001" in text
        assert "Kolej Empat Belas" in text
        assert "{{rujukan_kami}}" not in text
    elif fmt == "CSV":
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8"))))
        assert rows[0] == ["Programme", "Venue", "Date"]
        assert rows[1][0] == "First Aid Awareness Programme"
        assert rows[1][1] == "Kolej Empat Belas"
        assert rows[1][2] == "20 January 2027"
    elif fmt == "PPTX":
        presentation = Presentation(str(target))
        assert len(presentation.slides) == 1
        slide = presentation.slides[0]
        assert slide.shapes.title.text == "First Aid Awareness Programme"
        texts = []
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                texts.append(shape.text)
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    texts.extend(cell.text for cell in row.cells)
        joined = "\n".join(texts)
        assert "First Aid Awareness Programme" in joined
        assert "Kolej Empat Belas" in joined
        assert "20 January 2027" in joined
        assert "Aina" in joined
        assert "{{" not in joined and "${" not in joined and "[PROGRAM" not in joined
        assert any(shape.shape_type == 13 for shape in slide.shapes)  # picture
        body_shape = next(
            shape for shape in slide.shapes
            if getattr(shape, "has_text_frame", False) and "Venue:" in shape.text
        )
        run = body_shape.text_frame.paragraphs[0].runs[0]
        assert run.font.bold is True
        assert run.font.size == PptxPt(20)
        assert run.font.color.rgb == PptxRGBColor(200, 10, 10)
    elif fmt == "HTML":
        text = raw.decode("utf-8")
        assert "<style>.title{color:#123456}</style>" in text
        assert '<h1 class="title">First Aid Awareness Programme</h1>' in text
        assert "Kolej Empat Belas" in text
        assert "[Note] stays." in text
    elif fmt == "JSON":
        body = json.loads(raw.decode("utf-8"))
        assert body["programme"] == "First Aid Awareness Programme"
        assert body["venue"] == "Kolej Empat Belas"
        assert body["date"] == "20 January 2027"
        assert body["nested"]["keep"] == "ordinary text"
        assert body["nested"]["reference"] == "CASE/2027/001"


class _InventingLlm:
    model_name = "stub-inventor"

    async def generate_json(self, prompt: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "purpose": "Programme letter",
            "fields": [
                {"key": "program_name", "label": "Programme name", "required": True},
                {
                    "key": "director_name",
                    "label": "Director",
                    "description": "Programme director",
                    "required": True,
                },
                {"key": "phone", "label": "Phone", "required": False},
            ],
            "values": {
                "program_name": "First Aid Awareness Programme",
                "director_name": "Invented Person",
                "phone": "0123456789",
            },
            "missing": [],
        }

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        return "stub"


@pytest.mark.anyio
async def test_mapping_never_invents_missing_values_and_keeps_confirmed_values() -> None:
    schema = {
        "placeholders": [
            {"key": "program_name", "label": "Nama program", "required": True},
            {"key": "director_name", "label": "Pengarah program", "required": True},
            {"key": "phone", "label": "Telefon", "required": False},
        ],
        "loops": [],
    }
    first = "Programme name: First Aid Awareness Programme"
    result = await understand_and_map_template(
        _InventingLlm(),
        schema,
        template_text="Template",
        source_text=first,
    )
    assert result["payload"]["program_name"] == "First Aid Awareness Programme"
    # The invented director is rejected; the optional phone stays empty.
    assert result["payload"]["director_name"] == ""
    assert result["payload"]["phone"] == ""
    assert any(item["label"] == "Director" for item in result["missing"])
    assert not any(item["label"] == "Phone" for item in result["missing"])

    second = (
        first
        + "\nDirector: Aina.\nPhone: 0123456789"
    )
    confirmed = await understand_and_map_template(
        _InventingLlm(),
        schema,
        template_text="Template",
        source_text=second,
        confirmed={"program_name": "First Aid Awareness Programme"},
    )
    assert confirmed["payload"]["program_name"] == "First Aid Awareness Programme"
    assert confirmed["payload"]["director_name"] == "Aina"
    assert confirmed["payload"]["phone"] == "0123456789"
    assert not confirmed["missing"]


class _DownLlm:
    model_name = "stub-down"

    async def generate_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise LlmUnavailable("OLLAMA_UNAVAILABLE", "offline")


@pytest.mark.anyio
async def test_model_unavailable_uses_only_explicit_labelled_answers() -> None:
    schema = {
        "placeholders": [
            {"key": "program_name", "label": "Programme name", "required": True},
            {"key": "phone", "label": "Phone", "required": False},
        ],
        "loops": [],
    }
    result = await understand_and_map_template(
        _DownLlm(),
        schema,
        template_text="Template",
        source_text="Programme name: First Aid\nPhone: 0123456789",
    )
    assert result["used_ai"] is False
    assert result["payload"]["program_name"] == "First Aid"
    assert result["payload"]["phone"] == "0123456789"
    assert result["missing"] == []


def test_template_fill_intent_rejects_ordinary_document_requests() -> None:
    ordinary = [
        "Please prepare a PDF report from this attached file.",
        "Use the attached notes to create a summary.",
        "Complete the analysis and send me the report.",
    ]
    for text in ordinary:
        assert has_template_fill_intent(text) is False, text
        assert looks_like_template_fill(text, [{"fileName": "notes.docx"}]) is False
    for text in (
        "Please fill in this attached template.",
        "Complete the attached form.",
        "Prepare the attached letter for Ali.",
    ):
        assert has_template_fill_intent(text) is True, text
        assert looks_like_template_fill(text, [{"fileName": "form.docx"}]) is True


class _StructuredValueLlm:
    model_name = "stub-structured"

    def __init__(self, values: dict[str, Any]) -> None:
        self.values = values

    async def generate_json(self, prompt: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"purpose": "Invoice", "fields": [], "values": self.values, "missing": []}


@pytest.mark.anyio
async def test_mapping_grounds_numbers_lists_and_nested_objects() -> None:
    schema = {
        "placeholders": [
            {"key": "amount", "label": "Amount", "required": True},
            {"key": "rows", "label": "Rows", "required": True},
        ],
        "loops": [],
    }
    invented = await understand_and_map_template(
        _StructuredValueLlm(
            {"amount": 12345, "rows": [{"item": "Invented"}]}
        ),  # type: ignore[arg-type]
        schema,
        template_text="Amount: ${amount}\n${rows}",
        source_text="Please prepare the invoice.",
    )
    assert invented["payload"] == {"amount": "", "rows": ""}
    assert {item["key"] for item in invented["missing"]} == {"amount", "rows"}

    grounded = await understand_and_map_template(
        _StructuredValueLlm(
            {"amount": 12345, "rows": [{"item": "Widget"}]}
        ),  # type: ignore[arg-type]
        schema,
        template_text="Amount: ${amount}\n${rows}",
        source_text="Invoice amount 12345 for item Widget.",
    )
    assert grounded["payload"]["amount"] == "12345"
    assert grounded["payload"]["rows"] == [{"item": "Widget"}]
    assert grounded["missing"] == []

    partial = await understand_and_map_template(
        _StructuredValueLlm(
            {"amount": 1, "rows": [{"item": "Widget"}]}
        ),  # type: ignore[arg-type]
        schema,
        template_text="Amount: ${amount}\n${rows}",
        source_text="Invoice amount 12345 for item Widget.",
    )
    assert partial["payload"]["amount"] == ""
    assert {item["key"] for item in partial["missing"]} == {"amount"}


def test_docx_split_run_tokens_keep_formatting(tmp_path: Path) -> None:
    for token, key in (("${name}", "name"), ("[NAME]", "name")):
        document = docx.Document()
        paragraph = document.add_paragraph()
        first = paragraph.add_run("Name: ")
        first.bold = True
        split_a = paragraph.add_run(token[:3])
        split_a.italic = True
        split_b = paragraph.add_run(token[3:] + " ")
        split_b.underline = True
        trailing = paragraph.add_run("KEEP BOLD")
        trailing.bold = True
        buffer = io.BytesIO()
        document.save(buffer)
        data = buffer.getvalue()
        schema = extract_template_schema("DOCX", data, "split.docx")
        target = tmp_path / f"split-{key}-{len(token)}.docx"
        compile_document(
            fmt="DOCX",
            template_data=data,
            schema=schema,
            payload={key: "Alice"},
            target=target,
        )
        result = docx.Document(str(target)).paragraphs[0]
        runs = [(run.text, bool(run.bold), bool(run.italic), bool(run.underline)) for run in result.runs]
        assert result.text == "Name: Alice KEEP BOLD"
        assert any(text == "Name: " and bold for text, bold, _, _ in runs)
        assert any(text == "Alice" and italic for text, _, italic, _ in runs)
        assert any(text == " " and underline for text, _, _, underline in runs)
        assert any(text == "KEEP BOLD" and bold for text, bold, _, _ in runs)


def test_html_attribute_values_escape_quotes(tmp_path: Path) -> None:
    template = b'<p title="[TITLE]">Hi [TITLE]</p>'
    schema = extract_template_schema("HTML", template, "quoted.html")
    target = tmp_path / "quoted.html"
    compile_document(
        fmt="HTML",
        template_data=template,
        schema=schema,
        payload={"title": 'A "quoted" title'},
        target=target,
    )
    rendered = target.read_text(encoding="utf-8")
    assert 'title="A &quot;quoted&quot; title"' in rendered
    assert 'Hi A "quoted" title' in rendered


def test_csv_fills_every_blank_cell_under_one_header(tmp_path: Path) -> None:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerows(
        [
            ["Name", "Date"],
            ["Alice", "1 Jan"],
            ["Bob", ""],
            ["Carol", ""],
        ]
    )
    template = buffer.getvalue().encode("utf-8")
    schema = extract_template_schema("CSV", template, "rows.csv")
    target = tmp_path / "rows.csv"
    compile_document(
        fmt="CSV",
        template_data=template,
        schema=schema,
        payload={"date": "1 Jan"},
        target=target,
    )
    rows = list(csv.reader(io.StringIO(target.read_text(encoding="utf-8"))))
    assert rows[2] == ["Bob", "1 Jan"]
    assert rows[3] == ["Carol", "1 Jan"]


def test_unsupported_and_corrupt_templates_fail_clearly() -> None:
    with pytest.raises(DocumentError) as error:
        extract_template_schema("CSV", b"\x00\x01\x02", "bad.csv")
    assert error.value.code == "CSV_INVALID"
    with pytest.raises(DocumentError) as error:
        extract_template_schema("PPTX", b"PK\x03\x04broken", "bad.pptx")
    assert error.value.code in {"DOCUMENT_INVALID", "PPTX_INVALID"}
    assert error.value.status_code == 422
    with pytest.raises(DocumentError) as error:
        compile_document(
            fmt="PPTX",
            template_data=_pptx_template(),
            schema={"placeholders": [{"key": "required_field", "required": True}]},
            payload={},
            target=Path("unused.pptx"),
        )
    assert error.value.code == "DOCUMENT_REQUIRED_VALUE_MISSING"


# ---------------------------------------------------------------------------
# Multi-turn request flow through Gmail and Telegram, runtime fill and delivery
# ---------------------------------------------------------------------------


class _FillTemplates:
    def __init__(self) -> None:
        self.draft: dict[str, Any] | None = None

    async def generate_ai_draft(
        self, draft: dict[str, Any], prompt: str, user: CurrentUser, *, execution_id: str | None = None
    ) -> dict[str, Any]:
        self.draft = draft
        return {
            "template": {
                "templateId": "draft-template-1",
                "name": draft["name"],
                "reviewStatus": "PENDING",
                "isActive": False,
                "steps": draft["steps"],
            },
            "reason": "The supplied template is filled and returned.",
        }


class _FillInstances:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def start(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"instance": {"instanceId": kwargs.get("instance_id"), "status": "PAUSED"}}

    async def detail(self, instance_id: str, user: CurrentUser) -> dict[str, Any]:
        return {"instance": {"instanceId": instance_id}, "stepRuns": []}


class _FlowLlm:
    model_name = "stub-fill-flow"

    async def generate_json(self, prompt: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if "Placeholder fields (JSON)" not in prompt:
            return {"templateId": None, "confidence": "0.10"}
        values: dict[str, str] = {}
        if "Programme name: First Aid Awareness Programme" in prompt:
            values["program_name"] = "First Aid Awareness Programme"
        if "Date: 20 January 2027" in prompt:
            values["program_date"] = "20 January 2027"
        if "Venue: Kolej Empat Belas" in prompt:
            values["program_venue"] = "Kolej Empat Belas"
        if "Director: Aina" in prompt:
            values["director_name"] = "Aina"
        return {
            "purpose": "Programme letter",
            "fields": [
                {"key": "program_name", "label": "Program name", "required": True},
                {"key": "program_date", "label": "Date", "required": True},
                {"key": "program_venue", "label": "Venue", "required": True},
                {"key": "director_name", "label": "Programme director", "required": True},
            ],
            "values": values,
            "missing": [],
        }

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        return "stub"


class _GeneratedRepo:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    async def create_generated(self, **kwargs: Any) -> dict[str, Any]:
        self.created.append(kwargs)
        return {
            "id": "generated-1",
            "documentId": "generated-1",
            "scope": kwargs["scope"],
            "name": kwargs["name"],
            "format": kwargs["fmt"],
            "mimeType": kwargs["mime_type"],
            "sizeBytes": kwargs["size_bytes"],
            "templateId": kwargs.get("template_id"),
            "workflowInstanceId": kwargs.get("workflow_instance_id"),
            "kind": "generated",
        }


def _fill_docx() -> bytes:
    document = docx.Document()
    title = document.add_paragraph()
    run = title.add_run("PROGRAMME LETTER")
    run.bold = True
    run.font.size = Pt(16)
    document.add_paragraph("Programme: {{program_name}}")
    document.add_paragraph("Date: ${program_date}")
    document.add_paragraph("Venue: [PROGRAM VENUE]")
    document.add_paragraph("Director: {{director_name}}")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("channel", "source", "sender"),
    [
        ("TELEGRAM", MessageSource.TELEGRAM, "tg:777001"),
        ("GMAIL", MessageSource.GMAIL, "requester@example.com"),
    ],
)
@pytest.mark.anyio
async def test_attached_template_fill_is_deferred_until_gate1_and_delivers(
    channel: str,
    source: MessageSource,
    sender: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    managed = (tmp_path / "managed").resolve()
    managed.mkdir(parents=True, exist_ok=True)
    inbound = (tmp_path / "inbound").resolve()
    inbound.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: managed)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: managed)
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: inbound)

    data = _fill_docx()
    ref = inbound_staging.stage_inbound_attachment(
        file_name="programme.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        data=data,
    )
    message = SimpleNamespace(
        source=source,
        subject="Fill attached template",
        body_text=(
            "Please fill in this attached template. "
            "Programme name: First Aid Awareness Programme. "
            "Date: 20 January 2027. Venue: Kolej Empat Belas. "
            "Programme director: Aina."
        ),
        sender=SimpleNamespace(id=sender, display_name="Requester"),
        metadata={},
        attachments=[
            SimpleNamespace(
                filename="programme.docx",
                mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                size_bytes=len(data),
            )
        ],
    )
    user = CurrentUser(
        user_id="u-flow",
        role=Role.OPERATOR,
        workspace_id=get_workflow_settings().workspace_id,
        email="operator@example.com",
        display_name="Operator",
    )
    templates = _FillTemplates()
    instances = _FillInstances()
    llm = _FlowLlm()

    def _forbid_pre_gate_read(ref: dict[str, Any]) -> bytes:
        raise AssertionError("staged template content was read before Gate 1")

    with monkeypatch.context() as pre_gate:
        pre_gate.setattr(
            "src.ai_intent.template_fill.load_staged_attachment",
            _forbid_pre_gate_read,
        )
        first = await start_request(
            templates=templates,
            instances=instances,
            message=message,
            user=user,
            execution_id="11111111-1111-4111-8111-111111111111",
            request_llm=llm,
            attachments=[ref],
        )
    assert first["status"] == "STARTED"
    assert first["fillMode"] == "ATTACHED_TEMPLATE"
    assert first["runOnce"] is True
    assert len(instances.calls) == 1
    call = instances.calls[0]
    runtime = call["case_input"]["_runtime_template"]
    assert runtime["format"] == "DOCX"
    assert runtime["deferred"] is True
    assert runtime["stagingRef"]["stagingId"] == ref["stagingId"]
    assert "schema" not in runtime and "payload" not in runtime
    assert "storagePath" not in runtime
    assert (inbound / ref["stagingId"]).is_file()
    assert [path for path in managed.rglob("*") if path.is_file()] == []
    assert call["run_once"] is True
    assert call["ai_template_id"] is None
    assert call.get("attachments") == [ref]
    assert templates.draft is not None
    assert any(step["type"] == "document" for step in templates.draft["steps"])
    terminal = next(
        step for step in templates.draft["steps"] if step["type"] in {"gmail", "telegram"}
    )
    assert terminal["type"] == ("gmail" if channel == "GMAIL" else "telegram")
    assert terminal["config"]["attachGenerated"] is True

    # The document step reads the staged template only after Gate 1 and fills it.
    service = DocumentService(_GeneratedRepo(), llm)  # type: ignore[arg-type]
    generated = await service.generate_runtime_for_workflow(
        state={
            "instanceId": str(call["instance_id"]),
            "operatorId": user.user_id,
            "operatorRole": "OPERATOR",
            "input": call["case_input"],
            "inboundAttachments": [ref],
            "events": [],
        },
        runtime=runtime,
        output_scope="PERSONAL",
        filename_pattern="",
        fallback_name="Programme",
        requested_format="DOCX",
    )
    output_path = Path(generated["file"])
    assert output_path.is_file()
    assert generated["attachedTemplate"] is True
    assert len(str(generated["attachedTemplateHash"])) == 64
    assert generated["attachedTemplateChars"] > 0
    output_doc = docx.Document(str(output_path))
    text = "\n".join(p.text for p in output_doc.paragraphs)
    assert "Programme: First Aid Awareness Programme" in text
    assert "Date: 20 January 2027" in text
    assert "Venue: Kolej Empat Belas" in text
    assert "Director: Aina" in text
    assert "{{" not in text and "${" not in text and "[PROGRAM" not in text
    assert output_doc.paragraphs[0].runs[0].bold is True
    leftovers = [
        path
        for path in managed.rglob("*")
        if path.is_file() and path.resolve() != output_path.resolve()
    ]
    assert leftovers == []

    # The actual generated file is the attachment the channel would deliver.
    monkeypatch.setattr(
        "src.workflow.outbound.resolve_document", lambda path: output_path if path else None
    )
    plan = resolve_plan(
        terminal,
        case_input=call["case_input"],
        ai_text="",
        prior_events=[
            {
                "stepId": "doc-1",
                "stepType": "document",
                "status": "COMPLETED",
                "result": generated,
            }
        ],
    )
    sent_files = delivery_files(plan)
    assert len(sent_files) == 1
    sent_name, _sent_mime, sent_bytes = sent_files[0]
    assert sent_name.endswith(".docx")
    assert sent_bytes == output_path.read_bytes()
    assert plan.recipient in {sender, sender.removeprefix("tg:")}
    assert (inbound / ref["stagingId"]).is_file()


@pytest.mark.anyio
async def test_attached_template_missing_values_fail_after_gate1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    managed = (tmp_path / "managed").resolve()
    managed.mkdir(parents=True, exist_ok=True)
    inbound = (tmp_path / "inbound").resolve()
    inbound.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: managed)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: managed)
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: inbound)
    data = _fill_docx()
    ref = inbound_staging.stage_inbound_attachment(
        file_name="programme.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        data=data,
    )
    user = CurrentUser(
        user_id="u-missing",
        role=Role.OPERATOR,
        workspace_id=get_workflow_settings().workspace_id,
        email="operator@example.com",
        display_name="Operator",
    )
    message = SimpleNamespace(
        source=MessageSource.TELEGRAM,
        subject="Fill attached template",
        body_text=(
            "Please fill in this attached template. "
            "Programme name: First Aid Awareness Programme."
        ),
        sender=SimpleNamespace(id="tg:777003", display_name="Requester"),
        metadata={},
        attachments=[SimpleNamespace(filename="programme.docx", size_bytes=len(data))],
    )
    instances = _FillInstances()
    started = await start_request(
        templates=_FillTemplates(),
        instances=instances,
        message=message,
        user=user,
        execution_id="44444444-4444-4444-8444-444444444444",
        request_llm=_FlowLlm(),
        attachments=[ref],
    )
    assert started["status"] == "STARTED"
    runtime = instances.calls[0]["case_input"]["_runtime_template"]
    service = DocumentService(_GeneratedRepo(), _FlowLlm())  # type: ignore[arg-type]
    with pytest.raises(DocumentError) as error:
        await service.generate_runtime_for_workflow(
            state={
                "instanceId": started["executionId"],
                "operatorId": user.user_id,
                "operatorRole": "OPERATOR",
                "input": instances.calls[0]["case_input"],
                "inboundAttachments": [ref],
                "events": [],
            },
            runtime=runtime,
            output_scope="PERSONAL",
            filename_pattern="",
            fallback_name="Programme",
            requested_format="DOCX",
        )
    assert error.value.code == "DOCUMENT_REQUIRED_VALUE_MISSING"
    assert error.value.status_code == 422
    assert "Programme director" in error.value.message
    assert [path for path in managed.rglob("*") if path.is_file()] == []


@pytest.mark.anyio
async def test_ordinary_attached_document_request_is_not_template_fill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    managed = (tmp_path / "managed").resolve()
    managed.mkdir(parents=True, exist_ok=True)
    inbound = (tmp_path / "inbound").resolve()
    inbound.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: managed)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: managed)
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: inbound)
    ref = inbound_staging.stage_inbound_attachment(
        file_name="notes.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        data=b"not a template package",
    )
    user = CurrentUser(
        user_id="u-source",
        role=Role.OPERATOR,
        workspace_id=get_workflow_settings().workspace_id,
        email="operator@example.com",
        display_name="Operator",
    )
    message = SimpleNamespace(
        source=MessageSource.TELEGRAM,
        subject="",
        body_text="Please prepare a PDF report from this attached file.",
        sender=SimpleNamespace(id="tg:777004", display_name="Requester"),
        metadata={},
        attachments=[SimpleNamespace(filename="notes.docx", size_bytes=22)],
    )
    templates = _FillTemplates()
    instances = _FillInstances()
    result = await start_request(
        templates=templates,
        instances=instances,
        message=message,
        user=user,
        execution_id="55555555-5555-4555-8555-555555555555",
        request_llm=_FlowLlm(),
        attachments=[ref],
    )
    assert result.get("fillMode") is None
    assert result.get("reason") != "TEMPLATE_FILL_CLARIFICATION"
    assert not str(result.get("question") or "").startswith(TEMPLATE_FILL_MARKER)
    assert not (templates.draft and str(templates.draft.get("name") or "").startswith("Fill "))


@pytest.mark.anyio
async def test_runtime_template_audit_logs_attachment_extraction_after_gate1() -> None:
    from src.workflow.instance_service import InstanceService

    class _RecordInstances:
        async def record_step_run(self, **kwargs: Any) -> None:
            return None

    service = object.__new__(InstanceService)
    service._instances = _RecordInstances()
    service._llm = SimpleNamespace(model_name="stub")
    logged: list[str] = []

    async def fake_log(**kwargs: Any) -> None:
        action = kwargs.get("action")
        logged.append(str(getattr(action, "value", action)))

    service._log = fake_log  # type: ignore[method-assign]
    base_result = {
        "documentId": "doc-1",
        "documentHash": "a" * 64,
        "format": "DOCX",
        "bytes": 10,
        "sizeBytes": 10,
        "usedAi": True,
        "model": "stub",
        "payloadHash": "b" * 64,
        "payloadChars": 20,
        "namingMode": "AUTO",
        "attachedTemplate": True,
        "attachedTemplateHash": "c" * 64,
        "attachedTemplateChars": 40,
    }
    await service._reconcile_events(
        tx=None,
        instance_id="instance-1",
        user=SimpleNamespace(user_id="operator"),
        events=[
            {
                "stepId": "doc-1",
                "stepType": "document",
                "status": "COMPLETED",
                "result": base_result,
            }
        ],
        steps_by_id={},
        existing=set(),
    )
    assert logged == ["ATTACHMENT_EXTRACTED", "AI_CONTENT_GENERATED", "DOCUMENT_GENERATED"]

    logged.clear()
    await service._reconcile_events(
        tx=None,
        instance_id="instance-2",
        user=SimpleNamespace(user_id="operator"),
        events=[
            {
                "stepId": "doc-1",
                "stepType": "document",
                "status": "COMPLETED",
                "result": {**base_result, "attachedTemplateHash": None},
            }
        ],
        steps_by_id={},
        existing=set(),
    )
    assert logged == ["AI_CONTENT_GENERATED", "DOCUMENT_GENERATED"]


class _AllowGate:
    async def authorize(self, **kwargs: Any) -> Any:
        return SimpleNamespace(allowed=True, reason_code=None)


class _QuietAudit:
    async def log_event(self, **kwargs: Any) -> None:
        return None


@pytest.mark.parametrize("channel", ["TELEGRAM", "GMAIL"])
@pytest.mark.anyio
async def test_dispatcher_routes_attached_template_fill_and_continues_reply(
    channel: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    managed = (tmp_path / "managed").resolve()
    managed.mkdir(parents=True, exist_ok=True)
    inbound = (tmp_path / "inbound").resolve()
    inbound.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: managed)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: managed)
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: inbound)

    data = _fill_docx()
    raw_attachment = ingress_attachments.RawAttachment(
        file_name="programme.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        data=data,
    )
    if channel == "GMAIL":
        sender_id = "requester@example.com"
        email = EmailMessage()
        email["From"] = sender_id
        email["To"] = "ops@example.com"
        email["Subject"] = "Fill attached template"
        email["Date"] = "Mon, 30 Nov 2026 09:00:00 +0000"
        email.set_content(
            "Please fill in this attached template. Programme name: First Aid Awareness Programme. "
            "Date: 20 January 2027. Venue: Kolej Empat Belas. Programme director: Aina."
        )
        raw: dict[str, Any] = {
            "id": "msg-fill-1",
            "raw": base64.urlsafe_b64encode(email.as_bytes()).decode("ascii").rstrip("="),
        }
        monkeypatch.setattr(
            "src.ingress.dispatcher.inbound_attachments.gmail_attachments",
            lambda raw_value: [raw_attachment] if raw_value.get("id") == "msg-fill-1" else [],
        )
        attachment_meta = [
            AttachmentMeta(
                filename="programme.docx",
                mime_type=raw_attachment.mime_type,
                size_bytes=len(data),
            )
        ]
        verification = (VerificationMethod.WHITELIST_DKIM_SPF, MessageSource.GMAIL)
    else:
        sender_id = "tg:777001"
        raw = {
            "update_id": 9001,
            "message": {
                "message_id": 1,
                "date": int(datetime.now(timezone.utc).timestamp()),
                "chat": {"id": 777001},
                "from": {"id": 777001, "username": "requester", "first_name": "Req"},
                "caption": (
                    "Please fill in this attached template. "
                    "Programme name: First Aid Awareness Programme. "
                    "Date: 20 January 2027. Venue: Kolej Empat Belas. "
                    "Programme director: Aina."
                ),
                "document": {
                    "file_id": "file-1",
                    "file_name": "programme.docx",
                    "mime_type": raw_attachment.mime_type,
                    "file_size": len(data),
                },
            },
        }

        async def fake_telegram_attachments(*args: Any, **kwargs: Any) -> list[Any]:
            return [raw_attachment]

        monkeypatch.setattr(
            "src.ingress.dispatcher.inbound_attachments.telegram_attachments",
            fake_telegram_attachments,
        )
        attachment_meta = [
            AttachmentMeta(
                filename="programme.docx",
                mime_type=raw_attachment.mime_type,
                size_bytes=len(data),
            )
        ]
        verification = (VerificationMethod.WHITELIST, MessageSource.TELEGRAM)

    async def fake_standardize(
        channel_arg: str,
        raw_arg: dict[str, Any],
        **kwargs: Any,
    ) -> StandardMessage:
        text = (
            "Please fill in this attached template. "
            "Programme name: First Aid Awareness Programme. "
            "Date: 20 January 2027. Venue: Kolej Empat Belas. "
            "Programme director: Aina."
        )
        if channel_arg == "GMAIL":
            raw_bytes = base64.urlsafe_b64decode(raw_arg["raw"] + "==")
            parsed = EmailMessage()
            parsed["From"] = sender_id
            parsed["Subject"] = "Fill attached template"
            parsed.set_content(text)
            text = parsed.get_body(preferencelist=("plain",)).get_content().strip()
        else:
            text = str(raw_arg["message"].get("caption") or "")
        return StandardMessage(
            workspace_id=str(get_workflow_settings().workspace_id),
            source=verification[1],
            source_message_id="msg-1",
            raw_hash="0" * 64,
            sender=Sender(
                id=sender_id,
                display_name="Requester",
                verified=True,
                verification_method=verification[0],
            ),
            received_at=datetime.now(timezone.utc),
            subject="Fill attached template" if channel_arg == "GMAIL" else None,
            body_text=text,
            attachments=attachment_meta if not getattr(fake_standardize, "reply", False) else [],
            metadata={"telegram_chat_id": "777001"} if channel_arg == "TELEGRAM" else {},
        )

    monkeypatch.setattr(dispatcher_module, "standardize_message", fake_standardize)
    templates = _FillTemplates()
    instances = _FillInstances()

    async def request_flow(**kwargs: Any) -> dict[str, Any]:
        return await start_request(
            templates=templates,
            instances=instances,
            request_llm=_FlowLlm(),
            **kwargs,
        )

    async def provider(operator: dict[str, Any]) -> list[dict[str, Any]]:
        return []

    telegram_replies: list[str] = []

    async def fake_send_telegram(*, secret: str, chat_id: str, text: str, **kwargs: Any) -> None:
        telegram_replies.append(text)

    monkeypatch.setattr("src.integrations.telegram.send_telegram", fake_send_telegram)
    workspace_id = str(get_workflow_settings().workspace_id)
    dispatcher = IngressDispatcher(
        workspace_id=workspace_id,
        gate=_AllowGate(),  # type: ignore[arg-type]
        templates=provider,
        start_workflow=lambda **kwargs: None,
        start_request=request_flow,
        audit=_QuietAudit(),  # type: ignore[arg-type]
    )
    operator = {
        "operator_id": "u-flow",
        "role": "operator",
        "email": "operator@example.com",
        "display_name": "Operator",
    }
    first = await dispatcher.handle(
        channel=channel,
        raw=raw,
        operator=operator,
        templates=[],
        telegram_token="123:secret-token" if channel == "TELEGRAM" else None,
    )
    assert first.reason is None
    assert first.clarification is None
    assert first.triggered == ["draft-template-1"]
    assert telegram_replies == []
    assert len(instances.calls) == 1
    call = instances.calls[0]
    runtime = call["case_input"]["_runtime_template"]
    assert runtime["deferred"] is True
    assert runtime["stagingRef"]["fileName"] == "programme.docx"
    assert call.get("attachments")
    assert call["attachments"][0]["stagingId"] == runtime["stagingRef"]["stagingId"]
    key_sender = sender_id if channel == "GMAIL" else "777001"
    assert dispatcher._pending.get((workspace_id, "u-flow", channel, key_sender)) is None
    assert list(inbound.iterdir())


class _ManagedRepo(_GeneratedRepo):
    """In-memory document library with the same access scoping as PostgreSQL."""

    def __init__(self) -> None:
        super().__init__()
        self.templates: dict[str, dict[str, Any]] = {}

    async def create_template(self, **kwargs: Any) -> dict[str, Any]:
        template_id = f"managed-{len(self.templates) + 1}"
        row = {
            "template_id": template_id,
            "workspace_id": kwargs["workspace_id"],
            "scope": kwargs["scope"],
            "operator_id": kwargs["operator_id"],
            "name": kwargs["name"],
            "description": kwargs.get("description"),
            "format": kwargs["fmt"],
            "storage_path": kwargs["storage_path"],
            "original_filename": kwargs["original_filename"],
            "size_bytes": kwargs["size_bytes"],
            "placeholders_json": json.dumps(kwargs["schema"]),
            "layout_blueprint_html": kwargs.get("layout_blueprint_html"),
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
            "placeholderCount": len(kwargs["schema"].get("placeholders") or []),
            "kind": "template",
        }

    async def list_templates(
        self, *, workspace_id: str, operator_id: str
    ) -> list[dict[str, Any]]:
        return [
            {
                "id": template_id,
                "name": row["name"],
                "format": row["format"],
            }
            for template_id, row in self.templates.items()
            if row["workspace_id"] == workspace_id
            and (row["scope"] == "WORKSPACE" or row["operator_id"] == operator_id)
        ]

    async def template_row(self, template_id: str) -> dict[str, Any] | None:
        return self.templates.get(template_id)


@pytest.mark.parametrize(
    ("filename", "data"),
    [
        ("rows.csv", _csv_template()),
        ("slides.pptx", _pptx_template()),
    ],
)
@pytest.mark.anyio
async def test_managed_upload_rejects_runtime_only_formats_cleanly(
    filename: str,
    data: bytes,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    managed = (tmp_path / "managed").resolve()
    managed.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: managed)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: managed)
    user = CurrentUser(
        user_id="u-upload-format",
        role=Role.OPERATOR,
        workspace_id=get_workflow_settings().workspace_id,
        email="operator@example.com",
        display_name="Operator",
    )
    repo = _ManagedRepo()
    service = DocumentService(repo, _FlowLlm())  # type: ignore[arg-type]
    with pytest.raises(DocumentError) as error:
        await service.upload_template(
            user,
            filename=filename,
            data=data,
            scope="PERSONAL",
        )
    assert error.value.code == "DOCUMENT_TYPE_NOT_ALLOWED"
    assert error.value.status_code == 422
    assert repo.templates == {}
    assert [path for path in managed.rglob("*") if path.is_file()] == []


class _WorkflowTemplateService(_FillTemplates):
    def __init__(self, workflows: list[dict[str, Any]]) -> None:
        super().__init__()
        self.workflows = workflows

    async def list(self, filters: dict[str, str]) -> list[dict[str, Any]]:
        return [
            item
            for item in self.workflows
            if (not filters.get("status") or item.get("reviewStatus") == filters["status"])
            and (
                filters.get("is_active") != "true"
                or item.get("isActive") is True
            )
        ]

    async def get(self, template_id: str) -> dict[str, Any]:
        return next(
            item for item in self.workflows if item.get("templateId") == template_id
        )


@pytest.mark.anyio
async def test_referenced_managed_template_multiturn_fill_without_attachment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    managed = (tmp_path / "managed").resolve()
    managed.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: managed)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: managed)
    user = CurrentUser(
        user_id="u-ref",
        role=Role.OPERATOR,
        workspace_id=get_workflow_settings().workspace_id,
        email="operator@example.com",
        display_name="Operator",
    )
    repo = _ManagedRepo()
    service = DocumentService(repo, _FlowLlm())  # type: ignore[arg-type]
    original_data = _fill_docx()
    uploaded = await service.upload_template(
        user,
        filename="programme.docx",
        data=original_data,
        scope="PERSONAL",
        name="Programme Letter",
    )
    source_row = await service.get_template_row(uploaded["id"], user)
    message = SimpleNamespace(
        source=MessageSource.TELEGRAM,
        subject="",
        body_text=(
            "Please fill in the Programme Letter template. "
            "Programme name: First Aid Awareness Programme. "
            "Date: 20 January 2027. Venue: Kolej Empat Belas."
        ),
        sender=SimpleNamespace(id="tg:777002", display_name="Requester"),
        metadata={},
        attachments=[],
    )
    templates = _FillTemplates()
    instances = _FillInstances()
    first = await start_request(
        templates=templates,
        instances=instances,
        documents=service,
        message=message,
        user=user,
        execution_id="22222222-2222-4222-8222-222222222222",
        request_llm=_FlowLlm(),
        attachments=[],
    )
    assert first["status"] == "CLARIFICATION"
    assert str(first["question"]).startswith(TEMPLATE_FILL_MARKER)
    assert "Programme director" in first["question"]
    assert instances.calls == []

    message.body_text += "\nProgramme director: Aina"
    second = await start_request(
        templates=templates,
        instances=instances,
        documents=service,
        message=message,
        user=user,
        execution_id="22222222-2222-4222-8222-222222222222",
        request_llm=_FlowLlm(),
        attachments=[],
    )
    assert second["status"] == "STARTED"
    assert second["fillMode"] == "REFERENCED_TEMPLATE"
    assert second["sourceTemplateId"] == uploaded["id"]
    assert second["runOnce"] is True
    assert len(instances.calls) == 1
    call = instances.calls[0]
    runtime = call["case_input"]["_runtime_template"]
    assert runtime["source"] == "MANAGED_TEMPLATE"
    assert runtime["sourceTemplateId"] == uploaded["id"]
    assert runtime["storagePath"] != source_row["storage_path"]
    assert "attachments" not in call
    assert templates.draft is not None
    assert any(step["type"] == "document" for step in templates.draft["steps"])

    generated = await service.generate_runtime_for_workflow(
        state={
            "instanceId": str(call["instance_id"]),
            "operatorId": user.user_id,
            "operatorRole": "OPERATOR",
            "input": call["case_input"],
            "events": [],
        },
        runtime=runtime,
        output_scope="PERSONAL",
        filename_pattern="",
        fallback_name="Programme",
        requested_format="DOCX",
    )
    output_doc = docx.Document(generated["file"])
    output_text = "\n".join(p.text for p in output_doc.paragraphs)
    assert "Programme: First Aid Awareness Programme" in output_text
    assert "Director: Aina" in output_text
    assert not (managed / runtime["storagePath"]).exists()
    # The managed library source is never overwritten or removed.
    kept_row, kept_data = await service.read_template_bytes(uploaded["id"], user)
    assert kept_row["storage_path"] == source_row["storage_path"]
    assert kept_data == original_data

    terminal = next(
        step for step in templates.draft["steps"] if step["type"] in {"gmail", "telegram"}
    )
    output_path = Path(generated["file"])
    monkeypatch.setattr(
        "src.workflow.outbound.resolve_document", lambda path: output_path if path else None
    )
    plan = resolve_plan(
        terminal,
        case_input=call["case_input"],
        ai_text="",
        prior_events=[
            {
                "stepId": "doc-1",
                "stepType": "document",
                "status": "COMPLETED",
                "result": generated,
            }
        ],
    )
    sent_files = delivery_files(plan)
    assert len(sent_files) == 1
    assert sent_files[0][2] == output_path.read_bytes()
    assert plan.recipient in {"tg:777002", "777002"}


@pytest.mark.anyio
async def test_referenced_template_checks_access_and_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    managed = (tmp_path / "managed").resolve()
    managed.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: managed)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: managed)
    owner = CurrentUser(
        user_id="u-owner",
        role=Role.OPERATOR,
        workspace_id=get_workflow_settings().workspace_id,
        email="owner@example.com",
        display_name="Owner",
    )
    other = CurrentUser(
        user_id="u-other",
        role=Role.OPERATOR,
        workspace_id=get_workflow_settings().workspace_id,
        email="other@example.com",
        display_name="Other",
    )
    repo = _ManagedRepo()
    service = DocumentService(repo, _FlowLlm())  # type: ignore[arg-type]
    uploaded = await service.upload_template(
        owner,
        filename="programme.docx",
        data=_fill_docx(),
        scope="PERSONAL",
        name="Private Programme Template",
    )
    # Another operator cannot resolve or read a Personal template.
    assert await resolve_referenced_template(
        text="Please fill in the Private Programme Template. Name: Aina",
        documents=service,
        user=other,
    ) is None
    # An approved workflow template resolves to its managed source template.
    workflow = {
        "templateId": "workflow-1",
        "name": "Programme Approval Flow",
        "purpose": "Prepare a programme letter",
        "reviewStatus": "APPROVED",
        "isActive": True,
        "steps": [
            {
                "id": "doc-1",
                "type": "document",
                "config": {"templateId": uploaded["id"]},
            }
        ],
    }
    resolved = await resolve_referenced_template(
        text="Please fill the Programme Approval Flow template. Name: Aina",
        documents=service,
        user=owner,
        workflow_templates=[workflow],
    )
    assert resolved is not None
    assert resolved["source"] == "APPROVED_WORKFLOW_TEMPLATE"
    assert resolved["templateId"] == uploaded["id"]
    assert resolved["workflowTemplateId"] == "workflow-1"
    # An unapproved or inactive workflow template is never used as a source.
    for patch in ({"reviewStatus": "PENDING"}, {"isActive": False}):
        blocked = {**workflow, **patch}
        assert await resolve_referenced_template(
            text="Please fill the Programme Approval Flow template. Name: Aina",
            documents=service,
            user=owner,
            workflow_templates=[blocked],
        ) is None


@pytest.mark.anyio
async def test_referenced_approved_workflow_starts_fill_without_attachment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    managed = (tmp_path / "managed").resolve()
    managed.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: managed)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: managed)
    user = CurrentUser(
        user_id="u-wf-ref",
        role=Role.OPERATOR,
        workspace_id=get_workflow_settings().workspace_id,
        email="operator@example.com",
        display_name="Operator",
    )
    repo = _ManagedRepo()
    service = DocumentService(repo, _FlowLlm())  # type: ignore[arg-type]
    uploaded = await service.upload_template(
        user,
        filename="programme.docx",
        data=_fill_docx(),
        scope="PERSONAL",
        name="Managed Programme Source",
    )
    workflow = {
        "templateId": "workflow-approved-1",
        "name": "Programme Approval Flow",
        "purpose": "Prepare a programme letter",
        "reviewStatus": "APPROVED",
        "isActive": True,
        "steps": [
            {
                "id": "doc-1",
                "type": "document",
                "config": {"templateId": uploaded["id"]},
            }
        ],
    }
    templates = _WorkflowTemplateService([workflow])
    instances = _FillInstances()
    message = SimpleNamespace(
        source=MessageSource.GMAIL,
        subject="Fill referenced template",
        body_text=(
            "Please fill in the Programme Approval Flow template. "
            "Programme name: First Aid Awareness Programme. "
            "Date: 20 January 2027. Venue: Kolej Empat Belas. "
            "Programme director: Aina"
        ),
        sender=SimpleNamespace(id="requester@example.com", display_name="Requester"),
        metadata={},
        attachments=[],
    )
    result = await start_request(
        templates=templates,
        instances=instances,
        documents=service,
        message=message,
        user=user,
        execution_id="33333333-3333-4333-8333-333333333333",
        request_llm=_FlowLlm(),
        attachments=[],
    )
    assert result["status"] == "STARTED"
    assert result["fillMode"] == "REFERENCED_TEMPLATE"
    assert result["sourceTemplateId"] == uploaded["id"]
    assert len(instances.calls) == 1
    call = instances.calls[0]
    runtime = call["case_input"]["_runtime_template"]
    assert runtime["source"] == "APPROVED_WORKFLOW_TEMPLATE"
    assert runtime["sourceTemplateId"] == uploaded["id"]
    assert runtime["workflowTemplateId"] == "workflow-approved-1"
    assert runtime["payload"]["director_name"] == "Aina"
    assert "attachments" not in call
    assert templates.draft is not None


@pytest.mark.parametrize("channel", ["TELEGRAM", "GMAIL"])
@pytest.mark.anyio
async def test_dispatcher_routes_referenced_template_flow_without_attachment(
    channel: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    managed = (tmp_path / "managed").resolve()
    managed.mkdir(parents=True, exist_ok=True)
    inbound = (tmp_path / "inbound").resolve()
    inbound.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: managed)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: managed)
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: inbound)
    workspace_id = str(get_workflow_settings().workspace_id)
    user = CurrentUser(
        user_id="u-ref-dispatch",
        role=Role.OPERATOR,
        workspace_id=get_workflow_settings().workspace_id,
        email="operator@example.com",
        display_name="Operator",
    )
    repo = _ManagedRepo()
    service = DocumentService(repo, _FlowLlm())  # type: ignore[arg-type]
    uploaded = await service.upload_template(
        user,
        filename="programme.docx",
        data=_fill_docx(),
        scope="PERSONAL",
        name="Programme Letter",
    )
    if channel == "GMAIL":
        sender_id = "requester@example.com"
        first_email = EmailMessage()
        first_email["From"] = sender_id
        first_email["To"] = "ops@example.com"
        first_email["Subject"] = "Fill referenced template"
        first_email["Date"] = "Mon, 30 Nov 2026 09:00:00 +0000"
        first_email.set_content("Please fill in the Programme Letter template.")
        reply_email = EmailMessage()
        reply_email["From"] = sender_id
        reply_email["To"] = "ops@example.com"
        reply_email["Subject"] = "Re: Fill referenced template"
        reply_email["Date"] = "Mon, 30 Nov 2026 09:05:00 +0000"
        reply_email.set_content("Programme director: Aina")
        raw: dict[str, Any] = {
            "id": "msg-ref-1",
            "raw": base64.urlsafe_b64encode(first_email.as_bytes()).decode("ascii").rstrip("="),
        }
        raw_reply = {
            "id": "msg-ref-2",
            "raw": base64.urlsafe_b64encode(reply_email.as_bytes()).decode("ascii").rstrip("="),
        }
        verification = (VerificationMethod.WHITELIST_DKIM_SPF, MessageSource.GMAIL)
    else:
        sender_id = "tg:900001"
        raw = {
            "update_id": 9101,
            "message": {
                "message_id": 1,
                "date": int(datetime.now(timezone.utc).timestamp()),
                "chat": {"id": 900001},
                "from": {"id": 900001, "username": "refuser", "first_name": "Ref"},
                "text": "Please fill in the Programme Letter template.",
            },
        }
        raw_reply = {
            "update_id": 9102,
            "message": {
                "message_id": 2,
                "date": int(datetime.now(timezone.utc).timestamp()),
                "chat": {"id": 900001},
                "from": {"id": 900001, "username": "refuser", "first_name": "Ref"},
                "text": "Programme director: Aina",
            },
        }
        verification = (VerificationMethod.WHITELIST, MessageSource.TELEGRAM)

    async def fake_standardize(
        channel_arg: str, raw_arg: dict[str, Any], **kwargs: Any
    ) -> StandardMessage:
        reply = raw_arg.get("id") == "msg-ref-2" or (
            channel_arg == "TELEGRAM" and raw_arg.get("update_id") == 9102
        )
        body = (
            "Programme director: Aina"
            if reply
            else (
                "Please fill in the Programme Letter template. "
                "Programme name: First Aid Awareness Programme. "
                "Date: 20 January 2027. Venue: Kolej Empat Belas."
            )
        )
        return StandardMessage(
            workspace_id=workspace_id,
            source=verification[1],
            source_message_id="ref-2" if reply else "ref-1",
            raw_hash=("2" if reply else "1") * 64,
            sender=Sender(
                id=sender_id,
                display_name="Requester",
                verified=True,
                verification_method=verification[0],
            ),
            received_at=datetime.now(timezone.utc),
            subject="Fill referenced template" if channel_arg == "GMAIL" else None,
            body_text=body,
            attachments=[],
            metadata={"telegram_chat_id": "900001"} if channel_arg == "TELEGRAM" else {},
        )

    monkeypatch.setattr(dispatcher_module, "standardize_message", fake_standardize)
    async def fake_send_telegram(*, secret: str, chat_id: str, text: str, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr("src.integrations.telegram.send_telegram", fake_send_telegram)
    templates = _FillTemplates()
    instances = _FillInstances()

    async def request_flow(**kwargs: Any) -> dict[str, Any]:
        return await start_request(
            templates=templates,
            instances=instances,
            documents=service,
            request_llm=_FlowLlm(),
            **kwargs,
        )

    async def provider(operator: dict[str, Any]) -> list[dict[str, Any]]:
        return []

    trigger = {
        "templateId": "trigger-1",
        "name": "Generic Trigger",
        "isActive": True,
        "reviewStatus": "APPROVED",
        "steps": [
            {
                "id": "t-1",
                "type": "trigger_telegram" if channel == "TELEGRAM" else "trigger_email",
                "config": {},
            }
        ],
    }
    starter_calls: list[dict[str, Any]] = []

    async def start_trigger(**kwargs: Any) -> dict[str, Any]:
        starter_calls.append(kwargs)
        return {"instanceId": "trigger-run"}

    dispatcher = IngressDispatcher(
        workspace_id=workspace_id,
        gate=_AllowGate(),  # type: ignore[arg-type]
        templates=provider,
        start_workflow=start_trigger,
        start_request=request_flow,
        audit=_QuietAudit(),  # type: ignore[arg-type]
        documents=service,
    )
    operator = {
        "operator_id": "u-ref-dispatch",
        "role": "operator",
        "email": "operator@example.com",
        "display_name": "Operator",
    }
    first = await dispatcher.handle(
        channel=channel,
        raw=raw,
        operator=operator,
        templates=[trigger],
        telegram_token="123:secret-token" if channel == "TELEGRAM" else None,
    )
    assert first.reason == "CLARIFICATION"
    assert str(first.clarification).startswith(TEMPLATE_FILL_MARKER)
    assert "Programme director" in str(first.clarification)
    assert first.skipped == ["trigger-1"]
    assert starter_calls == []
    assert instances.calls == []
    assert dispatcher._pending.get(
        (workspace_id, "u-ref-dispatch", channel, sender_id.removeprefix("tg:"))
    ) is not None

    second = await dispatcher.handle(
        channel=channel,
        raw=raw_reply,
        operator=operator,
        templates=[trigger],
        telegram_token="123:secret-token" if channel == "TELEGRAM" else None,
    )
    assert second.reason is None
    assert second.triggered == ["draft-template-1"]
    assert starter_calls == []
    assert len(instances.calls) == 1
    call = instances.calls[0]
    runtime = call["case_input"]["_runtime_template"]
    assert runtime["source"] == "MANAGED_TEMPLATE"
    assert runtime["sourceTemplateId"] == uploaded["id"]
    assert runtime["payload"]["director_name"] == "Aina"
    assert "attachments" not in call
