"""CASE — reading the PDF or image a person uploaded at an intake step.

A text layer is preferred (pypdf). An image goes through Tesseract with
pytesseract. PDFs are **never** sent to OCR: a scanned PDF without a text layer
is reported as unreadable instead of silently running OCR on its pages.

The image path is hardened for phone photographs: EXIF orientation is applied, a
pixel-count guard refuses oversized images before any OCR work, and a small
image is upscaled (at most 3×) to the configured minimum width. The result
carries the configured language, the mean word confidence and whether the text
was truncated, so a caller can tell a poor scan from a good one.

If neither a text layer nor OCR is available the caller gets a stable
`FileReadError` so the API can return 503 instead of resuming a run with an
empty document.
"""

from __future__ import annotations

import io
import math
from pathlib import Path
from typing import Any

from .config import get_ai_settings

ALLOWED_FILE_TYPES = {"pdf", "jpg", "jpeg", "png"}
ALLOWED_MIME_TYPES = {
    "application/pdf": "pdf",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
}
MAX_UPLOAD_BYTES = 15 * 1024 * 1024

# A mean word confidence below this marks the reading as poor. It is a signal
# for a person, never a reason to reject the file or to trust it more.
OCR_LOW_CONFIDENCE = 60.0
OCR_UPSCALE_CAP = 3.0


class FileReadError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _setting(name: str, default: Any) -> Any:
    """One AI setting, with a fallback for a settings object that lacks it.

    Kept as a module-level function so OCR settings are read through the same
    place every call, and a test can point one setting at a value without
    changing the environment.
    """
    return getattr(get_ai_settings(), name, default)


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


def _upscale(image: Any, min_width: int, max_pixels: int) -> Any:
    """Enlarge a small image to the configured width, never beyond 3×.

    The result must still fit `ocr_max_pixels`: the largest allowed factor is
    computed before the resize, and the original image is returned unchanged
    when no factor above 1 fits.
    """
    if min_width <= 0 or image.width <= 0 or image.width >= min_width:
        return image
    factor = min(OCR_UPSCALE_CAP, min_width / image.width)
    original_pixels = image.width * image.height
    if max_pixels > 0 and original_pixels > 0:
        factor = min(factor, math.sqrt(max_pixels / original_pixels))
    if factor <= 1.0:
        return image
    from PIL import Image

    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
    # Floor both sides so rounding can never cross the pixel limit.
    size = (max(1, int(image.width * factor)), max(1, int(image.height * factor)))
    if max_pixels > 0 and size[0] * size[1] > max_pixels:
        return image
    return image.resize(size, resample)


def _at(values: Any, index: int) -> int:
    try:
        return int(values[index])
    except (IndexError, KeyError, TypeError, ValueError):
        return 0


def _score(values: Any, index: int) -> float | None:
    """A word's confidence, or None when the engine did not give a usable one."""
    try:
        raw = values[index]
    except (IndexError, KeyError, TypeError):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _reading(data: dict[str, Any]) -> tuple[str, float | None]:
    """Rebuild the text line by line and average the valid word confidences."""
    texts = data.get("text") or []
    confidences = data.get("conf") or []
    blocks = data.get("block_num") or []
    paragraphs = data.get("par_num") or []
    lines = data.get("line_num") or []

    grouped: dict[tuple[int, int, int], list[str]] = {}
    scores: list[float] = []
    for index, raw in enumerate(texts):
        word = str(raw or "").strip()
        if not word:
            continue
        key = (_at(blocks, index), _at(paragraphs, index), _at(lines, index))
        grouped.setdefault(key, []).append(word)
        score = _score(confidences, index)
        if score is not None:
            scores.append(score)

    text = "\n".join(" ".join(words) for words in grouped.values())
    confidence = round(sum(scores) / len(scores), 2) if scores else None
    return text, confidence


