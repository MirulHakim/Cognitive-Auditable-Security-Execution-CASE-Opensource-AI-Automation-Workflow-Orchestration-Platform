"""CASE — rich document helpers: validation, rendering and sanitisation.

This module holds the format-specific parts of the document engine:

* a shared rich-block model for custom DOCX/PDF/HTML documents,
* a strict HTML/CSS sanitiser used for HTML templates and custom HTML,
* rich DOCX and PDF renderers (WeasyPrint primary, ReportLab fallback),
* multi-worksheet XLSX, CSV and PPTX renderers,
* validators used before any compiler runs.

It never imports the engine, so both sides stay free of import cycles.
"""

from __future__ import annotations

import base64
import binascii
import csv
import html
import io
import json
import math
import re
import zipfile
from datetime import date, datetime, time, timezone
from decimal import Decimal
from html.parser import HTMLParser
from typing import Any
from xml.etree import ElementTree


class DocumentError(Exception):
    """A document could not be parsed, compiled or stored."""

    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


CUSTOM_FORMATS = ("DOCX", "XLSX", "PDF", "JSON", "HTML", "CSV", "PPTX")
TEMPLATE_FORMATS = ("DOCX", "XLSX", "PDF", "JSON", "HTML")
# Formats fillable from a request-supplied attachment. CSV and PPTX are handled
# as runtime templates without changing the managed library schema/migration.
ATTACHED_TEMPLATE_FORMATS = TEMPLATE_FORMATS + ("CSV", "PPTX")

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAX_SHEETS = 50
MAX_SHEET_ROWS = 5000
MAX_SHEET_IMAGES = 50
MAX_XLSX_IMAGE_PX = 600
MIN_XLSX_IMAGE_PX = 20
MAX_PPTX_SLIDES = 100

IMAGE_MIME_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
}
_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------


