"""CASE — reading the document a person uploaded at an intake step.

PDF keeps its text layer (pypdf). A scanned PDF without a usable text layer
renders each page to an image (PyMuPDF) and sends it through the same OCR path
as an uploaded photo. The page count, rendered pixels and total OCR time are
bounded. A missing engine or requested language pack is a clear 503. An image goes
through Tesseract with pytesseract. DOCX and XLSX are read with the libraries the
project already installs for generation (`python-docx`, `openpyxl`), and their
text is flattened into one string with explicit structure markers so the
existing AI path needs no new contract:

* DOCX — headings as ``# Heading``, one paragraph per line, tables as
  ``| a | b |`` rows.
* XLSX — each worksheet starts with ``## Sheet: <name>``, then ``| a | b |``
  rows, so sheet boundaries and the table shape survive.

Plain text (``.txt``) and comma-separated values (``.csv``) are read directly:
a text file keeps its lines, and a CSV becomes one pipe row per record so its
columns stay related. Both accept UTF-8, UTF-8 with a BOM, UTF-16 with a BOM
and cp1252.

The OOXML readers are bounded (sheets, rows, cells, characters) and refuse
encrypted or corrupt packages with a stable error code instead of returning an
empty reading. A file is accepted only when its bytes agree with its extension.
The declared MIME type is recorded as metadata and is not validated. The legacy
binary ``.doc``/``.xls`` formats are recognised and refused with conversion
guidance, because no safe reader for them is installed.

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

import csv
import io
import math
import os
import re
import threading
import zipfile
from contextlib import contextmanager
from datetime import date, datetime, time
from time import monotonic
from pathlib import Path
from typing import Any

from .config import get_ai_settings

ALLOWED_FILE_TYPES = {
    "pdf", "docx", "xlsx", "txt", "csv", "doc", "xls", "jpg", "jpeg", "png"
}
MAX_UPLOAD_BYTES = 15 * 1024 * 1024

# A zip package can describe far more data than it holds. The whole package is
# refused above this size before a reader expands it, so a compression bomb
# costs a header scan rather than a worker's memory.
MAX_OOXML_UNCOMPRESSED = 100 * 1024 * 1024
MAX_OOXML_ENTRIES = 10_000

# Plain text has no magic number; these encodings cover what operators export
# from Word, Excel and Notepad on Windows (UTF-8, UTF-8 with a BOM, cp1252).
TEXT_ENCODINGS = ("utf-8-sig", "utf-8", "cp1252")
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")

# --- OOXML reading limits -------------------------------------------------
# A zip package can describe far more content than any operator needs, so each
# reader stops at a fixed bound. The final text is still capped by
# `CASE_MAX_EXTRACTED_CHARS`; these bounds only stop the walk itself.
MAX_DOCX_PARAGRAPHS = 5_000
MAX_DOCX_TABLES = 200
MAX_TABLE_ROWS = 5_000
MAX_XLSX_SHEETS = 20
MAX_XLSX_ROWS_PER_SHEET = 1_000
MAX_XLSX_CELLS = 50_000
BUILD_CHAR_BUDGET = 400_000

# An encrypted OOXML file is an OLE compound document, not a zip package.
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_FORMAT_LABELS = {
    "pdf": "PDF",
    "docx": "Word",
    "xlsx": "Excel",
    "jpg": "JPEG",
    "png": "PNG",
    "doc": "Word",
    "xls": "Excel",
}

# A mean word confidence below this marks the reading as poor. It is a signal
# for a person, never a reason to reject the file or to trust it more.
OCR_LOW_CONFIDENCE = 60.0
OCR_UPSCALE_CAP = 3.0
# Bounds for the render resolution of a scanned PDF page.
PDF_DPI_MIN = 72
PDF_DPI_MAX = 400

# Installed language sets, keyed by (binary, tessdata folder). Listing the
# languages runs the binary, so the answer is kept for the life of the process.
_LANGUAGE_CACHE: dict[tuple[str, str], set[str]] = {}
# Tesseract reads `TESSDATA_PREFIX` from its environment. pytesseract's
# `--tessdata-dir` cannot carry a Windows path that contains a space (it keeps
# the quotes), so the folder is published through the variable instead, one OCR
# run at a time.
_TESSDATA_LOCK = threading.Lock()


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


def _extension(file_name: str) -> str:
    """The format comes from the file name, never from the declared type.

    A declared type is only a claim by the uploader. If it could pick the
    format, `scan.exe` sent as `application/pdf` would reach the PDF reader.
    The bytes are checked against the name afterwards, so both must agree.
    """
    ext = Path(file_name or "").suffix.lower().lstrip(".")
    if ext in ALLOWED_FILE_TYPES:
        return "jpg" if ext == "jpeg" else ext
    raise FileReadError(
        "UNSUPPORTED_FILE_TYPE",
        "Upload a PDF, Word, Excel, text, CSV, JPG or PNG file.",
    )


def _check_signature(kind: str, data: bytes) -> None:
    """Refuse a file whose bytes are not the type its name claims.

    The extension alone is never trusted: a renamed executable or a truncated
    download would otherwise reach a parser. An encrypted OOXML package is an
    OLE document, so it passes here and the reader reports it as encrypted.
    Text formats have no magic number, so a NUL byte is used to refuse binary
    data that was renamed to .txt or .csv.
    """
    if kind in {"txt", "csv"}:
        # A UTF-16 text file is full of NUL bytes but is still text: its BOM says
        # so. Any other NUL byte means the file was renamed, not exported.
        utf16 = data.startswith(_UTF16_BOMS)
        if not utf16 and b"\x00" in data[:8192]:
            raise FileReadError(
                "FILE_SIGNATURE_MISMATCH", "That file is not a text file."
            )
        return
    if kind in {"doc", "xls"}:
        if data[:8] != _OLE_MAGIC:
            raise FileReadError(
                "FILE_SIGNATURE_MISMATCH",
                f"That file is not a {_FORMAT_LABELS[kind]} file.",
            )
        return
    if kind in {"docx", "xlsx"} and data[:8] == _OLE_MAGIC:
        return
    if kind == "pdf":
        matches = b"%PDF-" in data[:1024]
    elif kind in {"docx", "xlsx"}:
        matches = data.startswith(b"PK\x03\x04") or data.startswith(b"PK\x05\x06")
    elif kind == "jpg":
        matches = data.startswith(b"\xff\xd8\xff")
    elif kind == "png":
        matches = data.startswith(b"\x89PNG\r\n\x1a\n")
    else:  # pragma: no cover - every allowed kind is listed above
        matches = True
    if not matches:
        raise FileReadError(
            "FILE_SIGNATURE_MISMATCH",
            f"That file is not a valid {_FORMAT_LABELS.get(kind, kind.upper())} file.",
        )


def _check_ooxml_archive(kind: str, data: bytes) -> None:
    """Refuse a corrupt, encrypted or oversized OOXML package before opening it.

    `zipfile` reads only the central directory here, so the declared sizes are
    checked without expanding any entry.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_OOXML_ENTRIES:
                raise FileReadError(
                    "DOCUMENT_TOO_LARGE",
                    "That file has too many parts to read safely.",
                    413,
                )
            if any(info.flag_bits & 0x1 for info in infos):
                raise FileReadError(
                    f"{kind.upper()}_ENCRYPTED",
                    f"The {_FORMAT_LABELS[kind]} file is password protected.",
                )
            if sum(info.file_size for info in infos) > MAX_OOXML_UNCOMPRESSED:
                raise FileReadError(
                    "DOCUMENT_TOO_LARGE",
                    "That file is too large to read safely.",
                    413,
                )
    except FileReadError:
        raise
    except zipfile.BadZipFile:
        raise FileReadError(
            f"{kind.upper()}_UNREADABLE",
            f"That {_FORMAT_LABELS[kind]} file could not be read.",
        ) from None
    except Exception:
        raise FileReadError(
            f"{kind.upper()}_UNREADABLE",
            f"That {_FORMAT_LABELS[kind]} file could not be read.",
        ) from None


