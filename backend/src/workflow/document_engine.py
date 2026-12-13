"""CASE — one canonical multi-format document engine.

The engine has two deliberately separate halves:

* **extraction** reads an uploaded template and describes its placeholders and
  repeating blocks. It never calls a model and never stores document content in
  audit details.
* **compilation** takes a JSON payload and fills the template deterministically
  with docxtpl/python-docx, openpyxl, WeasyPrint or the standard JSON parser.

Ollama is only used by :func:`synthesize_payload`, which asks for a strict JSON
object matching the extracted schema. Binary bytes are never produced by an AI.
"""

from __future__ import annotations

import html
import io
import json
import re
import shutil
import zipfile
from copy import copy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4
from xml.etree import ElementTree

from ..ai_intent.llm import LlmClient, LlmUnavailable
from ..ai_intent.untrusted import UNTRUSTED_DATA_SYSTEM, wrap_document
from ..standardization.utils import sha256_hex
from .config import get_workflow_settings

DOCUMENT_FORMATS = ("DOCX", "XLSX", "PDF", "JSON")
MIME_BY_FORMAT = {
    "DOCX": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "XLSX": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "PDF": "application/pdf",
    "JSON": "application/json",
    "HTML": "text/html; charset=utf-8",
}
EXTENSION_BY_FORMAT = {
    "DOCX": "docx",
    "XLSX": "xlsx",
    "PDF": "pdf",
    "JSON": "json",
}
FORMAT_BY_EXTENSION = {
    "docx": "DOCX",
    "xlsx": "XLSX",
    "pdf": "PDF",
    "json": "JSON",
}
MAX_TEMPLATE_BYTES = 15 * 1024 * 1024
MAX_DOCUMENT_NAME = 80
PREVIEW_MAX_CHARS = 6000

# Naming modes of a Document node. AUTO names each file from the request;
# PATTERN renders the user's own ``{{placeholder}}`` template.
NAMING_AUTO = "AUTO"
NAMING_PATTERN = "PATTERN"
# One reserved key in the AI's JSON answer. It names the file only, and the
# service removes it before the payload is rendered, so a template can never
# render it and a placeholder can never collide with it.
SUGGESTED_FILENAME_KEY = "_suggested_filename"
# The default pattern older workflows saved. `{{name}}` was never a template
# placeholder, so it rendered empty and every file became "Document.docx".
# It is read as AUTO so a saved workflow gets the new naming too.
LEGACY_DEFAULT_PATTERN = "document_{{name}}"

_PLACEHOLDER = re.compile(r"{{\s*([^{}]+?)\s*}}")
_LOOP_TAG = re.compile(
    r"{%\s*(?:tr|tc)?\s*for\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)\s*%}"
    r"(.*?){%\s*(?:tr|tc)?\s*endfor\s*%}",
    re.S,
)
_LOOP_FIELD = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\[\]\.([A-Za-z_][A-Za-z0-9_]*)"
)
_ROW_FIELD = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)"
)
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._ -]+")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_RESERVED_CHARS = re.compile(r'[<>:"|?*]')
_SPACES = re.compile(r"\s+")


class DocumentError(Exception):
    """A document could not be parsed, compiled or stored."""

    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class CompiledDocument:
    path: Path
    file_name: str
    format: str
    mime_type: str
    size: int
    document_hash: str


# ---------------------------------------------------------------------------
# Managed storage
# ---------------------------------------------------------------------------


def managed_root() -> Path:
    root = (get_workflow_settings().documents_root / "managed").resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _kind_root(kind: str, workspace_id: str) -> Path:
    if kind not in {"templates", "generated"}:
        raise DocumentError("DOCUMENT_KIND_INVALID", "Unknown document kind.")
    root = managed_root()
    folder = (root / kind / str(workspace_id)).resolve()
    if root not in folder.parents:
        raise DocumentError("DOCUMENT_PATH_INVALID", "Invalid workspace storage path.")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def store_file(*, kind: str, workspace_id: str, fmt: str, data: bytes) -> str:
    """Store bytes under managed storage and return a relative path."""
    extension = EXTENSION_BY_FORMAT.get(fmt)
    if extension is None:
        raise DocumentError("UNSUPPORTED_DOCUMENT_FORMAT", f"Unsupported format: {fmt}")
    folder = _kind_root(kind, workspace_id)
    name = f"{uuid4().hex}.{extension}"
    target = (folder / name).resolve()
    if target.parent != folder:
        raise DocumentError("DOCUMENT_PATH_INVALID", "Refusing to write outside managed storage.")
    target.write_bytes(data)
    return target.relative_to(managed_root()).as_posix()


def resolve_stored_path(storage_path: str) -> Path:
    """Resolve a relative managed path and refuse traversal/symlinks."""
    if not storage_path:
        raise DocumentError("DOCUMENT_NOT_FOUND", "The document has no stored file.", 404)
    candidate = Path(storage_path)
    if candidate.is_absolute():
        raise DocumentError("DOCUMENT_PATH_INVALID", "The stored document path is invalid.", 500)
    root = managed_root()
    target = (root / candidate).resolve()
    if root not in target.parents or not target.is_file():
        raise DocumentError("DOCUMENT_NOT_FOUND", "The document file is missing.", 404)
    return target


def remove_stored_file(storage_path: str) -> None:
    try:
        target = resolve_stored_path(storage_path)
    except DocumentError:
        return
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass


def safe_filename_stem(value: str, fallback: str = "document") -> str:
    """Make one safe file stem for disk, zip and mail attachments.

    Path separators are dropped, control characters and ``<>:"|?*`` are
    removed, spaces become underscores and every underscore run is collapsed.
    The result is capped at MAX_DOCUMENT_NAME characters and never starts or
    ends with a dot, dash or underscore. `fallback` is returned when nothing
    usable is left.
    """
    text = str(value or "").replace("\\", "/").rsplit("/", 1)[-1]
    text = _CONTROL_CHARS.sub("", text).replace("..", " ")
    text = _RESERVED_CHARS.sub(" ", text)
    text = _SAFE_NAME.sub(" ", text)
    text = _SPACES.sub("_", text)
    text = re.sub(r"_+", "_", text)
    text = re.sub(r"\.{2,}", ".", text)
    text = text[:MAX_DOCUMENT_NAME].strip(" ._-")
    return text or fallback