def _sniff_image_mime(data: bytes) -> str:
    for magic, mime in _IMAGE_MAGIC:
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def validate_image_bytes(
    data: bytes, *, mime: str = "", context: str = "image"
) -> dict[str, Any]:
    """Validate image bytes by magic number, size and Pillow verification."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise DocumentError("DOCUMENT_IMAGE_INVALID", f"The {context} is empty.")
    data = bytes(data)
    if len(data) > MAX_IMAGE_BYTES:
        raise DocumentError(
            "DOCUMENT_IMAGE_TOO_LARGE",
            f"The {context} must be 5 MB or smaller.",
            413,
        )
    sniffed = _sniff_image_mime(data)
    if not sniffed:
        raise DocumentError(
            "DOCUMENT_IMAGE_INVALID",
            f"The {context} is not a PNG, JPEG, GIF or WebP image.",
        )
    declared = str(mime or "").strip().lower()
    if declared == "image/jpg":
        declared = "image/jpeg"
    if declared and declared not in IMAGE_MIME_EXTENSIONS:
        raise DocumentError(
            "DOCUMENT_IMAGE_INVALID",
            f"The {context} type '{declared}' is not supported.",
        )
    if declared and declared != sniffed:
        raise DocumentError(
            "DOCUMENT_IMAGE_INVALID",
            f"The {context} type does not match the image content.",
        )
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise DocumentError(
                    "DOCUMENT_IMAGE_INVALID", f"The {context} has too many pixels."
                )
            image.verify()
    except DocumentError:
        raise
    except Exception:
        raise DocumentError(
            "DOCUMENT_IMAGE_INVALID", f"The {context} is not a valid image."
        ) from None
    return {"data": data, "mime": sniffed}


def parse_image(block: dict[str, Any], *, context: str = "image") -> dict[str, Any]:
    """Validate one embedded image and return its bytes and layout settings.

    Only embedded ``data:`` URIs or base64 payloads are accepted. Local paths,
    ``file:`` URLs and remote URLs are rejected so a document can never read a
    file from the server or make the server fetch a URL.
    """
    raw = block.get("data", block.get("base64"))
    source = block.get("src", block.get("url"))
    mime = str(block.get("mimeType") or block.get("mime") or "").strip().lower()

    if isinstance(source, str) and source.strip():
        text = source.strip()
        if not text.lower().startswith("data:"):
            raise DocumentError(
                "DOCUMENT_IMAGE_INVALID",
                f"The {context} must be embedded as a base64 data URI.",
            )
        if "," not in text:
            raise DocumentError(
                "DOCUMENT_IMAGE_INVALID", f"The {context} data URI is malformed."
            )
        header, encoded = text[5:].split(",", 1)
        if ";base64" not in header.lower():
            raise DocumentError(
                "DOCUMENT_IMAGE_INVALID", f"The {context} must be base64 encoded."
            )
        mime = header.split(";", 1)[0].strip().lower()
        raw = encoded
    elif isinstance(raw, str) and raw.strip().lower().startswith("data:"):
        return parse_image({**block, "src": raw, "data": None}, context=context)

    if not isinstance(raw, str) or not raw.strip():
        raise DocumentError(
            "DOCUMENT_IMAGE_INVALID", f"The {context} needs base64 image data."
        )
    if mime == "image/jpg":
        mime = "image/jpeg"
    if mime and mime not in IMAGE_MIME_EXTENSIONS:
        raise DocumentError(
            "DOCUMENT_IMAGE_INVALID",
            f"The {context} type '{mime}' is not supported.",
        )
    encoded = raw.strip()
    try:
        data = base64.b64decode(re.sub(r"\s+", "", encoded), validate=True)
    except (binascii.Error, ValueError):
        raise DocumentError(
            "DOCUMENT_IMAGE_INVALID", f"The {context} is not valid base64."
        ) from None
    validated = validate_image_bytes(data, mime=mime, context=context)
    data = validated["data"]
    mime = validated["mime"]

    def _dimension(name: str) -> float | None:
        value = block.get(name)
        if value is None or value == "":
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise DocumentError(
                "DOCUMENT_FORMAT_INVALID",
                f"The {context} {name} must be a number of inches.",
            )
        number = float(value)
        if not math.isfinite(number) or number <= 0 or number > 20:
            raise DocumentError(
                "DOCUMENT_FORMAT_INVALID",
                f"The {context} {name} must be between 0 and 20 inches.",
            )
        return number

    align = str(block.get("align") or "center").strip().lower()
    if align not in {"left", "center", "right"}:
        raise DocumentError(
            "DOCUMENT_FORMAT_INVALID",
            f"The {context} align must be left, center or right.",
        )
    return {
        "type": "image",
        "data": data,
        "mime": mime,
        "width": _dimension("width"),
        "height": _dimension("height"),
        "align": align,
        "alt": str(block.get("alt") or ""),
    }


def image_data_uri(image: dict[str, Any], encoded: str | None = None) -> str:
    payload = encoded if encoded is not None else base64.b64encode(image["data"]).decode("ascii")
    return f"data:{image['mime']};base64,{payload}"


# ---------------------------------------------------------------------------
# Rich content model
# ---------------------------------------------------------------------------


def _string(value: Any, field: str) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raise DocumentError(
        "DOCUMENT_FORMAT_INVALID", f"The {field} must be text."
    )


def _number(value: Any, field: str, *, minimum: float, maximum: float) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DocumentError(
            "DOCUMENT_FORMAT_INVALID", f"The {field} must be a number."
        )
    number = float(value)
    if not math.isfinite(number) or number < minimum or number > maximum:
        raise DocumentError(
            "DOCUMENT_FORMAT_INVALID",
            f"The {field} must be between {minimum:g} and {maximum:g}.",
        )
    return number


def _flag(value: Any) -> bool:
    return bool(value) if isinstance(value, bool) else False


def _hex_colour(value: Any, field: str) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not re.fullmatch(r"#?[0-9A-Fa-f]{6}|#?[0-9A-Fa-f]{3}", value):
        raise DocumentError(
            "DOCUMENT_FORMAT_INVALID", f"The {field} must be a hex colour such as #1f2937."
        )
    text = value.lstrip("#")
    if len(text) == 3:
        text = "".join(char * 2 for char in text)
    return "#" + text.lower()


def _alignment(value: Any, field: str = "align") -> str:
    align = str(value or "left").strip().lower()
    if align not in {"left", "center", "right", "justify"}:
        raise DocumentError(
            "DOCUMENT_FORMAT_INVALID",
            f"The {field} must be left, center, right or justify.",
        )
    return align


def _normalise_runs(runs: Any, field: str) -> list[dict[str, Any]]:
    if not isinstance(runs, list) or not runs:
        raise DocumentError("DOCUMENT_FORMAT_INVALID", f"The {field} runs must be a list.")
    output: list[dict[str, Any]] = []
    for index, run in enumerate(runs):
        if not isinstance(run, dict):
            raise DocumentError(
                "DOCUMENT_FORMAT_INVALID", f"The {field} run {index + 1} must be an object."
            )
        text = _string(run.get("text"), f"{field} run {index + 1} text")
        if "text" not in run:
            raise DocumentError(
                "DOCUMENT_FORMAT_INVALID", f"The {field} run {index + 1} needs text."
            )
        output.append(
            {
                "text": text,
                "bold": _flag(run.get("bold")),
                "italic": _flag(run.get("italic")),
                "underline": _flag(run.get("underline")),
                "fontSize": _number(run.get("fontSize"), f"{field} run fontSize", minimum=6, maximum=96),
                "color": _hex_colour(run.get("color"), f"{field} run color"),
            }
        )
    return output


def _normalise_block(block: Any, index: int) -> dict[str, Any]:
    if isinstance(block, str):
        return {"type": "paragraph", "text": block, "align": "left"}
    if not isinstance(block, dict):
        raise DocumentError(
            "DOCUMENT_FORMAT_INVALID", f"Content block {index + 1} must be an object or text."
        )
    kind = str(block.get("type") or "paragraph").strip().lower().replace("-", "_")
    aliases = {
        "text": "paragraph",
        "subheading": "subheading",
        "subtitle": "subheading",
        "h1": "heading",
        "h2": "heading",
        "h3": "heading",
        "bullets": "list",
        "bullet_list": "list",
        "numbered_list": "list",
        "page_break": "pagebreak",
        "break": "pagebreak",
    }
    kind = aliases.get(kind, kind)

    if kind == "pagebreak":
        return {"type": "pagebreak"}

    if kind in {"paragraph", "heading", "subheading"}:
        if "runs" in block and block.get("runs") is not None:
            runs = _normalise_runs(block["runs"], "paragraph")
            text = "".join(run["text"] for run in runs)
        else:
            if "text" not in block:
                raise DocumentError(
                    "DOCUMENT_FORMAT_INVALID",
                    f"Content block {index + 1} ({kind}) needs text.",
                )
            text = _string(block.get("text"), f"block {index + 1} text")
            runs = None
        result: dict[str, Any] = {
            "type": kind,
            "text": text,
            "align": _alignment(block.get("align")),
            "bold": _flag(block.get("bold")),
            "italic": _flag(block.get("italic")),
            "underline": _flag(block.get("underline")),
            "fontSize": _number(block.get("fontSize"), "fontSize", minimum=6, maximum=96),
            "color": _hex_colour(block.get("color"), "color"),
        }
        if runs is not None:
            result["runs"] = runs
        if kind == "heading":
            level = block.get("level", 2)
            if isinstance(level, bool) or not isinstance(level, int) or not 1 <= level <= 3:
                raise DocumentError(
                    "DOCUMENT_FORMAT_INVALID", "A heading level must be 1, 2 or 3."
                )
            result["level"] = level
        return result

    if kind == "list":
        raw_items = block.get("items")
        if raw_items is None:
            raw_items = block.get("list")
        if not isinstance(raw_items, list):
            raise DocumentError(
                "DOCUMENT_FORMAT_INVALID",
                f"Content block {index + 1} (list) needs an items list.",
            )
        block_level = block.get("level", 0)
        if block_level is None:
            block_level = 0
        if isinstance(block_level, bool) or not isinstance(block_level, int) or not 0 <= block_level <= 5:
            raise DocumentError(
                "DOCUMENT_FORMAT_INVALID",
                f"Content block {index + 1} (list) level must be 0 to 5.",
            )
        items: list[dict[str, Any]] = []
        for item_index, item in enumerate(raw_items):
            if isinstance(item, str):
                items.append({"text": item, "level": block_level})
            elif isinstance(item, dict):
                level = item.get("level", 0)
                if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= 5:
                    raise DocumentError(
                        "DOCUMENT_FORMAT_INVALID",
                        f"List item {item_index + 1} level must be 0 to 5.",
                    )
                items.append(
                    {"text": _string(item.get("text"), f"list item {item_index + 1}"), "level": level}
                )
            else:
                raise DocumentError(
                    "DOCUMENT_FORMAT_INVALID",
                    f"List item {item_index + 1} must be text or an object.",
                )
        return {
            "type": "list",
            "ordered": bool(block.get("ordered")),
            "items": items,
        }

    if kind == "table":
        headers = block.get("headers")
        rows = block.get("rows")
        if headers is None:
            headers = []
        if rows is None:
            rows = []
        if not isinstance(headers, list):
            raise DocumentError("DOCUMENT_FORMAT_INVALID", "A table headers value must be a list.")
        if not isinstance(rows, list):
            raise DocumentError("DOCUMENT_FORMAT_INVALID", "A table rows value must be a list.")

        def _cell(value: Any, where: str) -> str:
            if value is None:
                return ""
            if isinstance(value, bool):
                return "TRUE" if value else "FALSE"
            if isinstance(value, (int, float, str, Decimal)):
                return str(value)
            if isinstance(value, (date, datetime, time)):
                return value.isoformat()
            raise DocumentError(
                "DOCUMENT_FORMAT_INVALID",
                f"Table cell {where} must be text, a number or a boolean.",
            )

        clean_headers = [_cell(value, f"header {i + 1}") for i, value in enumerate(headers)]
        clean_rows: list[list[str]] = []
        for row_index, row in enumerate(rows):
            if not isinstance(row, list):
                raise DocumentError(
                    "DOCUMENT_FORMAT_INVALID",
                    f"Table row {row_index + 1} must be a list.",
                )
            clean_rows.append(
                [_cell(value, f"{row_index + 1}:{col + 1}") for col, value in enumerate(row)]
            )
        if not clean_headers and not clean_rows:
            raise DocumentError("DOCUMENT_FORMAT_INVALID", "A table needs headers or rows.")
        return {"type": "table", "headers": clean_headers, "rows": clean_rows}

    if kind == "image":
        return parse_image(block, context="image")

    raise DocumentError(
        "DOCUMENT_FORMAT_INVALID", f"Unsupported content block type: '{kind}'."
    )


def normalise_document_model(payload: Any) -> dict[str, Any]:
    """Validate a custom DOCX/PDF/HTML payload into one shared block model."""
    if not isinstance(payload, dict):
        raise DocumentError("DOCUMENT_PAYLOAD_INVALID", "The document payload must be a JSON object.")
    title = _string(payload.get("title"), "title") if payload.get("title") is not None else ""
    subtitle = (
        _string(payload.get("subtitle"), "subtitle") if payload.get("subtitle") is not None else ""
    )
    header = _string(payload.get("header"), "header") if payload.get("header") is not None else ""
    footer = _string(payload.get("footer"), "footer") if payload.get("footer") is not None else ""

    blocks: list[dict[str, Any]] = []
    content = payload.get("content")
    if content is None:
        content = payload.get("blocks")
    if content is None:
        content_blocks: list[Any] = []
    elif isinstance(content, str):
        content_blocks = [part.strip() for part in re.split(r"\n\s*\n", content) if part.strip()]
    elif isinstance(content, list):
        content_blocks = content
    else:
        raise DocumentError(
            "DOCUMENT_FORMAT_INVALID", "The content must be text or a list of content blocks."
        )
    for index, block in enumerate(content_blocks):
        if isinstance(block, str):
            if not block.strip():
                continue
        blocks.append(_normalise_block(block, index))

    margins = payload.get("margins")
    clean_margins: dict[str, float] = {}
    if margins is not None:
        if not isinstance(margins, dict):
            raise DocumentError("DOCUMENT_FORMAT_INVALID", "The margins value must be an object.")
        for side in ("top", "right", "bottom", "left"):
            if side in margins:
                value = _number(margins[side], f"margin {side}", minimum=0, maximum=200)
                if value is not None:
                    clean_margins[side] = value
    page_size = str(payload.get("pageSize") or "A4").strip().upper()
    if page_size not in {"A4", "LETTER"}:
        raise DocumentError("DOCUMENT_FORMAT_INVALID", "The page size must be A4 or LETTER.")
    return {
        "title": title,
        "subtitle": subtitle,
        "header": header,
        "footer": footer,
        "blocks": blocks,
        "margins": clean_margins,
        "pageSize": page_size,
        "css": payload.get("css"),
        "html": payload.get("contentHtml", payload.get("html")),
    }


# ---------------------------------------------------------------------------
# HTML / CSS sanitisation
# ---------------------------------------------------------------------------

ALLOWED_TAGS = {
    "html", "head", "body", "title", "meta", "style",
    "div", "section", "article", "header", "footer", "main", "aside",
    "p", "span", "strong", "b", "em", "i", "u", "s", "small", "mark", "br", "hr",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li", "dl", "dt", "dd",
    "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption", "colgroup", "col",
    "blockquote", "pre", "code", "figure", "figcaption", "img", "a",
}
VOID_TAGS = {"meta", "br", "hr", "img", "col"}
GLOBAL_ATTRIBUTES = {
    "class", "id", "style", "title", "dir", "lang", "role",
    "aria-label", "aria-hidden", "aria-describedby",
}
TAG_ATTRIBUTES = {
    "img": {"src", "alt", "width", "height"},
    "a": {"href", "target", "rel"},
    "td": {"colspan", "rowspan", "align", "valign"},
    "th": {"colspan", "rowspan", "align", "valign", "scope"},
    "col": {"span", "width"},
    "colgroup": {"span"},
    "ol": {"start", "type"},
    "meta": {"charset", "name", "content"},
    "html": {"lang"},
}
ALLOWED_CSS_PROPERTIES = {
    "color", "background", "background-color", "opacity",
    "font", "font-family", "font-size", "font-style", "font-weight", "font-variant",
    "line-height", "letter-spacing", "word-spacing", "text-align", "text-decoration",
    "text-transform", "text-indent", "white-space", "word-break", "overflow-wrap",
    "margin", "margin-top", "margin-right", "margin-bottom", "margin-left",
    "padding", "padding-top", "padding-right", "padding-bottom", "padding-left",
    "border", "border-top", "border-right", "border-bottom", "border-left",
    "border-color", "border-style", "border-width", "border-collapse", "border-spacing",
    "border-radius", "border-top-left-radius", "border-top-right-radius",
    "border-bottom-left-radius", "border-bottom-right-radius",
    "width", "min-width", "max-width", "height", "min-height", "max-height",
    "display", "visibility", "overflow", "overflow-x", "overflow-y", "box-sizing",
    "vertical-align", "list-style", "list-style-type", "table-layout",
    "flex", "flex-direction", "flex-wrap", "flex-grow", "flex-shrink", "flex-basis",
    "justify-content", "align-items", "align-self", "align-content", "gap",
    "row-gap", "column-gap", "order", "grid-template-columns", "grid-template-rows",
    "text-overflow", "page-break-after", "break-after", "page-break-before",
    "break-before", "page-break-inside", "break-inside",
}
_DANGEROUS_CSS = re.compile(
    r"(?i)(@import|url\s*\(|expression\s*\(|javascript\s*:|vbscript\s*:|data\s*:\s*text/html|"
    r"behavior\s*:|-moz-binding|<|\\)"
)
_SAFE_URL = re.compile(r"(?i)^(https?://|mailto:)")
_DATA_IMAGE = re.compile(
    r"(?i)^data:image/(png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=\s]+$"
)


def sanitize_css(css: Any, *, field: str = "CSS") -> str:
    """Validate CSS: no imports, URLs, scripts, expressions or at-rules except @media."""
    if css is None:
        return ""
    if not isinstance(css, str):
        raise DocumentError("HTML_UNSAFE_CONTENT", f"The {field} must be text.")
    text = re.sub(r"/\*.*?\*/", "", css, flags=re.S).strip()
    if not text:
        return ""
    if _DANGEROUS_CSS.search(text):
        raise DocumentError(
            "HTML_UNSAFE_CONTENT",
            f"The {field} contains a disallowed CSS feature (import, URL, script or expression).",
        )
    if text.count("{") != text.count("}") or text.count("{") > 200:
        raise DocumentError("HTML_UNSAFE_CONTENT", f"The {field} has unbalanced blocks.")

    def validate_rules(source: str, *, allow_media: bool = True) -> None:
        index = 0
        length = len(source)
        while index < length:
            while index < length and source[index].isspace():
                index += 1
            if index >= length:
                break
            brace = source.find("{", index)
            if brace < 0:
                # A bare declaration list (inline style or inside a rule).
                break
            prelude = source[index:brace].strip()
            depth = 1
            end = brace + 1
            while end < length and depth:
                if source[end] == "{":
                    depth += 1
                elif source[end] == "}":
                    depth -= 1
                end += 1
            if depth:
                raise DocumentError("HTML_UNSAFE_CONTENT", f"The {field} has unbalanced blocks.")
            inner = source[brace + 1 : end - 1]
            if prelude.startswith("@"):
                if allow_media and re.match(r"(?i)^@media\s", prelude):
                    validate_rules(inner, allow_media=False)
                else:
                    raise DocumentError(
                        "HTML_UNSAFE_CONTENT",
                        f"The {field} uses an unsupported at-rule: {prelude.split()[0]}.",
                    )
            else:
                validate_declarations(inner)
            index = end

    def validate_declarations(source: str) -> None:
        for part in source.split(";"):
            part = part.strip()
            if not part:
                continue
            if ":" not in part:
                raise DocumentError("HTML_UNSAFE_CONTENT", f"The {field} has a malformed declaration.")
            prop, value = part.split(":", 1)
            prop = prop.strip().lower()
            value = value.strip()
            if prop not in ALLOWED_CSS_PROPERTIES:
                raise DocumentError(
                    "HTML_UNSAFE_CONTENT", f"The {field} property '{prop}' is not allowed."
                )
            if not value or len(value) > 400:
                raise DocumentError("HTML_UNSAFE_CONTENT", f"The {field} has an invalid value.")
            if re.search(r"(?i)(url|expression|javascript|vbscript|@import|[<>])", value):
                raise DocumentError(
                    "HTML_UNSAFE_CONTENT", f"The {field} value for '{prop}' is not allowed."
                )
            if value.count("(") != value.count(")"):
                raise DocumentError("HTML_UNSAFE_CONTENT", f"The {field} value is malformed.")

    if "{" in text:
        validate_rules(text)
    else:
        # A declaration list without a selector is an inline style.
        validate_declarations(text)
    return text


class _Sanitiser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.output: list[str] = []
        self._style_depth = 0
        self._style_parts: list[str] = []

    def _attrs(self, tag: str, attrs: list[tuple[str, str | None]]) -> str:
        allowed = GLOBAL_ATTRIBUTES | TAG_ATTRIBUTES.get(tag, set())
        parts: list[str] = []
        for name, raw in attrs:
            name = (name or "").lower()
            value = "" if raw is None else raw
            if name.startswith("on"):
                raise DocumentError(
                    "HTML_UNSAFE_CONTENT", f"Event handler attribute '{name}' is not allowed."
                )
            if name not in allowed:
                raise DocumentError(
                    "HTML_UNSAFE_CONTENT", f"Attribute '{name}' is not allowed on <{tag}>."
                )
            if name == "style":
                value = sanitize_css(value, field="inline style")
            elif name == "src":
                text = value.strip()
                if not _DATA_IMAGE.match(text):
                    raise DocumentError(
                        "HTML_UNSAFE_CONTENT",
                        "Images must be embedded as PNG, JPEG, GIF or WebP data URIs.",
                    )
                header, _, sample = text[5:].partition(",")
                try:
                    decoded = base64.b64decode(re.sub(r"\s+", "", sample), validate=True)
                except (binascii.Error, ValueError):
                    raise DocumentError("HTML_UNSAFE_CONTENT", "The image data URI is malformed.") from None
                if len(decoded) > MAX_IMAGE_BYTES:
                    raise DocumentError("DOCUMENT_IMAGE_TOO_LARGE", "The embedded image is too large.", 413)
                declared = header.split(";", 1)[0].strip().lower()
                if declared == "image/jpg":
                    declared = "image/jpeg"
                if not decoded or _sniff_image_mime(decoded) != declared:
                    raise DocumentError(
                        "HTML_UNSAFE_CONTENT",
                        "The image data does not match its declared type.",
                    )
                value = re.sub(r"\s+", "", text)
            elif name == "href":
                target = value.strip()
                if not _SAFE_URL.match(target):
                    raise DocumentError(
                        "HTML_UNSAFE_CONTENT",
                        "Links must use http, https or mailto URLs.",
                    )
                value = target
            elif name == "content" and tag == "meta":
                if len(value) > 500:
                    raise DocumentError("HTML_UNSAFE_CONTENT", "Meta content is too long.")
            elif name in {"width", "height", "colspan", "rowspan", "span", "start"}:
                if value and not re.fullmatch(r"[0-9]{1,5}%?", value.strip()):
                    raise DocumentError("HTML_UNSAFE_CONTENT", f"Attribute '{name}' must be a size.")
                value = value.strip()
            elif name == "target" and value not in {"_blank", "_self"}:
                raise DocumentError("HTML_UNSAFE_CONTENT", "Unsupported link target.")
            elif len(value) > 400:
                raise DocumentError("HTML_UNSAFE_CONTENT", f"Attribute '{name}' is too long.")
            parts.append(f' {name}="{html.escape(value, quote=True)}"')
        if tag == "a":
            existing = {name for name, _ in attrs}
            if "rel" not in existing:
                parts.append(' rel="noopener noreferrer"')
        return "".join(parts)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag not in ALLOWED_TAGS:
            raise DocumentError("HTML_UNSAFE_CONTENT", f"HTML tag <{tag}> is not allowed.")
        if tag == "style":
            self._style_depth = 1
            self._style_parts = []
            self.output.append("<style>")
            return
        if self._style_depth:
            return
        rendered = self._attrs(tag, attrs)
        if tag in VOID_TAGS:
            self.output.append(f"<{tag}{rendered}/>")
        else:
            self.output.append(f"<{tag}{rendered}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag not in ALLOWED_TAGS:
            raise DocumentError("HTML_UNSAFE_CONTENT", f"HTML tag <{tag}> is not allowed.")
        if tag == "style":
            if self._style_depth:
                css = sanitize_css("".join(self._style_parts), field="style block")
                self.output.append(css)
                self.output.append("</style>")
            self._style_depth = 0
            self._style_parts = []
            return
        if self._style_depth:
            return
        if tag not in VOID_TAGS:
            self.output.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self._style_depth:
            self._style_parts.append(data)
            return
        self.output.append(html.escape(data, quote=False))

    def handle_comment(self, data: str) -> None:
        return

    def handle_decl(self, decl: str) -> None:
        if decl.strip().lower() != "doctype html":
            raise DocumentError("HTML_UNSAFE_CONTENT", "Only the HTML doctype declaration is allowed.")
        self.output.append("<!doctype html>")

    def handle_pi(self, data: str) -> None:
        raise DocumentError("HTML_UNSAFE_CONTENT", "Processing instructions are not allowed.")

    def unknown_decl(self, data: str) -> None:
        raise DocumentError("HTML_UNSAFE_CONTENT", "Unknown declarations are not allowed.")


def sanitize_html_fragment(markup: str) -> str:
    if not isinstance(markup, str):
        raise DocumentError("DOCUMENT_PAYLOAD_INVALID", "HTML content must be text.")
    parser = _Sanitiser()
    try:
        parser.feed(markup)
        parser.close()
    except DocumentError:
        raise
    except Exception:
        raise DocumentError("HTML_UNSAFE_CONTENT", "The HTML could not be parsed.") from None
    if parser._style_depth:
        raise DocumentError("HTML_UNSAFE_CONTENT", "A style block was not closed.")
    return "".join(parser.output)


_MANAGED_HTML_CSS = (
    "*{box-sizing:border-box}"
    "body{margin:0;padding:24px;color:#1f2937;font-family:Helvetica,Arial,sans-serif;"
    "font-size:15px;line-height:1.55}"
    "h1,h2,h3,h4{color:#0f172a;line-height:1.25}"
    "h1{font-size:26px;margin:0 0 6px}h2{font-size:20px;margin:18px 0 6px}"
    "h3{font-size:16px;margin:14px 0 4px}h4{font-size:14px;margin:12px 0 4px}"
    "p{margin:0 0 10px}.subtitle{color:#64748b;font-size:15px;margin:0 0 16px}"
    ".align-center{text-align:center}.align-right{text-align:right}.align-justify{text-align:justify}"
    "ul,ol{margin:0 0 10px 22px;padding:0}li{margin:2px 0}"
    "table{width:100%;border-collapse:collapse;margin:12px 0}"
    "th,td{border:1px solid #cbd5e1;padding:6px 8px;text-align:left;vertical-align:top}"
    "th{background:#f1f5f9;font-weight:700}"
    "img{max-width:100%;height:auto;border-radius:2px}"
    ".image-left{text-align:left}.image-center{text-align:center}.image-right{text-align:right}"
    ".page-break{break-after:page;page-break-after:always;height:0}"
    "@media (max-width:640px){body{padding:12px;font-size:14px}table{font-size:12px}}"
)


def _paragraph_html(block: dict[str, Any]) -> str:
    align = block.get("align") or "left"
    styles: list[str] = []
    if align != "left":
        styles.append(f"text-align:{align}")
    if block.get("fontSize"):
        styles.append(f"font-size:{block['fontSize']:g}pt")
    if block.get("color"):
        styles.append(f"color:{block['color']}")
    classes = f' class="align-{align}"' if align != "left" else ""
    attr = classes + (f' style="{";".join(styles)}"' if styles else "")

    def run_html(run: dict[str, Any]) -> str:
        text = html.escape(str(run.get("text") or "")).replace("\n", "<br/>")
        if run.get("underline"):
            text = f"<u>{text}</u>"
        if run.get("italic"):
            text = f"<em>{text}</em>"
        if run.get("bold"):
            text = f"<strong>{text}</strong>"
        if run.get("color") or run.get("fontSize"):
            styles_run = []
            if run.get("color"):
                styles_run.append(f"color:{run['color']}")
            if run.get("fontSize"):
                styles_run.append(f"font-size:{run['fontSize']:g}pt")
            text = f'<span style="{";".join(styles_run)}">{text}</span>'
        return text

    if block.get("runs"):
        inner = "".join(run_html(run) for run in block["runs"])
    else:
        inner = html.escape(str(block.get("text") or "")).replace("\n", "<br/>")
        if block.get("fontSize"):
            inner = f'<span style="font-size:{block["fontSize"]:g}pt">{inner}</span>'
        if block.get("color"):
            inner = f'<span style="color:{block["color"]}">{inner}</span>'
        if block.get("underline"):
            inner = f"<u>{inner}</u>"
        if block.get("italic"):
            inner = f"<em>{inner}</em>"
        if block.get("bold"):
            inner = f"<strong>{inner}</strong>"
    if block["type"] == "heading":
        level = block.get("level", 2)
        tag = {1: "h2", 2: "h3", 3: "h4"}.get(level, "h3")
        return f"<{tag}{attr}>{inner}</{tag}>"
    return f"<p{attr}>{inner or '&nbsp;'}</p>"


def render_rich_blocks_html(blocks: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for block in blocks:
        kind = block["type"]
        if kind in {"paragraph", "heading", "subheading"}:
            parts.append(_paragraph_html(block))
        elif kind == "list":
            tag = "ol" if block.get("ordered") else "ul"
            items = []
            for item in block.get("items") or []:
                level = int(item.get("level") or 0)
                style = f' style="margin-left:{level * 18}px"' if level else ""
                items.append(f"<li{style}>{html.escape(item.get('text') or '')}</li>")
            parts.append(f"<{tag}>{''.join(items)}</{tag}>")
        elif kind == "table":
            headers = block.get("headers") or []
            rows = block.get("rows") or []
            cols = max([len(headers)] + [len(row) for row in rows] + [0])
            if cols <= 0:
                continue
            head = ""
            if headers:
                cells = [f"<th>{html.escape(str(value))}</th>" for value in headers]
                cells.extend("<th></th>" for _ in range(cols - len(headers)))
                head = f"<thead><tr>{''.join(cells)}</tr></thead>"
            body_rows = []
            for row in rows:
                cells = [f"<td>{html.escape(str(value)).replace(chr(10), '<br/>')}</td>" for value in row]
                cells.extend("<td></td>" for _ in range(cols - len(row)))
                body_rows.append(f"<tr>{''.join(cells)}</tr>")
            parts.append(f"<table>{head}<tbody>{''.join(body_rows)}</tbody></table>")
        elif kind == "image":
            uri = image_data_uri(block)
            width = f"width:{block['width']:g}in;" if block.get("width") else ""
            height = f"height:{block['height']:g}in;" if block.get("height") else ""
            style = width + height + "max-width:100%;height:auto"
            if block.get("width") and block.get("height"):
                style = width + height
            parts.append(
                f'<div class="image-{block.get("align") or "center"}">'
                f'<img src="{uri}" alt="{html.escape(block.get("alt") or "", quote=True)}" style="{style}"/>'
                f"</div>"
            )
        elif kind == "pagebreak":
            parts.append('<div class="page-break"></div>')
    return "".join(parts)


def rich_html_markup(model: dict[str, Any], *, extra_css: str = "", body_extra: str = "") -> str:
    title = model.get("title") or ""
    subtitle = model.get("subtitle") or ""
    custom_css = sanitize_css(extra_css, field="CSS") if extra_css else ""
    body_parts: list[str] = []
    if title:
        body_parts.append(f"<h1>{html.escape(title)}</h1>")
    if subtitle:
        body_parts.append(f'<p class="subtitle">{html.escape(subtitle)}</p>')
    body_parts.append(render_rich_blocks_html(model.get("blocks") or []))
    if body_extra:
        body_parts.append(body_extra)
    body = "".join(body_parts) or "<p>&nbsp;</p>"
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"/>'
        '<meta name="viewport" content="width=device-width, initial-scale=1"/>'
        f"<title>{html.escape(title or 'Document')}</title>"
        f"<style>{_MANAGED_HTML_CSS}{custom_css}</style></head>"
        f"<body>{body}</body></html>"
    )


def compile_custom_html(payload: Any, target: Any) -> None:
    model = normalise_document_model(payload)
    extra_html = model.get("html")
    body_extra = ""
    if extra_html is not None:
        if not isinstance(extra_html, str):
            raise DocumentError("DOCUMENT_FORMAT_INVALID", "The HTML content must be text.")
        body_extra = sanitize_html_fragment(extra_html)
    markup = rich_html_markup(model, extra_css=model.get("css") or "", body_extra=body_extra)
    target.write_text(sanitize_html_fragment(markup), encoding="utf-8")


def validate_html_template(data: bytes) -> str:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise DocumentError("HTML_INVALID", "The HTML template must be UTF-8 text.") from None
    if not text.strip():
        raise DocumentError("HTML_INVALID", "The HTML template is empty.")
    text = sanitize_html_fragment(text)
    if "{%" in text:
        # Only non-nested, simple for/endfor loop syntax is accepted.
        loops = re.findall(r"{%\s*([^%{}]+?)\s*%}", text)
        depth = 0
        for tag in loops:
            tag = tag.strip()
            if re.fullmatch(
                r"for\s+[A-Za-z_][A-Za-z0-9_]*\s+in\s+[A-Za-z_][A-Za-z0-9_]*", tag
            ):
                depth += 1
                if depth > 1:
                    raise DocumentError(
                        "HTML_LOOP_UNSUPPORTED",
                        "HTML template loops cannot be nested.",
                    )
            elif tag == "endfor":
                depth -= 1
                if depth < 0:
                    raise DocumentError(
                        "HTML_LOOP_UNSUPPORTED",
                        "The HTML template has an unmatched endfor tag.",
                    )
            else:
                raise DocumentError(
                    "HTML_LOOP_UNSUPPORTED",
                    "The HTML template uses unsupported template tag syntax.",
                )
        if depth:
            raise DocumentError(
                "HTML_LOOP_UNSUPPORTED",
                "The HTML template has an unmatched for tag.",
            )
    if "{#" in text:
        raise DocumentError("HTML_LOOP_UNSUPPORTED", "HTML comments in template syntax are not supported.")
    return text


def render_html_template(
    template_html: str,
    payload: dict[str, Any],
    *,
    schema: dict[str, Any] | None = None,
) -> str:
    """Fill a validated HTML template without allowing values to inject markup."""
    from .template_fields import render_text as render_universal

    placeholder = re.compile(r"{{\s*([^{}]+?)\s*}}")

    def render_text(value: str, scope: dict[str, Any]) -> str:
        return placeholder.sub(
            lambda match: html.escape(_lookup_value(scope, match.group(1))),
            value,
        )

    def lookup(scope: dict[str, Any], key: str) -> Any:
        current: Any = scope
        for part in key.replace("[]", "").split("."):
            if not part:
                continue
            if isinstance(current, dict) and part in current:
                current = current[part]
            else:
                return ""
        return current

    def _lookup_value(scope: dict[str, Any], key: str) -> str:
        value = lookup(scope, key.strip())
        if value is None:
            return ""
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    loop = re.compile(
        r"{%\s*for\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\s+([A-Za-z_][A-Za-z0-9_]*)\s*%}"
        r"(.*?){%\s*endfor\s*%}",
        re.S,
    )

    def expand(source: str, scope: dict[str, Any]) -> str:
        def replace_loop(match: re.Match[str]) -> str:
            item_name, list_name, block = match.groups()
            items = lookup(scope, list_name)
            if not isinstance(items, list):
                return ""
            rendered: list[str] = []
            for item in items:
                item_scope = dict(scope)
                item_scope[item_name] = item if isinstance(item, dict) else {"value": item}
                rendered.append(expand(block, item_scope))
            return "".join(rendered)

        expanded = loop.sub(replace_loop, source)
        return render_text(expanded, scope)

    output = expand(template_html, payload)
    if re.search(r"{%", output):
        raise DocumentError("HTML_LOOP_UNSUPPORTED", "The HTML template has an unmatched template tag.")
    # Fill ${}, bracketed, labelled-blank and blank conventions through the
    # shared field renderer. Values are HTML-escaped, never injected as markup.
    output = render_universal(
        output, payload, schema=schema, escape=lambda value: html.escape(value, quote=True)
    )
    return sanitize_html_fragment(output)


def html_preview_text(data: bytes) -> str:
    text = data.decode("utf-8-sig", errors="replace")

    class _Collector(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.parts: list[str] = []
            self._skip = 0

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            tag = tag.lower()
            if tag in {"style", "script"}:
                self._skip += 1
            if tag in {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "br"}:
                self.parts.append("\n")

        def handle_endtag(self, tag: str) -> None:
            if tag.lower() in {"style", "script"} and self._skip:
                self._skip -= 1
            if tag.lower() in {"p", "div", "li", "tr", "h1", "h2", "h3", "h4"}:
                self.parts.append("\n")

        def handle_data(self, data: str) -> None:
            if not self._skip:
                self.parts.append(data)

    collector = _Collector()
    try:
        collector.feed(text)
        collector.close()
    except Exception:
        raise DocumentError("HTML_INVALID", "That HTML file could not be read.") from None
    lines = [" ".join(line.split()) for line in "".join(collector.parts).splitlines()]
    return "\n".join(line for line in lines if line)


# ---------------------------------------------------------------------------
# Rich DOCX
# ---------------------------------------------------------------------------


def _docx_alignment(align: str):
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    return {
        "left": WD_ALIGN_PARAGRAPH.LEFT,
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
        "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
    }.get(align, WD_ALIGN_PARAGRAPH.LEFT)


def _docx_rgb(value: str | None):
    from docx.shared import RGBColor

    if not value:
        return None
    text = value.lstrip("#")
    return RGBColor(int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16))


def _docx_apply_run(run: Any, *, bold=None, italic=None, underline=None, size=None, color=None, font_name=None) -> None:
    from docx.shared import Pt

    if bold is not None:
        run.bold = bool(bold)
    if italic is not None:
        run.italic = bool(italic)
    if underline is not None:
        run.underline = bool(underline)
    if size:
        run.font.size = Pt(float(size))
    rgb = _docx_rgb(color)
    if rgb is not None:
        run.font.color.rgb = rgb
    if font_name:
        run.font.name = font_name


def compile_rich_docx(payload: Any, target: Any, *, default_title: str = "") -> None:
    import docx
    from docx.enum.section import WD_ORIENT
    from docx.shared import Inches, Pt

    model = normalise_document_model(payload)
    document = docx.Document()
    section = document.sections[0]
    margins = {"top": 72.0, "right": 72.0, "bottom": 72.0, "left": 72.0, **model["margins"]}
    section.top_margin = Pt(margins["top"])
    section.bottom_margin = Pt(margins["bottom"])
    section.left_margin = Pt(margins["left"])
    section.right_margin = Pt(margins["right"])
    if model["pageSize"] == "A4":
        section.page_width = Inches(8.27)
        section.page_height = Inches(11.69)
    else:
        section.page_width = Inches(8.5)
        section.page_height = Inches(11)
    section.orientation = WD_ORIENT.PORTRAIT

    if model["header"]:
        header = section.header
        paragraph = header.paragraphs[0] if header.paragraphs else header.add_paragraph()
        paragraph.text = model["header"]
    if model["footer"]:
        footer = section.footer
        paragraph = footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
        paragraph.text = model["footer"]

    title = model["title"] or default_title
    if title:
        heading = document.add_heading(title, level=0)
        for run in heading.runs:
            _docx_apply_run(run, font_name="Calibri")
    if model["subtitle"]:
        paragraph = document.add_paragraph()
        run = paragraph.add_run(model["subtitle"])
        _docx_apply_run(run, italic=True, size=12, color="#64748b", font_name="Calibri")

    for block in model["blocks"]:
        kind = block["type"]
        if kind == "pagebreak":
            document.add_page_break()
        elif kind in {"heading", "subheading"}:
            level = block.get("level", 2) if kind == "heading" else 3
            heading = document.add_heading(block.get("text") or "", level=max(1, min(9, level)))
            heading.alignment = _docx_alignment(block.get("align") or "left")
            for run in heading.runs:
                _docx_apply_run(
                    run,
                    bold=True if block.get("bold") else None,
                    italic=True if block.get("italic") else None,
                    underline=True if block.get("underline") else None,
                    size=block.get("fontSize"),
                    color=block.get("color"),
                )
        elif kind == "paragraph":
            paragraph = document.add_paragraph()
            paragraph.alignment = _docx_alignment(block.get("align") or "left")
            if block.get("runs"):
                for run_spec in block["runs"]:
                    run = paragraph.add_run(run_spec["text"])
                    _docx_apply_run(
                        run,
                        bold=run_spec.get("bold"),
                        italic=run_spec.get("italic"),
                        underline=run_spec.get("underline"),
                        size=run_spec.get("fontSize"),
                        color=run_spec.get("color"),
                        font_name="Calibri",
                    )
            else:
                run = paragraph.add_run(block.get("text") or "")
                _docx_apply_run(
                    run,
                    bold=block.get("bold"),
                    italic=block.get("italic"),
                    underline=block.get("underline"),
                    size=block.get("fontSize"),
                    color=block.get("color"),
                    font_name="Calibri",
                )
        elif kind == "list":
            style = "List Number" if block.get("ordered") else "List Bullet"
            for item in block.get("items") or []:
                paragraph = document.add_paragraph(style=style)
                if item.get("level"):
                    paragraph.paragraph_format.left_indent = Pt(18 * int(item["level"]))
                run = paragraph.add_run(item.get("text") or "")
                _docx_apply_run(run, font_name="Calibri")
        elif kind == "table":
            headers = block.get("headers") or []
            rows = block.get("rows") or []
            cols = max([len(headers)] + [len(row) for row in rows] + [0])
            if cols <= 0:
                continue
            table = document.add_table(rows=(1 if headers else 0) + len(rows), cols=cols)
            table.style = "Table Grid"
            row_index = 0
            if headers:
                for col in range(cols):
                    cell = table.cell(0, col)
                    cell.text = str(headers[col]) if col < len(headers) else ""
                    for paragraph in cell.paragraphs:
                        for run in paragraph.runs:
                            run.bold = True
                row_index = 1
            for offset, row in enumerate(rows):
                for col in range(cols):
                    cell = table.cell(row_index + offset, col)
                    cell.text = str(row[col]) if col < len(row) else ""
        elif kind == "image":
            paragraph = document.add_paragraph()
            paragraph.alignment = _docx_alignment(block.get("align") or "center")
            run = paragraph.add_run()
            kwargs: dict[str, Any] = {}
            if block.get("width"):
                kwargs["width"] = Inches(block["width"])
            if block.get("height"):
                kwargs["height"] = Inches(block["height"])
            run.add_picture(io.BytesIO(block["data"]), **kwargs)
    document.save(str(target))


# ---------------------------------------------------------------------------
# Rich PDF
# ---------------------------------------------------------------------------

_PAGE_SIZES_PT = {"A4": (595.276, 841.89), "LETTER": (612.0, 792.0)}
_DEFAULT_MARGINS = {"top": 48.0, "right": 48.0, "bottom": 48.0, "left": 48.0}


def _css_string(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _css_content(value: str) -> str:
    """CSS content value with {page} replaced by the page counter."""
    parts = value.split("{page}")
    return " counter(page) ".join(f'"{_css_string(part)}"' for part in parts)


def _pdf_model_html(model: dict[str, Any]) -> str:
    width, height = _PAGE_SIZES_PT.get(model.get("pageSize", "A4"), _PAGE_SIZES_PT["A4"])
    margins = {**_DEFAULT_MARGINS, **(model.get("margins") or {})}
    title = model.get("title") or ""
    subtitle = model.get("subtitle") or ""
    blocks = render_rich_blocks_html(model.get("blocks") or [])
    header = model.get("header") or ""
    footer = model.get("footer") or ""
    custom_css = sanitize_css(model.get("css") or "", field="CSS") if model.get("css") else ""
    header_box = (
        f"@top-left {{ content: {_css_content(header)}; font-size: 8pt; color: #64748b; }}"
        if header
        else ""
    )
    footer_box = (
        f"@bottom-center {{ content: {_css_content(footer)}; font-size: 8pt; color: #64748b; }}"
        if footer
        else "@bottom-center { content: counter(page); font-size: 8pt; color: #94a3b8; }"
    )
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\"/><style>"
        f"@page {{ size: {width:.2f}pt {height:.2f}pt; "
        f"margin: {margins['top']:.2f}pt {margins['right']:.2f}pt "
        f"{margins['bottom']:.2f}pt {margins['left']:.2f}pt; {header_box} {footer_box} }}"
        "body{margin:0;color:#1f2937;font-family:Helvetica,Arial,sans-serif;"
        "font-size:11pt;line-height:1.45}"
        "h1{font-size:22pt;color:#0f172a;margin:0 0 6pt}"
        ".subtitle{color:#64748b;font-size:12pt;margin:0 0 14pt}"
        "h2{font-size:16pt;color:#0f172a;margin:14pt 0 6pt}"
        "h3{font-size:13pt;color:#0f172a;margin:12pt 0 5pt}"
        "h4{font-size:11.5pt;color:#0f172a;margin:10pt 0 4pt}"
        "p{margin:0 0 8pt}.align-center{text-align:center}.align-right{text-align:right}"
        ".align-justify{text-align:justify}"
        "ul,ol{margin:0 0 8pt 18pt;padding:0}li{margin:2pt 0}"
        "table{width:100%;border-collapse:collapse;margin:10pt 0}"
        "th,td{border:0.5pt solid #cbd5e1;padding:4pt 6pt;text-align:left;vertical-align:top}"
        "th{background:#f1f5f9;font-weight:700}"
        "img{max-width:100%;height:auto}"
        ".image-left{text-align:left}.image-center{text-align:center}.image-right{text-align:right}"
        ".page-break{break-after:page;page-break-after:always;height:0}"
        f"{custom_css}</style></head><body>"
        + (f"<h1>{html.escape(title)}</h1>" if title else "")
        + (f'<p class="subtitle">{html.escape(subtitle)}</p>' if subtitle else "")
        + blocks
        + "</body></html>"
    )


def _pdf_reportlab_markup(text: str) -> str:
    return html.escape(str(text or "")).replace("\n", "<br/>")


def _image_dimensions_pt(block: dict[str, Any], max_width: float) -> tuple[float, float]:
    from PIL import Image

    with Image.open(io.BytesIO(block["data"])) as image:
        px_width, px_height = image.size
    px_width = max(int(px_width), 1)
    px_height = max(int(px_height), 1)
    width = float(block.get("width") or 0) * 72.0 if block.get("width") else 0.0
    height = float(block.get("height") or 0) * 72.0 if block.get("height") else 0.0
    if width and height:
        pass
    elif width:
        height = width * px_height / px_width
    elif height:
        width = height * px_width / px_height
    else:
        # No size given: use natural pixels at 72 dpi.
        width, height = float(px_width), float(px_height)
    if width > max_width:
        scale = max_width / width
        width *= scale
        height *= scale
    return width, height


def _pdf_cell_chunks(text: str, limit: int) -> list[str]:
    value = str(text or "")
    if len(value) <= limit:
        return [value]
    chunks: list[str] = []
    remaining = value
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit + 1)
        if cut < limit // 2:
            cut = remaining.rfind(" ", 0, limit + 1)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        chunks.append(remaining)
    return chunks or [""]


def _pdf_expand_table_rows(
    rows: list[list[str]], cols: int, limit: int
) -> list[list[str]]:
    expanded: list[list[str]] = []
    for row in rows:
        cell_chunks = [
            _pdf_cell_chunks(row[i] if i < len(row) else "", limit)
            for i in range(cols)
        ]
        height = max(len(parts) for parts in cell_chunks)
        for index in range(height):
            expanded.append(
                [
                    parts[index] if index < len(parts) else ""
                    for parts in cell_chunks
                ]
            )
    return expanded


def render_rich_pdf_reportlab(model: dict[str, Any], target: Any) -> None:
    """Fallback PDF renderer that preserves the same structure as the HTML renderer."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY, TA_LEFT, TA_RIGHT
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import (
        Image as RLImage,
        PageBreak,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    page_size = _PAGE_SIZES_PT.get(model.get("pageSize", "A4"), _PAGE_SIZES_PT["A4"])
    margins = {**_DEFAULT_MARGINS, **(model.get("margins") or {})}
    content_width = page_size[0] - margins["left"] - margins["right"]
    align_map = {"left": TA_LEFT, "center": TA_CENTER, "right": TA_RIGHT, "justify": TA_JUSTIFY}

    def style(name: str, *, size: float, leading: float, color: str = "#1f2937", bold=False, align="left", space_after=6.0):
        return ParagraphStyle(
            name,
            fontName="Helvetica-Bold" if bold else "Helvetica",
            fontSize=size,
            leading=leading,
            textColor=colors.HexColor(color),
            alignment=align_map.get(align, TA_LEFT),
            spaceAfter=space_after,
        )

    title_style = style("Title", size=22, leading=27, color="#0f172a", bold=True, space_after=6)
    subtitle_style = style("Subtitle", size=12, leading=16, color="#64748b", space_after=14)
    heading_styles = {
        1: style("Heading1", size=16, leading=20, color="#0f172a", bold=True, space_after=6),
        2: style("Heading2", size=13, leading=17, color="#0f172a", bold=True, space_after=5),
        3: style("Heading3", size=11.5, leading=15, color="#0f172a", bold=True, space_after=4),
    }
    body_style = style("Body", size=10.5, leading=14.5, space_after=7)

    def paragraph_markup(block: dict[str, Any]) -> str:
        def one(run: dict[str, Any]) -> str:
            text = _pdf_reportlab_markup(run.get("text") or "")
            if run.get("underline"):
                text = f"<u>{text}</u>"
            if run.get("italic"):
                text = f"<i>{text}</i>"
            if run.get("bold"):
                text = f"<b>{text}</b>"
            attrs = []
            if run.get("fontSize"):
                attrs.append(f'size="{float(run["fontSize"]):g}"')
            if run.get("color"):
                attrs.append(f'color="{run["color"]}"')
            if attrs:
                text = f"<font {' '.join(attrs)}>{text}</font>"
            return text

        if block.get("runs"):
            return "".join(one(run) for run in block["runs"])
        single = {
            "text": block.get("text") or "",
            "bold": block.get("bold"),
            "italic": block.get("italic"),
            "underline": block.get("underline"),
            "fontSize": block.get("fontSize"),
            "color": block.get("color"),
        }
        return one(single) or "&nbsp;"

    story: list[Any] = []
    if model.get("title"):
        story.append(Paragraph(_pdf_reportlab_markup(model["title"]), title_style))
    if model.get("subtitle"):
        story.append(Paragraph(_pdf_reportlab_markup(model["subtitle"]), subtitle_style))

    for block in model["blocks"]:
        kind = block["type"]
        if kind == "pagebreak":
            story.append(PageBreak())
        elif kind in {"heading", "subheading"}:
            level = block.get("level", 2) if kind == "heading" else 2
            style_obj = ParagraphStyle(
                f"HeadingDynamic{level}",
                parent=heading_styles.get(level, heading_styles[2]),
                alignment=align_map.get(block.get("align") or "left", TA_LEFT),
            )
            if block.get("fontSize"):
                style_obj.fontSize = float(block["fontSize"])
                style_obj.leading = float(block["fontSize"]) * 1.25
            if block.get("color"):
                style_obj.textColor = colors.HexColor(block["color"])
            story.append(Paragraph(paragraph_markup(block), style_obj))
        elif kind == "paragraph":
            style_obj = ParagraphStyle(
                "BodyDynamic",
                parent=body_style,
                alignment=align_map.get(block.get("align") or "left", TA_LEFT),
            )
            if block.get("fontSize"):
                style_obj.fontSize = float(block["fontSize"])
                style_obj.leading = float(block["fontSize"]) * 1.35
            if block.get("color"):
                style_obj.textColor = colors.HexColor(block["color"])
            story.append(Paragraph(paragraph_markup(block), style_obj))
        elif kind == "list":
            for index, item in enumerate(block.get("items") or [], start=1):
                bullet = f"{index}." if block.get("ordered") else "•"
                level = int(item.get("level") or 0)
                style_obj = ParagraphStyle(
                    "ListItem",
                    parent=body_style,
                    leftIndent=14 + level * 16,
                    bulletIndent=level * 16,
                )
                story.append(
                    Paragraph(_pdf_reportlab_markup(item.get("text") or ""), style_obj, bulletText=bullet)
                )
        elif kind == "table":
            headers = block.get("headers") or []
            rows = block.get("rows") or []
            cols = max([len(headers)] + [len(row) for row in rows] + [0])
            if cols <= 0:
                continue
            # A table row cannot split across pages. Split long cell text into
            # continuation rows so no row is taller than the page frame.
            chars_per_line = max(8, int((content_width / cols) / 5.0))
            cell_limit = max(80, chars_per_line * 30)
            cell_style = ParagraphStyle("Cell", parent=body_style, spaceAfter=0, fontSize=9, leading=12)
            header_style = ParagraphStyle(
                "CellHeader", parent=cell_style, fontName="Helvetica-Bold", textColor=colors.HexColor("#0f172a")
            )
            header_rows = (
                _pdf_expand_table_rows([list(headers[:cols])], cols, cell_limit)
                if headers
                else []
            )
            data: list[list[Any]] = [
                [
                    Paragraph(_pdf_reportlab_markup(row[i]), header_style)
                    for i in range(cols)
                ]
                for row in header_rows
            ]
            header_count = len(data)
            for row in _pdf_expand_table_rows(rows, cols, cell_limit):
                data.append(
                    [
                        Paragraph(_pdf_reportlab_markup(row[i]), cell_style)
                        for i in range(cols)
                    ]
                )
            table = Table(
                data,
                colWidths=[content_width / cols] * cols,
                repeatRows=header_count,
            )
            commands = [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
            if header_count:
                commands.append(
                    ("BACKGROUND", (0, 0), (-1, header_count - 1), colors.HexColor("#f1f5f9"))
                )
            table.setStyle(TableStyle(commands))
            story.append(table)
            story.append(Spacer(1, 6))
        elif kind == "image":
            width, height = _image_dimensions_pt(block, content_width)
            image = RLImage(io.BytesIO(block["data"]), width=width, height=height)
            image.hAlign = {"left": "LEFT", "center": "CENTER", "right": "RIGHT"}.get(
                block.get("align") or "center", "CENTER"
            )
            story.append(image)
            story.append(Spacer(1, 6))
        else:  # pragma: no cover - normalisation rejects unknown blocks
            raise DocumentError(
                "PDF_FALLBACK_UNSUPPORTED",
                f"The PDF fallback renderer cannot preserve block type '{kind}'.",
            )

    if not story:
        story.append(Paragraph("Generated document", body_style))

    header_text = model.get("header") or ""
    footer_text = model.get("footer") or ""

    def draw_page(canvas: Any, doc: Any) -> None:
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#64748b"))
        if header_text:
            canvas.drawString(margins["left"], page_size[1] - max(24.0, margins["top"] - 18), header_text)
        if footer_text:
            text = footer_text.replace("{page}", str(canvas.getPageNumber()))
            canvas.drawCentredString(page_size[0] / 2, max(18.0, margins["bottom"] - 24), text)
        else:
            canvas.drawCentredString(
                page_size[0] / 2, max(18.0, margins["bottom"] - 24), str(canvas.getPageNumber())
            )
        canvas.restoreState()

    document = SimpleDocTemplate(
        str(target),
        pagesize=page_size,
        leftMargin=margins["left"],
        rightMargin=margins["right"],
        topMargin=margins["top"],
        bottomMargin=margins["bottom"],
    )
    document.build(story, onFirstPage=draw_page, onLaterPages=draw_page)


def compile_rich_pdf(payload: Any, target: Any, *, weasyprint_html: Any = None) -> None:
    """Compile a rich PDF. Primary renderer uses WeasyPrint; fallback preserves structure."""
    model = normalise_document_model(payload)
    markup = _pdf_model_html(model)
    if weasyprint_html is not None:
        html_class = weasyprint_html
    else:
        try:
            from weasyprint import HTML as html_class
        except Exception:
            html_class = None
    if html_class is not None:
        try:
            html_class(string=markup).write_pdf(str(target))
            return
        except Exception:
            pass
    render_rich_pdf_reportlab(model, target)


# PDF template layout fallback -------------------------------------------------


def _layout_block_flowables(
    blocks: list[dict[str, Any]],
    *,
    content_width: float,
    styles: dict[str, Any],
    colors: Any,
) -> list[Any]:
    from reportlab.platypus import (
        Image as RLImage,
        PageBreak,
        Paragraph,
        Spacer,
        Table,
        TableStyle,
    )

    story: list[Any] = []
    for block in blocks:
        kind = block.get("type")
        if kind == "pagebreak":
            story.append(PageBreak())
        elif kind == "heading":
            style_obj = styles.get(f"h{int(block.get('level') or 2)}", styles["h2"])
            story.append(
                Paragraph(html.escape(str(block.get("text") or "")).replace("\n", "<br/>"), style_obj)
            )
        elif kind == "paragraph":
            align = str(block.get("align") or "left")
            style_obj = styles.get(f"p-{align}", styles["p"])
            text = html.escape(str(block.get("text") or "")).replace("\n", "<br/>")
            if block.get("bold"):
                text = f"<b>{text}</b>"
            story.append(Paragraph(text or "&nbsp;", style_obj))
        elif kind == "table":
            rows = block.get("rows") or []
            headers = block.get("headers") or []
            all_rows = ([headers] if headers else []) + rows
            if not all_rows:
                continue
            cols = max(len(row) for row in all_rows)
            if cols <= 0:
                continue
            widths = block.get("colWidths")
            if isinstance(widths, list) and len(widths) == cols and all(
                isinstance(item, (int, float)) and item > 0 for item in widths
            ):
                total = float(sum(widths))
                col_widths = [content_width * float(item) / total for item in widths]
            else:
                col_widths = [content_width / cols] * cols
            cell_style = ParagraphStyleNoSpace(styles["p"])
            data = [
                [
                    Paragraph(
                        html.escape(str(row[i]) if i < len(row) else "").replace("\n", "<br/>"),
                        cell_style,
                    )
                    for i in range(cols)
                ]
                for row in all_rows
            ]
            table = Table(data, colWidths=col_widths, repeatRows=1 if headers else 0)
            commands = [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]
            if headers:
                commands.append(("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f1f5f9")))
            table.setStyle(TableStyle(commands))
            story.append(table)
            story.append(Spacer(1, 5))
        elif kind == "image":
            raw = block.get("data")
            if isinstance(raw, str) and raw:
                try:
                    raw = base64.b64decode(raw)
                except Exception:
                    raw = None
            if not isinstance(raw, (bytes, bytearray)) or not raw:
                raise DocumentError(
                    "PDF_FALLBACK_UNSUPPORTED",
                    "The PDF fallback renderer could not read an embedded template image.",
                )
            try:
                width, height = _image_dimensions_pt(
                    {
                        "data": bytes(raw),
                        "width": block.get("width"),
                        "height": block.get("height"),
                    },
                    content_width,
                )
                image = RLImage(io.BytesIO(bytes(raw)), width=width, height=height)
                image.hAlign = "CENTER"
                story.append(image)
                story.append(Spacer(1, 5))
            except Exception:
                raise DocumentError(
                    "PDF_FALLBACK_UNSUPPORTED",
                    "The PDF fallback renderer could not place an embedded template image.",
                ) from None
        elif kind == "columns":
            columns = block.get("columns") or []
            if not columns:
                continue
            cells = [
                _layout_block_flowables(
                    column,
                    content_width=(content_width / len(columns)) - 8,
                    styles=styles,
                    colors=colors,
                )
                for column in columns
            ]
            table = Table([cells], colWidths=[content_width / len(columns)] * len(columns))
            table.setStyle(
                TableStyle(
                    [
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("LEFTPADDING", (0, 0), (-1, -1), 0),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                        ("TOPPADDING", (0, 0), (-1, -1), 0),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                    ]
                )
            )
            story.append(table)
            story.append(Spacer(1, 5))
        else:
            raise DocumentError(
                "PDF_FALLBACK_UNSUPPORTED",
                f"The PDF fallback renderer cannot preserve template element '{kind}'.",
            )
    return story


def ParagraphStyleNoSpace(parent: Any) -> Any:
    from reportlab.lib.styles import ParagraphStyle

    return ParagraphStyle("TableCell", parent=parent, spaceAfter=0, fontSize=9, leading=12)


def render_pdf_layout_reportlab(schema: dict[str, Any], payload: dict[str, Any], target: Any) -> None:
    """Fallback renderer for a PDF template: keeps headings, labels, tables and images."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY, TA_LEFT, TA_RIGHT
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate

    pages = schema.get("layout_pages") or []
    if not pages:
        raise DocumentError(
            "PDF_FALLBACK_UNSUPPORTED",
            "The PDF template has no structural layout for the fallback renderer.",
        )
    if schema.get("fallback_unsupported"):
        reasons = ", ".join(str(item) for item in schema.get("fallback_unsupported"))
        raise DocumentError(
            "PDF_FALLBACK_UNSUPPORTED",
            "This PDF template contains elements the fallback renderer cannot preserve: "
            f"{reasons}.",
        )
    first = pages[0]
    page_size = (
        float(first.get("width") or 595.276),
        float(first.get("height") or 841.89),
    )
    margin = 48.0
    content_width = max(72.0, page_size[0] - margin * 2)
    align_map = {"left": TA_LEFT, "center": TA_CENTER, "right": TA_RIGHT, "justify": TA_JUSTIFY}

    def make(name: str, *, size: float, leading: float, bold=False, align="left", color="#1f2937", after=5.0):
        return ParagraphStyle(
            name,
            fontName="Helvetica-Bold" if bold else "Helvetica",
            fontSize=size,
            leading=leading,
            alignment=align_map.get(align, TA_LEFT),
            textColor=colors.HexColor(color),
            spaceAfter=after,
        )

    styles = {
        "h1": make("LayoutH1", size=17, leading=21, bold=True, color="#0f172a", after=8),
        "h2": make("LayoutH2", size=14, leading=18, bold=True, color="#0f172a", after=6),
        "h3": make("LayoutH3", size=12, leading=16, bold=True, color="#0f172a", after=5),
        "p": make("LayoutP", size=10.5, leading=14.5, after=5),
        "p-center": make("LayoutPCenter", size=10.5, leading=14.5, align="center", after=5),
        "p-right": make("LayoutPRight", size=10.5, leading=14.5, align="right", after=5),
        "p-justify": make("LayoutPJustify", size=10.5, leading=14.5, align="justify", after=5),
    }

    story: list[Any] = []
    for page_index, page in enumerate(pages):
        if page_index:
            story.append(PageBreak())
        blocks = _render_layout_payload(page.get("blocks") or [], payload)
        story.extend(
            _layout_block_flowables(
                blocks,
                content_width=content_width,
                styles=styles,
                colors=colors,
            )
        )
    if not story:
        story.append(Paragraph("Generated document", styles["p"]))
    document = SimpleDocTemplate(
        str(target),
        pagesize=page_size,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=margin,
    )
    document.build(story)


def _render_placeholder_text(text: str, payload: dict[str, Any]) -> str:
    from .template_fields import render_text as render_universal

    placeholder = re.compile(r"{{\s*([^{}]+?)\s*}}")

    def lookup(key: str) -> Any:
        current: Any = payload
        for part in key.replace("[]", "").split("."):
            if not part:
                continue
            if isinstance(current, dict) and part in current:
                current = current[part]
            else:
                return ""
        return current

    def replace(match: re.Match[str]) -> str:
        value = lookup(match.group(1).strip())
        if value is None:
            return ""
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    return render_universal(placeholder.sub(replace, text), payload)


def _render_layout_payload(blocks: list[dict[str, Any]], payload: dict[str, Any]) -> list[dict[str, Any]]:
    rendered: list[dict[str, Any]] = []
    for block in blocks:
        kind = block.get("type")
        if kind == "columns":
            rendered.append(
                {
                    "type": "columns",
                    "columns": [
                        _render_layout_payload(column, payload)
                        for column in block.get("columns") or []
                    ],
                }
            )
        elif kind in {"heading", "paragraph"}:
            rendered.append({**block, "text": _render_placeholder_text(str(block.get("text") or ""), payload)})
        elif kind == "table":
            rendered.append(
                {
                    **block,
                    "headers": [
                        _render_placeholder_text(str(cell), payload)
                        for cell in block.get("headers") or []
                    ],
                    "rows": [
                        [_render_placeholder_text(str(cell), payload) for cell in row]
                        for row in block.get("rows") or []
                    ],
                }
            )
        else:
            rendered.append(block)
    return rendered


# ---------------------------------------------------------------------------
# Multi-sheet XLSX
# ---------------------------------------------------------------------------

_BAD_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")


def _excel_date(value: Any, where: str) -> date | datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        raise DocumentError("XLSX_INVALID_DATA", f"{where} must be an ISO date string.")
    text = value.strip()
    try:
        if "T" in text or " " in text:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
            return parsed
        return date.fromisoformat(text)
    except ValueError:
        raise DocumentError("XLSX_INVALID_DATA", f"{where} is not a valid ISO date.") from None


def _excel_cell(value: Any, column: dict[str, Any], where: str) -> Any:
    if isinstance(value, dict) and "value" in value and "type" in value:
        explicit = str(value.get("type") or "").strip().lower()
        return _excel_cell(value.get("value"), {"type": explicit}, where)
    col_type = str(column.get("type") or "").strip().lower()
    if col_type in {"", "string", "text", "auto"}:
        if value is None:
            return None
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float, str, date, datetime, time)):
            return value
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)
    if value is None or value == "":
        return None
    if col_type in {"number", "numeric", "float", "integer", "int"}:
        if isinstance(value, bool):
            raise DocumentError("XLSX_INVALID_DATA", f"{where} must be a number.")
        if isinstance(value, (int, float, Decimal)):
            number = float(value) if isinstance(value, (float, Decimal)) else int(value)
            if isinstance(number, float) and not math.isfinite(number):
                raise DocumentError("XLSX_INVALID_DATA", f"{where} must be a finite number.")
            if col_type in {"integer", "int"} and isinstance(number, float) and not number.is_integer():
                raise DocumentError("XLSX_INVALID_DATA", f"{where} must be an integer.")
            return number
        if isinstance(value, str):
            text = value.strip()
            if col_type in {"integer", "int"}:
                try:
                    return int(text)
                except ValueError:
                    raise DocumentError("XLSX_INVALID_DATA", f"{where} must be an integer.") from None
            try:
                number = float(text)
            except ValueError:
                raise DocumentError("XLSX_INVALID_DATA", f"{where} must be a number.") from None
            if not math.isfinite(number):
                raise DocumentError("XLSX_INVALID_DATA", f"{where} must be a finite number.")
            return int(number) if number.is_integer() and "." not in text else number
        raise DocumentError("XLSX_INVALID_DATA", f"{where} must be a number.")
    if col_type in {"boolean", "bool"}:
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
            return value.strip().lower() == "true"
        raise DocumentError("XLSX_INVALID_DATA", f"{where} must be true or false.")
    if col_type in {"date", "datetime"}:
        return _excel_date(value, where)
    raise DocumentError("XLSX_INVALID_DATA", f"The column type '{col_type}' is not supported.")


_XLSX_CELL_REF = re.compile(r"^[A-Za-z]{1,3}[1-9][0-9]*$")


def _normalise_xlsx_image(
    raw: Any, *, sheet_name: str, index: int
) -> dict[str, Any]:
    context = f"Worksheet '{sheet_name}' image {index + 1}"
    if not isinstance(raw, dict):
        raise DocumentError("XLSX_INVALID", f"{context} must be an object.")
    cell = raw.get("cell", raw.get("anchor"))
    if cell is None and isinstance(raw.get("row"), int) and isinstance(raw.get("column"), int):
        from openpyxl.utils import get_column_letter

        if raw["row"] > 0 and raw["column"] > 0:
            cell = f"{get_column_letter(raw['column'])}{raw['row']}"
    if not isinstance(cell, str) or not _XLSX_CELL_REF.fullmatch(cell.strip()):
        raise DocumentError(
            "XLSX_INVALID", f"{context} needs a valid cell reference such as A3."
        )
    cell = cell.strip().upper()
    block = {
        key: value
        for key, value in raw.items()
        if key not in {"cell", "anchor", "width", "height", "widthPx", "heightPx"}
    }
    parsed = parse_image(block, context=context)

    def _pixels(name: str, *, allow_inches: bool = False) -> int | None:
        value = raw.get(name)
        if value is None or value == "":
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise DocumentError(
                "XLSX_INVALID", f"{context} {name} must be a number."
            )
        number = float(value)
        if not math.isfinite(number) or number <= 0:
            raise DocumentError(
                "XLSX_INVALID", f"{context} {name} must be a positive number."
            )
        # `widthPx`/`heightPx` are pixels. `width`/`height` follow the image
        # helper's inch convention when small, and pixels when already large.
        if allow_inches and number <= 20:
            number *= 96
        if number < MIN_XLSX_IMAGE_PX or number > MAX_XLSX_IMAGE_PX:
            raise DocumentError(
                "XLSX_INVALID",
                f"{context} {name} must be between {MIN_XLSX_IMAGE_PX} and "
                f"{MAX_XLSX_IMAGE_PX} pixels.",
            )
        return int(round(number))

    width = (
        _pixels("widthPx")
        if raw.get("widthPx") is not None
        else _pixels("width", allow_inches=True)
    )
    height = (
        _pixels("heightPx")
        if raw.get("heightPx") is not None
        else _pixels("height", allow_inches=True)
    )
    return {
        "cell": cell,
        "data": parsed["data"],
        "mime": parsed["mime"],
        "width": width,
        "height": height,
        "alt": parsed["alt"],
    }


def _normalise_sheets(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        raise DocumentError("DOCUMENT_PAYLOAD_INVALID", "The spreadsheet payload must be a JSON object.")
    raw_sheets: list[Any]
    legacy = "sheets" not in payload or payload.get("sheets") is None
    if legacy:
        raw_sheets = [
            {
                "name": "Document",
                "title": payload.get("title") or "Case data",
                "headers": payload.get("headers") or [],
                "rows": payload.get("rows") or [],
                "columns": payload.get("columns"),
                "images": payload.get("images") or [],
            }
        ]
    else:
        raw_sheets = payload.get("sheets")
        if not isinstance(raw_sheets, list):
            raise DocumentError("XLSX_INVALID", "The sheets value must be a list.")
        if not raw_sheets:
            raise DocumentError("XLSX_INVALID", "A workbook needs at least one worksheet.")
    if len(raw_sheets) > MAX_SHEETS:
        raise DocumentError("XLSX_INVALID", f"A workbook can have at most {MAX_SHEETS} worksheets.")
    sheets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_sheets):
        if not isinstance(raw, dict):
            raise DocumentError("XLSX_INVALID", f"Worksheet {index + 1} must be an object.")
        name = raw.get("name", raw.get("sheetName"))
        if not legacy:
            if not isinstance(name, str) or not name.strip():
                raise DocumentError("XLSX_SHEET_NAME_INVALID", f"Worksheet {index + 1} needs a name.")
            name = name.strip()
            if len(name) > 31:
                raise DocumentError(
                    "XLSX_SHEET_NAME_INVALID", f"Worksheet name '{name}' is longer than 31 characters."
                )
            if _BAD_SHEET_CHARS.search(name) or name.startswith("'") or name.endswith("'"):
                raise DocumentError(
                    "XLSX_SHEET_NAME_INVALID",
                    f"Worksheet name '{name}' contains characters Excel does not allow.",
                )
            if name.lower() in seen:
                raise DocumentError(
                    "XLSX_SHEET_NAME_DUPLICATE", f"Worksheet name '{name}' is used more than once."
                )
            seen.add(name.lower())
        else:
            name = "Document"
        if "headers" in raw:
            headers = raw.get("headers")
        else:
            raw_columns = raw.get("columns")
            headers = (
                list(raw_columns)
                if isinstance(raw_columns, list) and all(isinstance(item, str) for item in raw_columns)
                else []
            )
        if not isinstance(headers, list):
            raise DocumentError("XLSX_INVALID", f"Worksheet '{name}' headers must be a list.")
        clean_headers = ["" if item is None else str(item) for item in headers]
        columns = raw.get("columns", raw.get("columnTypes"))
        clean_columns: list[dict[str, Any]] = []
        if columns is not None:
            if not isinstance(columns, list):
                raise DocumentError("XLSX_INVALID", f"Worksheet '{name}' columns must be a list.")
            for col_index, column in enumerate(columns):
                if isinstance(column, str):
                    clean_columns.append({"type": "string"})
                    if len(clean_headers) <= col_index:
                        clean_headers.append(column)
                elif isinstance(column, dict):
                    header = column.get("header", column.get("name"))
                    if header is not None and len(clean_headers) <= col_index:
                        clean_headers.append(str(header))
                    number_format = column.get("format") or column.get("numberFormat")
                    clean_columns.append(
                        {
                            "type": str(column.get("type") or "string"),
                            "format": str(number_format) if number_format else None,
                        }
                    )
                else:
                    raise DocumentError(
                        "XLSX_INVALID", f"Worksheet '{name}' column {col_index + 1} is invalid."
                    )
        while len(clean_columns) < len(clean_headers):
            clean_columns.append({"type": "string", "format": None})
        rows = raw.get("rows")
        if rows is None:
            rows = []
        if not isinstance(rows, list):
            raise DocumentError("XLSX_INVALID", f"Worksheet '{name}' rows must be a list.")
        if len(rows) > MAX_SHEET_ROWS:
            raise DocumentError(
                "XLSX_INVALID",
                f"Worksheet '{name}' has more than {MAX_SHEET_ROWS} rows.",
            )
        clean_rows: list[list[Any]] = []
        for row_index, row in enumerate(rows):
            if not isinstance(row, list):
                raise DocumentError(
                    "XLSX_INVALID",
                    f"Worksheet '{name}' row {row_index + 1} must be a list of cells.",
                )
            clean_row = []
            for col_index, value in enumerate(row):
                column = clean_columns[col_index] if col_index < len(clean_columns) else {"type": "string"}
                clean_row.append(
                    _excel_cell(value, column, f"Worksheet '{name}' cell {row_index + 1}:{col_index + 1}")
                )
            clean_rows.append(clean_row)
        title = raw.get("title")
        if title is not None and not isinstance(title, str):
            raise DocumentError("XLSX_INVALID", f"Worksheet '{name}' title must be text.")
        raw_images = raw.get("images")
        if raw_images is None:
            raw_images = []
        if not isinstance(raw_images, list):
            raise DocumentError(
                "XLSX_INVALID", f"Worksheet '{name}' images must be a list."
            )
        if len(raw_images) > MAX_SHEET_IMAGES:
            raise DocumentError(
                "XLSX_INVALID",
                f"Worksheet '{name}' has more than {MAX_SHEET_IMAGES} images.",
            )
        clean_images = [
            _normalise_xlsx_image(image, sheet_name=name, index=image_index)
            for image_index, image in enumerate(raw_images)
        ]
        sheets.append(
            {
                "name": name,
                "title": title,
                "headers": clean_headers,
                "columns": clean_columns,
                "rows": clean_rows,
                "images": clean_images,
            }
        )
    return sheets


def write_xlsx_cell(cell: Any, value: Any) -> None:
    """Write one cell; untrusted strings that start with '=' stay literal text."""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    cell.value = value
    if isinstance(value, str) and value.startswith("="):
        cell.data_type = "s"


def _xlsx_image_bytes(image: dict[str, Any]) -> bytes:
    """Return PNG/JPEG bytes Excel can embed; convert GIF/WebP to PNG."""
    data = bytes(image["data"])
    if image.get("mime") in {"image/png", "image/jpeg"}:
        return data
    from PIL import Image as PILImage

    with PILImage.open(io.BytesIO(data)) as source:
        source.seek(0)
        if source.mode not in {"RGB", "RGBA"}:
            source = source.convert("RGBA" if "A" in source.getbands() else "RGB")
        buffer = io.BytesIO()
        source.save(buffer, format="PNG")
        return buffer.getvalue()


def compile_custom_xlsx(payload: Any, target: Any, *, default_title: str = "Case data") -> None:
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import column_index_from_string, get_column_letter

    workbook_sheets = _normalise_sheets(payload)
    if isinstance(payload, dict) and isinstance(payload.get("imageRequest"), dict):
        if not any(sheet.get("images") for sheet in workbook_sheets):
            raise DocumentError(
                "DOCUMENT_IMAGE_SOURCE_REQUIRED",
                "The requested images must be retrieved before the workbook can be generated.",
            )
    workbook = Workbook()
    workbook.remove(workbook.active)
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1F4E79", end_color="1F4E79", fill_type="solid")
    title_font = Font(name="Calibri", size=14, bold=True, color="1F4E79")
    data_font = Font(name="Calibri", size=10)
    thin = Border(
        left=Side(style="thin", color="D9D9D9"),
        right=Side(style="thin", color="D9D9D9"),
        top=Side(style="thin", color="D9D9D9"),
        bottom=Side(style="thin", color="D9D9D9"),
    )
    for sheet_data in workbook_sheets:
        sheet = workbook.create_sheet(title=sheet_data["name"])
        headers = sheet_data["headers"]
        columns = sheet_data["columns"]
        title = sheet_data.get("title") or (default_title if len(workbook_sheets) == 1 else "")
        row_index = 1
        if title:
            title_cell = sheet.cell(row=row_index, column=1)
            write_xlsx_cell(title_cell, str(title))
            title_cell.font = title_font
            sheet.row_dimensions[row_index].height = 24
            row_index += 1
        header_row = row_index if headers else 0
        if headers:
            for col_index, header in enumerate(headers, start=1):
                cell = sheet.cell(row=row_index, column=col_index)
                write_xlsx_cell(cell, header)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.border = thin
            sheet.row_dimensions[row_index].height = 19
            row_index += 1
        for row in sheet_data["rows"]:
            for col_index, value in enumerate(row, start=1):
                cell = sheet.cell(row=row_index, column=col_index)
                write_xlsx_cell(cell, value)
                cell.font = data_font
                cell.border = thin
                column = columns[col_index - 1] if col_index - 1 < len(columns) else {}
                if column.get("format"):
                    cell.number_format = column["format"]
                elif isinstance(value, (date, datetime)):
                    cell.number_format = "yyyy-mm-dd"
                if isinstance(value, bool):
                    cell.alignment = Alignment(horizontal="center")
                elif isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
                    cell.alignment = Alignment(horizontal="right")
                else:
                    cell.alignment = Alignment(horizontal="left")
            row_index += 1
        if header_row:
            sheet.freeze_panes = f"A{header_row + 1}"
        if header_row:
            sheet.auto_filter.ref = (
                f"A{header_row}:{get_column_letter(max(len(headers), max((len(r) for r in sheet_data['rows']), default=1)))}"
                f"{max(header_row, row_index - 1)}"
            )
        for col_index in range(1, max(len(headers), max((len(r) for r in sheet_data["rows"]), default=1)) + 1):
            max_len = 10
            for row_cells in sheet.iter_rows(min_col=col_index, max_col=col_index):
                for cell in row_cells:
                    max_len = max(max_len, len(str(cell.value or "")))
            sheet.column_dimensions[get_column_letter(col_index)].width = min(max(max_len + 4, 12), 60)
        for image in sheet_data.get("images") or []:
            drawing = XLImage(io.BytesIO(_xlsx_image_bytes(image)))
            width = image.get("width")
            height = image.get("height")
            natural_width = int(drawing.width or 0) or 1
            natural_height = int(drawing.height or 0) or 1
            if width and height:
                target_width, target_height = int(width), int(height)
            elif width:
                target_width = int(width)
                target_height = max(1, round(target_width * natural_height / natural_width))
            elif height:
                target_height = int(height)
                target_width = max(1, round(target_height * natural_width / natural_height))
            else:
                scale = min(1.0, 160 / max(natural_width, natural_height))
                target_width = max(1, round(natural_width * scale))
                target_height = max(1, round(natural_height * scale))
            drawing.width = target_width
            drawing.height = target_height
            sheet.add_image(drawing, image["cell"])
            match = re.fullmatch(r"([A-Z]+)([0-9]+)", image["cell"])
            if match:
                col_letters, row_text = match.groups()
                row_number = int(row_text)
                col_number = column_index_from_string(col_letters)
                cell = sheet.cell(row=row_number, column=col_number)
                cell.alignment = Alignment(horizontal="center", vertical="center")
                needed_height = target_height * 0.75 + 12
                current_height = sheet.row_dimensions[row_number].height or 15
                sheet.row_dimensions[row_number].height = max(
                    float(current_height), float(needed_height)
                )
                needed_width = target_width / 7 + 4
                current_width = sheet.column_dimensions[col_letters].width or 8.43
                sheet.column_dimensions[col_letters].width = max(
                    float(current_width), float(needed_width)
                )
    workbook.save(str(target))


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


def normalise_csv(payload: Any) -> tuple[list[str], list[list[Any]]]:
    if not isinstance(payload, dict):
        raise DocumentError("DOCUMENT_PAYLOAD_INVALID", "The CSV payload must be a JSON object.")
    headers = payload.get("headers")
    rows = payload.get("rows")
    if headers is None and rows is None and isinstance(payload.get("sheets"), list):
        sheets = payload["sheets"]
        if sheets and isinstance(sheets[0], dict):
            headers = sheets[0].get("headers")
            rows = sheets[0].get("rows")
    if not isinstance(headers, list) or not headers:
        raise DocumentError("CSV_INVALID", "A CSV document needs a non-empty headers list.")
    if not isinstance(rows, list):
        raise DocumentError("CSV_INVALID", "A CSV document needs a rows list.")
    clean_headers = ["" if item is None else str(item) for item in headers]
    clean_rows: list[list[Any]] = []
    for row_index, row in enumerate(rows):
        if not isinstance(row, list):
            raise DocumentError("CSV_INVALID", f"CSV row {row_index + 1} must be a list.")
        clean_rows.append(list(row))
    return clean_headers, clean_rows


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        # Spreadsheet programs treat these prefixes as formulas or control
        # characters. A leading apostrophe keeps the cell as plain text.
        return "'" + value
    return str(value)


def compile_custom_csv(payload: Any, target: Any) -> None:
    headers, rows = normalise_csv(payload)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
        writer.writerow([_csv_cell(header) for header in headers])
        for row in rows:
            values = [_csv_cell(cell) for cell in row[: len(headers)]]
            if len(values) < len(headers):
                values.extend([""] * (len(headers) - len(values)))
            writer.writerow(values)


# ---------------------------------------------------------------------------
# PPTX
# ---------------------------------------------------------------------------


def _pptx_alignment(value: Any):
    from pptx.enum.text import PP_ALIGN

    return {
        "left": PP_ALIGN.LEFT,
        "center": PP_ALIGN.CENTER,
        "right": PP_ALIGN.RIGHT,
        "justify": PP_ALIGN.JUSTIFY,
    }.get(str(value or "left").lower(), PP_ALIGN.LEFT)


def _pptx_set_bullet(paragraph: Any, *, ordered: bool, level: int = 0) -> None:
    from pptx.oxml.ns import qn

    paragraph.level = max(0, min(8, level))
    pPr = paragraph._p.get_or_add_pPr()
    if ordered:
        element = pPr.makeelement(qn("a:buAutoNum"), {"type": "arabicPeriod"})
        pPr.append(element)
    elif not ordered:
        element = pPr.makeelement(qn("a:buChar"), {"char": "•"})
        pPr.append(element)


def _normalise_pptx(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise DocumentError("DOCUMENT_PAYLOAD_INVALID", "The presentation payload must be a JSON object.")
    slides = payload.get("slides")
    if slides is None:
        raise DocumentError("PPTX_INVALID", "A presentation needs a slides list.")
    if not isinstance(slides, list):
        raise DocumentError("PPTX_INVALID", "The slides value must be a list.")
    if not slides:
        title = payload.get("title")
        if isinstance(title, str) and title.strip():
            slides = [{"title": title, "items": []}]
        else:
            raise DocumentError("PPTX_INVALID", "A presentation needs at least one slide.")
    if len(slides) > MAX_PPTX_SLIDES:
        raise DocumentError("PPTX_INVALID", f"A presentation can have at most {MAX_PPTX_SLIDES} slides.")
    clean_slides: list[dict[str, Any]] = []
    for index, slide in enumerate(slides):
        if not isinstance(slide, dict):
            raise DocumentError("PPTX_INVALID", f"Slide {index + 1} must be an object.")
        title = slide.get("title")
        if title is not None and not isinstance(title, str):
            raise DocumentError("PPTX_INVALID", f"Slide {index + 1} title must be text.")
        subtitle = slide.get("subtitle")
        if subtitle is not None and not isinstance(subtitle, str):
            raise DocumentError("PPTX_INVALID", f"Slide {index + 1} subtitle must be text.")
        raw_items = slide.get("items", slide.get("bullets"))
        items: list[dict[str, Any]] = []
        if raw_items is not None:
            if not isinstance(raw_items, list):
                raise DocumentError("PPTX_INVALID", f"Slide {index + 1} items must be a list.")
            for item_index, item in enumerate(raw_items):
                if isinstance(item, str):
                    items.append({"text": item, "level": 0, "bold": False, "italic": False, "underline": False, "fontSize": None, "color": None})
                elif isinstance(item, dict):
                    if "text" not in item:
                        raise DocumentError(
                            "PPTX_INVALID", f"Slide {index + 1} item {item_index + 1} needs text."
                        )
                    level = item.get("level", 0)
                    if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= 5:
                        raise DocumentError("PPTX_INVALID", f"Slide {index + 1} item level must be 0 to 5.")
                    items.append(
                        {
                            "text": _string(item.get("text"), f"slide {index + 1} item text"),
                            "level": level,
                            "bold": _flag(item.get("bold")),
                            "italic": _flag(item.get("italic")),
                            "underline": _flag(item.get("underline")),
                            "fontSize": _number(item.get("fontSize"), "item fontSize", minimum=8, maximum=96),
                            "color": _hex_colour(item.get("color"), "item color"),
                        }
                    )
                else:
                    raise DocumentError(
                        "PPTX_INVALID", f"Slide {index + 1} item {item_index + 1} must be text or an object."
                    )
        blocks: list[dict[str, Any]] = []
        content = slide.get("content", slide.get("blocks"))
        if content is not None:
            if isinstance(content, str):
                content = [part.strip() for part in re.split(r"\n\s*\n", content) if part.strip()]
            if not isinstance(content, list):
                raise DocumentError("PPTX_INVALID", f"Slide {index + 1} content must be text or a list.")
            for block_index, block in enumerate(content):
                parsed = _normalise_block(block, block_index)
                if parsed["type"] in {"pagebreak"}:
                    raise DocumentError("PPTX_INVALID", "Page breaks are not supported inside a slide.")
                blocks.append(parsed)
        table = slide.get("table")
        if table is not None:
            parsed_table = _normalise_block({**table, "type": "table"} if isinstance(table, dict) else table, index)
            blocks.append(parsed_table)
        image = slide.get("image")
        if image is not None:
            if not isinstance(image, dict):
                raise DocumentError("PPTX_INVALID", f"Slide {index + 1} image must be an object.")
            blocks.append(parse_image(image, context=f"slide {index + 1} image"))
        alignment = str(slide.get("align") or "left").strip().lower()
        if alignment not in {"left", "center", "right", "justify"}:
            raise DocumentError("PPTX_INVALID", f"Slide {index + 1} align is invalid.")
        clean_slides.append(
            {
                "title": title or "",
                "subtitle": subtitle or "",
                "items": items,
                "ordered": bool(slide.get("ordered")),
                "blocks": blocks,
                "align": alignment,
            }
        )
    title = payload.get("title")
    if title is not None and not isinstance(title, str):
        raise DocumentError("PPTX_INVALID", "The presentation title must be text.")
    return {"title": title or "", "slides": clean_slides}


def compile_custom_pptx(payload: Any, target: Any) -> None:
    from pptx import Presentation
    from pptx.util import Inches, Pt

    model = _normalise_pptx(payload)
    presentation = Presentation()
    presentation.slide_width = Inches(13.333)
    presentation.slide_height = Inches(7.5)
    blank = presentation.slide_layouts[6]
    content_width = 12.333
    for slide_model in model["slides"]:
        slide = presentation.slides.add_slide(blank)
        top = 0.45
        if slide_model["title"]:
            box = slide.shapes.add_textbox(Inches(0.5), Inches(top), Inches(content_width), Inches(1.0))
            frame = box.text_frame
            frame.word_wrap = True
            paragraph = frame.paragraphs[0]
            paragraph.alignment = _pptx_alignment(slide_model["align"])
            run = paragraph.add_run()
            run.text = slide_model["title"]
            run.font.size = Pt(32)
            run.font.bold = True
            run.font.name = "Calibri"
            top += 1.05
        if slide_model["subtitle"]:
            box = slide.shapes.add_textbox(Inches(0.5), Inches(top), Inches(content_width), Inches(0.6))
            frame = box.text_frame
            frame.word_wrap = True
            paragraph = frame.paragraphs[0]
            paragraph.alignment = _pptx_alignment(slide_model["align"])
            run = paragraph.add_run()
            run.text = slide_model["subtitle"]
            run.font.size = Pt(20)
            run.font.italic = True
            run.font.color.rgb = _pptx_rgb("#64748b")
            run.font.name = "Calibri"
            top += 0.65
        if slide_model["items"]:
            height = min(5.6, max(0.8, 0.42 * max(1, len(slide_model["items"])) + 0.3))
            box = slide.shapes.add_textbox(Inches(0.6), Inches(top), Inches(content_width - 0.2), Inches(height))
            frame = box.text_frame
            frame.word_wrap = True
            for item_index, item in enumerate(slide_model["items"]):
                paragraph = frame.paragraphs[0] if item_index == 0 else frame.add_paragraph()
                _pptx_set_bullet(paragraph, ordered=slide_model["ordered"], level=item["level"])
                run = paragraph.add_run()
                run.text = item["text"]
                run.font.size = Pt(item["fontSize"] or 20)
                run.font.bold = bool(item["bold"])
                run.font.italic = bool(item["italic"])
                run.font.underline = bool(item["underline"])
                run.font.name = "Calibri"
                if item["color"]:
                    run.font.color.rgb = _pptx_rgb(item["color"])
            top += height + 0.15
        for block in slide_model["blocks"]:
            kind = block["type"]
            if kind in {"heading", "paragraph", "subheading"}:
                height = 0.6 if kind != "paragraph" else max(0.6, 0.35 * (str(block.get("text") or "").count("\n") + 2))
                box = slide.shapes.add_textbox(Inches(0.6), Inches(top), Inches(content_width - 0.2), Inches(min(height, 1.6)))
                frame = box.text_frame
                frame.word_wrap = True
                paragraph = frame.paragraphs[0]
                paragraph.alignment = _pptx_alignment(block.get("align") or "left")
                run = paragraph.add_run()
                run.text = block.get("text") or ""
                run.font.size = Pt(block.get("fontSize") or (26 if kind == "heading" else 18))
                run.font.bold = bool(block.get("bold") or kind == "heading")
                run.font.italic = bool(block.get("italic"))
                run.font.underline = bool(block.get("underline"))
                run.font.name = "Calibri"
                if block.get("color"):
                    run.font.color.rgb = _pptx_rgb(block["color"])
                top += min(height, 1.6) + 0.1
            elif kind == "list":
                height = min(5.0, max(0.8, 0.42 * max(1, len(block["items"])) + 0.3))
                box = slide.shapes.add_textbox(Inches(0.6), Inches(top), Inches(content_width - 0.2), Inches(height))
                frame = box.text_frame
                frame.word_wrap = True
                for item_index, item in enumerate(block["items"]):
                    paragraph = frame.paragraphs[0] if item_index == 0 else frame.add_paragraph()
                    _pptx_set_bullet(paragraph, ordered=block.get("ordered", False), level=item.get("level", 0))
                    run = paragraph.add_run()
                    run.text = item.get("text") or ""
                    run.font.size = Pt(18)
                    run.font.name = "Calibri"
                top += height + 0.1
            elif kind == "table":
                headers = block.get("headers") or []
                rows = block.get("rows") or []
                all_rows = ([headers] if headers else []) + rows
                if not all_rows:
                    continue
                cols = max(len(row) for row in all_rows)
                if cols <= 0:
                    continue
                row_count = len(all_rows)
                height = min(4.5, 0.4 * row_count + 0.15)
                shape = slide.shapes.add_table(
                    row_count, cols, Inches(0.6), Inches(top), Inches(content_width - 0.2), Inches(height)
                )
                table = shape.table
                for row_index, row in enumerate(all_rows):
                    for col_index in range(cols):
                        cell = table.cell(row_index, col_index)
                        cell.text = str(row[col_index]) if col_index < len(row) else ""
                        for paragraph in cell.text_frame.paragraphs:
                            for run in paragraph.runs:
                                run.font.size = Pt(13)
                                run.font.name = "Calibri"
                                if headers and row_index == 0:
                                    run.font.bold = True
                top += height + 0.15
            elif kind == "image":
                width_in, height_in = _pptx_image_size(block, max_width=7.0, max_height=4.2)
                left = Inches((13.333 - width_in) / 2 if block.get("align") == "center" else (0.6 if block.get("align") == "left" else 13.333 - 0.6 - width_in))
                slide.shapes.add_picture(
                    io.BytesIO(block["data"]), left, Inches(top), width=Inches(width_in), height=Inches(height_in)
                )
                top += height_in + 0.15
    presentation.save(str(target))


def _pptx_rgb(value: str):
    from pptx.dml.color import RGBColor

    text = value.lstrip("#")
    return RGBColor(int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16))


def _pptx_image_size(block: dict[str, Any], *, max_width: float, max_height: float) -> tuple[float, float]:
    from PIL import Image

    with Image.open(io.BytesIO(block["data"])) as image:
        px_width, px_height = image.size
    width = float(block.get("width") or 0)
    height = float(block.get("height") or 0)
    if width and height:
        return min(width, max_width), min(height, max_height)
    if width:
        height = width * px_height / max(px_width, 1)
    elif height:
        width = height * px_width / max(px_height, 1)
    else:
        width = min(max_width, max(2.0, px_width / 96.0))
        height = width * px_height / max(px_width, 1)
    if width > max_width:
        height *= max_width / width
        width = max_width
    if height > max_height:
        width *= max_height / height
        height = max_height
    return width, height


def pptx_preview_text(data: bytes) -> str:
    from pptx import Presentation

    presentation = Presentation(io.BytesIO(data))
    lines: list[str] = []
    for slide_index, slide in enumerate(presentation.slides, start=1):
        lines.append(f"[Slide {slide_index}]")
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                for paragraph in shape.text_frame.paragraphs:
                    text = "".join(run.text for run in paragraph.runs).strip()
                    if text:
                        lines.append(text)
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    cells = [cell.text.strip() for cell in row.cells]
                    if any(cells):
                        lines.append(" | ".join(cells))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Payload validation entry points
# ---------------------------------------------------------------------------


def validate_generated_document(
    fmt: str, data: bytes, *, strict: bool = True
) -> None:
    """Verify that generated bytes really are the requested format.

    ``strict=True`` (the default) opens the serialized file with the matching
    parser.  ``strict=False`` is the delivery-time signature check: it proves
    the bytes are not another format without rejecting minimal test fixtures
    that carry only a valid magic header.

    A mismatch raises ``DOCUMENT_INVALID`` before the file can be stored or
    delivered as another format.
    """
    chosen = (fmt or "").upper()
    raw = bytes(data or b"")
    if not raw:
        raise DocumentError("DOCUMENT_EMPTY", "The generated file is empty.", 500)
    try:
        if chosen == "PDF":
            if not raw.startswith(b"%PDF-"):
                raise DocumentError(
                    "PDF_INVALID", "The generated file is not a valid PDF.", 500
                )
            if strict:
                try:
                    import pymupdf
                except Exception:  # pragma: no cover - optional import fallback
                    try:
                        import fitz as pymupdf  # type: ignore[no-redef]
                    except Exception:
                        pymupdf = None  # type: ignore[assignment]
                if pymupdf is not None:
                    document = pymupdf.open(stream=raw, filetype="pdf")
                    try:
                        if document.page_count < 1:
                            raise DocumentError(
                                "PDF_INVALID", "The generated PDF has no pages.", 500
                            )
                    finally:
                        document.close()
        elif chosen in {"DOCX", "XLSX", "PPTX"}:
            required = {
                "DOCX": "word/document.xml",
                "XLSX": "xl/workbook.xml",
                "PPTX": "ppt/presentation.xml",
            }[chosen]
            if strict:
                if chosen == "DOCX":
                    import docx

                    document = docx.Document(io.BytesIO(raw))
                    if not (
                        any(paragraph.text.strip() for paragraph in document.paragraphs)
                        or document.tables
                        or document.inline_shapes
                    ):
                        raise DocumentError(
                            "DOCX_INVALID",
                            "The generated Word document has no content.",
                            500,
                        )
                elif chosen == "XLSX":
                    from openpyxl import load_workbook

                    workbook = load_workbook(io.BytesIO(raw), read_only=True)
                    try:
                        if not workbook.sheetnames:
                            raise DocumentError(
                                "XLSX_INVALID",
                                "The generated Excel workbook has no worksheets.",
                                500,
                            )
                    finally:
                        workbook.close()
                else:
                    from pptx import Presentation

                    presentation = Presentation(io.BytesIO(raw))
                    if len(presentation.slides) < 1:
                        raise DocumentError(
                            "PPTX_INVALID",
                            "The generated PowerPoint presentation has no slides.",
                            500,
                        )
            else:
                with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                    if required not in archive.namelist():
                        raise DocumentError(
                            f"{chosen}_INVALID",
                            f"The generated file is not a valid {chosen} document.",
                            500,
                        )
        elif chosen == "CSV":
            text = raw.decode("utf-8-sig")
            rows = list(csv.reader(io.StringIO(text)))
            if not rows or not any(cell.strip() for cell in rows[0]):
                raise DocumentError(
                    "CSV_INVALID", "The generated CSV has no header row.", 500
                )
        elif chosen == "HTML":
            markup = raw.decode("utf-8-sig")
            lower = markup.lower()
            if "<!doctype html" not in lower and "<html" not in lower:
                raise DocumentError(
                    "HTML_INVALID", "The generated file is not an HTML document.", 500
                )
            parser = HTMLParser()
            parser.feed(markup)
            parser.close()
        elif chosen == "JSON":
            def _reject_constant(value: str) -> Any:
                raise ValueError(f"Invalid JSON constant: {value}")

            # Managed JSON templates may compile an object or an array. Any
            # valid JSON value (without NaN/Infinity) is a valid .json file.
            json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_constant)
        else:
            raise DocumentError(
                "UNSUPPORTED_DOCUMENT_FORMAT", f"Unsupported format: {chosen}"
            )
    except DocumentError:
        raise
    except Exception:
        raise DocumentError(
            "DOCUMENT_INVALID",
            "The generated file does not match the requested format.",
            500,
        ) from None


def validate_custom_payload(fmt: str, payload: Any) -> dict[str, Any]:
    """Validate one custom payload and return the normalised structure."""
    chosen = (fmt or "").upper()
    if not isinstance(payload, dict):
        raise DocumentError("DOCUMENT_PAYLOAD_INVALID", "The document payload must be a JSON object.")
    if not payload:
        raise DocumentError("DOCUMENT_PAYLOAD_INVALID", "The document payload is empty.")
    if chosen == "JSON":
        title = payload.get("title")
        if not isinstance(title, str) or not title.strip():
            raise DocumentError(
                "DOCUMENT_PAYLOAD_INVALID", "The JSON document needs a non-empty title."
            )
        if "content" not in payload or payload.get("content") is None:
            raise DocumentError("DOCUMENT_PAYLOAD_INVALID", "The JSON document needs content.")
        content = payload.get("content")
        if isinstance(content, (str, list, dict)) and not content:
            raise DocumentError(
                "DOCUMENT_PAYLOAD_INVALID", "The JSON document content cannot be empty."
            )
        try:
            json.dumps(payload, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            raise DocumentError(
                "DOCUMENT_PAYLOAD_INVALID",
                "The JSON document payload must be valid JSON.",
            ) from None
        return payload
    if chosen == "XLSX":
        return {"sheets": _normalise_sheets(payload)}
    if chosen == "CSV":
        headers, rows = normalise_csv(payload)
        return {"headers": headers, "rows": rows}
    if chosen == "PPTX":
        return _normalise_pptx(payload)
    if chosen == "HTML":
        model = normalise_document_model(payload)
        if model.get("css") is not None:
            sanitize_css(model["css"], field="CSS")
        if model.get("html") is not None:
            sanitize_html_fragment(model["html"])
        return model
    if chosen in {"DOCX", "PDF"}:
        model = normalise_document_model(payload)
        if not model["title"] and not model["subtitle"] and not model["blocks"]:
            raise DocumentError(
                "DOCUMENT_PAYLOAD_INVALID", "The document has no title or content to generate."
            )
        return model
    raise DocumentError("UNSUPPORTED_DOCUMENT_FORMAT", f"Unsupported format: {chosen}")