def _pdf_page_limit() -> int:
    return max(1, int(_setting("ocr_pdf_max_pages", 10) or 10))


def _check_pdf_page_limit(pages: int, *, scanned: bool = False) -> None:
    limit = _pdf_page_limit()
    if pages <= limit:
        return
    subject = "scanned PDF" if scanned else "PDF"
    reader = "OCR reader" if scanned else "PDF reader"
    raise FileReadError(
        "PDF_TOO_MANY_PAGES",
        f"This {subject} has {pages} pages. The {reader} handles up to {limit} pages.",
        413,
    )


def _read_pdf(data: bytes) -> tuple[list[str], int]:
    try:
        from pypdf import PdfReader
    except Exception:  # pragma: no cover
        raise FileReadError("PDF_READER_UNAVAILABLE", "PDF reading is not available.", 503) from None
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise FileReadError("PDF_ENCRYPTED", "The PDF is password protected.")
        pages = len(reader.pages)
        # Apply the page bound before extracting text from every page.
        _check_pdf_page_limit(pages)
        texts = [(page.extract_text() or "") for page in reader.pages]
    except FileReadError:
        raise
    except Exception:
        raise FileReadError("PDF_UNREADABLE", "That PDF could not be read.") from None
    return texts, pages


@contextmanager
def _tessdata_prefix(folder: str):
    """Point Tesseract at a language folder for the length of one call.

    The lock is held for the whole read: the variable is process-wide, so two
    OCR runs must not change it under each other. An empty folder keeps the
    system location and costs no lock.
    """
    if not folder:
        yield
        return
    with _TESSDATA_LOCK:
        previous = os.environ.get("TESSDATA_PREFIX")
        os.environ["TESSDATA_PREFIX"] = folder
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop("TESSDATA_PREFIX", None)
            else:
                os.environ["TESSDATA_PREFIX"] = previous