def naming_mode(pattern: str | None) -> str:
    """AUTO when no pattern is set (or it says auto); PATTERN otherwise."""
    text = (pattern or "").strip()
    if not text or text.lower() == "auto":
        return NAMING_AUTO
    if text.lower() == LEGACY_DEFAULT_PATTERN:
        return NAMING_AUTO
    return NAMING_PATTERN


def strip_document_extension(stem: str) -> str:
    """Drop a known document extension so it is never appended twice."""
    text = (stem or "").strip()
    lowered = text.lower()
    for extension in set(EXTENSION_BY_FORMAT.values()):
        if lowered.endswith(f".{extension}"):
            text = text[: -(len(extension) + 1)]
            break
    return text.strip(" ._-")


def with_extension(stem: str, fmt: str) -> str:
    """Sanitized stem plus the one canonical extension for the format."""
    extension = EXTENSION_BY_FORMAT.get(str(fmt or "").upper(), "bin")
    clean = strip_document_extension(stem)
    return f"{clean or 'document'}.{extension}"


def request_subject(case_input: dict[str, Any] | None) -> str:
    """The first meaningful line of the request, for a fallback file name."""
    if not isinstance(case_input, dict):
        return ""
    for key in ("subject", "title", "message", "body", "text", "description"):
        value = case_input.get(key)
        if not isinstance(value, str):
            continue
        line = next((part.strip() for part in value.splitlines() if part.strip()), "")
        if line:
            return line[:60]
    return ""


def auto_document_name(
    *,
    fmt: str,
    case_input: dict[str, Any] | None,
    template_name: str,
    suggested: str = "",
    now: datetime | None = None,
) -> str:
    """Name one generated file from this request, never from a UUID.

    The AI's short title wins, then the request's own first line. Both are
    sanitized. When neither exists the template name and date stamp make a
    deterministic name, so the same request keeps the same file name.
    """
    stamp = now or datetime.now(timezone.utc)
    template = safe_filename_stem(template_name, fallback="Document")
    for candidate in (suggested, request_subject(case_input)):
        stem = safe_filename_stem(candidate, fallback="")
        if stem:
            return with_extension(stem, fmt)
    dated = safe_filename_stem(f"{template}_{stamp.strftime('%Y-%m-%d')}", fallback="")
    if not dated:
        dated = f"Document_{stamp.strftime('%Y%m%d_%H%M%S')}"
    return with_extension(dated, fmt)


def take_suggested_filename(payload: dict[str, Any]) -> str:
    """Remove the reserved naming key so it never reaches a template."""
    value = payload.pop(SUGGESTED_FILENAME_KEY, "") if isinstance(payload, dict) else ""
    return " ".join(str(value or "").split())


# ---------------------------------------------------------------------------
# Schema extraction
# ---------------------------------------------------------------------------


def _label(key: str) -> str:
    tail = re.split(r"[.\]]", key.rstrip("]"))[-1] or key
    return re.sub(r"[_-]+", " ", tail).strip().title() or key


