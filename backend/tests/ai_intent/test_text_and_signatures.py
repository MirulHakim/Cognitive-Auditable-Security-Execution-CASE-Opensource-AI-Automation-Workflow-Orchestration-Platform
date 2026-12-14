"""C-SAM-P2 Workstream A — text intake and real file-signature validation.

Requirements covered here:

* `.txt` and `.csv` are read through the same intake interface as PDF/Word,
* a file is accepted only when its bytes agree with the type its name claims,
* a legacy `.doc`/`.xls` upload is refused with conversion guidance,
* an OOXML package is bounded before it is expanded, so a compression bomb or a
  large package cannot cost unbounded memory,
* Malay and English text survive unchanged.

The DOCX/XLSX cases build a real zip package, because the point is the guard in
front of the real reader, not a mocked parser.
"""

from __future__ import annotations

import io
import zipfile

import pytest

from src.ai_intent import file_reader
from src.ai_intent.file_reader import FileReadError, read_upload

OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Text and CSV
# ---------------------------------------------------------------------------


def test_a_utf8_text_file_is_read_unchanged() -> None:
    reading = read_upload(
        file_name="aduan.txt",
        mime_type="text/plain",
        data="Aduan rosak: paip bocor di blok B.\nPlease repair it.".encode("utf-8"),
    )

    assert reading["method"] == "text"
    assert reading["text"] == "Aduan rosak: paip bocor di blok B.\nPlease repair it."
    assert reading["truncated"] is False
    assert reading["pages"] == 1


def test_a_text_file_with_a_bom_and_cp1252_text_is_readable() -> None:
    with_bom = read_upload(
        file_name="notes.txt",
        mime_type="text/plain",
        data="Laporan penyelenggaraan".encode("utf-8-sig"),
    )
    assert with_bom["text"] == "Laporan penyelenggaraan"

    # A file saved by an older Windows program is cp1252, not UTF-8.
    old = read_upload(
        file_name="notes.txt",
        mime_type="text/plain",
        data="café résumé".encode("cp1252"),
    )
    assert old["text"] == "café résumé"


def test_a_utf16_text_file_is_read_by_its_bom() -> None:
    # Notepad's "Unicode" option writes UTF-16 with a BOM, so the NUL bytes in
    # the file are part of real text, not a renamed binary.
    reading = read_upload(
        file_name="notes.txt",
        mime_type="text/plain",
        data="Aduan: paip bocor".encode("utf-16"),
    )

    assert reading["text"] == "Aduan: paip bocor"


def test_a_csv_keeps_rows_and_columns_related() -> None:
    reading = read_upload(
        file_name="aset.csv",
        mime_type="text/csv",
        data=(
            "id,item,note\n"
            "1,Pump,\"Block B, level 2\"\n"
            "2,Valve,ok\n"
        ).encode("utf-8"),
    )

    assert reading["method"] == "csv-text"
    assert reading["text"].splitlines() == [
        "| id | item | note |",
        "| 1 | Pump | Block B, level 2 |",
        "| 2 | Valve | ok |",
    ]


def test_a_text_limit_marks_the_reading_as_truncated(monkeypatch) -> None:
    class Settings:
        max_text_chars = 5

    monkeypatch.setattr(file_reader, "get_ai_settings", lambda: Settings())

    reading = read_upload(
        file_name="long.txt", mime_type="text/plain", data=b"0123456789"
    )

    assert reading["text"] == "01234"
    assert reading["totalChars"] == 10
    assert reading["truncated"] is True


# ---------------------------------------------------------------------------
# Signatures
# ---------------------------------------------------------------------------


def test_a_binary_file_renamed_to_pdf_is_refused_before_a_parser_runs() -> None:
    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="invoice.pdf",
            mime_type="application/pdf",
            data=b"MZ\x90\x00 this is an executable",
        )

    assert failure.value.code == "FILE_SIGNATURE_MISMATCH"
    assert failure.value.status_code == 422


def test_a_word_file_that_is_not_a_zip_package_is_refused() -> None:
    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="report.docx",
            mime_type=DOCX_MIME,
            data=b"%PDF-1.4 actually a pdf",
        )

    assert failure.value.code == "FILE_SIGNATURE_MISMATCH"


def test_binary_data_renamed_to_text_is_refused() -> None:
    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="notes.txt", mime_type="text/plain", data=b"case\x00notes"
        )

    assert failure.value.code == "FILE_SIGNATURE_MISMATCH"


def test_a_real_ooxml_encrypted_package_is_reported_as_encrypted() -> None:
    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="report.docx",
            mime_type=DOCX_MIME,
            data=OLE_MAGIC + b"\x00" * 64,
        )

    assert failure.value.code == "DOCX_ENCRYPTED"


def test_a_legacy_excel_file_is_refused_with_conversion_guidance() -> None:
    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="old.xls",
            mime_type="application/vnd.ms-excel",
            data=OLE_MAGIC + b"\x00" * 64,
        )

    assert failure.value.code == "LEGACY_FORMAT_UNSUPPORTED"
    assert "xlsx" in failure.value.message


# ---------------------------------------------------------------------------
# OOXML archive bounds
# ---------------------------------------------------------------------------


def test_an_oversized_ooxml_package_is_refused_before_it_is_expanded(
    monkeypatch,
) -> None:
    monkeypatch.setattr(file_reader, "MAX_OOXML_UNCOMPRESSED", 1)

    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="big.docx",
            mime_type=DOCX_MIME,
            data=_zip({"word/document.xml": b"x" * 100}),
        )

    assert failure.value.code == "DOCUMENT_TOO_LARGE"
    assert failure.value.status_code == 413


def test_a_package_with_too_many_parts_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(file_reader, "MAX_OOXML_ENTRIES", 1)

    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="many.docx",
            mime_type=DOCX_MIME,
            data=_zip({"a.xml": b"a", "b.xml": b"b"}),
        )

    assert failure.value.code == "DOCUMENT_TOO_LARGE"


def test_a_corrupt_zip_package_is_reported_as_unreadable() -> None:
    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="broken.docx",
            mime_type=DOCX_MIME,
            data=b"PK\x03\x04 not a real zip",
        )

    assert failure.value.code == "DOCX_UNREADABLE"
    assert failure.value.status_code == 422