def _installed_languages(pytesseract: Any, command: str, folder: str) -> set[str]:
    """The language packs the binary can see, or an empty set when unknown."""
    key = (command, folder)
    if key in _LANGUAGE_CACHE:
        return _LANGUAGE_CACHE[key]
    try:
        listed = pytesseract.get_languages()
        found = {str(item).strip() for item in listed if str(item).strip()}
    except Exception:
        # An engine that cannot list its languages must not block OCR: the
        # request is tried as configured and the engine reports a real error.
        return set()
    if found:
        _LANGUAGE_CACHE[key] = found
    return found


def _resolve_languages(
    pytesseract: Any, requested: str, command: str, folder: str
) -> tuple[str, bool]:
    """Return `requested` only when every requested pack is installed.

    `(language, fell_back)` keeps the caller's result shape. A missing part
    returns an empty language, which the caller reports as a clear 503 instead of
    reading with a partial language set. An engine that cannot list its packs is
    still tried as configured so the engine reports the real failure.
    """
    wanted = [part.strip() for part in str(requested or "").split("+") if part.strip()]
    if not wanted:
        wanted = ["eng"]
    installed = _installed_languages(pytesseract, command, folder)
    if not installed:
        return "+".join(wanted), False
    if any(part not in installed for part in wanted):
        return "", False
    return "+".join(wanted), False


def _run_engine(
    pytesseract: Any, image: Any, language: str, timeout: float
) -> dict[str, Any]:
    """Run one OCR pass and turn every engine failure into a stable code."""
    try:
        return pytesseract.image_to_data(
            image,
            lang=language,
            config="",
            output_type=pytesseract.Output.DICT,
            timeout=timeout if timeout > 0 else None,
        )
    except pytesseract.TesseractNotFoundError:
        raise FileReadError(
            "OCR_UNAVAILABLE", "Tesseract is not installed on this server.", 503
        ) from None
    except Exception as exc:
        detail = str(exc).lower()
        if "timeout" in detail or "timed out" in detail:
            raise FileReadError(
                "OCR_TIMEOUT",
                "OCR took too long on that image. Upload a smaller or clearer image.",
                503,
            ) from None
        if "language" in detail or "traineddata" in detail:
            raise FileReadError(
                "OCR_LANGUAGE_UNAVAILABLE",
                f"The OCR language '{language}' is not installed on this server.",
                503,
            ) from None
        raise FileReadError("OCR_FAILED", "OCR could not read that image.", 503) from None


def _prepare(image: Any) -> Any:
    """Grayscale with stretched contrast: steadier text for the engine.

    Tesseract works on brightness, not colour, so the conversion also cuts the
    memory it needs. A bilevel image is already prepared and is left alone.
    """
    try:
        from PIL import ImageOps

        if image.mode not in ("L", "1"):
            image = image.convert("L")
        return image if image.mode == "1" else ImageOps.autocontrast(image)
    except Exception:
        return image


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