def _schema_from_tokens(tokens: list[str], loops: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    seen: set[str] = set()
    placeholders: list[dict[str, Any]] = []
    for token in tokens:
        key = token.strip()
        if not key or key in seen or key.startswith(("{%", "{#")):
            continue
        if key.startswith(".") or key.endswith("."):
            continue
        seen.add(key)
        item: dict[str, Any] = {"key": key, "label": _label(key), "type": "string", "hint": ""}
        if "[]" in key:
            item["type"] = "array"
        placeholders.append(item)
    return {
        "placeholders": placeholders,
        "loops": loops or [],
        "placeholder_count": len(placeholders),
    }


def _loop_fields(block: str, item_name: str) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    seen: set[str] = set()
    for match in _PLACEHOLDER.finditer(block):
        key = match.group(1).strip()
        if not key.startswith(f"{item_name}."):
            continue
        field = key[len(item_name) + 1 :]
        if not field or field in seen:
            continue
        seen.add(field)
        fields.append({"key": field, "label": _label(field), "type": "string", "hint": ""})
    return fields


def extract_docx_schema(data: bytes) -> dict[str, Any]:
    text_parts: list[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for name in archive.namelist():
                if not (
                    name == "word/document.xml"
                    or name.startswith("word/header")
                    or name.startswith("word/footer")
                    or name == "word/footnotes.xml"
                ):
                    continue
                root = ElementTree.fromstring(archive.read(name))
                # Join the text nodes of every paragraph. Word commonly splits a
                # token such as {{name}} across runs; joining before tokenizing
                # keeps it intact.
                for paragraph in root.iter():
                    if not paragraph.tag.endswith("}p"):
                        continue
                    pieces = [
                        node.text or ""
                        for node in paragraph.iter()
                        if node.tag.endswith("}t")
                    ]
                    if pieces:
                        text_parts.append("".join(pieces))
    except (zipfile.BadZipFile, ElementTree.ParseError, KeyError):
        raise DocumentError("DOCX_INVALID", "That Word file could not be read.") from None

    text = "\n".join(text_parts)
    tokens = [match.group(1).strip() for match in _PLACEHOLDER.finditer(text)]
    loops: list[dict[str, Any]] = []
    for match in _LOOP_TAG.finditer(text):
        item_name, list_name, block = match.groups()
        loops.append(
            {
                "name": list_name,
                "item": item_name,
                "fields": _loop_fields(block, item_name),
            }
        )
    for match in _LOOP_FIELD.finditer(text):
        list_name, field = match.groups()
        if not any(loop["name"] == list_name for loop in loops):
            loops.append(
                {
                    "name": list_name,
                    "item": "item",
                    "fields": [{"key": field, "label": _label(field), "type": "string", "hint": ""}],
                }
            )
    loop_items = {str(loop.get("item") or "") for loop in loops}
    tokens = [
        token
        for token in tokens
        if not any(token.startswith(f"{item_name}.") for item_name in loop_items if item_name)
    ]
    schema = _schema_from_tokens(tokens, loops)
    schema["format"] = "DOCX"
    schema["logo_marker"] = bool(
        re.search(r"placeholder[_-]?logo|logo[_-]?placeholder", text, re.I)
    )
    return schema


def extract_xlsx_schema(data: bytes) -> dict[str, Any]:
    try:
        from openpyxl import load_workbook

        workbook = load_workbook(io.BytesIO(data), data_only=False, read_only=False)
    except Exception:
        raise DocumentError("XLSX_INVALID", "That Excel file could not be read.") from None

    tokens: list[str] = []
    loops: dict[str, dict[str, Any]] = {}
    cells: list[dict[str, Any]] = []
    try:
        for sheet in workbook.worksheets:
            for row in sheet.iter_rows():
                for cell in row:
                    value = cell.value
                    if not isinstance(value, str):
                        continue
                    found = [match.group(1).strip() for match in _PLACEHOLDER.finditer(value)]
                    if not found:
                        continue
                    cells.append({"sheet": sheet.title, "cell": cell.coordinate})
                    tokens.extend(found)
                    for match in _LOOP_FIELD.finditer(value):
                        list_name, field = match.groups()
                        loop = loops.setdefault(
                            list_name, {"name": list_name, "item": "item", "fields": []}
                        )
                        if not any(item["key"] == field for item in loop["fields"]):
                            loop["fields"].append(
                                {"key": field, "label": _label(field), "type": "string", "hint": ""}
                            )
    finally:
        workbook.close()

    schema = _schema_from_tokens(tokens, list(loops.values()))
    schema["format"] = "XLSX"
    schema["cells"] = cells[:200]
    return schema


def _pdf_text_fitz(data: bytes) -> tuple[list[dict[str, Any]], bool]:
    try:
        import fitz  # PyMuPDF
    except Exception:
        return [], False
    pages: list[dict[str, Any]] = []
    try:
        with fitz.open(stream=data, filetype="pdf") as document:
            for page in document:
                blocks: list[str] = []
                payload = page.get_text("dict")
                for block in payload.get("blocks", []):
                    if block.get("type") != 0:
                        continue
                    lines = []
                    for line in block.get("lines", []):
                        line_text = "".join(
                            span.get("text", "") for span in line.get("spans", [])
                        )
                        if line_text.strip():
                            lines.append(line_text)
                    if lines:
                        blocks.append("\n".join(lines))
                pages.append(
                    {
                        "width": float(page.rect.width),
                        "height": float(page.rect.height),
                        "text": "\n".join(blocks),
                    }
                )
    except Exception:
        return [], False
    return pages, True


def _pdf_text_pypdf(data: bytes) -> list[dict[str, Any]]:
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        pages: list[dict[str, Any]] = []
        for page in reader.pages:
            box = page.mediabox
            pages.append(
                {
                    "width": float(box.width),
                    "height": float(box.height),
                    "text": str(page.extract_text() or ""),
                }
            )
        return pages
    except Exception:
        raise DocumentError("PDF_INVALID", "That PDF file could not be read.") from None


def _pdf_blueprint(pages: list[dict[str, Any]], has_content_placeholder: bool) -> str:
    width = pages[0]["width"] if pages else 612
    height = pages[0]["height"] if pages else 792
    bands: list[str] = []
    for page in pages:
        lines = [line.strip() for line in str(page.get("text") or "").splitlines() if line.strip()]
        paragraphs = "".join(
            f"<p>{html.escape(line).replace(chr(10), '<br/>')}</p>" for line in lines
        )
        bands.append(f'<section class="page">{paragraphs}</section>')
    if not pages:
        bands.append('<section class="page"><p>{{content}}</p></section>')
    elif has_content_placeholder:
        bands[0] = '<section class="page"><div class="generated">{{content}}</div>' + bands[0][len('<section class="page">') :]
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\"/>"
        "<style>"
        f"@page {{ size: {width:.0f}pt {height:.0f}pt; margin: 46pt 48pt; "
        "@bottom-center { content: counter(page); font-size: 8pt; color: #94a3b8; } }"
        "body { margin: 0; color: #1f2937; font-family: Helvetica, Arial, sans-serif; "
        "font-size: 10.5pt; line-height: 1.45; }"
        ".page { break-after: page; } .page:last-child { break-after: auto; }"
        "p { margin: 0 0 7pt; } .generated { margin-bottom: 14pt; padding: 10pt 12pt; "
        "border-left: 3pt solid #2563eb; background: #f8fafc; white-space: pre-wrap; }"
        "table { width: 100%; border-collapse: collapse; }"
        "thead { display: table-header-group; }"
        "th, td { border: 0.5pt solid #cbd5e1; padding: 4pt 6pt; text-align: left; }"
        "</style></head><body>" + "".join(bands) + "</body></html>"
    )


def extract_pdf_schema(data: bytes) -> dict[str, Any]:
    pages, _used_fitz = _pdf_text_fitz(data)
    if not pages:
        pages = _pdf_text_pypdf(data)
    text = "\n".join(str(page.get("text") or "") for page in pages)
    tokens = [match.group(1).strip() for match in _PLACEHOLDER.finditer(text)]
    has_content = not tokens
    if has_content:
        tokens = ["content"]
    schema = _schema_from_tokens(tokens)
    schema["format"] = "PDF"
    schema["pages"] = len(pages)
    schema["layout_source"] = "BLOCKS"
    schema["layout_blueprint_html"] = _pdf_blueprint(pages, has_content)
    if has_content:
        schema["auto_content"] = True
    return schema


def _json_tokens(value: Any, path: str = "") -> list[str]:
    tokens: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{path}.{key}" if path else str(key)
            tokens.extend(_json_tokens(item, child))
    elif isinstance(value, list):
        for item in value:
            tokens.extend(_json_tokens(item, f"{path}[]"))
    elif isinstance(value, str):
        tokens.extend(match.group(1).strip() for match in _PLACEHOLDER.finditer(value))
    return tokens


def extract_json_schema(data: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise DocumentError("JSON_INVALID", "That JSON file could not be read.") from None
    tokens = _json_tokens(payload)
    if not tokens:
        def keys(value: Any, path: str = "") -> list[str]:
            found: list[str] = []
            if isinstance(value, dict):
                for key, item in value.items():
                    child = f"{path}.{key}" if path else str(key)
                    found.append(child)
                    found.extend(keys(item, child))
            elif isinstance(value, list) and value:
                found.extend(keys(value[0], f"{path}[]"))
            return found

        tokens = keys(payload)
    schema = _schema_from_tokens(tokens)
    schema["format"] = "JSON"
    schema["schema_source"] = "TOKENS" if any(
        _PLACEHOLDER.search(item) for item in _json_strings(payload)
    ) else "KEYS"
    return schema


def _json_strings(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [text for item in value.values() for text in _json_strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _json_strings(item)]
    return [value] if isinstance(value, str) else []


def format_from_filename(filename: str) -> str:
    extension = Path(filename or "").suffix.lower().lstrip(".")
    fmt = FORMAT_BY_EXTENSION.get(extension)
    if fmt is None:
        raise DocumentError(
            "DOCUMENT_TYPE_NOT_ALLOWED",
            "Upload a DOCX, XLSX, PDF or JSON template.",
        )
    return fmt


def extract_template_schema(fmt: str, data: bytes, filename: str | None = None) -> dict[str, Any]:
    if not data:
        raise DocumentError("DOCUMENT_EMPTY", "That file is empty.")
    if len(data) > MAX_TEMPLATE_BYTES:
        raise DocumentError("DOCUMENT_TOO_LARGE", "Templates must be 15 MB or smaller.", 413)
    chosen = (fmt or (format_from_filename(filename) if filename else "")).upper()
    if chosen == "DOCX":
        return extract_docx_schema(data)
    if chosen == "XLSX":
        return extract_xlsx_schema(data)
    if chosen == "PDF":
        return extract_pdf_schema(data)
    if chosen == "JSON":
        return extract_json_schema(data)
    raise DocumentError("UNSUPPORTED_DOCUMENT_FORMAT", f"Unsupported format: {chosen}")


# ---------------------------------------------------------------------------
# Payload synthesis (the AI's only job)
# ---------------------------------------------------------------------------


def schema_prompt(schema: dict[str, Any], context: dict[str, Any], instructions: str | None) -> str:
    placeholders = schema.get("placeholders") or []
    loops = schema.get("loops") or []
    fields = [str(item.get("key")) for item in placeholders if item.get("key")]
    loop_lines = []
    for loop in loops:
        names = [str(field.get("key")) for field in loop.get("fields") or []]
        loop_lines.append(
            f"- {loop.get('name')}: an array of objects; each object may contain "
            + ", ".join(names or ["value"])
        )
    return (
        "You map workflow data into a document template. Return ONE JSON object and "
        "nothing else. Use only the supplied facts; do not invent names, amounts, "
        "dates or identifiers. Every top-level placeholder must be present; use an "
        "empty string when the data is genuinely unavailable.\n\n"
        f"Format: {schema.get('format')}\n"
        f"Placeholders: {', '.join(fields) if fields else '(none — return an object with a content field)'}\n"
        + (
            'Also add exactly one extra top-level key "'
            f'{SUGGESTED_FILENAME_KEY}": a short, specific 2-6 word title for this '
            "document for this request, taken from its subject or entity, for "
            'example "Invoice_Acme_Logistics" or "Leave_Request_Amirul". Use no '
            "ids, serial numbers or file extensions. It is not a template "
            "placeholder, so do not repeat it under any other key.\n"
        )
        + (("Repeating blocks:\n" + "\n".join(loop_lines) + "\n") if loop_lines else "")
        + (f"Instructions: {instructions.strip()}\n" if instructions and instructions.strip() else "")
        + "\nWorkflow data (JSON):\n"
        + wrap_document(json.dumps(context, ensure_ascii=False, default=str)[:24000])
        + "\n\nReturn the JSON object now:"
    )


def _normalise_payload(schema: dict[str, Any], payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise DocumentError("DOCUMENT_PAYLOAD_INVALID", "The document payload must be a JSON object.")
    normalised = dict(payload)
    for item in schema.get("placeholders") or []:
        key = str(item.get("key") or "")
        if key and "[]" not in key and key not in normalised:
            normalised[key] = ""
    for loop in schema.get("loops") or []:
        name = str(loop.get("name") or "")
        if name and not isinstance(normalised.get(name), list):
            normalised[name] = []
    # Jinja resolves {{customer.name}} against nested data. Accept the flat key
    # the model may return and add the nested form without discarding it.
    for key, value in list(normalised.items()):
        parts = key.split(".")
        if len(parts) < 2 or "[]" in key or not all(parts):
            continue
        cursor = normalised
        for part in parts[:-1]:
            child = cursor.get(part)
            if not isinstance(child, dict):
                child = {}
                cursor[part] = child
            cursor = child
        cursor.setdefault(parts[-1], value)
    return normalised


def fallback_payload(schema: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Deterministic best effort used only when Ollama is unavailable."""
    case = context.get("case") if isinstance(context.get("case"), dict) else {}
    flattened: dict[str, Any] = {}
    for key, value in case.items():
        flattened[str(key)] = value
        flattened[str(key).lower().replace(" ", "_")] = value

    payload: dict[str, Any] = {}
    for item in schema.get("placeholders") or []:
        key = str(item.get("key") or "")
        payload[key] = flattened.get(key, flattened.get(key.lower(), ""))
    for loop in schema.get("loops") or []:
        payload[str(loop.get("name") or "")] = []
    if schema.get("auto_content"):
        prior = context.get("prior_steps") or []
        text = "\n\n".join(
            str(step.get("text") or "")
            for step in prior
            if isinstance(step, dict) and step.get("text")
        )
        payload["content"] = text or "\n".join(f"{key}: {value}" for key, value in case.items())
    return payload


async def synthesize_payload(
    llm: LlmClient,
    schema: dict[str, Any],
    context: dict[str, Any],
    instructions: str | None,
) -> tuple[dict[str, Any], bool, str | None]:
    try:
        payload = await llm.generate_json(
            schema_prompt(schema, context, instructions),
            system=UNTRUSTED_DATA_SYSTEM,
            temperature=0.1,
        )
        return _normalise_payload(schema, payload), True, llm.model_name
    except LlmUnavailable:
        return _normalise_payload(schema, fallback_payload(schema, context)), False, None


# ---------------------------------------------------------------------------
# Compilers
# ---------------------------------------------------------------------------


def _lookup(payload: dict[str, Any], key: str, default: Any = "") -> Any:
    current: Any = payload
    for part in key.replace("[]", "").split("."):
        if not part:
            continue
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return default
    return current


def _render_text(template: str, payload: dict[str, Any]) -> str:
    def replace(match: re.Match[str]) -> str:
        value = _lookup(payload, match.group(1))
        if value is None:
            return ""
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    return _PLACEHOLDER.sub(replace, template)


def _docx_compile(data: bytes, schema: dict[str, Any], payload: dict[str, Any], target: Path) -> None:
    normalised = _normalise_payload(schema, payload)
    try:
        from docxtpl import DocxTemplate
        from jinja2 import ChainableUndefined, Environment
    except Exception:
        _docx_compile_simple(data, normalised, target)
        return
    import docx

    environment = Environment(undefined=ChainableUndefined, autoescape=False)
    document = DocxTemplate(io.BytesIO(data))
    document.render(normalised, jinja_env=environment)
    document.save(str(target))
    # Confirm the output is a readable Word package before it is recorded.
    docx.Document(str(target))


def _docx_compile_simple(data: bytes, payload: dict[str, Any], target: Path) -> None:
    import docx

    document = docx.Document(io.BytesIO(data))

    def replace_paragraph(paragraph: Any) -> None:
        for run in paragraph.runs:
            if "{{" in (run.text or ""):
                run.text = _render_text(run.text, payload)

    for paragraph in document.paragraphs:
        replace_paragraph(paragraph)
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    replace_paragraph(paragraph)
    document.save(str(target))


def _xlsx_replace_loop_text(text: str, list_name: str, item: dict[str, Any]) -> str:
    def replace(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        field = ""
        if key.startswith(f"{list_name}[]."):
            field = key[len(list_name) + 3 :]
        elif list_name == "items" and key.startswith("item."):
            field = key[len("item.") :]
        if not field:
            return match.group(0)
        value = item.get(field, "")
        return "" if value is None else str(value)

    return _PLACEHOLDER.sub(replace, text)


def _xlsx_fill_cell(text: str, payload: dict[str, Any]) -> Any:
    exact = _PLACEHOLDER.fullmatch(text.strip())
    if exact:
        found = _lookup(payload, exact.group(1), "")
        if found is None:
            return ""
        if not isinstance(found, (dict, list)):
            # Preserve numbers/booleans so =SUM() formulas keep working.
            return found
    return _render_text(text, payload)


def _copy_cell_style(source: Any, target: Any) -> None:
    target._style = copy(source._style)
    target.number_format = source.number_format
    target.font = copy(source.font)
    target.fill = copy(source.fill)
    target.border = copy(source.border)
    target.alignment = copy(source.alignment)
    target.protection = copy(source.protection)


def _xlsx_expand_loop(sheet: Any, row_index: int, list_name: str, items: list[Any]) -> None:
    from openpyxl.formula.translate import Translator

    template_cells = {
        cell.column: (cell, cell.value)
        for cell in sheet[row_index]
        if isinstance(cell.value, str)
    }
    if not template_cells:
        return

    # Remember formulas below the template row, then translate them after the
    # rows below have shifted. This keeps references such as =SUM(D2:D20) valid.
    formulas: list[tuple[str, str]] = []
    for row in sheet.iter_rows(min_row=row_index + 1):
        for cell in row:
            if isinstance(cell.value, str) and cell.value.startswith("="):
                formulas.append((cell.coordinate, cell.value))

    extra = max(0, len(items) - 1)
    if extra:
        sheet.insert_rows(row_index + 1, extra)
        for coordinate, formula in formulas:
            old_row = int(re.sub(r"[A-Z]+", "", coordinate))
            new_coordinate = f"{re.sub(r'[0-9]+', '', coordinate)}{old_row + extra}"
            sheet[new_coordinate] = Translator(
                formula, origin=coordinate
            ).translate_formula(new_coordinate)

    for offset, item in enumerate(items or [{}]):
        target_row = row_index + offset
        item_payload = item if isinstance(item, dict) else {"value": item}
        for column, (source, template_value) in template_cells.items():
            target = sheet.cell(row=target_row, column=column)
            _copy_cell_style(source, target)
            value = template_value
            if isinstance(value, str) and value.startswith("="):
                target.value = Translator(
                    value, origin=source.coordinate
                ).translate_formula(target.coordinate)
            elif isinstance(value, str):
                exact = _PLACEHOLDER.fullmatch(value.strip())
                key = exact.group(1).strip() if exact else ""
                field = ""
                if key.startswith(f"{list_name}[]."):
                    field = key[len(list_name) + 3 :]
                elif list_name == "items" and key.startswith("item."):
                    field = key[len("item.") :]
                if field and field in item_payload:
                    target.value = item_payload[field]
                else:
                    target.value = _xlsx_replace_loop_text(value, list_name, item_payload)

    # Empty loops: clear the template placeholders rather than leaving one row.
    if not items:
        for column, (_source, template_value) in template_cells.items():
            target = sheet.cell(row=row_index, column=column)
            if isinstance(template_value, str):
                target.value = _xlsx_replace_loop_text(template_value, list_name, {})


def _xlsx_compile(data: bytes, schema: dict[str, Any], payload: dict[str, Any], target: Path) -> None:
    try:
        from openpyxl import load_workbook

        workbook = load_workbook(io.BytesIO(data), data_only=False)
    except Exception:
        raise DocumentError("XLSX_INVALID", "That Excel template could not be read.") from None

    normalised = _normalise_payload(schema, payload)
    try:
        for sheet in workbook.worksheets:
            # Work through the sheet's loops one at a time; each pass expands a
            # single repeating row and leaves all other cells/formulas intact.
            for _ in range(20):
                found: tuple[int, str] | None = None
                for row in sheet.iter_rows():
                    for cell in row:
                        if not isinstance(cell.value, str):
                            continue
                        match = _LOOP_FIELD.search(cell.value)
                        if match:
                            found = (cell.row, match.group(1))
                            break
                    if found:
                        break
                if found is None:
                    break
                row_index, list_name = found
                if list_name not in normalised:
                    break
                items = normalised.get(list_name)
                if not isinstance(items, list):
                    items = []
                _xlsx_expand_loop(sheet, row_index, list_name, items)
                # Continue scanning for a second repeating block on this sheet;
                # the expanded row no longer contains loop tokens.
                continue

            for row in sheet.iter_rows():
                for cell in row:
                    if isinstance(cell.value, str) and not cell.value.startswith("="):
                        if _LOOP_FIELD.search(cell.value):
                            continue
                        cell.value = _xlsx_fill_cell(cell.value, normalised)
        workbook.save(str(target))
    except DocumentError:
        raise
    except Exception:
        raise DocumentError("XLSX_COMPILE_FAILED", "The spreadsheet could not be generated.", 500) from None
    finally:
        workbook.close()


def _pdf_compile(
    data: bytes,
    schema: dict[str, Any],
    payload: dict[str, Any],
    target: Path,
) -> None:
    normalised = _normalise_payload(schema, payload)
    blueprint = schema.get("layout_blueprint_html")
    if not isinstance(blueprint, str) or not blueprint:
        extracted = extract_pdf_schema(data)
        blueprint = extracted.get("layout_blueprint_html") or "<p>{{content}}</p>"
    populated = _render_text(blueprint, normalised)
    try:
        from weasyprint import HTML

        HTML(string=populated).write_pdf(str(target))
        return
    except Exception:
        # WeasyPrint needs native Pango/Cairo. On hosts without them the same
        # extracted content is compiled with ReportLab instead of failing the run.
        _reportlab_pdf(normalised, target)


def _reportlab_pdf(payload: dict[str, Any], target: Path) -> None:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    styles = getSampleStyleSheet()
    body = ParagraphStyle(
        "ManagedBody",
        parent=styles["BodyText"],
        fontSize=10,
        leading=14,
        textColor=colors.HexColor("#334155"),
        spaceAfter=7,
    )
    content = str(payload.get("content") or "").strip()
    if not content:
        content = "\n\n".join(
            f"{key}: {value}"
            for key, value in payload.items()
            if key not in {"loops"} and not isinstance(value, (dict, list))
        )
    story = [
        Paragraph(
            html.escape(part).replace("\n", "<br/>") or " ",
            body,
        )
        for part in (content.split("\n\n") if content else ["Generated document"])
    ]
    story.append(Spacer(1, 4))
    SimpleDocTemplate(str(target), pagesize=letter, margins=46).build(story)


def _json_replace(value: Any, payload: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        return {key: _json_replace(item, payload) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_replace(item, payload) for item in value]
    if isinstance(value, str):
        stripped = value.strip()
        exact = _PLACEHOLDER.fullmatch(stripped)
        if exact:
            found = _lookup(payload, exact.group(1), "")
            return found if found is not None else ""
        return _render_text(value, payload)
    return value


def _json_merge(template: Any, payload: Any) -> Any:
    if isinstance(template, dict) and isinstance(payload, dict):
        output = {key: _json_merge(item, payload.get(key)) for key, item in template.items() if key in payload}
        for key, item in payload.items():
            if key not in output:
                output[key] = item
        return output
    if isinstance(template, list) and isinstance(payload, list):
        if template and isinstance(template[0], dict):
            return [_json_merge(template[0], item) for item in payload]
        return payload
    return payload


def _json_compile(data: bytes, schema: dict[str, Any], payload: dict[str, Any], target: Path) -> None:
    try:
        template = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise DocumentError("JSON_INVALID", "That JSON template could not be read.") from None
    normalised = _normalise_payload(schema, payload)
    if schema.get("schema_source") == "KEYS":
        output = _json_merge(template, normalised)
    else:
        output = _json_replace(template, normalised)
    target.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")


def custom_schema(fmt: str) -> dict[str, Any]:
    chosen = (fmt or "DOCX").upper()
    if chosen == "XLSX":
        schema = _schema_from_tokens(["title", "headers", "rows"])
        schema["placeholders"][1]["type"] = "array"
        schema["placeholders"][2]["type"] = "array"
    elif chosen == "JSON":
        schema = _schema_from_tokens(["title", "content"])
    else:
        schema = _schema_from_tokens(["title", "subtitle", "content"])
    schema["format"] = chosen
    schema["custom"] = True
    return schema


# Header words the prompt used to show as an example. A model with thinking
# off copied them into a workbook instead of the case data (live qwen3.5:9b
# answered headers ["Column"] and rows [["value"]] for a real complaint), so
# they are recognised and never compiled as content.
EXAMPLE_HEADERS = frozenset({"column", "column name", "header", "field", "value"})


def echoes_the_shape(payload: dict[str, Any]) -> bool:
    """True when the model copied the prompt's example cells instead of data.

    Only a table answer can be checked this way: an answer whose every header is
    an example word carries no real column names, so it is not case data.
    """
    headers = payload.get("headers")
    if not isinstance(headers, list) or not headers:
        return False
    words = {str(item).strip().lower() for item in headers}
    return bool(words) and words <= EXAMPLE_HEADERS


async def synthesize_custom_payload(
    llm: LlmClient,
    fmt: str,
    context: dict[str, Any],
    instructions: str | None,
) -> tuple[dict[str, Any], bool, str | None]:
    chosen = fmt.upper()
    shape = (
        '{"title": "<short document title>", "subtitle": "<one line, optional>", '
        '"content": "<the document body, as plain text paragraphs>"}'
        if chosen in {"DOCX", "PDF"}
        else '{"title": "<short workbook title>", "headers": ["<column name>", ...], '
        '"rows": [["<cell value>", ...], ...]}'
        if chosen == "XLSX"
        else '{"title": "<short title>", "content": <structured JSON value>}'
    )
    prompt = (
        "Create the data for a document from the workflow facts below. Return ONE "
        "JSON object only. Do not invent facts.\n"
        "Fill that shape with the real values from the workflow data: each header "
        "is a real column name for this case and each row holds that case's real "
        "values. Never copy the field names or the example wording.\n\n"
        f"Output format: {chosen}\nRequired shape: {shape}\n"
        + (
            'Also add exactly one extra top-level key "'
            f'{SUGGESTED_FILENAME_KEY}": a short, specific 2-6 word title for this '
            "document for this request, taken from its subject or entity. Use no "
            "ids, serial numbers or file extensions.\n"
        )
        + (f"Instructions: {instructions.strip()}\n" if instructions and instructions.strip() else "")
        + "Workflow data (JSON):\n"
        + wrap_document(json.dumps(context, ensure_ascii=False, default=str)[:24000])
        + "\n"
    )
    try:
        payload = await llm.generate_json(
            prompt, system=UNTRUSTED_DATA_SYSTEM, temperature=0.1
        )
        if not isinstance(payload, dict):
            raise DocumentError("DOCUMENT_PAYLOAD_INVALID", "The AI returned an invalid payload.")
        if chosen == "XLSX" and echoes_the_shape(payload):
            # The answer is the prompt's example, not this case's data: compile
            # the grounded fallback below instead of an empty table.
            raise LlmUnavailable("OLLAMA_PLACEHOLDER_ANSWER")
        return payload, True, llm.model_name
    except LlmUnavailable:
        case = context.get("case") if isinstance(context.get("case"), dict) else {}
        content = "\n\n".join(f"{key}: {value}" for key, value in case.items())
        fallback: dict[str, Any] = {"title": "Case document", "content": content}
        if chosen == "XLSX":
            fallback = {
                "title": "Case data",
                "headers": list(case.keys())[:50],
                "rows": [list(case.values())[:50]],
            }
        return fallback, False, None


def compile_custom_document(
    *, fmt: str, payload: dict[str, Any], target: Path
) -> CompiledDocument:
    """Compile a document when no uploaded template was selected."""
    chosen = (fmt or "DOCX").upper()
    if chosen not in DOCUMENT_FORMATS:
        raise DocumentError("UNSUPPORTED_DOCUMENT_FORMAT", f"Unsupported format: {chosen}")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        if chosen == "DOCX":
            import docx

            document = docx.Document()
            title = str(payload.get("title") or "Case document")
            document.add_heading(title, level=0)
            subtitle = str(payload.get("subtitle") or "")
            if subtitle:
                document.add_paragraph(subtitle)
            for paragraph in str(payload.get("content") or "").split("\n\n"):
                if paragraph.strip():
                    document.add_paragraph(paragraph.strip())
            document.save(str(target))
        elif chosen == "XLSX":
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill

            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Document"
            sheet.append([str(payload.get("title") or "Case data")])
            sheet["A1"].font = Font(bold=True, size=14)
            headers = payload.get("headers") or []
            rows = payload.get("rows") or []
            if isinstance(headers, list) and headers:
                sheet.append([str(item) for item in headers])
                for cell in sheet[2]:
                    cell.font = Font(bold=True, color="FFFFFF")
                    cell.fill = PatternFill("solid", fgColor="1F4E79")
            if isinstance(rows, list):
                for row in rows[:5000]:
                    values = row if isinstance(row, list) else [row]
                    sheet.append([item if isinstance(item, (int, float, str)) else str(item) for item in values])
            workbook.save(str(target))
        elif chosen == "PDF":
            body = html.escape(str(payload.get("content") or "")).replace("\n", "<br/>")
            title = html.escape(str(payload.get("title") or "Case document"))
            page = (
                '<!doctype html><html><head><meta charset="utf-8"/><style>'
                "@page { size: A4; margin: 46pt; }"
                "body { font-family: Helvetica, Arial, sans-serif; color: #1f2937; "
                "font-size: 11pt; line-height: 1.5; }"
                "h1 { color: #0f172a; font-size: 22pt; margin: 0 0 10pt; }"
                "</style></head><body>"
                f"<h1>{title}</h1><p>{body or '&nbsp;'}</p></body></html>"
            )
            try:
                from weasyprint import HTML

                HTML(string=page).write_pdf(str(target))
            except Exception:
                _reportlab_pdf(payload, target)
        else:
            target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except DocumentError:
        raise
    except Exception:
        raise DocumentError(
            "DOCUMENT_COMPILE_FAILED", "The document could not be generated.", 500
        ) from None
    if not target.is_file() or target.stat().st_size == 0:
        raise DocumentError("DOCUMENT_COMPILE_FAILED", "The compiler produced an empty file.", 500)
    data = target.read_bytes()
    return CompiledDocument(
        path=target,
        file_name=target.name,
        format=chosen,
        mime_type=MIME_BY_FORMAT[chosen],
        size=len(data),
        document_hash=sha256_hex(data),
    )


def compile_document(
    *,
    fmt: str,
    template_data: bytes,
    schema: dict[str, Any],
    payload: dict[str, Any],
    target: Path,
) -> CompiledDocument:
    chosen = (fmt or "").upper()
    if chosen not in DOCUMENT_FORMATS:
        raise DocumentError("UNSUPPORTED_DOCUMENT_FORMAT", f"Unsupported format: {chosen}")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        if chosen == "DOCX":
            _docx_compile(template_data, schema, payload, target)
        elif chosen == "XLSX":
            _xlsx_compile(template_data, schema, payload, target)
        elif chosen == "PDF":
            _pdf_compile(template_data, schema, payload, target)
        else:
            _json_compile(template_data, schema, payload, target)
    except DocumentError:
        raise
    except Exception:
        raise DocumentError(
            "DOCUMENT_COMPILE_FAILED",
            "The document could not be compiled from that template.",
            500,
        ) from None
    if not target.is_file() or target.stat().st_size == 0:
        raise DocumentError("DOCUMENT_COMPILE_FAILED", "The compiler produced an empty file.", 500)
    data = target.read_bytes()
    return CompiledDocument(
        path=target,
        file_name=target.name,
        format=chosen,
        mime_type=MIME_BY_FORMAT[chosen],
        size=len(data),
        document_hash=sha256_hex(data),
    )


def render_filename(
    pattern: str,
    *,
    fmt: str,
    payload: dict[str, Any],
    case_input: dict[str, Any],
) -> str:
    """PATTERN mode: fill the user's pattern, then sanitize and add the extension."""
    source = _render_text(
        pattern or "document",
        {**case_input, **payload},
    )
    return with_extension(safe_filename_stem(source), fmt)


def preview_document(
    fmt: str, data: bytes, *, max_chars: int = PREVIEW_MAX_CHARS
) -> dict[str, Any]:
    """Plain text of a stored document, for an on-screen preview.

    The binary is read, never changed. The text is capped so a large file does
    not flood the browser; `truncated` says whether the rest was left out.
    """
    chosen = (fmt or "").upper()
    if not data:
        raise DocumentError("DOCUMENT_EMPTY", "That file is empty.")
    try:
        if chosen == "DOCX":
            import docx

            document = docx.Document(io.BytesIO(data))
            parts = [p.text for p in document.paragraphs if p.text.strip()]
            for table in document.tables:
                for row in table.rows:
                    cells = [cell.text.strip() for cell in row.cells]
                    if any(cells):
                        parts.append(" | ".join(cells))
            text = "\n".join(parts)
        elif chosen == "XLSX":
            from openpyxl import load_workbook

            workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            parts: list[str] = []
            try:
                for sheet in workbook.worksheets:
                    parts.append(f"[{sheet.title}]")
                    for index, row in enumerate(sheet.iter_rows(values_only=True)):
                        if index >= 60:
                            parts.append("…")
                            break
                        cells = ["" if value is None else str(value) for value in row]
                        if any(cell.strip() for cell in cells):
                            parts.append(" | ".join(cells))
            finally:
                workbook.close()
            text = "\n".join(parts)
        elif chosen == "PDF":
            pages, _used = _pdf_text_fitz(data)
            if not pages:
                pages = _pdf_text_pypdf(data)
            text = "\n".join(str(page.get("text") or "") for page in pages).strip()
        elif chosen == "JSON":
            try:
                value = json.loads(data.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise DocumentError("JSON_INVALID", "That JSON file could not be read.") from None
            text = json.dumps(value, ensure_ascii=False, indent=2)
        else:
            raise DocumentError(
                "UNSUPPORTED_DOCUMENT_FORMAT", f"Unsupported format: {chosen}"
            )
    except DocumentError:
        raise
    except Exception:
        raise DocumentError(
            "DOCUMENT_PREVIEW_FAILED", "That document could not be read for a preview.", 422
        ) from None
    text = (text or "").strip() or "This document has no readable text."
    return {
        "format": chosen,
        "text": text[:max_chars],
        "truncated": len(text) > max_chars,
    }


def remove_tree(path: Path) -> None:
    """Small helper used by tests and cleanup; never called on arbitrary roots."""
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


__all__ = [
    "CompiledDocument",
    "DOCUMENT_FORMATS",
    "DocumentError",
    "EXTENSION_BY_FORMAT",
    "FORMAT_BY_EXTENSION",
    "LEGACY_DEFAULT_PATTERN",
    "MAX_TEMPLATE_BYTES",
    "MIME_BY_FORMAT",
    "NAMING_AUTO",
    "NAMING_PATTERN",
    "SUGGESTED_FILENAME_KEY",
    "auto_document_name",
    "compile_custom_document",
    "compile_document",
    "custom_schema",
    "echoes_the_shape",
    "extract_template_schema",
    "fallback_payload",
    "format_from_filename",
    "managed_root",
    "naming_mode",
    "preview_document",
    "remove_stored_file",
    "render_filename",
    "request_subject",
    "resolve_stored_path",
    "safe_filename_stem",
    "schema_prompt",
    "store_file",
    "strip_document_extension",
    "synthesize_custom_payload",
    "synthesize_payload",
    "take_suggested_filename",
    "with_extension",
]
