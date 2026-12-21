"""Regression and feature tests for the CASE Document Generator remediation.

The tests render real DOCX, XLSX, PDF, JSON, HTML, CSV and PPTX files and read
them back with their own parsers. OCR tests use the installed Tesseract engine
(English and Malay) unless a specific dependency failure is being tested.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import sys
import types
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import docx
import pymupdf
import pytest
from openpyxl import Workbook, load_workbook
from PIL import Image, ImageDraw, ImageFont
from pptx import Presentation
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.pdfgen import canvas as pdf_canvas
from reportlab.platypus import Image as RLImage, Paragraph, SimpleDocTemplate, Table, TableStyle

from src.ai_intent import file_reader
from src.ai_intent.drafter import CONFIG_RULES
from src.ai_intent.llm import LlmUnavailable
from src.security.models import CurrentUser, Role
from src.standardization.utils import sha256_hex
from src.workflow import document_engine
from src.workflow import rules as workflow_rules
from src.workflow.config import get_workflow_settings
from src.workflow.document_engine import (
    DocumentError,
    compile_custom_document,
    compile_document,
    extract_template_schema,
    preview_document,
    store_file,
    synthesize_custom_payload,
)
from src.workflow.document_service import DocumentService
from src.workflow.schemas import NODE_BY_TYPE
from src.workflow.steps import StepFailure, execute_step
from tests.workflow.test_document_engine import (  # noqa: F401  (fixture)
    WS,
    managed,
)

TEMPLATE_WORKSPACE = WS


def _user(operator_id: str = "op-1", role: Role = Role.OPERATOR) -> CurrentUser:
    return CurrentUser(
        user_id=operator_id,
        role=role,
        workspace_id=WS,
        email=f"{operator_id}@example.com",
        display_name=operator_id,
    )


def _png_b64() -> str:
    image = Image.new("RGB", (80, 40), (20, 120, 200))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _png_bytes() -> bytes:
    return base64.b64decode(_png_b64())


def _text_png(text: str) -> bytes:
    image = Image.new("RGB", (1000, 200), "white")
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("arial.ttf", 48)
    except Exception:
        font = None
    draw.text((30, 60), text, fill="black", font=font)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _scanned_pdf(pages: list[str]) -> bytes:
    document = pymupdf.open()
    try:
        for text in pages:
            page = document.new_page(width=595, height=842)
            page.insert_image(pymupdf.Rect(30, 60, 565, 160), stream=_text_png(text))
        return document.tobytes()
    finally:
        document.close()


def _mixed_pdf(typed: str, scanned: str) -> bytes:
    document = pymupdf.open()
    try:
        first = document.new_page(width=595, height=842)
        first.insert_text((72, 72), typed)
        second = document.new_page(width=595, height=842)
        second.insert_image(pymupdf.Rect(30, 60, 565, 160), stream=_text_png(scanned))
        return document.tobytes()
    finally:
        document.close()


def _pdf_from_flowables(path: Path, flowables: list[Any]) -> bytes:
    document = SimpleDocTemplate(str(path), pagesize=(595, 842))
    document.build(flowables)
    return path.read_bytes()


def _grid_table_pdf(path: Path, *, heading: str = "Invoice {{customer_name}}") -> bytes:
    styles = getSampleStyleSheet()
    table = Table(
        [["Item", "Price"], ["{{item_name}}", "{{total}}"]],
        colWidths=[200, 200],
    )
    table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black)]))
    return _pdf_from_flowables(
        path,
        [
            Paragraph(heading, styles["Heading1"]),
            Paragraph("Reference: {{reference}}", styles["Normal"]),
            table,
            Paragraph("Closing label", styles["Normal"]),
        ],
    )


class _CapturingWeasyPrint:
    """Mocked primary PDF renderer: records the HTML and writes a real PDF."""

    html: list[str] = []

    class HTML:
        def __init__(self, *, string: str) -> None:
            _CapturingWeasyPrint.html.append(string)

        def write_pdf(self, target: str) -> None:
            buffer = io.BytesIO()
            pdf = pdf_canvas.Canvas(buffer)
            pdf.drawString(72, 720, "primary renderer output")
            pdf.save()
            Path(target).write_bytes(buffer.getvalue())


def _no_weasyprint(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Unavailable:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("WeasyPrint native libraries are unavailable")

    monkeypatch.setitem(sys.modules, "weasyprint", types.SimpleNamespace(HTML=_Unavailable))


# ---------------------------------------------------------------------------
# In-memory repository for lifecycle / service tests
# ---------------------------------------------------------------------------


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
            "createdAt": "2026-12-17T00:00:00.000Z",
            "kind": "template",
        }

    async def template_row(self, template_id: str) -> dict[str, Any] | None:
        return self.templates.get(template_id)

    async def delete_template(self, template_id: str) -> dict[str, Any] | None:
        row = self.templates.pop(template_id, None)
        if row is None:
            return None
        return {
            "id": template_id,
            "scope": row["scope"],
            "format": row["format"],
            "sizeBytes": row["size_bytes"],
        }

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
            "document_id": document_id,
            "workspace_id": kwargs["workspace_id"],
            "operator_id": kwargs["operator_id"],
            "storage_path": kwargs["storage_path"],
            "mime_type": kwargs["mime_type"],
            "size_bytes": kwargs["size_bytes"],
            "created_at": datetime.now(timezone.utc),
        }
        return record

    async def generated_row(self, document_id: str) -> dict[str, Any] | None:
        return self.generated.get(document_id)

    async def delete_generated(self, document_id: str) -> dict[str, Any] | None:
        row = self.generated.pop(document_id, None)
        if row is None:
            return None
        return {
            "id": document_id,
            "templateId": row.get("templateId"),
            "scope": row["scope"],
            "format": row["format"],
            "sizeBytes": row["size_bytes"],
        }


class _Llm:
    model_name = "fake-document-model"

    def __init__(self, payload: Any = None, *, unavailable: bool = False) -> None:
        self.payload = payload
        self.unavailable = unavailable
        self.prompts: list[str] = []

    async def generate_json(self, prompt: str, **_kwargs: Any) -> Any:
        self.prompts.append(prompt)
        if self.unavailable:
            raise LlmUnavailable("OLLAMA_UNAVAILABLE")
        return self.payload


# ---------------------------------------------------------------------------
# P1.1 / P2.1 / P2.2 / Section 12 — PDF template structure and fallback
# ---------------------------------------------------------------------------


def test_pdf_template_fallback_preserves_structure_table_and_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_weasyprint(monkeypatch)
    styles = getSampleStyleSheet()
    table = Table([["Item", "Price"], ["{{item_name}}", "{{total}}"]], colWidths=[200, 200])
    table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black)]))
    template = _pdf_from_flowables(
        tmp_path / "template.pdf",
        [
            Paragraph("Invoice {{customer_name}}", styles["Heading1"]),
            Paragraph("Reference: {{reference}}", styles["Normal"]),
            table,
            RLImage(io.BytesIO(_png_bytes()), width=60, height=30),
            Paragraph("Closing label", styles["Normal"]),
        ],
    )
    schema = extract_template_schema("PDF", template, "invoice.pdf")
    assert {item["key"] for item in schema["placeholders"]} == {
        "customer_name",
        "reference",
        "item_name",
        "total",
    }
    assert schema["layout_source"] == "STRUCTURED"
    assert schema["tables"], "the grid table must be extracted as a table"
    assert schema["layout_limitations"] == []
    assert schema["fallback_unsupported"] == []

    target = tmp_path / "filled.pdf"
    compile_document(
        fmt="PDF",
        template_data=template,
        schema=schema,
        payload={
            "customer_name": "ACME",
            "reference": "REF-9",
            "item_name": "Pen",
            "total": "42",
        },
        target=target,
    )
    output = target.read_bytes()
    assert output.startswith(b"%PDF")
    text = preview_document("PDF", output)["text"]
    for expected in ("Invoice ACME", "Reference: REF-9", "Item", "Price", "Pen", "42", "Closing label"):
        assert expected in text
    # Ordering is preserved: heading, label, table, closing label.
    assert text.index("Invoice ACME") < text.index("Reference: REF-9")
    assert text.index("Reference: REF-9") < text.index("Pen")
    assert text.index("Pen") < text.index("Closing label")
    document = pymupdf.open(stream=output, filetype="pdf")
    try:
        page = document[0]
        assert page.get_images(), "the template image must survive the fallback"
        tables = page.find_tables().tables
        assert tables, "the fallback must render a real table"
        rows = tables[0].extract()
        assert ["Item", "Price"] in rows
        assert ["Pen", "42"] in rows
    finally:
        document.close()


def test_pdf_template_primary_renderer_receives_structured_blueprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _CapturingWeasyPrint.html = []
    monkeypatch.setitem(sys.modules, "weasyprint", _CapturingWeasyPrint)
    template = _grid_table_pdf(tmp_path / "template.pdf")
    schema = extract_template_schema("PDF", template, "invoice.pdf")
    target = tmp_path / "filled-primary.pdf"
    compile_document(
        fmt="PDF",
        template_data=template,
        schema=schema,
        payload={
            "customer_name": "ACME",
            "reference": "REF-9",
            "item_name": "Pen",
            "total": "42",
        },
        target=target,
    )
    assert target.read_bytes().startswith(b"%PDF")
    assert _CapturingWeasyPrint.html, "the primary renderer must be used when it loads"
    markup = _CapturingWeasyPrint.html[0]
    assert "Invoice ACME" in markup
    assert "<table>" in markup and "<td>Pen</td>" in markup
    assert "Reference: REF-9" in markup


def test_pdf_template_fallback_reports_unsupported_elements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    buffer = io.BytesIO()
    pdf = pdf_canvas.Canvas(buffer)
    pdf.drawString(72, 720, "Invoice {{customer_name}}")
    pdf.rect(72, 600, 120, 60, stroke=1, fill=0)
    pdf.save()
    template = buffer.getvalue()
    schema = extract_template_schema("PDF", template, "vector.pdf")
    assert "vector graphics" in schema["fallback_unsupported"]
    _no_weasyprint(monkeypatch)
    target = tmp_path / "filled.pdf"
    with pytest.raises(DocumentError) as error:
        compile_document(
            fmt="PDF",
            template_data=template,
            schema=schema,
            payload={"customer_name": "ACME"},
            target=target,
        )
    assert error.value.code == "PDF_FALLBACK_UNSUPPORTED"
    assert "vector graphics" in error.value.message
    assert not target.exists()


def test_custom_pdf_includes_subtitle_in_fallback_and_primary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {
        "title": "Complaint report",
        "subtitle": "Prepared for A. Rahman",
        "content": "A. Rahman reported a blocked drain.",
    }
    _no_weasyprint(monkeypatch)
    target = tmp_path / "fallback.pdf"
    compile_custom_document(fmt="PDF", payload=payload, target=target)
    document = pymupdf.open(stream=target.read_bytes(), filetype="pdf")
    try:
        blocks = document[0].get_text("blocks")
        text = "\n".join(block[4] for block in blocks)
        assert "Complaint report" in text
        assert "Prepared for A. Rahman" in text
        assert "A. Rahman reported a blocked drain." in text
        positions = {
            "title": next(b[1] for b in blocks if "Complaint report" in b[4]),
            "subtitle": next(b[1] for b in blocks if "Prepared for A. Rahman" in b[4]),
            "body": next(b[1] for b in blocks if "blocked drain" in b[4]),
        }
        assert positions["title"] < positions["subtitle"] < positions["body"]
    finally:
        document.close()

    _CapturingWeasyPrint.html = []
    monkeypatch.setitem(sys.modules, "weasyprint", _CapturingWeasyPrint)
    primary = tmp_path / "primary.pdf"
    compile_custom_document(fmt="PDF", payload=payload, target=primary)
    markup = _CapturingWeasyPrint.html[0]
    assert '<p class="subtitle">Prepared for A. Rahman</p>' in markup
    assert "blocked drain" in markup


# ---------------------------------------------------------------------------
# P1.2 — XLSX loop expansion beyond 20 blocks
# ---------------------------------------------------------------------------


def test_xlsx_expands_twenty_two_loop_blocks_without_unresolved_tokens(
    tmp_path: Path,
) -> None:
    workbook = Workbook()
    sheet = workbook.active
    for index in range(1, 23):
        sheet.cell(row=index, column=1, value=f"Row{index}")
        sheet.cell(row=index, column=2, value="{{items" + str(index) + "[].name}}")
    buffer = io.BytesIO()
    workbook.save(buffer)
    template = buffer.getvalue()
    schema = extract_template_schema("XLSX", template, "loops.xlsx")
    assert len(schema["loops"]) == 22

    payload: dict[str, Any] = {}
    for index in range(1, 23):
        payload[f"items{index}"] = [
            {"name": f"V{index}a"},
            {"name": f"V{index}b"},
        ]
    target = tmp_path / "loops.xlsx"
    compile_document(fmt="XLSX", template_data=template, schema=schema, payload=payload, target=target)
    rendered = load_workbook(target).active
    values = [cell.value for row in rendered.iter_rows() for cell in row if cell.value is not None]
    assert rendered.max_row == 44
    assert not [value for value in values if isinstance(value, str) and (
        "{{" in value or "[]." in value or "items" in value
    )]
    assert "V1a" in values and "V1b" in values
    assert "V22a" in values and "V22b" in values


# ---------------------------------------------------------------------------
# P2.3 — JSON unsupported loop syntax
# ---------------------------------------------------------------------------


def test_json_template_loop_syntax_is_rejected(tmp_path: Path) -> None:
    template = json.dumps(
        {"customer": "{{customer_name}}", "items": [{"name": "{{items[].name}}"}]}
    ).encode()
    with pytest.raises(DocumentError) as error:
        extract_template_schema("JSON", template, "loop.json")
    assert error.value.code == "JSON_LOOP_UNSUPPORTED"
    assert "items[].name" in error.value.message or "array or loop" in error.value.message

    target = tmp_path / "out.json"
    with pytest.raises(DocumentError) as compile_error:
        compile_document(
            fmt="JSON",
            template_data=template,
            schema={
                "format": "JSON",
                "placeholders": [{"key": "customer_name"}],
                "loops": [],
                "schema_source": "TOKENS",
            },
            payload={"customer_name": "ACME"},
            target=target,
        )
    assert compile_error.value.code == "JSON_LOOP_UNSUPPORTED"
    assert not target.exists()


# ---------------------------------------------------------------------------
# P2.4 / P3.1 — Legacy builders
# ---------------------------------------------------------------------------


def test_legacy_excel_preserves_numeric_looking_strings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.document_generators.xlsx import excel_builder
    from src.document_generators.xlsx.excel_schemas import ExcelDocumentSchema, ExcelSheetData

    folder = tmp_path / "xlsx"
    folder.mkdir()
    monkeypatch.setattr(excel_builder, "__file__", str(folder / "excel_builder.py"))
    payload = ExcelDocumentSchema(
        filename="values.xlsx",
        title="Values",
        sheets=[
            ExcelSheetData(
                sheet_name="Rows",
                headers=["Code", "Amount", "Count", "Note"],
                rows=[["00123", "45.50", "7", "plain"], ["00999", "0.10", "3", "text"]],
            )
        ],
    )
    saved = Path(excel_builder.generate_excel_safely(payload))
    workbook = load_workbook(saved)
    try:
        sheet = workbook["Rows"]
        assert sheet["A4"].value == "00123" and sheet["A4"].data_type == "s"
        assert sheet["B4"].value == "45.50" and sheet["B4"].data_type == "s"
        assert sheet["C4"].value == "7" and sheet["C4"].data_type == "s"
        assert sheet["A5"].value == "00999"
        assert sheet["B5"].value == "0.10"
        assert sheet["B5"].data_type == "s"
    finally:
        workbook.close()


def test_legacy_builders_never_duplicate_uppercase_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.document_generators.pdf import pdf_builder
    from src.document_generators.pdf.schemas import PDFDocumentSchema, PDFSection
    from src.document_generators.word import word_builder
    from src.document_generators.word.word_schemas import WordDocumentSchema, WordSection
    from src.document_generators.xlsx import excel_builder
    from src.document_generators.xlsx.excel_schemas import ExcelDocumentSchema, ExcelSheetData

    folders = {name: tmp_path / name for name in ("pdf", "word", "xlsx")}
    for folder in folders.values():
        folder.mkdir()
    monkeypatch.setattr(pdf_builder, "__file__", str(folders["pdf"] / "pdf_builder.py"))
    monkeypatch.setattr(word_builder, "__file__", str(folders["word"] / "word_builder.py"))
    monkeypatch.setattr(excel_builder, "__file__", str(folders["xlsx"] / "excel_builder.py"))

    pdf_path = Path(
        pdf_builder.generate_pdf_safely(
            PDFDocumentSchema(
                filename="Report.PDF",
                document_title="Report",
                subtitle=None,
                sections=[PDFSection(heading="H", body="Body")],
                table=None,
            )
        )
    )
    docx_path = Path(
        word_builder.generate_word_safely(
            WordDocumentSchema(
                filename="Letter.DOCX",
                document_title="Letter",
                author_or_subtitle=None,
                sections=[WordSection(heading="H", paragraphs=["Body"])],
            )
        )
    )
    xlsx_path = Path(
        excel_builder.generate_excel_safely(
            ExcelDocumentSchema(
                filename="Sheet.XLSX",
                title="Sheet",
                sheets=[ExcelSheetData(sheet_name="S", headers=["A"], rows=[["B"]])],
            )
        )
    )
    for path, suffix in ((pdf_path, ".pdf"), (docx_path, ".docx"), (xlsx_path, ".xlsx")):
        assert path.name.lower().endswith(suffix)
        assert not path.name.lower().endswith(f"{suffix}{suffix}")
        assert path.is_file()


# ---------------------------------------------------------------------------
# P2.5 / Section 13 — OCR for scanned PDF templates
# ---------------------------------------------------------------------------


class _OcrSettings:
    ocr_enabled = True
    ocr_lang = "eng+msa"
    ocr_max_pixels = 40_000_000
    ocr_min_width = 0
    max_text_chars = 40_000
    ocr_timeout_seconds = 60.0
    tessdata_dir = ""
    ocr_pdf_dpi = 200
    ocr_pdf_max_pages = 10
    tesseract_cmd = ""


@pytest.fixture(autouse=True)
def _clear_language_cache():
    file_reader._LANGUAGE_CACHE.clear()
    yield
    file_reader._LANGUAGE_CACHE.clear()


def _enable_real_ocr(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> None:
    settings = _OcrSettings()
    for key, value in overrides.items():
        setattr(settings, key, value)
    monkeypatch.setattr(file_reader, "get_ai_settings", lambda: settings)


def test_scanned_pdf_template_ocr_english_and_malay_with_real_tesseract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_real_ocr(monkeypatch, ocr_lang="eng+msa")
    import pytesseract

    installed = set(pytesseract.get_languages())
    if "eng" not in installed or "msa" not in installed:
        pytest.skip("Tesseract language data for eng and msa is not installed")
    english = extract_template_schema("PDF", _scanned_pdf(["SCANNED REPORT"]), "scan.pdf")
    assert english["ocr_pages"] == [1]
    assert english["auto_content"] is True
    assert english["layout_limitations"] == ["ocr_text_only"]
    english_text = " ".join(
        block.get("text", "")
        for page in english["layout_pages"]
        for block in page["blocks"]
    )
    assert "SCANNED REPORT" in english_text

    malay = extract_template_schema(
        "PDF", _scanned_pdf(["LAPORAN KEROSAKAN SISTEM"]), "scan-ms.pdf"
    )
    malay_text = " ".join(
        block.get("text", "")
        for page in malay["layout_pages"]
        for block in page["blocks"]
    )
    assert "LAPORAN" in malay_text and "KEROSAKAN" in malay_text

    # The OCR text becomes the template body and compiles to a real PDF.
    target = Path(__import__("tempfile").mkdtemp()) / "ocr-filled.pdf"
    compile_document(
        fmt="PDF",
        template_data=_scanned_pdf(["SCANNED REPORT"]),
        schema=english,
        payload={"content": "Generated body text"},
        target=target,
    )
    output_text = preview_document("PDF", target.read_bytes())["text"]
    assert "SCANNED REPORT" in output_text
    assert "Generated body text" in output_text


def test_mixed_pdf_template_ocrs_only_scanned_pages_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_real_ocr(monkeypatch)
    mixed = _mixed_pdf("Typed page {{customer_name}}", "SECOND PAGE SCAN")
    schema = extract_template_schema("PDF", mixed, "mixed.pdf")
    assert schema["ocr_pages"] == [2]
    assert [item["key"] for item in schema["placeholders"]] == ["customer_name"]
    pages = schema["layout_pages"]
    assert len(pages) == 2
    first_text = " ".join(block.get("text", "") for block in pages[0]["blocks"])
    second_text = " ".join(block.get("text", "") for block in pages[1]["blocks"])
    assert "Typed page {{customer_name}}" in first_text
    assert "SECOND PAGE SCAN" in second_text


def test_scanned_pdf_ocr_disabled_and_missing_dependencies_are_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scan = _scanned_pdf(["SCANNED REPORT"])

    _enable_real_ocr(monkeypatch, ocr_enabled=False)
    with pytest.raises(DocumentError) as disabled:
        extract_template_schema("PDF", scan, "scan.pdf")
    assert disabled.value.code == "OCR_DISABLED"
    assert disabled.value.status_code == 503

    _enable_real_ocr(monkeypatch)
    monkeypatch.setitem(sys.modules, "pytesseract", None)
    with pytest.raises(DocumentError) as missing:
        extract_template_schema("PDF", scan, "scan.pdf")
    assert missing.value.code == "OCR_UNAVAILABLE"
    assert missing.value.status_code == 503

    class _OnlyEnglish:
        class Output:
            DICT = "dict"

        class TesseractNotFoundError(Exception):
            pass

        @staticmethod
        def get_languages() -> list[str]:
            return ["eng"]

        @staticmethod
        def image_to_data(*args: Any, **kwargs: Any) -> dict[str, Any]:  # pragma: no cover
            raise AssertionError("OCR must not run when a requested language is missing")

    _enable_real_ocr(monkeypatch, ocr_lang="eng+msa")
    monkeypatch.setitem(sys.modules, "pytesseract", _OnlyEnglish)
    with pytest.raises(DocumentError) as language:
        extract_template_schema("PDF", scan, "scan.pdf")
    assert language.value.code == "OCR_LANGUAGE_UNAVAILABLE"
    assert language.value.status_code == 503


# ---------------------------------------------------------------------------
# P2.6 — Custom JSON validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {},
        [],
        ["not", "an", "object"],
        {"content": {"a": 1}},
        {"title": "Title"},
        {"title": "", "content": {"a": 1}},
        {"title": "Title", "content": {}},
        {"title": "Title", "content": ""},
        {"title": "Title", "content": []},
    ],
)
def test_custom_json_validation_rejects_invalid_payloads(
    tmp_path: Path, payload: Any
) -> None:
    target = tmp_path / "invalid.json"
    with pytest.raises(DocumentError) as error:
        compile_custom_document(fmt="JSON", payload=payload, target=target)  # type: ignore[arg-type]
    assert error.value.code == "DOCUMENT_PAYLOAD_INVALID"
    assert not target.exists()


@pytest.mark.anyio
async def test_custom_json_synthesis_rejects_invalid_model_shapes() -> None:
    for invalid in ({}, [], {"title": "T"}, {"title": "T", "content": {}}, {"content": {}}):
        llm = _Llm(invalid)
        with pytest.raises(DocumentError) as error:
            await synthesize_custom_payload(llm, "JSON", {"case": {"a": "b"}}, None)
        assert error.value.code == "DOCUMENT_PAYLOAD_INVALID"


# ---------------------------------------------------------------------------
# P3.2 / P3.3 / P3.4 / Section 6
# ---------------------------------------------------------------------------


def test_template_required_value_is_rejected_and_optional_stays_blank(
    tmp_path: Path,
) -> None:
    document = docx.Document()
    document.add_paragraph("Name: {{name}}")
    document.add_paragraph("Note: {{note}}")
    buffer = io.BytesIO()
    document.save(buffer)
    data = buffer.getvalue()
    schema = extract_template_schema("DOCX", data, "required.docx")
    assert all(item["required"] is True for item in schema["placeholders"])
    schema["placeholders"][1]["required"] = False  # `note` is explicitly optional

    good = tmp_path / "good.docx"
    compile_document(
        fmt="DOCX",
        template_data=data,
        schema=schema,
        payload={"name": "Aisyah"},
        target=good,
    )
    texts = [p.text.strip() for p in docx.Document(str(good)).paragraphs if p.text.strip()]
    assert texts == ["Name: Aisyah", "Note:"]

    missing = tmp_path / "missing.docx"
    with pytest.raises(DocumentError) as error:
        compile_document(
            fmt="DOCX",
            template_data=data,
            schema=schema,
            payload={"note": "Optional"},
            target=missing,
        )
    assert error.value.code == "DOCUMENT_REQUIRED_VALUE_MISSING"
    assert "Name" in error.value.message
    assert not missing.exists()


@pytest.mark.anyio
async def test_storage_failures_return_structured_errors_without_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = (tmp_path / "managed").resolve()
    root.mkdir()
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: root)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: root)

    secret_path = r"C:\private\server\documents\secret.docx"

    def _fail_write(self: Path, data: bytes) -> int:
        raise OSError(f"[Errno 28] disk full: {secret_path}")

    monkeypatch.setattr(Path, "write_bytes", _fail_write)
    with pytest.raises(DocumentError) as error:
        store_file(kind="generated", workspace_id=WS, fmt="DOCX", data=b"data")
    assert error.value.code == "DOCUMENT_STORAGE_FAILED"
    assert error.value.status_code == 500
    assert secret_path not in error.value.message
    assert "private" not in error.value.message

    monkeypatch.undo()
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: root)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: root)

    document = docx.Document()
    document.add_paragraph("{{name}}")
    buffer = io.BytesIO()
    document.save(buffer)
    repo = _Repo()
    service = DocumentService(repo, _Llm())

    def _fail_store(**kwargs: Any) -> str:
        raise OSError(f"permission denied: {secret_path}")

    monkeypatch.setattr("src.workflow.document_service.store_file", _fail_store)
    with pytest.raises(DocumentError) as upload_error:
        await service.upload_template(
            _user(), filename="template.docx", data=buffer.getvalue(), scope="PERSONAL"
        )
    assert upload_error.value.code == "DOCUMENT_STORAGE_FAILED"
    assert secret_path not in upload_error.value.message
    assert repo.templates == {}

    monkeypatch.undo()
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: root)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: root)

    class _BrokenFile:
        def read_bytes(self) -> bytes:
            raise OSError(f"cannot read {secret_path}")

    seed_service = DocumentService(repo, _Llm())
    upload = await seed_service.upload_template(
        _user(), filename="template.docx", data=buffer.getvalue(), scope="PERSONAL"
    )
    monkeypatch.setattr(
        "src.workflow.document_service.resolve_stored_path", lambda _path: _BrokenFile()
    )
    with pytest.raises(DocumentError) as generate_error:
        await seed_service.test_generate(
            _user(), template_id=upload["id"], values={"name": "Aisyah"}
        )
    assert generate_error.value.code == "DOCUMENT_STORAGE_FAILED"
    assert secret_path not in generate_error.value.message


def test_xlsx_preview_reports_truncation_when_row_cap_is_reached() -> None:
    workbook = Workbook()
    sheet = workbook.active
    for index in range(1, 66):
        sheet.cell(row=index, column=1, value=f"row-{index}")
    buffer = io.BytesIO()
    workbook.save(buffer)
    truncated = preview_document("XLSX", buffer.getvalue())
    assert truncated["truncated"] is True
    assert "…" in truncated["text"]
    assert "row-64" not in truncated["text"]

    small = Workbook()
    small.active.cell(row=1, column=1, value="only row")
    small_buffer = io.BytesIO()
    small.save(small_buffer)
    complete = preview_document("XLSX", small_buffer.getvalue())
    assert complete["truncated"] is False
    assert "only row" in complete["text"]
    assert "…" not in complete["text"]


def test_pymupdf_import_uses_supported_module_with_fitz_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = document_engine._pymupdf_module()
    assert module is not None and hasattr(module, "open")
    fake_fitz = types.SimpleNamespace(open=lambda *a, **k: None)
    monkeypatch.setitem(sys.modules, "pymupdf", None)
    monkeypatch.setitem(sys.modules, "fitz", fake_fitz)
    try:
        assert document_engine._pymupdf_module() is fake_fitz
    finally:
        module = document_engine._pymupdf_module()
        assert module is not None


# ---------------------------------------------------------------------------
# Section 7 — Multiple worksheets in custom XLSX
# ---------------------------------------------------------------------------


def test_custom_xlsx_multiple_worksheets_types_formatting_and_validation(
    tmp_path: Path,
) -> None:
    payload = {
        "title": "Complaint report",
        "sheets": [
            {
                "name": "Complaints",
                "title": "Complaints register",
                "headers": ["Code", "Amount", "Active", "Date"],
                "columns": [
                    {"type": "string"},
                    {"type": "number", "format": "0.00"},
                    {"type": "boolean"},
                    {"type": "date", "format": "yyyy-mm-dd"},
                ],
                "rows": [
                    ["00123", "45.50", True, "2026-12-17"],
                    ["00999", 12, False, "2026-01-02"],
                ],
            },
            {
                "name": "Summary",
                "headers": ["Label", "Value"],
                "rows": [["Total", 2]],
            },
            {"name": "Empty"},
        ],
    }
    target = tmp_path / "multi.xlsx"
    compiled = compile_custom_document(fmt="XLSX", payload=payload, target=target)
    assert compiled.mime_type == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    workbook = load_workbook(target)
    try:
        assert workbook.sheetnames == ["Complaints", "Summary", "Empty"]
        sheet = workbook["Complaints"]
        assert sheet["A1"].value == "Complaints register"
        assert sheet["A2"].value == "Code"
        assert sheet["A2"].font.bold is True
        assert sheet["A3"].value == "00123" and sheet["A3"].data_type == "s"
        assert sheet["B3"].value == 45.5 and sheet["B3"].data_type == "n"
        assert sheet["B3"].number_format == "0.00"
        assert sheet["C3"].value is True and sheet["C3"].data_type == "b"
        assert sheet["D3"].value == datetime(2026, 12, 17)
        assert sheet["D3"].number_format == "yyyy-mm-dd"
        assert sheet["A4"].value == "00999"
        summary = workbook["Summary"]
        assert [summary["A1"].value, summary["B1"].value] == ["Label", "Value"]
        assert [summary["A2"].value, summary["B2"].value] == ["Total", 2]
        assert workbook["Empty"].max_row == 1
        assert sheet.freeze_panes == "A3"
    finally:
        workbook.close()

    for bad, code in (
        (
            {"sheets": [{"name": "One"}, {"name": "one"}]},
            "XLSX_SHEET_NAME_DUPLICATE",
        ),
        ({"sheets": [{"name": "Bad/Name"}]}, "XLSX_SHEET_NAME_INVALID"),
        ({"sheets": [{"name": ""}]}, "XLSX_SHEET_NAME_INVALID"),
        ({"sheets": [{"name": "A" * 32}]}, "XLSX_SHEET_NAME_INVALID"),
        ({"sheets": []}, "XLSX_INVALID"),
        ({"sheets": "not a list"}, "XLSX_INVALID"),
        ({"sheets": [{"name": "S", "rows": ["not a row"]}]}, "XLSX_INVALID"),
        ({"sheets": [{"name": "S", "headers": "bad"}]}, "XLSX_INVALID"),
        (
            {
                "sheets": [
                    {
                        "name": "S",
                        "headers": ["N"],
                        "columns": [{"type": "number"}],
                        "rows": [["not a number"]],
                    }
                ]
            },
            "XLSX_INVALID_DATA",
        ),
    ):
        with pytest.raises(DocumentError) as error:
            compile_custom_document(
                fmt="XLSX", payload=bad, target=tmp_path / "bad.xlsx"  # type: ignore[arg-type]
            )
        assert error.value.code == code


# ---------------------------------------------------------------------------
# Section 8 — CSV generation
# ---------------------------------------------------------------------------


def test_csv_generation_escaping_unicode_missing_values_and_validation(
    tmp_path: Path,
) -> None:
    payload = {
        "title": "Aduan",
        "headers": ["Name", "Note", "Empty"],
        "rows": [
            ['A, B', 'He said "hi"\nnext line', None],
            ["Siti Nurhaliza", "Aduan kerosakan jalan — Kuala Lumpur", "OK"],
        ],
    }
    target = tmp_path / "complaints.csv"
    compiled = compile_custom_document(fmt="CSV", payload=payload, target=target)
    assert compiled.mime_type == "text/csv; charset=utf-8"
    raw = target.read_bytes()
    assert raw.decode("utf-8").startswith("Name,Note,Empty")
    with target.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == ["Name", "Note", "Empty"]
    assert rows[1] == ["A, B", 'He said "hi"\nnext line', ""]
    assert rows[2] == ["Siti Nurhaliza", "Aduan kerosakan jalan — Kuala Lumpur", "OK"]
    preview = preview_document("CSV", raw)
    assert preview["format"] == "CSV"
    assert "Siti Nurhaliza" in preview["text"]

    for bad in (
        {"headers": [], "rows": []},
        {"headers": "Name", "rows": []},
        {"headers": ["Name"], "rows": ["not a row"]},
        {},
        [],
    ):
        with pytest.raises(DocumentError):
            compile_custom_document(fmt="CSV", payload=bad, target=tmp_path / "bad.csv")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Section 9 — Rich custom DOCX
# ---------------------------------------------------------------------------


def test_rich_docx_formatting_lists_tables_images_and_page_layout(
    tmp_path: Path,
) -> None:
    payload = {
        "title": "Complaint report",
        "subtitle": "Prepared for the housing office",
        "header": "CASE confidential",
        "footer": "Page footer",
        "margins": {"top": 60, "bottom": 60, "left": 50, "right": 50},
        "pageSize": "A4",
        "content": [
            {"type": "heading", "level": 2, "text": "Findings"},
            {
                "type": "paragraph",
                "align": "center",
                "fontSize": 14,
                "runs": [
                    {"text": "Bold", "bold": True},
                    {"text": " Italic", "italic": True},
                    {"text": " Underlined", "underline": True, "color": "#aa0000"},
                ],
            },
            {"type": "list", "ordered": True, "items": ["First step", {"text": "Nested", "level": 1}]},
            {"type": "list", "ordered": False, "items": ["Bullet point"]},
            {"type": "table", "headers": ["Item", "Price"], "rows": [["Pen", "2.50"]]},
            {
                "type": "image",
                "src": "data:image/png;base64," + _png_b64(),
                "width": 1.5,
                "align": "center",
                "alt": "Logo",
            },
            {"type": "pagebreak"},
            {"type": "paragraph", "text": "Second page body"},
        ],
    }
    target = tmp_path / "rich.docx"
    compiled = compile_custom_document(fmt="DOCX", payload=payload, target=target)
    assert compiled.size == target.stat().st_size
    document = docx.Document(str(target))
    texts = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
    assert texts[0] == "Complaint report"
    assert texts[1] == "Prepared for the housing office"
    assert "Findings" in texts
    assert "Bold Italic Underlined" in texts
    assert "First step" in texts and "Nested" in texts
    assert "Bullet point" in texts
    assert "Second page body" in texts
    styles = [paragraph.style.name for paragraph in document.paragraphs if paragraph.text.strip()]
    assert "List Number" in styles and "List Bullet" in styles
    runs = [
        run
        for paragraph in document.paragraphs
        for run in paragraph.runs
        if run.text in {"Bold", " Italic", " Underlined"}
    ]
    by_text = {run.text: run for run in runs}
    assert by_text["Bold"].bold is True
    assert by_text[" Italic"].italic is True
    assert by_text[" Underlined"].underline is True
    assert str(by_text[" Underlined"].font.color.rgb).lower() == "aa0000"
    centered = next(p for p in document.paragraphs if p.text == "Bold Italic Underlined")
    assert centered.alignment == 1  # WD_ALIGN_PARAGRAPH.CENTER
    assert document.tables[0].rows[0].cells[0].text == "Item"
    assert document.tables[0].rows[1].cells[1].text == "2.50"
    assert len(document.inline_shapes) == 1
    assert document.sections[0].header.paragraphs[0].text == "CASE confidential"
    assert document.sections[0].footer.paragraphs[0].text == "Page footer"
    assert int(document.sections[0].left_margin.pt) == 50
    assert any("w:br" in paragraph._p.xml and 'type="page"' in paragraph._p.xml for paragraph in document.paragraphs)

    for bad in (
        {"title": "T", "content": [{"type": "unknown", "text": "x"}]},
        {"title": "T", "content": [{"type": "paragraph"}]},
        {"title": "T", "content": [{"type": "image", "src": "/etc/passwd"}]},
        {"title": "T", "content": [{"type": "image", "data": "not-base64"}]},
        {"title": "T", "content": [{"type": "paragraph", "text": "x", "align": "sideways"}]},
        {"title": "T", "content": [{"type": "table", "rows": ["bad"]}]},
        {"title": "T", "content": [{"type": "list", "items": "bad"}]},
        {"title": "T", "subtitle": 7, "content": []},
        {"title": "T", "content": "text", "margins": {"left": -5}},
    ):
        with pytest.raises(DocumentError):
            compile_custom_document(fmt="DOCX", payload=bad, target=tmp_path / "bad.docx")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Section 10 — Rich custom PDF
# ---------------------------------------------------------------------------


def test_rich_pdf_formatting_tables_images_pagebreaks_and_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {
        "title": "Complaint report",
        "subtitle": "Prepared for the housing office",
        "header": "CASE confidential",
        "footer": "Page {page}",
        "margins": {"top": 54, "bottom": 54, "left": 50, "right": 50},
        "content": [
            {"type": "heading", "level": 2, "text": "Findings"},
            {"type": "paragraph", "text": "Bold Italic Underlined", "bold": True, "italic": True, "underline": True, "fontSize": 13, "align": "center"},
            {"type": "list", "ordered": False, "items": ["Bullet point"]},
            {"type": "list", "ordered": True, "items": ["Step one", "Step two"]},
            {"type": "table", "headers": ["Item", "Price"], "rows": [["Pen", "2.50"]]},
            {"type": "image", "data": _png_b64(), "width": 1.2, "align": "center"},
            {"type": "pagebreak"},
            {"type": "paragraph", "text": "Second page body"},
        ],
    }
    _no_weasyprint(monkeypatch)
    target = tmp_path / "rich.pdf"
    compile_custom_document(fmt="PDF", payload=payload, target=target)
    data = target.read_bytes()
    assert data.startswith(b"%PDF")
    document = pymupdf.open(stream=data, filetype="pdf")
    try:
        assert document.page_count >= 2
        text = "\n".join(page.get_text() for page in document)
        for expected in (
            "Complaint report",
            "Prepared for the housing office",
            "CASE confidential",
            "Findings",
            "Bold Italic Underlined",
            "Bullet point",
            "Step one",
            "Step two",
            "Item",
            "Price",
            "Pen",
            "2.50",
            "Second page body",
        ):
            assert expected in text
        assert "Page 1" in document[0].get_text()
        assert "Page 2" in document[1].get_text()
        assert any(page.get_images() for page in document)
        table_rows = []
        for page in document:
            for table in page.find_tables().tables:
                table_rows.extend(table.extract())
        assert ["Item", "Price"] in table_rows
        assert ["Pen", "2.50"] in table_rows
    finally:
        document.close()

    _CapturingWeasyPrint.html = []
    monkeypatch.setitem(sys.modules, "weasyprint", _CapturingWeasyPrint)
    primary = tmp_path / "rich-primary.pdf"
    compile_custom_document(fmt="PDF", payload=payload, target=primary)
    markup = _CapturingWeasyPrint.html[0]
    assert '<p class="subtitle">Prepared for the housing office</p>' in markup
    assert "@page { size:" in markup and "margin: 54.00pt" in markup
    assert 'content: "CASE confidential"' in markup
    assert 'content: "Page " counter(page)' in markup
    assert "<table>" in markup and "data:image/png;base64," in markup
    assert "page-break" in markup


# ---------------------------------------------------------------------------
# Section 11 — HTML CSS, images, styling and sanitisation
# ---------------------------------------------------------------------------


def test_html_custom_styling_images_and_sanitisation(tmp_path: Path) -> None:
    payload = {
        "title": "Aduan <b>Report</b>",
        "subtitle": "Disemak oleh pegawai",
        "css": "body{color:#112233} .note{color:#aa0000;font-weight:700}",
        "content": [
            {"type": "heading", "level": 1, "text": "Findings"},
            {"type": "paragraph", "text": "Literal <script>alert(1)</script>", "align": "center"},
            {"type": "list", "ordered": False, "items": ["Satu", "Dua"]},
            {"type": "table", "headers": ["Item", "Price"], "rows": [["Pen", "2.50"]]},
            {"type": "image", "data": _png_b64(), "width": 1.0, "align": "center", "alt": "Logo"},
            {"type": "paragraph", "text": "Safe link", "runs": [{"text": "Bold", "bold": True}]},
        ],
        "contentHtml": '<div class="note">Safe fragment</div>',
    }
    target = tmp_path / "custom.html"
    compiled = compile_custom_document(fmt="HTML", payload=payload, target=target)
    assert compiled.mime_type == "text/html; charset=utf-8"
    markup = target.read_text(encoding="utf-8")
    assert '<meta name="viewport"' in markup
    assert "body{color:#112233}" in markup
    assert "@media (max-width:640px)" in markup
    assert "Aduan &lt;b&gt;Report&lt;/b&gt;" in markup
    assert "Literal &lt;script&gt;alert(1)&lt;/script&gt;" in markup
    assert "class=\"align-center\"" in markup
    assert "<ul><li>Satu</li><li>Dua</li></ul>" in markup
    assert "<table>" in markup and "<td>Pen</td>" in markup
    assert "data:image/png;base64," in markup and "max-width:100%" in markup
    assert '<div class="note">Safe fragment</div>' in markup
    preview = preview_document("HTML", target.read_bytes())
    assert preview["format"] == "HTML"
    assert "Findings" in preview["text"]

    unsafe_payloads = [
        {"title": "T", "contentHtml": "<script>alert(1)</script>"},
        {"title": "T", "contentHtml": '<img src=x onerror="alert(1)">'},
        {"title": "T", "contentHtml": '<a href="javascript:alert(1)">x</a>'},
        {"title": "T", "contentHtml": '<img src="file:///etc/passwd">'},
        {"title": "T", "contentHtml": '<img src="/etc/passwd">'},
        {"title": "T", "contentHtml": '<iframe src="https://example.com"></iframe>'},
        {"title": "T", "contentHtml": '<div style="background:url(http://example.com/x.png)">x</div>'},
        {"title": "T", "css": "@import 'https://evil.example/x.css';"},
        {"title": "T", "css": "body{background:url(javascript:alert(1))}"},
        {"title": "T", "css": "body{width:expression(alert(1))}"},
        {"title": "T", "css": "@font-face{font-family:x}"},
    ]
    for bad in unsafe_payloads:
        with pytest.raises(DocumentError) as error:
            compile_custom_document(fmt="HTML", payload=bad, target=tmp_path / "bad.html")
        assert error.value.code in {"HTML_UNSAFE_CONTENT", "HTML_FORMAT_INVALID"}
    with pytest.raises(DocumentError) as bad_css:
        compile_custom_document(
            fmt="HTML",
            payload={"title": "T", "css": "body{position:fixed}"},
            target=tmp_path / "bad2.html",
        )
    assert bad_css.value.code == "HTML_UNSAFE_CONTENT"


# ---------------------------------------------------------------------------
# Section 15 — HTML managed template lifecycle and workflow integration
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_html_managed_template_lifecycle_preview_compile_and_delete(
    managed: Path, tmp_path: Path
) -> None:
    repo = _Repo()
    llm = _Llm({"customer_name": "ACME", "items": [{"name": "Pen"}]})
    service = DocumentService(repo, llm, None)
    template_html = (
        "<!doctype html><html><head><style>body{color:#112233}</style></head><body>"
        "<h1>Invoice {{customer_name}}</h1>"
        "<ul>{% for item in items %}<li>{{item.name}}</li>{% endfor %}</ul>"
        "</body></html>"
    ).encode("utf-8")
    record = await service.upload_template(
        _user(),
        filename="invoice.html",
        data=template_html,
        scope="PERSONAL",
        name="HTML invoice",
    )
    assert record["format"] == "HTML"
    assert record["placeholderCount"] >= 1
    template_id = record["id"]
    row = await repo.template_row(template_id)
    assert row is not None and Path(managed / row["storage_path"]).is_file()

    preview = await service.preview_template(template_id, _user())
    assert preview["format"] == "HTML"
    assert "Invoice {{customer_name}}" in preview["text"]

    generated = await service.test_generate(
        _user(),
        template_id=template_id,
        values={"customer_name": "ACME <evil>", "items": [{"name": "Pen"}]},
    )
    assert generated["format"] == "HTML"
    assert generated["fileName"].endswith(".html")
    assert generated["mimeType"] == "text/html; charset=utf-8"
    generated_path = Path(generated["file"])
    markup = generated_path.read_text(encoding="utf-8")
    assert "Invoice ACME &lt;evil&gt;" in markup
    assert "<li>Pen</li>" in markup
    assert "<script" not in markup

    preview_generated = await service.preview_generated(generated["id"], _user())
    assert preview_generated["format"] == "HTML"
    assert "Invoice ACME" in preview_generated["text"]

    path, download_name, mime = service.generated_download(
        await repo.generated_row(generated["id"]), _user()
    )
    assert path.is_file()
    assert download_name.endswith(".html")
    assert mime == "text/html; charset=utf-8"

    workflow_state = {
        "instanceId": "instance-html",
        "operatorId": "op-1",
        "operatorRole": "OPERATOR",
        "input": {"customer_name": "ACME"},
        "events": [],
    }
    workflow_doc = await service.generate_for_workflow(
        template_id=template_id,
        state=workflow_state,
        output_scope="PERSONAL",
        filename_pattern="Invoice_{{customer_name}}",
        instructions=None,
    )
    assert workflow_doc["format"] == "HTML"
    assert workflow_doc["fileName"] == "Invoice_ACME.html"
    assert Path(workflow_doc["file"]).read_text(encoding="utf-8").startswith("<!doctype html>")

    template_path = managed / row["storage_path"]
    await service.delete_template(template_id, _user())
    assert not template_path.exists()
    await service.delete_generated(generated["id"], _user())
    assert not generated_path.exists()

    with pytest.raises(DocumentError) as unsafe:
        await service.upload_template(
            _user(),
            filename="unsafe.html",
            data=b"<html><body><script>alert(1)</script></body></html>",
            scope="PERSONAL",
        )
    assert unsafe.value.code == "HTML_UNSAFE_CONTENT"
    assert len(repo.templates) == 0


@pytest.mark.anyio
async def test_custom_html_workflow_generation_is_sanitised(managed: Path) -> None:
    repo = _Repo()
    llm = _Llm({"title": "Aduan", "content": "A. Rahman reported <script>bad</script>"})
    service = DocumentService(repo, llm, None)
    document = await service.generate_custom_for_workflow(
        state={
            "instanceId": "instance-1",
            "operatorId": "op-1",
            "operatorRole": "OPERATOR",
            "input": {"complainant": "A. Rahman"},
            "events": [],
        },
        output_format="HTML",
        output_scope="PERSONAL",
        filename_pattern="Aduan_{{title}}",
        instructions=None,
    )
    assert document["format"] == "HTML"
    assert document["fileName"].endswith(".html")
    markup = Path(document["file"]).read_text(encoding="utf-8")
    assert "Aduan" in markup
    assert "&lt;script&gt;bad&lt;/script&gt;" in markup
    assert "<script>bad" not in markup


# ---------------------------------------------------------------------------
# Section 14 — PPTX generation
# ---------------------------------------------------------------------------


def test_pptx_generation_multiple_slides_tables_images_and_validation(
    tmp_path: Path,
) -> None:
    payload = {
        "title": "Complaint deck",
        "slides": [
            {
                "title": "Overview",
                "subtitle": "Prepared for the housing office",
                "items": [
                    {"text": "First point", "bold": True},
                    {"text": "Nested point", "level": 1},
                ],
                "ordered": True,
                "align": "center",
            },
            {
                "title": "Details",
                "items": ["Bullet point"],
                "table": {"headers": ["Item", "Price"], "rows": [["Pen", "2.50"]]},
                "image": {
                    "src": "data:image/png;base64," + _png_b64(),
                    "width": 2,
                    "align": "center",
                    "alt": "Logo",
                },
                "content": [{"type": "paragraph", "text": "Slide body text", "bold": True}],
            },
        ],
    }
    target = tmp_path / "deck.pptx"
    compiled = compile_custom_document(fmt="PPTX", payload=payload, target=target)
    assert compiled.mime_type == (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    )
    presentation = Presentation(str(target))
    assert len(presentation.slides) == 2
    assert round(presentation.slide_width / 914400, 2) == 13.33
    assert round(presentation.slide_height / 914400, 2) == 7.5
    first_text = [
        paragraph.text
        for shape in presentation.slides[0].shapes
        if shape.has_text_frame
        for paragraph in shape.text_frame.paragraphs
        if paragraph.text
    ]
    assert "Overview" in first_text
    assert "Prepared for the housing office" in first_text
    assert "First point" in first_text and "Nested point" in first_text
    second_shapes = presentation.slides[1].shapes
    assert any(shape.has_table for shape in second_shapes)
    table = next(shape.table for shape in second_shapes if shape.has_table)
    assert [table.cell(0, 0).text, table.cell(0, 1).text] == ["Item", "Price"]
    assert [table.cell(1, 0).text, table.cell(1, 1).text] == ["Pen", "2.50"]
    assert any(shape.shape_type == 13 for shape in second_shapes)  # picture
    preview = preview_document("PPTX", target.read_bytes())
    assert preview["format"] == "PPTX"
    assert "Overview" in preview["text"]
    assert "Item | Price" in preview["text"]
    assert "Slide body text" in preview["text"]

    for bad in (
        {},
        {"slides": "bad"},
        {"slides": []},
        {"slides": ["bad"]},
        {"slides": [{"title": "S", "items": "bad"}]},
        {"slides": [{"title": "S", "items": [{"no_text": 1}]}]},
        {"slides": [{"title": "S", "image": {"src": "/etc/passwd"}}]},
        {"slides": [{"title": "S", "table": {"headers": ["A"], "rows": ["bad"]}}]},
    ):
        with pytest.raises(DocumentError):
            compile_custom_document(fmt="PPTX", payload=bad, target=tmp_path / "bad.pptx")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Section 12 — PDF table, column and extraction-failure handling
# ---------------------------------------------------------------------------


def test_pdf_table_and_multicolumn_extraction_and_multipage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two pages, each with a grid table.
    styles = getSampleStyleSheet()
    tables = []
    for page_index in range(2):
        table = Table(
            [["Item", "Price"], [f"P{page_index + 1}A " + "{{cell}}", str(page_index + 1)]],
            colWidths=[180, 180],
        )
        table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black)]))
        tables.extend([Paragraph(f"Page {page_index + 1} intro", styles["Normal"]), table])
        if page_index == 0:
            from reportlab.platypus import PageBreak

            tables.append(PageBreak())
    template = _pdf_from_flowables(tmp_path / "twopage.pdf", tables)
    schema = extract_template_schema("PDF", template, "twopage.pdf")
    assert [item["key"] for item in schema["placeholders"]] == ["cell"]
    assert [table["page"] for table in schema["tables"]] == [1, 2]
    assert schema["tables"][0]["rows"][1][0] == "P1A {{cell}}"
    first_blocks = schema["layout_pages"][0]["blocks"]
    assert [block["type"] for block in first_blocks] == ["paragraph", "table"]
    assert first_blocks[0]["text"] == "Page 1 intro"
    table_block = first_blocks[1]
    assert table_block["rows"] == [["Item", "Price"], ["P1A {{cell}}", "1"]]
    assert len(table_block["colWidths"]) == 2

    # Merged cells are preserved without inventing missing data.
    merged_table = Table([["Merged head", ""], ["A", "B"], ["C", "D"]], colWidths=[150, 150])
    merged_table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
                ("SPAN", (0, 0), (1, 0)),
            ]
        )
    )
    merged_pdf = _pdf_from_flowables(
        tmp_path / "merged.pdf",
        [Paragraph("Intro " + "{{x}}", styles["Normal"]), merged_table],
    )
    merged_schema = extract_template_schema("PDF", merged_pdf, "merged.pdf")
    assert merged_schema["tables"][0]["rows"][0] == ["Merged head", ""]
    assert merged_schema["tables"][0]["rows"][1] == ["A", "B"]
    assert merged_schema["tables"][0]["rows"][2] == ["C", "D"]

    # Multi-column text is kept side-by-side as a columns block.
    document = pymupdf.open()
    page = document.new_page(width=595, height=842)
    for index in range(4):
        page.insert_text((50, 100 + index * 20), f"LEFT {index} " + "{{a}}")
        page.insert_text((340, 100 + index * 20), f"RIGHT {index} " + "{{b}}")
    columns_pdf = document.tobytes()
    document.close()
    columns_schema = extract_template_schema("PDF", columns_pdf, "columns.pdf")
    assert {item["key"] for item in columns_schema["placeholders"]} == {"a", "b"}
    blocks = columns_schema["layout_pages"][0]["blocks"]
    assert blocks[0]["type"] == "columns"
    assert len(blocks[0]["columns"]) == 2
    assert "LEFT 0 {{a}}" in blocks[0]["columns"][0][0]["text"]
    assert "RIGHT 0 {{b}}" in blocks[0]["columns"][1][0]["text"]
    target = tmp_path / "columns-filled.pdf"
    compile_document(
        fmt="PDF",
        template_data=columns_pdf,
        schema=columns_schema,
        payload={"a": "AA", "b": "BB"},
        target=target,
    )
    output_text = preview_document("PDF", target.read_bytes())["text"]
    assert "LEFT 0 AA" in output_text and "RIGHT 0 BB" in output_text

    # Without PyMuPDF the layout is text-only and the fallback refuses instead of flattening.
    monkeypatch.setattr(document_engine, "_pymupdf_module", lambda: None)
    fallback_schema = extract_template_schema("PDF", template, "twopage.pdf")
    assert fallback_schema["layout_source"] == "TEXT_ONLY"
    assert "layout_extraction_unavailable" in fallback_schema["layout_limitations"]
    assert "layout extraction unavailable" in fallback_schema["fallback_unsupported"]
    _no_weasyprint(monkeypatch)
    with pytest.raises(DocumentError) as error:
        compile_document(
            fmt="PDF",
            template_data=template,
            schema=fallback_schema,
            payload={"cell": "X"},
            target=tmp_path / "text-only.pdf",
        )
    assert error.value.code == "PDF_FALLBACK_UNSUPPORTED"

    # A table detector failure is reported and the fallback refuses to flatten tables.
    monkeypatch.undo()
    _no_weasyprint(monkeypatch)
    original_module = document_engine._pymupdf_module()

    class _PageWithoutDetector:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError("unused")

    real_positions = document_engine._pdf_positions_to_layout

    def _broken_positions(page: Any, document: Any, page_number: int) -> dict[str, Any]:
        result = real_positions(page, document, page_number)
        result["limitations"] = sorted(set(result["limitations"]) | {"table_detection_failed"})
        result["unsupported"] = sorted(set(result["unsupported"]) | {"table layout"})
        return result

    monkeypatch.setattr(document_engine, "_pdf_positions_to_layout", _broken_positions)
    broken = extract_template_schema("PDF", template, "twopage.pdf")
    assert "table_detection_failed" in broken["layout_limitations"]
    assert "table layout" in broken["fallback_unsupported"]
    with pytest.raises(DocumentError) as broken_error:
        compile_document(
            fmt="PDF",
            template_data=template,
            schema=broken,
            payload={"cell": "X"},
            target=tmp_path / "broken.pdf",
        )
    assert broken_error.value.code == "PDF_FALLBACK_UNSUPPORTED"


# ---------------------------------------------------------------------------
# Sections 16 / 17 — Workflow Builder, step and AI integration
# ---------------------------------------------------------------------------


def _document_step(output_format: str, template_id: str = "CUSTOM_FORMAT") -> dict[str, Any]:
    return {
        "id": "doc-1",
        "name": "Generate document",
        "type": "document",
        "config": {
            "templateId": template_id,
            "outputFormat": output_format,
            "outputScope": "PERSONAL",
            "filenamePattern": "Out_{{title}}",
            "title": "Case document",
        },
    }


def test_workflow_node_catalogue_and_rules_accept_new_formats() -> None:
    definition = NODE_BY_TYPE["document"]
    output_field = next(field for field in definition.fields if field.key == "outputFormat")
    assert set(output_field.options or []) == {
        "DOCX",
        "XLSX",
        "PDF",
        "JSON",
        "HTML",
        "CSV",
        "PPTX",
    }
    for fmt in ("DOCX", "XLSX", "PDF", "JSON", "HTML", "CSV", "PPTX"):
        result = workflow_rules.validate_business_rules(
            "Document test", [_document_step(fmt)]
        )
        assert not result, (fmt, result)
    invalid = workflow_rules.validate_business_rules(
        "Document test", [_document_step("EXE")]
    )
    assert any(issue["rule"] == "document-format" for issue in invalid)
    assert "HTML, CSV or PPTX" in CONFIG_RULES


def test_telegram_trigger_routing_mode_is_validated() -> None:
    def trigger(kind: str, mode: str | None) -> dict[str, Any]:
        config: dict[str, Any] = {"senderScope": "ANY_WHITELISTED"}
        if mode is not None:
            config["triggerMode"] = mode
        return {
            "id": "trigger-1",
            "name": "Start",
            "type": kind,
            "description": "",
            "config": config,
        }

    for mode in (None, "SINGLE_BEST", "MULTI"):
        assert not workflow_rules.validate_business_rules(
            "Trigger test", [trigger("trigger_telegram", mode)]
        )
    invalid = workflow_rules.validate_business_rules(
        "Trigger test", [trigger("trigger_telegram", "FANOUT")]
    )
    assert [issue["rule"] for issue in invalid] == ["trigger-routing-mode"]
    # Gmail keeps its existing fan-out behaviour and ignores the Telegram field.
    assert not workflow_rules.validate_business_rules(
        "Trigger test", [trigger("trigger_email", "FANOUT")]
    )


@pytest.mark.anyio
async def test_workflow_document_step_calls_custom_generator_for_csv_and_reports_failure() -> None:
    calls: list[dict[str, Any]] = []

    class _Service:
        async def generate_custom_for_workflow(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(kwargs)
            if kwargs["output_format"] == "BAD":
                raise DocumentError("UNSUPPORTED_DOCUMENT_FORMAT", "Bad format.")
            return {
                "id": "doc-1",
                "documentId": "doc-1",
                "fileName": "Out_Complaint.csv",
                "file": "C:/tmp/Out_Complaint.csv",
                "mimeType": "text/csv; charset=utf-8",
                "format": "CSV",
                "bytes": 10,
                "sizeBytes": 10,
            }

    state = {
        "instanceId": "instance-1",
        "operatorId": "op-1",
        "operatorRole": "OPERATOR",
        "input": {"title": "Complaint"},
        "events": [],
    }
    event = await execute_step(
        _document_step("CSV"), state, llm=_Llm(), document_service=_Service()
    )
    assert event["status"] == "COMPLETED"
    assert event["result"]["fileName"] == "Out_Complaint.csv"
    assert calls[0]["output_format"] == "CSV"
    assert calls[0]["state"]["input"] == {"title": "Complaint"}

    with pytest.raises(StepFailure) as failure:
        await execute_step(
            _document_step("BAD"), state, llm=_Llm(), document_service=_Service()
        )
    assert failure.value.code == "UNSUPPORTED_DOCUMENT_FORMAT"


@pytest.mark.anyio
async def test_workflow_custom_csv_pptx_and_html_generation(managed: Path) -> None:
    repo = _Repo()
    state = {
        "instanceId": "instance-1",
        "operatorId": "op-1",
        "operatorRole": "OPERATOR",
        "input": {"title": "Aduan", "complainant": "A. Rahman", "issue": "blocked drain"},
        "events": [],
    }
    expected_payloads = {
        "CSV": {"title": "Aduan", "headers": ["Complainant", "Issue"], "rows": [["A. Rahman", "blocked drain"]]},
        "PPTX": {"title": "Aduan", "slides": [{"title": "Overview", "items": ["Blocked drain"]}]},
        "HTML": {"title": "Aduan", "subtitle": "Report", "content": "Blocked drain at Jalan Ampang."},
    }
    expected_mime = {
        "CSV": "text/csv; charset=utf-8",
        "PPTX": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "HTML": "text/html; charset=utf-8",
    }
    for fmt, payload in expected_payloads.items():
        repo = _Repo()
        service = DocumentService(repo, _Llm(payload), None)
        document = await service.generate_custom_for_workflow(
            state=state,
            output_format=fmt,
            output_scope="PERSONAL",
            filename_pattern="Aduan_{{title}}",
            instructions=None,
        )
        assert document["format"] == fmt
        assert document["fileName"] == "Aduan_Aduan." + fmt.lower()
        assert document["mimeType"] == expected_mime[fmt]
        path = Path(document["file"])
        assert path.is_file() and path.suffix.lower() == "." + fmt.lower()
        assert document["workflowInstanceId"] == "instance-1"
        if fmt == "CSV":
            text = path.read_text(encoding="utf-8")
            assert text.startswith("Complainant,Issue")
            assert "A. Rahman,blocked drain" in text
        elif fmt == "PPTX":
            preview = preview_document("PPTX", path.read_bytes())
            assert "Overview" in preview["text"]
            assert "Blocked drain" in preview["text"]
        else:
            markup = path.read_text(encoding="utf-8")
            assert "Blocked drain at Jalan Ampang." in markup
            assert "<!doctype html>" in markup

    with pytest.raises(DocumentError) as invalid:
        await DocumentService(repo, _Llm({}), None).generate_custom_for_workflow(
            state=state,
            output_format="EXE",
            output_scope="PERSONAL",
            filename_pattern="",
            instructions=None,
        )
    assert invalid.value.code == "UNSUPPORTED_DOCUMENT_FORMAT"


@pytest.mark.anyio
async def test_ai_custom_generation_validates_new_formats_and_falls_back() -> None:
    state_case = {"case": {"complainant": "A. Rahman", "issue": "blocked drain"}}
    for fmt, payload in (
        ("CSV", {"title": "Aduan", "headers": ["Complainant"], "rows": [["A. Rahman"]]}),
        ("HTML", {"title": "Aduan", "content": "Blocked drain"}),
        ("PPTX", {"title": "Aduan", "slides": [{"title": "Overview", "items": ["Blocked drain"]}]}),
        ("JSON", {"title": "Aduan", "content": {"issue": "blocked drain"}}),
    ):
        answer, used_ai, model = await synthesize_custom_payload(
            _Llm(payload), fmt, state_case, None
        )
        assert answer == payload and used_ai is True and model == "fake-document-model"

    invalid_llm = _Llm({"title": "", "content": {}})
    with pytest.raises(DocumentError) as invalid:
        await synthesize_custom_payload(invalid_llm, "JSON", state_case, None)
    assert invalid.value.code == "DOCUMENT_PAYLOAD_INVALID"

    for fmt in ("CSV", "HTML", "PPTX", "JSON", "DOCX", "XLSX", "PDF"):
        answer, used_ai, model = await synthesize_custom_payload(
            _Llm(unavailable=True), fmt, state_case, None
        )
        assert used_ai is False and model is None
        assert isinstance(answer, dict)
        # The deterministic fallback must compile cleanly for every format.
        target = Path(__import__("tempfile").mkdtemp()) / f"fallback.{fmt.lower()}"
        compile_custom_document(fmt=fmt, payload=answer, target=target)
        assert target.is_file() and target.stat().st_size > 0


# ---------------------------------------------------------------------------
# Section 18 — Review hardening: escaping, CSS, loops and spreadsheet edges
# ---------------------------------------------------------------------------


def test_pdf_template_values_are_escaped_in_blueprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    styles = getSampleStyleSheet()
    template = _pdf_from_flowables(
        tmp_path / "escape.pdf",
        [
            Paragraph("Invoice {{customer_name}}", styles["Heading1"]),
            Paragraph("Reference: {{reference}}", styles["Normal"]),
        ],
    )
    schema = extract_template_schema("PDF", template, "escape.pdf")
    _CapturingWeasyPrint.html = []
    monkeypatch.setitem(sys.modules, "weasyprint", _CapturingWeasyPrint)
    compile_document(
        fmt="PDF",
        template_data=template,
        schema=schema,
        payload={"customer_name": "<img src='http://x'>", "reference": "R-1"},
        target=tmp_path / "escaped.pdf",
    )
    markup = _CapturingWeasyPrint.html[0]
    assert "&lt;img src=&#x27;http://x&#x27;&gt;" in markup
    assert "<img src='http://x'>" not in markup
    assert "Reference: R-1" in markup


def test_html_keeps_css_combinators_and_rejects_nested_loops(tmp_path: Path) -> None:
    target = tmp_path / "styled.html"
    compile_custom_document(
        fmt="HTML",
        payload={
            "title": "Styled",
            "css": "ul > li{color:#112233}",
            "content": [{"type": "list", "items": ["One"]}],
        },
        target=target,
    )
    assert "ul > li{color:#112233}" in target.read_text(encoding="utf-8")

    nested = (
        b"<html><body>{% for a in xs %}{% for b in ys %}"
        b"<p>{{b}}</p>{% endfor %}{% endfor %}</body></html>"
    )
    with pytest.raises(DocumentError) as error:
        extract_template_schema("HTML", nested, "nested.html")
    assert error.value.code == "HTML_LOOP_UNSUPPORTED"

    unmatched = b"<html><body>{% for a in xs %}<p>{{a}}</p></body></html>"
    with pytest.raises(DocumentError) as unmatched_error:
        extract_template_schema("HTML", unmatched, "unmatched.html")
    assert unmatched_error.value.code == "HTML_LOOP_UNSUPPORTED"

    with pytest.raises(DocumentError) as bad_level:
        compile_custom_document(
            fmt="DOCX",
            payload={"title": "T", "content": [{"type": "list", "level": "x", "items": ["A"]}]},
            target=tmp_path / "bad.docx",
        )
    assert bad_level.value.code == "DOCUMENT_FORMAT_INVALID"


def test_xlsx_literal_formula_cells_json_objects_and_date_timezones(tmp_path: Path) -> None:
    target = tmp_path / "edges.xlsx"
    compile_custom_document(
        fmt="XLSX",
        payload={
            "sheets": [
                {
                    "name": "Data",
                    "headers": ["Note", "Meta", "At"],
                    "columns": [{"type": "string"}, {"type": "string"}, {"type": "date"}],
                    "rows": [["=1+1", {"a": 1}, "2026-12-17T10:00:00Z"]],
                }
            ]
        },
        target=target,
    )
    workbook = load_workbook(target)
    try:
        sheet = workbook["Data"]
        assert sheet["A1"].value == "Case data"
        assert sheet["A3"].value == "=1+1" and sheet["A3"].data_type == "s"
        assert sheet["B3"].value == '{"a": 1}'
        assert sheet["C3"].value == datetime(2026, 12, 17, 10, 0, 0)
        assert sheet["C3"].value.tzinfo is None
    finally:
        workbook.close()

    too_many = {
        "sheets": [
            {
                "name": "Big",
                "headers": ["N"],
                "rows": [[index] for index in range(5001)],
            }
        ]
    }
    with pytest.raises(DocumentError) as error:
        compile_custom_document(fmt="XLSX", payload=too_many, target=tmp_path / "big.xlsx")
    assert error.value.code == "XLSX_INVALID"

    with pytest.raises(DocumentError) as bad_number:
        compile_custom_document(
            fmt="XLSX",
            payload={
                "sheets": [
                    {
                        "name": "N",
                        "headers": ["Amount"],
                        "columns": [{"type": "number"}],
                        "rows": [["nan"]],
                    }
                ]
            },
            target=tmp_path / "nan.xlsx",
        )
    assert bad_number.value.code == "XLSX_INVALID_DATA"


def test_real_weasyprint_custom_pdf_and_template_pdf(tmp_path: Path) -> None:
    try:
        import weasyprint
    except Exception as exc:  # native Pango/Cairo/GObject libraries missing
        pytest.skip(f"WeasyPrint is not available: {exc}")
    assert weasyprint.__version__

    payload = {
        "title": "Complaint report",
        "subtitle": "Prepared for the housing office",
        "header": "CASE confidential",
        "footer": "Page {page}",
        "content": [
            {"type": "heading", "level": 1, "text": "Findings"},
            {"type": "list", "ordered": True, "items": ["First step", "Second step"]},
            {"type": "table", "headers": ["Item", "Price"], "rows": [["Pen", "2.50"]]},
            {"type": "image", "data": _png_b64(), "width": 1.5, "align": "center"},
            {"type": "pagebreak"},
            {"type": "paragraph", "text": "Second page body"},
        ],
    }
    target = tmp_path / "real-custom.pdf"
    compile_custom_document(fmt="PDF", payload=payload, target=target)
    with pymupdf.open(target) as document:
        assert document.metadata["producer"].startswith("WeasyPrint")
        assert document.page_count == 2
        assert round(document[0].rect.width) == 595 and round(document[0].rect.height) == 842
        first = document[0].get_text()
        for expected in (
            "Complaint report",
            "Prepared for the housing office",
            "Findings",
            "First step",
            "Second step",
            "Item",
            "Price",
            "Pen",
            "2.50",
            "CASE confidential",
            "Page 1",
        ):
            assert expected in first
        assert "Page 2" in document[1].get_text()
        assert "Second page body" in document[1].get_text()
        assert document[0].get_image_info()
        rows = [row for table in document[0].find_tables().tables for row in table.extract()]
        assert ["Item", "Price"] in rows and ["Pen", "2.50"] in rows

    styles = getSampleStyleSheet()
    template = _pdf_from_flowables(
        tmp_path / "real-template.pdf",
        [
            Paragraph("Invoice {{customer_name}}", styles["Heading1"]),
            Paragraph("Reference: {{reference}}", styles["Normal"]),
        ],
    )
    schema = extract_template_schema("PDF", template, "real-template.pdf")
    filled = tmp_path / "real-filled.pdf"
    compile_document(
        fmt="PDF",
        template_data=template,
        schema=schema,
        payload={
            "customer_name": "ACME <script>alert(1)</script>",
            "reference": "R-42",
        },
        target=filled,
    )
    with pymupdf.open(filled) as document:
        assert document.metadata["producer"].startswith("WeasyPrint")
        text = document[0].get_text()
        assert "Invoice ACME <script>alert(1)</script>" in text
        assert "Reference: R-42" in text
        assert "1" in text


def test_docx_template_values_are_escaped_and_cannot_inject_xml(tmp_path: Path) -> None:
    document = docx.Document()
    document.add_paragraph("Name: {{name}}")
    buffer = io.BytesIO()
    document.save(buffer)
    template = buffer.getvalue()
    schema = extract_template_schema("DOCX", template, "name.docx")

    special = "A & B <tag> \"quoted\""
    target = tmp_path / "special.docx"
    compile_document(
        fmt="DOCX",
        template_data=template,
        schema=schema,
        payload={"name": special},
        target=target,
    )
    texts = [p.text for p in docx.Document(str(target)).paragraphs if p.text.strip()]
    assert texts == [f"Name: {special}"]

    injected = "</w:t></w:r></w:p><w:p><w:r><w:t>INJECTED"
    injected_target = tmp_path / "injected.docx"
    compile_document(
        fmt="DOCX",
        template_data=template,
        schema=schema,
        payload={"name": injected},
        target=injected_target,
    )
    paragraphs = [p.text for p in docx.Document(str(injected_target)).paragraphs if p.text.strip()]
    assert paragraphs == [f"Name: {injected}"]


def test_xlsx_literal_formula_text_in_titles_headers_and_template_values(tmp_path: Path) -> None:
    target = tmp_path / "formula-guard.xlsx"
    compile_custom_document(
        fmt="XLSX",
        payload={
            "sheets": [
                {
                    "name": "Data",
                    "title": "=TITLE()",
                    "headers": ["=HEADER()"],
                    "rows": [["=1+1"]],
                }
            ]
        },
        target=target,
    )
    workbook = load_workbook(target)
    try:
        sheet = workbook["Data"]
        assert sheet["A1"].value == "=TITLE()" and sheet["A1"].data_type == "s"
        assert sheet["A2"].value == "=HEADER()" and sheet["A2"].data_type == "s"
        assert sheet["A3"].value == "=1+1" and sheet["A3"].data_type == "s"
    finally:
        workbook.close()

    template_book = Workbook()
    template_sheet = template_book.active
    template_sheet.title = "Data"
    template_sheet["A1"] = "{{value}}"
    template_sheet["A2"] = "{{items[].name}}"
    template_buffer = io.BytesIO()
    template_book.save(template_buffer)
    template = template_buffer.getvalue()
    schema = extract_template_schema("XLSX", template, "formula.xlsx")
    template_target = tmp_path / "template-formula.xlsx"
    compile_document(
        fmt="XLSX",
        template_data=template,
        schema=schema,
        payload={
            "value": "=2+2",
            "items": [{"name": "=HYPERLINK(\"http://example.com\",\"click\")"}],
        },
        target=template_target,
    )
    rounded = load_workbook(template_target)
    try:
        sheet = rounded["Data"]
        assert sheet["A1"].value == "=2+2" and sheet["A1"].data_type == "s"
        assert sheet["A2"].value.startswith("=HYPERLINK") and sheet["A2"].data_type == "s"
    finally:
        rounded.close()


def test_csv_headers_and_string_cells_with_formula_prefixes_stay_text(tmp_path: Path) -> None:
    target = tmp_path / "formula.csv"
    compile_custom_document(
        fmt="CSV",
        payload={
            "title": "Formula guard",
            "headers": ["=HEADER()", "Name", "Note"],
            "rows": [["=1+1", "A. Rahman", "@SUM(1,1)"]],
        },
        target=target,
    )
    with target.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == ["'=HEADER()", "Name", "Note"]
    assert rows[1] == ["'=1+1", "A. Rahman", "'@SUM(1,1)"]


def test_html_template_uses_sanitised_markup_for_schema_and_output(tmp_path: Path) -> None:
    template = b"<!-- {{hidden}} --><p>{{shown}}</p><div/>"
    schema = extract_template_schema("HTML", template, "comment.html")
    assert [item["key"] for item in schema["placeholders"]] == ["shown"]

    target = tmp_path / "filled.html"
    compile_document(
        fmt="HTML",
        template_data=template,
        schema=schema,
        payload={"shown": "Visible"},
        target=target,
    )
    markup = target.read_text(encoding="utf-8")
    assert "hidden" not in markup
    assert "Visible" in markup
    assert "<div></div>" in markup


def test_invalid_or_oversized_image_data_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = base64.b64encode(b"\x89PNG\r\n\x1a\nnot-an-image").decode("ascii")
    with pytest.raises(DocumentError) as invalid:
        compile_custom_document(
            fmt="DOCX",
            payload={"title": "T", "content": [{"type": "image", "data": bad}]},
            target=tmp_path / "bad-image.docx",
        )
    assert invalid.value.code == "DOCUMENT_IMAGE_INVALID"

    monkeypatch.setattr("src.workflow.document_formats.MAX_IMAGE_PIXELS", 100)
    with pytest.raises(DocumentError) as too_many_pixels:
        compile_custom_document(
            fmt="DOCX",
            payload={"title": "T", "content": [{"type": "image", "data": _png_b64()}]},
            target=tmp_path / "large-image.docx",
        )
    assert too_many_pixels.value.code == "DOCUMENT_IMAGE_INVALID"