def _ocr_image(data: bytes, *, timeout_seconds: float | None = None) -> dict[str, Any]:
    """OCR one image through Tesseract with pytesseract.

    `timeout_seconds` overrides the configured bound for this call, so a
    multi-page scan can share one time budget across its pages.
    """
    if not _setting("ocr_enabled", True):
        raise FileReadError("OCR_DISABLED", "OCR is disabled on this server.", 503)
    try:
        import pytesseract
        from PIL import Image, ImageOps
    except Exception:  # pragma: no cover
        raise FileReadError("OCR_UNAVAILABLE", "OCR is not installed on this server.", 503) from None

    requested = str(_setting("ocr_lang", "eng+msa") or "eng+msa").strip() or "eng+msa"
    max_pixels = int(_setting("ocr_max_pixels", 40_000_000) or 0)
    min_width = int(_setting("ocr_min_width", 0) or 0)
    command = str(_setting("tesseract_cmd", "") or "").strip()
    engine = getattr(pytesseract, "pytesseract", None)
    if engine is not None:
        # Always apply the current setting, including the empty default, so a
        # failed custom command cannot leave the library pointed at a bad path.
        engine.tesseract_cmd = command or "tesseract"
    folder = str(_setting("tessdata_dir", "") or "").strip()
    try:
        timeout = float(_setting("ocr_timeout_seconds", 60.0) or 0)
    except (TypeError, ValueError):
        timeout = 0.0
    if timeout_seconds is not None:
        timeout = max(0.0, float(timeout_seconds))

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

    image = _prepare(_upscale(image, min_width, max_pixels))

    with _tessdata_prefix(folder):
        language, fell_back = _resolve_languages(
            pytesseract, requested, command, folder
        )
        if not language:
            raise FileReadError(
                "OCR_LANGUAGE_UNAVAILABLE",
                f"The OCR language '{requested}' is not installed on this server.",
                503,
            )
        result = _run_engine(pytesseract, image, language, timeout)

    text, confidence = _reading(result if isinstance(result, dict) else {})
    return {
        "text": text,
        "confidence": confidence,
        "language": language,
        "languagesRequested": requested,
        "languageFallback": fell_back,
    }


def _render_pdf_page(pymupdf: Any, page: Any, zoom: float, max_pixels: int) -> Any | None:
    """Render one PDF page as a pixmap that fits `max_pixels`.

    The zoom is lowered before rendering when the page would exceed the pixel
    guard, so a large page costs bounded memory instead of being refused.
    Returns None for a page with no usable size.
    """
    rect = page.rect
    width = float(rect.width)
    height = float(rect.height)
    if width <= 0 or height <= 0:
        return None
    if max_pixels > 0 and width * height * zoom * zoom > max_pixels:
        # A small margin keeps integer pixel rounding inside the guard.
        zoom = math.sqrt((max_pixels * 0.98) / (width * height))
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
    if max_pixels > 0 and pixmap.width * pixmap.height > max_pixels:
        # Rounding the raster up can still cross the guard: render once more
        # at the zoom the real pixel count allows.
        factor = math.sqrt((max_pixels * 0.98) / (pixmap.width * pixmap.height))
        pixmap = page.get_pixmap(
            matrix=pymupdf.Matrix(zoom * factor, zoom * factor), alpha=False
        )
    return pixmap