def _ocr_image(data: bytes) -> dict[str, Any]:
    if not _setting("ocr_enabled", True):
        raise FileReadError("OCR_DISABLED", "OCR is disabled on this server.", 503)
    try:
        import pytesseract
        from PIL import Image, ImageOps
    except Exception:  # pragma: no cover
        raise FileReadError("OCR_UNAVAILABLE", "OCR is not installed on this server.", 503) from None

    language = str(_setting("ocr_lang", "eng") or "eng").strip() or "eng"
    max_pixels = int(_setting("ocr_max_pixels", 40_000_000) or 0)
    min_width = int(_setting("ocr_min_width", 0) or 0)
    command = str(_setting("tesseract_cmd", "") or "").strip()
    if command:
        engine = getattr(pytesseract, "pytesseract", None)
        if engine is not None:
            engine.tesseract_cmd = command

    # `Image.open` reads the header only, so the size is known before the
    # bitmap is decoded. The guard runs here to keep a large or compressed
    # image from costing memory it never needs.
    try:
        image = Image.open(io.BytesIO(data))
    except Image.DecompressionBombError:
        raise FileReadError(
            "IMAGE_TOO_LARGE",
            "The image has too many pixels to read safely. Upload a smaller image.",
            413,
        ) from None
    except Exception:
        raise FileReadError("IMAGE_UNREADABLE", "That image could not be read.") from None

    if max_pixels > 0 and image.width * image.height > max_pixels:
        raise FileReadError(
            "IMAGE_TOO_LARGE",
            "The image has too many pixels to read safely. Upload a smaller image.",
            413,
        )

    try:
        image.load()
        # EXIF orientation is applied after the guard: it needs the decoded
        # pixels, and the guard has already refused an oversized image.
        image = ImageOps.exif_transpose(image)
    except Exception:
        raise FileReadError("IMAGE_UNREADABLE", "That image could not be read.") from None

    image = _upscale(image, min_width, max_pixels)

    try:
        result = pytesseract.image_to_data(
            image, lang=language, output_type=pytesseract.Output.DICT
        )
    except pytesseract.TesseractNotFoundError:
        raise FileReadError("OCR_UNAVAILABLE", "Tesseract is not installed on this server.", 503) from None
    except Exception as exc:
        detail = str(exc).lower()
        if "language" in detail or "traineddata" in detail:
            raise FileReadError(
                "OCR_LANGUAGE_UNAVAILABLE",
                f"The OCR language '{language}' is not installed on this server.",
                503,
            ) from None
        raise FileReadError("OCR_FAILED", "OCR could not read that image.", 503) from None

    text, confidence = _reading(result if isinstance(result, dict) else {})
    return {"text": text, "confidence": confidence, "language": language}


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
    ocr: dict[str, Any] | None = None
    if kind == "pdf":
        text, pages = _read_pdf(data)
        if len(text.strip()) < 20:
            # A scanned PDF: OCR is deliberately not attempted here, so the
            # operator is told the text layer is missing instead of guessing.
            method = "pdf-no-text"
    else:
        ocr = _ocr_image(data)
        text = str(ocr["text"])
        method = "ocr"

    text = (text or "").strip()
    if not text:
        raise FileReadError(
            "NO_READABLE_TEXT",
            "The file has no readable text. Upload a clearer scan or a PDF with a text layer.",
            503 if method == "pdf-no-text" else 422,
        )

    limit = int(_setting("max_text_chars", 40_000) or 0)
    total_chars = len(text)
    if limit > 0:
        text = text[:limit]

    reading: dict[str, Any] = {
        "fileName": Path(file_name).name,
        "mimeType": mime_type or f"application/{kind}",
        "bytes": len(data),
        "method": method,
        "pages": pages,
        "chars": len(text),
        "totalChars": total_chars,
        "truncated": total_chars > len(text),
        "text": text,
    }
    if ocr is not None:
        confidence = ocr.get("confidence")
        reading.update(
            {
                "language": ocr.get("language"),
                "confidence": confidence,
                # A missing score is unknown, not good: flag it for a person.
                "lowConfidence": confidence is None or confidence < OCR_LOW_CONFIDENCE,
            }
        )
    return reading


__all__ = [
    "read_upload",
    "FileReadError",
    "ALLOWED_FILE_TYPES",
    "MAX_UPLOAD_BYTES",
    "OCR_LOW_CONFIDENCE",
]
