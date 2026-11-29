"""CASE — reading the PDF or image a person uploaded at an intake step.

A text layer is preferred (pypdf). Images and scanned PDFs fall back to OCR
(Tesseract through pytesseract). If neither is available the caller gets a
stable `FileReadError` so the API can return 503 instead of resuming a run with
an empty document.
"""

from __future__ import annotations

import io
from pathlib import Path

from .config import get_ai_settings

ALLOWED_FILE_TYPES = {"pdf", "jpg", "jpeg", "png"}
ALLOWED_MIME_TYPES = {
    "application/pdf": "pdf",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
}
MAX_UPLOAD_BYTES = 15 * 1024 * 1024


class FileReadError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _extension(file_name: str, mime_type: str) -> str:
    ext = Path(file_name or "").suffix.lower().lstrip(".")
    if ext in ALLOWED_FILE_TYPES:
        return "jpg" if ext == "jpeg" else ext
    mapped = ALLOWED_MIME_TYPES.get((mime_type or "").lower())
    if mapped:
        return mapped
    raise FileReadError("UNSUPPORTED_FILE_TYPE", "Upload a PDF, JPG or PNG file.")


def _read_pdf(data: bytes) -> tuple[str, int]:
    try:
        from pypdf import PdfReader
    except Exception:  # pragma: no cover
        raise FileReadError("PDF_READER_UNAVAILABLE", "PDF reading is not available.", 503) from None
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise FileReadError("PDF_ENCRYPTED", "The PDF is password protected.")
        pages = len(reader.pages)
        text = "\n".join((page.extract_text() or "") for page in reader.pages)
    except FileReadError:
        raise
    except Exception:
        raise FileReadError("PDF_UNREADABLE", "That PDF could not be read.") from None
    return text, pages


def _ocr_image(data: bytes) -> str:
    settings = get_ai_settings()
    if not settings.ocr_enabled:
        raise FileReadError("OCR_DISABLED", "OCR is disabled on this server.", 503)
    try:
        import pytesseract
        from PIL import Image
    except Exception:  # pragma: no cover
        raise FileReadError("OCR_UNAVAILABLE", "OCR is not installed on this server.", 503) from None
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
        return pytesseract.image_to_string(image)
    except pytesseract.TesseractNotFoundError:
        raise FileReadError("OCR_UNAVAILABLE", "Tesseract is not installed on this server.", 503) from None
    except Exception:
        raise FileReadError("IMAGE_UNREADABLE", "That image could not be read.") from None


def read_upload(
    *,
    file_name: str,
    mime_type: str,
    data: bytes,
    accepted: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """Return the reading record stored in `step_runs.result`."""
    if not data:
        raise FileReadError("EMPTY_FILE", "The uploaded file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise FileReadError("FILE_TOO_LARGE", "The uploaded file is larger than 15 MB.", 413)

    kind = _extension(file_name, mime_type)
    allowed = {str(item).lower().replace("jpeg", "jpg") for item in (accepted or ALLOWED_FILE_TYPES)}
    if kind not in allowed:
        raise FileReadError(
            "FILE_TYPE_NOT_ALLOWED",
            f"This step accepts: {', '.join(sorted(allowed))}.",
        )

    method = "pdf-text"
    pages = 1
    text = ""
    if kind == "pdf":
        text, pages = _read_pdf(data)
        if len(text.strip()) < 20:
            # A scanned PDF: render is not attempted here (no poppler), so the
            # operator is told the text layer is missing instead of guessing.
            method = "pdf-no-text"
    else:
        text = _ocr_image(data)
        method = "ocr"

    text = (text or "").strip()
    if not text:
        raise FileReadError(
            "NO_READABLE_TEXT",
            "The file has no readable text. Upload a clearer scan or a PDF with a text layer.",
            503 if method == "pdf-no-text" else 422,
        )

    settings = get_ai_settings()
    text = text[: settings.max_text_chars]
    return {
        "fileName": Path(file_name).name,
        "mimeType": mime_type or f"application/{kind}",
        "bytes": len(data),
        "method": method,
        "pages": pages,
        "chars": len(text),
        "text": text,
    }


__all__ = ["read_upload", "FileReadError", "ALLOWED_FILE_TYPES", "MAX_UPLOAD_BYTES"]
