"""Direct tests for the legacy PDF, DOCX, XLSX and HTML document builders."""

from __future__ import annotations

from pathlib import Path

import docx
import pytest
from openpyxl import load_workbook

from src.document_generators.pdf import pdf_builder
from src.document_generators.pdf.schemas import PDFDocumentSchema, PDFSection
from src.document_generators.word import word_builder
from src.document_generators.word.word_schemas import (
    WordDocumentSchema,
    WordSection,
)
from src.document_generators.xlsx import excel_builder
from src.document_generators.xlsx.excel_schemas import (
    ExcelDocumentSchema,
    ExcelSheetData,
)
from src.standardization.utils import sha256_hex
from src.workflow import documents
from src.workflow.document_engine import preview_document


def test_legacy_pdf_builder_sanitizes_filename_and_writes_valid_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "pdf"
    folder.mkdir()
    monkeypatch.setattr(pdf_builder, "__file__", str(folder / "pdf_builder.py"))
    payload = PDFDocumentSchema(
        filename="../../reports/summary",
        document_title="Complaint report",
        subtitle="A. Rahman",
        sections=[
            PDFSection(
                heading="Details",
                body="A. Rahman reported a blocked drain.",
            )
        ],
    )

    saved = Path(pdf_builder.generate_pdf_safely(payload))

    assert saved.parent == folder.resolve()
    assert saved.name == "summary.pdf"
    assert list(folder.iterdir()) == [saved]
    data = saved.read_bytes()
    assert data.startswith(b"%PDF")
    assert "blocked drain" in preview_document("PDF", data)["text"]


def test_legacy_docx_builder_sanitizes_filename_and_writes_valid_docx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "word"
    folder.mkdir()
    monkeypatch.setattr(word_builder, "__file__", str(folder / "word_builder.py"))
    payload = WordDocumentSchema(
        filename="../../letters/decision",
        document_title="Leave decision",
        author_or_subtitle="Human Resources",
        sections=[
            WordSection(
                heading="Decision",
                paragraphs=["Your leave request was approved."],
                bullet_points=["Return to work on Monday."],
            )
        ],
    )

    saved = Path(word_builder.generate_word_safely(payload))

    assert saved.parent == folder.resolve()
    assert saved.name == "decision.docx"
    assert list(folder.iterdir()) == [saved]
    rendered = docx.Document(str(saved))
    texts = [paragraph.text for paragraph in rendered.paragraphs if paragraph.text.strip()]
    assert texts[0] == "Leave decision"
    assert "Your leave request was approved." in texts
    assert "Return to work on Monday." in texts


def test_legacy_xlsx_builder_sanitizes_filename_and_writes_valid_xlsx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "xlsx"
    folder.mkdir()
    monkeypatch.setattr(excel_builder, "__file__", str(folder / "excel_builder.py"))
    payload = ExcelDocumentSchema(
        filename="../../sheets/complaints",
        title="Complaint summary",
        sheets=[
            ExcelSheetData(
                sheet_name="Details",
                headers=["Complainant", "Issue"],
                rows=[["A. Rahman", "blocked drain"]],
            )
        ],
    )

    saved = Path(excel_builder.generate_excel_safely(payload))

    assert saved.parent == folder.resolve()
    assert saved.name == "complaints.xlsx"
    assert list(folder.iterdir()) == [saved]
    workbook = load_workbook(saved)
    try:
        assert workbook.sheetnames == ["Details"]
        sheet = workbook["Details"]
        assert sheet["A1"].value == "Complaint summary"
        assert [sheet["A3"].value, sheet["B3"].value] == ["Complainant", "Issue"]
        assert [sheet["A4"].value, sheet["B4"].value] == ["A. Rahman", "blocked drain"]
    finally:
        workbook.close()


@pytest.mark.anyio
async def test_legacy_html_builder_sanitizes_filename_and_writes_valid_html(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folders = {
        fmt: tmp_path / fmt.lower() for fmt in ("PDF", "DOCX", "XLSX", "HTML")
    }
    for folder in folders.values():
        folder.mkdir()
    monkeypatch.setattr(documents, "BUILDER_DIRS", folders)

    generated = await documents.generate_document(
        instance_id="instance-1234",
        step_id="../evil step",
        title="Complaint <report>",
        body="A. Rahman reported a blocked drain.\n\nSecond paragraph.",
        template_format="html",
    )

    path = Path(generated.file)
    assert path.parent == folders["HTML"].resolve()
    assert path.name.endswith(".html")
    assert "/" not in path.name and "\\" not in path.name
    assert generated.format == "HTML"
    assert generated.mime_type == documents.MIME_BY_FORMAT["HTML"]
    data = path.read_bytes()
    assert generated.bytes == len(data)
    assert generated.document_hash == sha256_hex(data)
    text = data.decode("utf-8")
    assert "<!doctype html>" in text.lower()
    assert "Complaint &lt;report&gt;" in text
    assert "blocked drain" in text
    assert "<p>Second paragraph.</p>" in text