def _ocr_scanned_pdf(data: bytes, page_texts: list[str]) -> dict[str, Any]:
    """OCR only the PDF pages that have no text layer.

    A typed page keeps its own text as it is. A page without a text layer is
    rendered and read through the image OCR path. The result keeps page order,
    so a mixed PDF (typed and scanned pages) loses nothing.

    Three bounds apply before and during the read:
    * pages: a PDF over `ocr_pdf_max_pages` is refused (413), so a long scan is
      never partly read and never holds a worker for minutes;
    * pixels: each page is rendered at `ocr_pdf_dpi` and reduced to fit
      `ocr_max_pixels`, then passes the same guard as an image upload;
    * time: all pages share one `ocr_timeout_seconds` budget, and each page
      receives only what is left of it.

    A missing renderer, a disabled OCR setting, a missing Tesseract binary or
    any missing requested language pack raises the same clear 503 as an image
    upload.
    """
    try:
        import pymupdf
    except Exception:  # pragma: no cover - dependency is pinned
        raise FileReadError(
            "PDF_RENDERER_UNAVAILABLE",
            "Scanned PDF reading is not available.",
            503,
        ) from None

    dpi = int(_setting("ocr_pdf_dpi", 200) or 200)
    dpi = max(PDF_DPI_MIN, min(PDF_DPI_MAX, dpi))
    zoom = dpi / 72.0
    max_pixels = int(_setting("ocr_max_pixels", 40_000_000) or 0)
    try:
        budget = float(_setting("ocr_timeout_seconds", 60.0) or 0)
    except (TypeError, ValueError):
        budget = 0.0
    deadline = monotonic() + budget if budget > 0 else None

    try:
        document = pymupdf.open(stream=data, filetype="pdf")
    except Exception:
        raise FileReadError("PDF_UNREADABLE", "That PDF could not be read.") from None

    texts: list[str] = []
    page_outputs: list[str] = []
    scores: list[float] = []
    language = ""
    requested = ""
    fell_back = False
    try:
        if getattr(document, "needs_pass", False):
            raise FileReadError("PDF_ENCRYPTED", "The PDF is password protected.")
        # The renderer is the authority on how many pages will be rendered, so
        # the page limit applies to its count, not only to the first reader's.
        pages = len(document)
        _check_pdf_page_limit(pages, scanned=True)
        for index in range(pages):
            # Keep a typed page as it is and spend OCR time only on scans.
            existing = str(page_texts[index] or "") if index < len(page_texts) else ""
            if existing.strip():
                texts.append(existing.strip())
                page_outputs.append(existing.strip())
                continue
            timeout = 0.0
            if deadline is not None:
                timeout = deadline - monotonic()
                if timeout <= 0:
                    raise FileReadError(
                        "OCR_TIMEOUT",
                        "OCR took too long on that PDF. Upload fewer or smaller pages.",
                        503,
                    )
            try:
                pixmap = _render_pdf_page(pymupdf, document[index], zoom, max_pixels)
            except Exception:
                raise FileReadError(
                    "PDF_UNREADABLE", "That PDF could not be read."
                ) from None
            if pixmap is None:
                page_outputs.append("")
                continue
            ocr = _ocr_image(pixmap.tobytes("png"), timeout_seconds=timeout)
            text = str(ocr.get("text") or "").strip()
            page_outputs.append(text)
            if text:
                texts.append(text)
            if ocr.get("confidence") is not None:
                scores.append(float(ocr["confidence"]))
            language = language or str(ocr.get("language") or "")
            requested = requested or str(ocr.get("languagesRequested") or "")
            fell_back = fell_back or bool(ocr.get("languageFallback"))
    finally:
        try:
            document.close()
        except Exception:  # pragma: no cover - closing is best effort
            pass

    return {
        "text": "\n".join(texts),
        "page_texts": page_outputs,
        "pages": pages,
        "confidence": round(sum(scores) / len(scores), 2) if scores else None,
        "language": language,
        "languagesRequested": requested,
        "languageFallback": fell_back,
    }


def _is_encrypted_package(data: bytes) -> bool:
    """True when the file is an OLE compound document, i.e. a protected OOXML."""
    return data[:8] == _OLE_MAGIC


def _cell_text(value: Any) -> str:
    """One cell or table cell as plain text; a date keeps its ISO form."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (datetime, date, time)):
        return value.isoformat(sep=" ") if isinstance(value, datetime) else value.isoformat()
    text = str(value).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    return " ".join(text.split())


def _table_row(values: list[str]) -> str:
    """One table/spreadsheet row as a pipe row, with empty edges removed."""
    while values and not values[-1]:
        values.pop()
    if not values:
        return ""
    return "| " + " | ".join(values) + " |"


def _docx_heading(paragraph: Any) -> str:
    """``# title`` / ``## heading 2`` for a heading style, else an empty string."""
    try:
        name = str(paragraph.style.name or "")
    except Exception:
        return ""
    lowered = name.strip().lower()
    if lowered == "title":
        return "#"
    if lowered.startswith("heading"):
        tail = lowered.replace("heading", "").strip()
        try:
            level = min(6, max(1, int(tail)))
        except ValueError:
            level = 2
        return "#" * level
    return ""


