"""CASE — the file reader separates bad uploads from missing capabilities.

The HTTP layer now forwards `FileReadError.status_code`, so these tests pin the
reader's own contract: unsupported/corrupt input is 4xx, while a missing PDF or
OCR dependency is 503.
"""

from __future__ import annotations

import sys
from typing import Any

import pytest

from src.ai_intent import file_reader
from src.ai_intent.file_reader import FileReadError, read_upload


# A 1x1 PNG: enough of a real file for the signature and image checks, with no
# readable text, so each test reaches the condition it names.
PNG_HEADER = b"\x89PNG\r\n\x1a\n"


def _read(**overrides: Any) -> dict[str, Any]:
    payload = {
        "file_name": "scan.pdf",
        "mime_type": "application/pdf",
        "data": b"%PDF-1.4 broken",
    }
    payload.update(overrides)
    return read_upload(**payload)


def test_a_corrupted_pdf_is_unprocessable() -> None:
    with pytest.raises(FileReadError) as failure:
        _read(data=b"%PDF-1.4\nthis is not a pdf")
    assert failure.value.code == "PDF_UNREADABLE"
    assert failure.value.status_code == 422


def test_an_empty_file_is_unprocessable() -> None:
    with pytest.raises(FileReadError) as failure:
        _read(data=b"")
    assert failure.value.code == "EMPTY_FILE"
    assert failure.value.status_code == 422


def test_an_oversized_file_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_reader, "MAX_UPLOAD_BYTES", 4)
    with pytest.raises(FileReadError) as failure:
        _read(data=b"12345")
    assert failure.value.code == "FILE_TOO_LARGE"
    assert failure.value.status_code == 413


def test_a_disallowed_extension_is_refused_even_with_an_allowed_mime() -> None:
    # A real PDF body and an allowed declared type are not enough: the name
    # says `exe`, so the file is refused before any reader sees it.
    with pytest.raises(FileReadError) as failure:
        _read(
            file_name="scan.exe",
            mime_type="application/pdf",
            data=b"%PDF-1.4\nreal enough",
        )
    assert failure.value.code == "UNSUPPORTED_FILE_TYPE"
    assert failure.value.status_code == 422


def test_a_name_without_an_extension_is_refused() -> None:
    with pytest.raises(FileReadError) as failure:
        _read(file_name="scan", mime_type="application/pdf", data=b"%PDF-1.4\nnot a pdf")
    assert failure.value.code == "UNSUPPORTED_FILE_TYPE"
    assert failure.value.status_code == 422


def test_an_extension_outside_the_step_filter_is_rejected() -> None:
    with pytest.raises(FileReadError) as failure:
        _read(file_name="photo.png", mime_type="image/png", data=b"x", accepted=["pdf"])
    assert failure.value.code == "FILE_TYPE_NOT_ALLOWED"
    assert failure.value.status_code == 422


def test_a_declared_mime_type_is_metadata_and_does_not_pick_the_reader() -> None:
    reading = read_upload(
        file_name="notes.txt",
        mime_type="application/pdf",
        data=b"case notes",
    )

    assert reading["method"] == "text"
    assert reading["mimeType"] == "application/pdf"
    assert reading["text"] == "case notes"


def test_a_missing_pdf_reader_is_a_503(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pypdf", None)
    with pytest.raises(FileReadError) as failure:
        _read()
    assert failure.value.code == "PDF_READER_UNAVAILABLE"
    assert failure.value.status_code == 503


def test_a_missing_ocr_engine_is_a_503(monkeypatch: pytest.MonkeyPatch) -> None:
    class Settings:
        ocr_enabled = True

    monkeypatch.setattr(file_reader, "get_ai_settings", lambda: Settings())
    monkeypatch.setitem(sys.modules, "pytesseract", None)
    with pytest.raises(FileReadError) as failure:
        _read(file_name="scan.png", mime_type="image/png", data=PNG_HEADER)
    assert failure.value.code == "OCR_UNAVAILABLE"
    assert failure.value.status_code == 503


def test_disabled_ocr_is_a_503(monkeypatch: pytest.MonkeyPatch) -> None:
    class Settings:
        ocr_enabled = False

    monkeypatch.setattr(file_reader, "get_ai_settings", lambda: Settings())
    with pytest.raises(FileReadError) as failure:
        _read(file_name="scan.png", mime_type="image/png", data=PNG_HEADER)
    assert failure.value.code == "OCR_DISABLED"
    assert failure.value.status_code == 503
