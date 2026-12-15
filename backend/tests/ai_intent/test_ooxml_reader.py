"""CASE — DOCX and XLSX intake reading.

These tests use the real `python-docx` and `openpyxl` libraries on real files,
so "Word and Excel intake works" is stated only when a real document was read.
The reader flattens the content into one string:

* DOCX — headings as ``# Heading``, paragraphs, tables as ``| a | b |``.
* XLSX — ``## Sheet: <name>`` per worksheet, then ``| a | b |`` rows.

Malay and English text must both survive unchanged. Every failure mode has a
stable code, so the API can return a clear error instead of an empty run.
"""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest

from src.ai_intent import file_reader
from src.ai_intent.file_reader import FileReadError, read_upload

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _docx(body: list[tuple[str, str]] | None = None, table: list[list[str]] | None = None) -> bytes:
    """A real .docx: (kind, text) pairs where kind is paragraph/heading2/title."""
    from docx import Document

    document = Document()
    for kind, text in body or []:
        if kind == "paragraph":
            document.add_paragraph(text)
        elif kind == "title":
            document.add_heading(text, level=0)
        else:
            document.add_heading(text, level=int(kind.removeprefix("heading")))
    if table:
        grid = document.add_table(rows=len(table), cols=len(table[0]))
        for row_index, row in enumerate(table):
            for cell_index, value in enumerate(row):
                grid.cell(row_index, cell_index).text = value
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _xlsx(sheets: list[tuple[str, list[list[object]]]]) -> bytes:
    from openpyxl import Workbook

    workbook = Workbook()
    workbook.remove(workbook.active)
    for name, rows in sheets:
        sheet = workbook.create_sheet(title=name)
        for row in rows:
            sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _use_settings(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> None:
    """Point the reader at deterministic settings without touching the env."""
    values = SimpleNamespace(
        ocr_enabled=True,
        max_text_chars=40_000,
        ocr_lang="eng",
        ocr_max_pixels=40_000_000,
        ocr_min_width=0,
        tesseract_cmd="",
    )
    for key, value in overrides.items():
        setattr(values, key, value)
    monkeypatch.setattr(file_reader, "_setting", lambda name, default: getattr(values, name, default))


@pytest.fixture(autouse=True)
def _default_settings(monkeypatch: pytest.MonkeyPatch):
    _use_settings(monkeypatch)


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------


def test_docx_paragraphs_and_headings_keep_their_structure() -> None:
    data = _docx(
        [
            ("title", "Maintenance Report"),
            ("paragraph", "The air conditioner on level 3 is not working."),
            ("heading2", "Findings"),
            ("paragraph", "The filter is blocked."),
        ]
    )

    reading = read_upload(file_name="report.docx", mime_type=DOCX_MIME, data=data)

    assert reading["method"] == "docx-text"
    assert reading["chars"] == len(reading["text"])
    assert "# Maintenance Report" in reading["text"]
    assert "## Findings" in reading["text"]
    assert "The filter is blocked." in reading["text"]
    # Blocks are separated, so a paragraph never runs into the next heading.
    assert "# Maintenance Report\n\nThe air conditioner" in reading["text"]


def test_docx_table_becomes_pipe_rows() -> None:
    data = _docx(
        [("paragraph", "Spare parts used:")],
        table=[["Part", "Quantity"], ["Filter", "2"], ["Belt", "1"]],
    )

    text = read_upload(file_name="table.docx", mime_type=DOCX_MIME, data=data)["text"]

    assert "| Part | Quantity |" in text
    assert "| Filter | 2 |" in text
    assert "| Belt | 1 |" in text


def test_docx_keeps_malay_and_english_text() -> None:
    data = _docx(
        [
            ("heading2", "Aduan"),
            ("paragraph", "Saya ingin membuat aduan tentang kerosakan penghawa dingin."),
            ("paragraph", "Please replace the damaged unit this week."),
        ]
    )

    text = read_upload(file_name="aduan.docx", mime_type=DOCX_MIME, data=data)["text"]

    assert "Saya ingin membuat aduan tentang kerosakan penghawa dingin." in text
    assert "Please replace the damaged unit this week." in text


def test_an_empty_docx_is_refused_with_a_clear_code() -> None:
    data = _docx([])

    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="empty.docx", mime_type=DOCX_MIME, data=data)

    assert failure.value.code == "NO_READABLE_TEXT"
    assert failure.value.status_code == 422


def test_a_corrupt_docx_is_unprocessable() -> None:
    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="broken.docx", mime_type=DOCX_MIME, data=b"PK\x03\x04not-a-real-package")

    assert failure.value.code == "DOCX_UNREADABLE"
    assert failure.value.status_code == 422


def test_an_encrypted_docx_is_reported_as_protected() -> None:
    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="locked.docx", mime_type=DOCX_MIME, data=OLE_MAGIC + b"0" * 64)

    assert failure.value.code == "DOCX_ENCRYPTED"
    assert failure.value.status_code == 422


# ---------------------------------------------------------------------------
# XLSX
# ---------------------------------------------------------------------------


def test_xlsx_sheet_headers_and_rows_are_read() -> None:
    data = _xlsx([("Claims", [["Claim", "Amount"], ["A-1", 250], ["A-2", 99.5]])])

    reading = read_upload(file_name="claims.xlsx", mime_type=XLSX_MIME, data=data)

    assert reading["method"] == "xlsx-text"
    assert reading["pages"] == 1
    assert "## Sheet: Claims" in reading["text"]
    assert "| Claim | Amount |" in reading["text"]
    assert "| A-1 | 250 |" in reading["text"]
    assert "| A-2 | 99.5 |" in reading["text"]