def _read_docx(data: bytes) -> tuple[str, int]:
    """Flatten a Word document: headings, paragraphs, then tables in order."""
    if _is_encrypted_package(data):
        raise FileReadError("DOCX_ENCRYPTED", "The Word document is password protected.")
    _check_ooxml_archive("docx", data)
    try:
        from docx import Document
    except Exception:  # pragma: no cover - the dependency ships with the app
        raise FileReadError(
            "DOCX_READER_UNAVAILABLE", "Word reading is not available.", 503
        ) from None
    try:
        document = Document(io.BytesIO(data))
    except Exception:
        raise FileReadError("DOCX_UNREADABLE", "That Word document could not be read.") from None

    blocks: list[str] = []
    chars = 0
    tables = 0
    paragraphs = 0
    table_rows = 0

    try:
        items = list(document.iter_inner_content())
    except Exception:
        raise FileReadError("DOCX_UNREADABLE", "That Word document could not be read.") from None

    for item in items:
        if chars >= BUILD_CHAR_BUDGET:
            break
        if hasattr(item, "rows"):  # a table
            tables += 1
            if tables > MAX_DOCX_TABLES or table_rows >= MAX_TABLE_ROWS:
                continue
            chunk: list[str] = []
            for row in item.rows:
                if table_rows >= MAX_TABLE_ROWS:
                    break
                table_rows += 1
                line = _table_row([_cell_text(cell.text) for cell in row.cells])
                if line:
                    chunk.append(line)
                    chars += len(line) + 1
            if chunk:
                # Rows of one table stay adjacent; tables are separated by a
                # blank line from the prose around them.
                blocks.append("\n".join(chunk))
        else:
            paragraphs += 1
            if paragraphs > MAX_DOCX_PARAGRAPHS:
                break
            text = " ".join(str(item.text or "").split())
            if not text:
                continue
            marks = _docx_heading(item)
            line = f"{marks} {text}".strip() if marks else text
            blocks.append(line)
            chars += len(line) + 1

    return "\n\n".join(blocks), 1


def _read_xlsx(data: bytes) -> tuple[str, int]:
    """Flatten a workbook: a ``## Sheet:`` marker per worksheet, then its rows."""
    if _is_encrypted_package(data):
        raise FileReadError("XLSX_ENCRYPTED", "The Excel workbook is password protected.")
    _check_ooxml_archive("xlsx", data)
    try:
        from openpyxl import load_workbook
    except Exception:  # pragma: no cover - the dependency ships with the app
        raise FileReadError(
            "XLSX_READER_UNAVAILABLE", "Excel reading is not available.", 503
        ) from None
    try:
        # read_only streams rows, so a large workbook is not held in memory;
        # data_only returns the cached value of a formula, never re-evaluates it.
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        raise FileReadError("XLSX_UNREADABLE", "That Excel workbook could not be read.") from None

    blocks: list[str] = []
    chars = 0
    cells = 0
    has_values = False
    sheets = list(workbook.sheetnames)[:MAX_XLSX_SHEETS]
    try:
        for name in sheets:
            if chars >= BUILD_CHAR_BUDGET or cells >= MAX_XLSX_CELLS:
                break
            chunk = [f"## Sheet: {name}"]
            chars += len(chunk[0]) + 1
            try:
                sheet = workbook[name]
            except Exception:
                blocks.append(chunk[0])
                continue
            rows = 0
            for row in sheet.iter_rows(values_only=True):
                rows += 1
                if rows > MAX_XLSX_ROWS_PER_SHEET or cells >= MAX_XLSX_CELLS:
                    break
                values = [_cell_text(value) for value in row]
                cells += len(values)
                line = _table_row(values)
                if line:
                    has_values = True
                    chunk.append(line)
                    chars += len(line) + 1
                if chars >= BUILD_CHAR_BUDGET:
                    break
            # One block per sheet: the marker and its rows stay together, and
            # a blank line separates one worksheet from the next.
            blocks.append("\n".join(chunk))
    finally:
        try:
            workbook.close()
        except Exception:  # pragma: no cover - closing is best effort
            pass

    if not has_values:
        raise FileReadError(
            "NO_READABLE_TEXT", "The workbook has no cell values to read."
        )
    return "\n\n".join(blocks), max(1, len(sheets))


def _decode_text(data: bytes) -> str:
    """Decode a plain-text upload: a UTF-16 BOM wins, else newest first."""
    if data.startswith(_UTF16_BOMS):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            raise FileReadError(
                "TEXT_UNREADABLE", "That text file is not in a readable encoding."
            ) from None
    for encoding in TEXT_ENCODINGS:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise FileReadError(
        "TEXT_UNREADABLE", "That text file is not in a readable encoding."
    )


def _read_text(data: bytes) -> tuple[str, int]:
    """A .txt file: keep its lines and reading order unchanged."""
    return _decode_text(data), 1


def _read_csv(data: bytes) -> tuple[str, int]:
    """A .csv file: one pipe row per record, so columns stay related."""
    rows: list[str] = []
    chars = 0
    try:
        reader = csv.reader(io.StringIO(_decode_text(data)))
        for index, row in enumerate(reader):
            if index >= MAX_TABLE_ROWS or chars >= BUILD_CHAR_BUDGET:
                break
            line = _table_row([_cell_text(value) for value in row])
            if line:
                rows.append(line)
                chars += len(line) + 1
    except csv.Error:
        raise FileReadError("CSV_UNREADABLE", "That CSV file could not be read.") from None
    return "\n".join(rows), 1