def test_every_worksheet_keeps_its_own_name_and_boundary() -> None:
    data = _xlsx(
        [
            ("January", [["Item", "Qty"], ["Paper", 10]]),
            ("February", [["Item", "Qty"], ["Pen", 4]]),
        ]
    )

    text = read_upload(file_name="two.xlsx", mime_type=XLSX_MIME, data=data)["text"]

    first = text.index("## Sheet: January")
    second = text.index("## Sheet: February")
    assert first < second
    assert "| Paper | 10 |" in text[first:second]
    assert "| Pen | 4 |" in text[second:]


def test_xlsx_malay_text_and_booleans_are_kept() -> None:
    data = _xlsx([("Aduan", [["Nama", "Selesai"], ["Ali", True], ["Siti", False]])])

    text = read_upload(file_name="aduan.xlsx", mime_type=XLSX_MIME, data=data)["text"]

    assert "| Nama | Selesai |" in text
    assert "| Ali | TRUE |" in text
    assert "| Siti | FALSE |" in text


def test_a_workbook_with_no_values_is_refused() -> None:
    data = _xlsx([("Empty", [])])

    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="blank.xlsx", mime_type=XLSX_MIME, data=data)

    assert failure.value.code == "NO_READABLE_TEXT"
    assert failure.value.status_code == 422


def test_a_corrupt_xlsx_is_unprocessable() -> None:
    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="broken.xlsx", mime_type=XLSX_MIME, data=b"PK\x03\x04broken")

    assert failure.value.code == "XLSX_UNREADABLE"
    assert failure.value.status_code == 422


def test_an_encrypted_xlsx_is_reported_as_protected() -> None:
    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="locked.xlsx", mime_type=XLSX_MIME, data=OLE_MAGIC + b"0" * 64)

    assert failure.value.code == "XLSX_ENCRYPTED"
    assert failure.value.status_code == 422


def test_a_formula_is_never_invented() -> None:
    """A formula with no cached value is empty, not the formula text."""
    data = _xlsx([("Totals", [["Item", "Total"], ["A", "=1+2"]])])

    text = read_upload(file_name="formula.xlsx", mime_type=XLSX_MIME, data=data)["text"]

    assert "=1+2" not in text
    assert "| Item | Total |" in text


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------


def test_only_twenty_worksheets_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _xlsx([(f"S{index}", [["A"], [index]]) for index in range(1, 26)])

    text = read_upload(file_name="many.xlsx", mime_type=XLSX_MIME, data=data)["text"]

    assert text.count("## Sheet:") == file_reader.MAX_XLSX_SHEETS
    assert "## Sheet: S20" in text
    assert "## Sheet: S21" not in text


def test_a_sheet_stops_after_one_thousand_rows() -> None:
    rows = [["Header"]] + [[f"row-{index}"] for index in range(1, 1_200)]
    data = _xlsx([("Long", rows)])

    text = read_upload(file_name="long.xlsx", mime_type=XLSX_MIME, data=data)["text"]

    # 1,000 rows in total, and the header counts as one of them.
    assert "| row-1 |" in text
    assert "| row-999 |" in text
    assert "| row-1000 |" not in text


def test_a_docx_over_the_character_cap_is_truncated_and_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paragraphs = [("paragraph", "x" * 200) for _ in range(60)]
    data = _docx(paragraphs)
    _use_settings(monkeypatch, max_text_chars=1_000)

    reading = read_upload(file_name="big.docx", mime_type=DOCX_MIME, data=data)

    assert reading["chars"] == 1_000
    assert reading["totalChars"] > reading["chars"]
    assert reading["truncated"] is True


def test_an_oversized_upload_is_refused_before_parsing() -> None:
    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="huge.docx",
            mime_type=DOCX_MIME,
            data=b"0" * (file_reader.MAX_UPLOAD_BYTES + 1),
        )

    assert failure.value.code == "FILE_TOO_LARGE"
    assert failure.value.status_code == 413


# ---------------------------------------------------------------------------
# Type filter
# ---------------------------------------------------------------------------


def test_a_docx_is_refused_when_the_step_does_not_accept_it() -> None:
    data = _docx([("paragraph", "hello")])

    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="a.docx", mime_type=DOCX_MIME, data=data, accepted=["pdf"])

    assert failure.value.code == "FILE_TYPE_NOT_ALLOWED"


def test_the_legacy_word_extension_is_refused_with_conversion_guidance() -> None:
    # The legacy binary Word format is recognised, then refused: this server has
    # no converter, so the operator is told to save the file as .docx.
    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="old.doc",
            mime_type="application/msword",
            data=OLE_MAGIC + b"\x00" * 16,
        )

    assert failure.value.code == "LEGACY_FORMAT_UNSUPPORTED"
    assert failure.value.status_code == 422


@pytest.mark.parametrize(
    ("file_name", "mime", "kind"),
    [("scan.docx", "", "docx"), ("scan.xlsx", "", "xlsx")],
)
def test_the_extension_alone_decides_the_format(file_name: str, mime: str, kind: str) -> None:
    data = (
        _docx([("paragraph", "MIME only")])
        if kind == "docx"
        else _xlsx([("S", [["MIME only"]])])
    )

    reading = read_upload(file_name=file_name, mime_type=mime, data=data)

    assert reading["method"] == f"{kind}-text"