_NUMERIC_CELL = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?$")


def _source_cell(value: Any) -> Any:
    """A spreadsheet source cell that stays JSON-safe and keeps its type."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else _cell_text(value)
    return _cell_text(value)


def _csv_source_cell(value: str) -> Any:
    text = str(value or "").strip()
    if not text:
        return ""
    if _NUMERIC_CELL.match(text):
        try:
            number = float(text) if "." in text else int(text)
        except (ValueError, OverflowError):
            return _cell_text(value)
        if isinstance(number, float) and not math.isfinite(number):
            return _cell_text(value)
        return number
    if text.lower() in {"true", "false"}:
        return text.lower() == "true"
    return _cell_text(value)


def _sheet_name(raw: str, fallback: str) -> str:
    text = str(raw or "").strip()
    for char in "[]:*?/\\":
        text = text.replace(char, "_")
    text = text[:31].strip().strip("'")
    return text or fallback


def _table_payload(rows: list[list[Any]], name: str) -> dict[str, Any] | None:
    """Turn raw rows into the bounded XLSX payload shape used by the compiler."""
    cleaned: list[list[Any]] = []
    for row in rows:
        values = list(row)
        while values and values[-1] in (None, ""):
            values.pop()
        if not values or all(value in (None, "") for value in values):
            continue
        cleaned.append(values)
    if not cleaned:
        return None
    width = max(len(row) for row in cleaned)
    header_values = list(cleaned[0]) + [""] * (width - len(cleaned[0]))
    headers = [
        _cell_text(value) if value not in (None, "") else f"Column {index + 1}"
        for index, value in enumerate(header_values)
    ]
    data_rows = [
        [_source_cell(value) for value in row] + [""] * (width - len(row))
        for row in cleaned[1:]
    ]
    return {"name": name, "headers": headers, "rows": data_rows}


def _read_xlsx_source(data: bytes) -> dict[str, Any]:
    """Read workbook sheets as structured headers and rows for XLSX generation."""
    if _is_encrypted_package(data):
        raise FileReadError("XLSX_ENCRYPTED", "The Excel workbook is password protected.")
    _check_ooxml_archive("xlsx", data)
    try:
        from openpyxl import load_workbook
    except Exception:  # pragma: no cover - the dependency ships with the app
        raise FileReadError(
            "XLSX_READER_UNAVAILABLE", "Excel reading is not available.", 503
        ) from None
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        raise FileReadError("XLSX_UNREADABLE", "That Excel workbook could not be read.") from None

    sheets: list[dict[str, Any]] = []
    cells = 0
    try:
        names = list(workbook.sheetnames)
        if len(names) > MAX_XLSX_SHEETS:
            raise FileReadError(
                "XLSX_TOO_LARGE",
                f"The workbook has more than {MAX_XLSX_SHEETS} worksheets to convert.",
                413,
            )
        for name in names:
            try:
                sheet = workbook[name]
            except Exception:
                continue
            raw_rows: list[list[Any]] = []
            row_count = 0
            for row in sheet.iter_rows(values_only=True):
                row_count += 1
                if row_count > MAX_XLSX_ROWS_PER_SHEET:
                    raise FileReadError(
                        "XLSX_TOO_LARGE",
                        f"A worksheet has more than {MAX_XLSX_ROWS_PER_SHEET} rows to convert.",
                        413,
                    )
                cells += len(row)
                if cells > MAX_XLSX_CELLS:
                    raise FileReadError(
                        "XLSX_TOO_LARGE",
                        "The workbook has too many cells to convert.",
                        413,
                    )
                raw_rows.append([_source_cell(value) for value in row])
            payload = _table_payload(
                raw_rows, _sheet_name(name, f"Sheet{len(sheets) + 1}")
            )
            if payload is not None:
                sheets.append(payload)
    finally:
        try:
            workbook.close()
        except Exception:  # pragma: no cover - closing is best effort
            pass

    if not sheets:
        raise FileReadError(
            "NO_READABLE_TEXT", "The workbook has no cell values to read."
        )
    return {"title": sheets[0]["name"], "sheets": sheets}


def _read_csv_source(data: bytes, file_name: str) -> dict[str, Any]:
    """Read a CSV file as one structured worksheet for XLSX generation."""
    raw_rows: list[list[Any]] = []
    chars = 0
    try:
        reader = csv.reader(io.StringIO(_decode_text(data)))
        for index, row in enumerate(reader):
            if index >= MAX_TABLE_ROWS:
                raise FileReadError(
                    "CSV_TOO_LARGE",
                    f"The CSV file has more than {MAX_TABLE_ROWS} rows to convert.",
                    413,
                )
            cells = [_csv_source_cell(value) for value in row]
            chars += sum(len(str(value)) for value in cells)
            if chars > BUILD_CHAR_BUDGET:
                raise FileReadError(
                    "CSV_TOO_LARGE",
                    "The CSV file has too much data to convert.",
                    413,
                )
            raw_rows.append(cells)
    except csv.Error:
        raise FileReadError("CSV_UNREADABLE", "That CSV file could not be read.") from None
    payload = _table_payload(raw_rows, _sheet_name(Path(file_name).stem, "Sheet1"))
    if payload is None:
        raise FileReadError(
            "NO_READABLE_TEXT", "The CSV file has no rows to read."
        )
    return {"title": payload["name"], "sheets": [payload]}


def read_upload(
    *,
    file_name: str,
    mime_type: str,
    data: bytes,
    accepted: list[str] | tuple[str, ...] | None = None,
    include_spreadsheet: bool = False,
) -> dict:
    """Return the reading record stored in `step_runs.result`."""
    if not data:
        raise FileReadError("EMPTY_FILE", "The uploaded file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise FileReadError("FILE_TOO_LARGE", "The uploaded file is larger than 15 MB.", 413)

    kind = _extension(file_name)
    if kind in {"doc", "xls"}:
        # The legacy binary formats need a converter this server does not ship.
        # Refusing with a precise message beats reading nothing or guessing, and
        # it comes before the step filter so the guidance is always shown.
        _check_signature(kind, data)
        raise FileReadError(
            "LEGACY_FORMAT_UNSUPPORTED",
            "Save a .doc file as .docx, or a .xls file as .xlsx, and upload it again.",
        )

    allowed = {str(item).lower().replace("jpeg", "jpg") for item in (accepted or ALLOWED_FILE_TYPES)}
    if kind not in allowed:
        raise FileReadError(
            "FILE_TYPE_NOT_ALLOWED",
            f"This step accepts: {', '.join(sorted(allowed))}.",
        )

    _check_signature(kind, data)

    method = "pdf-text"
    pages = 1
    ocr: dict[str, Any] | None = None
    if kind == "pdf":
        page_texts, pages = _read_pdf(data)
        has_text = [bool(item.strip()) for item in page_texts]
        if all(has_text):
            # Every page has a text layer: leave the text as it is.
            text = "\n".join(page_texts)
        else:
            # At least one page has no text layer: OCR only those pages and
            # keep the typed pages as they are. A missing engine or requested
            # language pack is a clear 503, never a silent gap in the document.
            ocr = _ocr_scanned_pdf(data, page_texts)
            text = str(ocr.get("text") or "")
            pages = int(ocr.get("pages") or pages)
            method = "pdf-ocr"
    elif kind == "docx":
        text, pages = _read_docx(data)
        method = "docx-text"
    elif kind == "xlsx":
        text, pages = _read_xlsx(data)
        method = "xlsx-text"
    elif kind == "txt":
        text, pages = _read_text(data)
        method = "text"
    elif kind == "csv":
        text, pages = _read_csv(data)
        method = "csv-text"
    else:
        ocr = _ocr_image(data)
        text = str(ocr["text"])
        method = "ocr"

    text = (text or "").strip()
    if not text:
        if method == "docx-text":
            message = "The Word document has no readable text."
        elif method == "xlsx-text":
            message = "The workbook has no cell values to read."
        elif method == "csv-text":
            message = "The CSV file has no rows to read."
        elif method == "pdf-ocr":
            message = "The scanned PDF has no readable text. Upload a clearer scan."
        else:
            message = (
                "The file has no readable text. Upload a clearer scan or a PDF with a text layer."
            )
        raise FileReadError(
            "NO_READABLE_TEXT",
            message,
            503 if method == "pdf-ocr" else 422,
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
    if include_spreadsheet and kind in {"csv", "xlsx"}:
        reading["spreadsheet"] = (
            _read_xlsx_source(data)
            if kind == "xlsx"
            else _read_csv_source(data, file_name)
        )
    if ocr is not None:
        confidence = ocr.get("confidence")
        reading.update(
            {
                "language": ocr.get("language"),
                "languagesRequested": ocr.get("languagesRequested"),
                "languageFallback": bool(ocr.get("languageFallback")),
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
