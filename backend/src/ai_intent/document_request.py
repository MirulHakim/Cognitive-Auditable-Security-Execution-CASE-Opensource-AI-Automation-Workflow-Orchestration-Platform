"""CASE — deterministic document format request understanding.

The parser recognises explicit requests for the seven supported custom document
formats and builds a grounded payload for the existing compilers.  It never
uploads a file, never bypasses Gate 1 and never invents case facts: missing data
is represented honestly as "Not provided" or omitted, and an unsupported or
ambiguous format returns a clear clarification/error instead of a substitute.
"""

from __future__ import annotations

import base64
import io
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .spreadsheet import CLARIFICATION_QUESTION as SPREADSHEET_CLARIFICATION_QUESTION

SUPPORTED_DOCUMENT_FORMATS = ("PDF", "DOCX", "XLSX", "CSV", "PPTX", "HTML", "JSON")

# One authoritative precedence order for the requested output format.  Callers
# pass the evidence they hold and `resolve_requested_format` picks the winner in
# code, never by model interpretation.
FORMAT_SOURCE_CURRENT_INSTRUCTION = "CURRENT_INSTRUCTION"
FORMAT_SOURCE_CLARIFICATION_ANSWER = "CLARIFICATION_ANSWER"
FORMAT_SOURCE_CONFIRMED_REQUEST = "CONFIRMED_REQUEST"
FORMAT_SOURCE_TEMPLATE = "TEMPLATE_CONFIGURATION"
FORMAT_SOURCE_DEFAULT = "SYSTEM_DEFAULT"
FORMAT_SOURCE_AI_INFERENCE = "AI_INFERENCE"
_SUPPORTED_FORMAT_CHOICES = (
    ", ".join(SUPPORTED_DOCUMENT_FORMATS[:-1])
    + " or "
    + SUPPORTED_DOCUMENT_FORMATS[-1]
)
FORMAT_LABELS = {
    "PDF": "PDF document",
    "XLSX": "Excel workbook",
    "DOCX": "Word document",
    "CSV": "CSV file",
    "PPTX": "PowerPoint presentation",
    "HTML": "HTML document",
    "JSON": "JSON document",
}
DEFAULT_TITLES = {
    "PDF": "PDF Report",
    "XLSX": "Excel Workbook",
    "DOCX": "Word Document",
    "CSV": "CSV Data",
    "PPTX": "PowerPoint Presentation",
    "HTML": "HTML Document",
    "JSON": "JSON Document",
}

SUPPORTED_FORMATS_QUESTION = (
    f"Which format should I generate? Choose {_SUPPORTED_FORMAT_CHOICES}."
)
UNSUPPORTED_FORMAT_MESSAGE = (
    "That output format is not supported. "
    f"Choose {_SUPPORTED_FORMAT_CHOICES}."
)
AMBIGUOUS_FORMAT_MESSAGE = (
    "More than one document format was requested. "
    f"Choose one format: {_SUPPORTED_FORMAT_CHOICES}."
)


@dataclass(frozen=True, slots=True)
class FormatResolution:
    """The authoritative requested output format and the rule that chose it."""

    format: str | None
    source: str | None = None
    needs_clarification: bool = False
    unsupported: bool = False
    question: str | None = None
    error_code: str | None = None


def _normalize_format_value(value: str | None) -> str | None:
    text = str(value or "").strip()[:100]
    if not text:
        return None
    upper = text.upper()
    if upper in SUPPORTED_DOCUMENT_FORMATS:
        return upper
    status, detected = parse_format_choice(text)
    return detected if status == "supported" else None


def resolve_requested_format(
    *,
    current_formats: Any = (),
    clarification_answer: str | None = None,
    clarification_status: str | None = None,
    confirmed_format: str | None = None,
    template_format: str | None = None,
    default_format: str | None = None,
    ai_format: str | None = None,
    unsupported: bool = False,
    ambiguous: bool = False,
) -> FormatResolution:
    """Resolve the requested output format using the fixed CASE precedence.

    1. An explicit format in the current user instruction.
    2. An explicit answer to an active format clarification.
    3. A previously confirmed explicit format for the same active request.
    4. The configured output format of an applicable template.
    5. The documented system default.
    6. An AI-inferred format.
    """
    if unsupported:
        return FormatResolution(
            None,
            unsupported=True,
            needs_clarification=True,
            question=UNSUPPORTED_FORMAT_MESSAGE,
            error_code="UNSUPPORTED_DOCUMENT_FORMAT",
        )
    current: list[str] = []
    for item in current_formats or ():
        candidate = str(item or "").strip().upper()
        if candidate in SUPPORTED_DOCUMENT_FORMATS and candidate not in current:
            current.append(candidate)
    if len(current) > 1 or ambiguous:
        return FormatResolution(
            None,
            needs_clarification=True,
            question=AMBIGUOUS_FORMAT_MESSAGE,
            error_code="DOCUMENT_FORMAT_AMBIGUOUS",
        )
    if len(current) == 1:
        return FormatResolution(current[0], FORMAT_SOURCE_CURRENT_INSTRUCTION)

    if clarification_answer is not None or clarification_status is not None:
        flat_answer = _flat(clarification_answer or "")
        found = detect_document_formats(flat_answer)
        if len(found) > 1 or clarification_status == "ambiguous":
            return FormatResolution(
                None,
                needs_clarification=True,
                question=AMBIGUOUS_FORMAT_MESSAGE,
                error_code="DOCUMENT_FORMAT_AMBIGUOUS",
            )
        if len(found) == 1:
            return FormatResolution(found[0], FORMAT_SOURCE_CLARIFICATION_ANSWER)
        if clarification_status == "unsupported" or _UNSUPPORTED_WORD.search(flat_answer):
            return FormatResolution(
                None,
                unsupported=True,
                needs_clarification=True,
                question=UNSUPPORTED_FORMAT_MESSAGE,
                error_code="UNSUPPORTED_DOCUMENT_FORMAT",
            )
        return FormatResolution(
            None,
            needs_clarification=True,
            question=SUPPORTED_FORMATS_QUESTION,
            error_code="DOCUMENT_FORMAT_REQUIRED",
        )

    for value, source in (
        (confirmed_format, FORMAT_SOURCE_CONFIRMED_REQUEST),
        (template_format, FORMAT_SOURCE_TEMPLATE),
        (default_format, FORMAT_SOURCE_DEFAULT),
        (ai_format, FORMAT_SOURCE_AI_INFERENCE),
    ):
        chosen = _normalize_format_value(value)
        if chosen:
            return FormatResolution(chosen, source)
    return FormatResolution(
        None,
        needs_clarification=True,
        question=SUPPORTED_FORMATS_QUESTION,
        error_code="DOCUMENT_FORMAT_REQUIRED",
    )

_CONTENT_QUESTIONS = {
    "PDF": (
        "What should this PDF document contain? Please include the title, main "
        "points, and any sections, tables, or details you want."
    ),
    "DOCX": (
        "What should this Word document contain? Please include the title, main "
        "points, and any sections, tables, or details you want."
    ),
    "XLSX": SPREADSHEET_CLARIFICATION_QUESTION,
    "CSV": (
        "What should the CSV file contain? Please include the column names and "
        "data rows you want."
    ),
    "PPTX": (
        "What should this PowerPoint presentation contain? Please include the "
        "slide topics and key points you want."
    ),
    "HTML": (
        "What should this HTML document contain? Please include the title, "
        "headings, paragraphs, lists, or details you want."
    ),
    "JSON": (
        "What should the JSON file contain? Please send the fields, values, or "
        "structured JSON data you want."
    ),
}

_REQUEST_VERB = re.compile(
    r"\b(?:create|make|generate|build|produce|prepare|export|give|send|need|want|"
    r"convert|turn|change|switch|update|replace|save|download|provide|render|"
    r"write|put|draft|compile|return|deliver|organi[sz]e|summari[sz]e|"
    r"extract|translate|read)\b",
    re.I,
)
_CREATE_VERB = re.compile(
    r"\b(?:create|make|generate|build|produce|prepare|export|write|draft|"
    r"compile|save|download|render|provide|need|want|give)\b",
    re.I,
)
_STRONG_CREATE_VERB = re.compile(
    r"\b(?:create|make|generate|build|produce|prepare|export|write|draft|"
    r"compile|save|download|render)\b",
    re.I,
)
_DOCUMENT_NOUN = re.compile(
    r"\b(?:report|document|file|presentation|slide\s*deck|slides?|spreadsheet|"
    r"workbook|worksheet|letter|invoice|proposal|resume|cv)\b",
    re.I,
)
_WORKFLOW_WORD = re.compile(
    r"\b(?:workflow|template|automation|automate|trigger|when|whenever|if)\b",
    re.I,
)


def _ignore_word_in_idiom(match: re.Match[str], flat: str) -> bool:
    if match.group(0).casefold() != "word":
        return False
    before = flat[max(0, match.start() - 16) : match.start()]
    after = flat[match.end() : match.end() + 16]
    if re.search(r"\bin\s+(?:a|other|one)\s*$", before, re.I):
        return True
    if re.search(r"\bfor\s*$", before, re.I):
        return True
    if re.match(r"\s+(?:for\s+word|of\s+mouth)\b", after, re.I):
        return True
    if re.search(
        r"\b(?:the|this|that|my|our|your|its|his|her|their)\s*$",
        before,
        re.I,
    ) and not _STRONG_CREATE_VERB.search(flat):
        return True
    return False


def _ignore_excel_as_verb(match: re.Match[str], flat: str) -> bool:
    if match.group(0).casefold() != "excel":
        return False
    after = flat[match.end() : match.end() + 24]
    return bool(re.match(r"\s+(?:at|in|on)\b", after, re.I))


def _ignore_existing_presentation(match: re.Match[str], flat: str) -> bool:
    word = match.group(0).casefold()
    if word not in {"presentation", "presentations"}:
        return False
    before = flat[max(0, match.start() - 48) : match.start()]
    if re.search(
        r"\b(?:attend|attending|watch|watching|view|viewing|join|joined|see|"
        r"during|at)\s+(?:the\s+|a\s+|an\s+)?$",
        before,
        re.I,
    ):
        return True
    return bool(
        re.search(
            r"\b(?:the|this|that|our|their|my|your|its|his|her)\s*$",
            before,
            re.I,
        )
        and not _STRONG_CREATE_VERB.search(flat)
    )


def _ignore_sliding_verb(match: re.Match[str], flat: str) -> bool:
    word = match.group(0).casefold()
    if word not in {"slide", "slides"}:
        return False
    after = flat[match.end() : match.end() + 24]
    if re.match(
        r"\s+(?:open|opened|shut|closed|across|down|up|into|through|out|"
        r"back|aside|over|under|along)\b",
        after,
        re.I,
    ):
        return True
    before = flat[max(0, match.start() - 32) : match.start()]
    return bool(
        re.search(
            r"\b(?:the|this|that|our|their|my|your|its|his|her)\s*$",
            before,
            re.I,
        )
        and not _STRONG_CREATE_VERB.search(flat)
    )


# Explicit format keywords are checked first.  When one is present, a generic
# noun such as "report" ("Generate a PDF report") does not create a conflicting
# DOCX request; the explicit format wins.
_EXPLICIT_FORMATS: tuple[tuple[str, re.Pattern[str], Any], ...] = (
    (
        "DOCX",
        re.compile(
            r"\b(?:docx|docs?|microsoft\s+word|"
            r"word\s+(?:document|file|report|letter|processor)|word)\b",
            re.I,
        ),
        _ignore_word_in_idiom,
    ),
    (
        "PDF",
        re.compile(r"\b(?:pdfs?|portable\s+documents?)\b", re.I),
        None,
    ),
    (
        "XLSX",
        re.compile(
            r"\b(?:excel|xlsx|spreadsheets?|workbooks?|worksheets?)\b", re.I
        ),
        _ignore_excel_as_verb,
    ),
    (
        "CSV",
        re.compile(
            r"\b(?:csvs?|comma[-\s]?separated\s+values?|"
            r"comma[-\s]?delimited(?:\s+values?)?)\b",
            re.I,
        ),
        None,
    ),
    (
        "PPTX",
        re.compile(
            r"\b(?:power\s*point|powerpoint|pptx?|presentations?|slideshows?|"
            r"slide\s+shows?|slide\s*decks?|slides?)\b",
            re.I,
        ),
        lambda match, flat: (
            _ignore_existing_presentation(match, flat)
            or _ignore_sliding_verb(match, flat)
        ),
    ),
    (
        "HTML",
        re.compile(r"\b(?:html|web\s*page|webpages?)\b", re.I),
        None,
    ),
    ("JSON", re.compile(r"\bjson\b", re.I), None),
)

_GENERIC_DOCX = re.compile(r"\bdocuments?\b|\breports?\b", re.I)


def _ignore_generic_docx_verb(match: re.Match[str], flat: str) -> bool:
    word = match.group(0).casefold()
    start, end = match.span()
    before = flat[max(0, start - 48) : start]
    after = flat[end : end + 28]
    if re.search(
        r"\b(?:attached|uploaded|existing|source|above|previous|following)"
        r"\s+(?:the\s+)?$",
        before,
        re.I,
    ):
        return True
    if re.search(
        r"\b(?:this|that|these|those|the|my|our|your|his|her|their)"
        r"\s+(?:the\s+)?$",
        before,
        re.I,
    ) and not _STRONG_CREATE_VERB.search(before):
        return True
    if word in {"document", "documents", "report", "reports"} and re.match(
        r"\s+(?:the|a|an|any|all|each|every|your|our|its|him|her|them|it|"
        r"this|that|these|those)\b",
        after,
        re.I,
    ):
        # "document the incident" / "reports a blocked drain" are actions, not
        # a request to create a DOCX.  A creation verb keeps the noun reading.
        if not _CREATE_VERB.search(before):
            return True
    return False


_SOURCE_FORMAT_WORD = (
    r"(?:excel|word|power\s*point|powerpoint|pdfs?|docs?|docx?|pptx?|xlsx?|"
    r"spreadsheets?|workbooks?|worksheets?|presentations?|slideshows?|slides?|"
    r"csvs?|html|json)\s+"
)
_SOURCE_FORMAT_PREFIX = re.compile(
    r"(?:\b(?:from|based\s+on|source(?:\s+is)?|input(?:\s+is)?)\s+"
    r"(?:(?:the|an?|my|our|this|that|these|those)\s+)?"
    r"(?:(?:attached|uploaded|provided)\s+)?"
    rf"(?:{_SOURCE_FORMAT_WORD}){{0,3}}"
    r"|\b(?:attached|uploaded|provided)\s+"
    rf"(?:{_SOURCE_FORMAT_WORD}){{0,3}})$",
    re.I,
)
_USING_FORMAT_PREFIX = re.compile(
    r"\busing\s+"
    r"(?:(?:the|an?|my|our|this|that|these|those)\s+)?"
    r"(?:(?:attached|uploaded|provided)\s+)?"
    rf"(?:{_SOURCE_FORMAT_WORD}){{0,3}}$",
    re.I,
)
_REJECTED_FORMAT_PREFIX = re.compile(
    r"\b(?:instead\s+of|rather\s+than|not)\s+"
    r"(?:(?:the|an?|my|our|this|that|these|those)\s+)?"
    r"(?:(?:attached|uploaded|provided)\s+)?$",
    re.I,
)
_CONVERSION_VERB = re.compile(
    r"\b(?:convert|change|turn|switch|transform|export)\b", re.I
)


def _has_other_explicit_format(flat: str, start: int, end: int) -> bool:
    for _, other_pattern, _ in _EXPLICIT_FORMATS:
        for other in other_pattern.finditer(flat):
            if other.start() >= end or other.end() <= start:
                return True
    return False


def _ignore_source_format(match: re.Match[str], flat: str) -> bool:
    # "using PDF format" names the output format, not a source attachment.
    after = flat[match.end() : match.end() + 24]
    if re.match(r"\s+(?:file\s+)?formats?\b", after, re.I):
        return False
    before = flat[max(0, match.start() - 64) : match.start()]
    if _SOURCE_FORMAT_PREFIX.search(before):
        return True
    if _REJECTED_FORMAT_PREFIX.search(before):
        return True
    # "Convert PDF to Excel" / "Turn this PDF into Word": the source format
    # before to/into is not the requested output format.
    if (
        _CONVERSION_VERB.search(before)
        and re.match(r"\s+(?:to|into)\s+", after, re.I)
        and _has_other_explicit_format(flat, match.start(), match.end())
    ):
        return True
    using_prefix = list(_USING_FORMAT_PREFIX.finditer(before))
    if not using_prefix:
        return False
    using_segment = before[using_prefix[-1].start() :]
    if re.search(r"\b(?:attached|uploaded|provided|source|input)\b", using_segment, re.I):
        return True
    # "convert using Word" and "report using PowerPoint" name output formats
    # unless the sentence already names another output format ("Create a PDF
    # using Excel").
    return _has_other_explicit_format(flat, match.start(), match.end())


def _format_match_is_output(
    match: re.Match[str], flat: str, ignore: Any = None
) -> bool:
    if _ignore_source_format(match, flat):
        return False
    return ignore is None or not ignore(match, flat)


def _format_matches(
    pattern: re.Pattern[str], flat: str, ignore: Any = None
) -> int | None:
    for match in pattern.finditer(flat):
        if _format_match_is_output(match, flat, ignore):
            return match.start()
    return None


def _detect_explicit_formats(flat: str) -> list[str]:
    found: list[tuple[int, str]] = []
    for fmt, pattern, ignore in _EXPLICIT_FORMATS:
        position = _format_matches(pattern, flat, ignore)
        if position is not None:
            found.append((position, fmt))
    found.sort(key=lambda item: (item[0], item[1]))
    return list(dict.fromkeys(fmt for _, fmt in found))


def detect_document_formats(text: str) -> list[str]:
    """Return the supported document formats named in a request, in text order.

    Explicit format words win over generic document words: "Generate a PDF
    report" names only PDF, while "Generate a PDF and DOCX report" names both
    so the caller can ask for one deterministic choice.
    """
    flat = _flat(text)
    if not flat:
        return []
    explicit = _detect_explicit_formats(flat)
    if explicit:
        return explicit
    if _format_matches(_GENERIC_DOCX, flat, _ignore_generic_docx_verb) is not None:
        return ["DOCX"]
    return []


def detect_document_format(text: str) -> str | None:
    """Return one detected format, or None when none or more than one match."""
    formats = detect_document_formats(text)
    return formats[0] if len(formats) == 1 else None


_UNSUPPORTED_FORMAT = (
    r"(?:markdown|md|txt|text\s+file|plain\s+text|rtf|odf|odt|odp|ods|xml|yaml|yml|"
    r"zip|png|jpe?g|gif|svg|mp3|mp4|wav|xls)"
)
_UNSUPPORTED_PATTERNS = (
    re.compile(
        rf"\b(?:generate|create|make|build|produce|prepare|export|save|convert|"
        rf"turn|write|render)\s+(?:me\s+)?(?:an?\s+|the\s+)?{_UNSUPPORTED_FORMAT}\b",
        re.I,
    ),
    re.compile(
        rf"\b(?:as|in|into|to)\s+(?:an?\s+)?{_UNSUPPORTED_FORMAT}"
        r"(?:\s+(?:file|format|document|report|presentation|workbook|"
        r"spreadsheet|image))?\b",
        re.I,
    ),
    re.compile(
        rf"\b{_UNSUPPORTED_FORMAT}\s+"
        r"(?:file|format|document|report|presentation|workbook|spreadsheet)\b",
        re.I,
    ),
)

_MISSING_FORMAT_PATTERN = re.compile(
    r"\b(?:generate|create|make|build|produce|prepare|export|save|convert|turn|"
    r"write|render)\s+(?:me\s+)?(?:an?\s+|the\s+)?(?:[\w-]+\s+){0,3}"
    r"(?:report|document|file|presentation|slide\s*deck|spreadsheet|workbook|"
    r"worksheet|letter|invoice|proposal|resume|cv)\b",
    re.I,
)
_UNSUPPORTED_WORD = re.compile(rf"\b{_UNSUPPORTED_FORMAT}\b", re.I)
_SOURCE_PROCESS_VERB = re.compile(
    r"\b(?:summari[sz]e|convert|extract|translate|read)\b", re.I
)
_SOURCE_FILE_EXTENSIONS = {
    ".pdf",
    ".docx",
    ".xlsx",
    ".csv",
    ".txt",
    ".jpg",
    ".jpeg",
    ".png",
}
_SOURCE_FILE_MIMES = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "text/csv",
        "application/csv",
        "text/plain",
        "image/jpeg",
        "image/png",
    }
)


def _attachment_field(item: Any, *names: str) -> Any:
    if isinstance(item, Mapping):
        for name in names:
            value = item.get(name)
            if value not in (None, ""):
                return value
        return None
    for name in names:
        value = getattr(item, name, None)
        if value not in (None, ""):
            return value
    return None


def document_source_attachment_names(attachments: Any) -> tuple[str, ...]:
    """Return readable source file names from attachment metadata only."""
    names: list[str] = []
    for item in attachments or ():
        name = str(
            _attachment_field(item, "filename", "fileName", "file_name") or ""
        ).strip()
        mime = str(
            _attachment_field(item, "mime_type", "mimeType") or ""
        ).strip().lower()
        lowered = name.lower()
        if any(lowered.endswith(ext) for ext in _SOURCE_FILE_EXTENSIONS) or mime in _SOURCE_FILE_MIMES:
            if name and name not in names:
                names.append(name)
    return tuple(names)


_INPUT_EXTENSION_FORMATS = {
    ".pdf": "PDF",
    ".docx": "DOCX",
    ".doc": "DOC",
    ".xlsx": "XLSX",
    ".xls": "XLS",
    ".csv": "CSV",
    ".pptx": "PPTX",
    ".ppt": "PPT",
    ".html": "HTML",
    ".htm": "HTML",
    ".json": "JSON",
    ".txt": "TXT",
    ".md": "MD",
    ".jpg": "JPG",
    ".jpeg": "JPG",
    ".png": "PNG",
}
_INPUT_MIME_FORMATS = {
    "application/pdf": "PDF",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "DOCX",
    "application/msword": "DOC",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "XLSX",
    "application/vnd.ms-excel": "XLS",
    "text/csv": "CSV",
    "application/csv": "CSV",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "PPTX",
    "application/vnd.ms-powerpoint": "PPT",
    "text/html": "HTML",
    "application/json": "JSON",
    "text/plain": "TXT",
    "image/jpeg": "JPG",
    "image/png": "PNG",
}


def input_document_format(attachments: Any) -> str | None:
    """Format of the uploaded source file, read from metadata only.

    This value never decides the requested output format; it only records what
    the source document was so the two stay distinct throughout a run.
    """
    for item in attachments or ():
        name = str(
            _attachment_field(item, "filename", "fileName", "file_name") or ""
        ).strip().lower()
        if "." in name:
            suffix = "." + name.rsplit(".", 1)[-1]
            if suffix in _INPUT_EXTENSION_FORMATS:
                return _INPUT_EXTENSION_FORMATS[suffix]
        mime = str(
            _attachment_field(item, "mime_type", "mimeType") or ""
        ).strip().lower().split(";", 1)[0].strip()
        if mime in _INPUT_MIME_FORMATS:
            return _INPUT_MIME_FORMATS[mime]
    return None


def explicit_document_formats(text: str) -> list[str]:
    """Supported formats named by an explicit format word, in text order."""
    return _detect_explicit_formats(_flat(text))


def refers_to_source_document(text: str) -> bool:
    """Whether the instruction asks CASE to process an attached source file."""
    flat = _flat(text)
    if not flat:
        return False
    return bool(_SOURCE_PROCESS_VERB.search(flat))


def parse_format_change(text: str) -> str | None:
    """Return the format of a short change instruction for an active request.

    "Actually, make it a Word document instead" names a format and no new
    content.  A new request such as "Create a Word document about expenses"
    carries substantive content and returns None, so rule 5 (a new request
    never inherits the old pending request) still holds.
    """
    flat = _flat(text)
    if not flat:
        return None
    if _unsupported_format(flat):
        return None
    formats = detect_document_formats(flat)
    if len(formats) != 1:
        return None
    if _format_change_content_words(flat):
        return None
    return formats[0]


def parse_format_choice(text: str) -> tuple[str, str | None]:
    """Classify a reply to a format question.

    Returns ``(status, format)`` where status is supported, unsupported,
    ambiguous or invalid.  Unsupported names such as ODF are never mapped to a
    supported format.
    """
    flat = _flat(text)
    if not flat:
        return "invalid", None
    formats = detect_document_formats(flat)
    if len(formats) == 1:
        return "supported", formats[0]
    if len(formats) > 1:
        return "ambiguous", None
    if _UNSUPPORTED_WORD.search(flat):
        return "unsupported", None
    return "invalid", None


def with_selected_format(text: str, fmt: str) -> str:
    """Keep the request content and replace conflicting formats with one choice."""
    flat = _flat(text)
    selected_format = str(fmt).strip().upper()
    spans: list[tuple[int, int]] = []
    for detected, pattern, ignore in _EXPLICIT_FORMATS:
        if detected == selected_format:
            continue
        spans.extend(
            match.span()
            for match in pattern.finditer(flat)
            if _format_match_is_output(match, flat, ignore)
        )
    pieces: list[str] = []
    cursor = 0
    for start, end in sorted(spans):
        if end <= cursor:
            continue
        if start > cursor:
            pieces.append(flat[cursor:start])
            pieces.append(" ")
        cursor = max(cursor, end)
    pieces.append(flat[cursor:])
    cleaned = " ".join("".join(pieces).split())
    selected = f"Use {selected_format} format."
    return f"{cleaned}\n{selected}" if cleaned else selected

_LIST_MARKER = re.compile(
    r"\b(?:containing|with|including|having|covering|featuring)\s+(.+?)(?:\.(?!\w)|$)",
    re.I,
)
_TOPIC_AFTER_ABOUT = re.compile(
    r"\b(?:about|on|for)\s+([A-Za-z][A-Za-z0-9 _-]{1,60})", re.I
)
_QUOTED_TITLE = re.compile(
    r"\b(?:titled|called|named|title\s*[:=])\s*[\"“”'‘’]([^\"“”'‘’]{2,80})[\"“”'‘’]",
    re.I,
)
_PLAIN_TITLE = re.compile(
    r"\b(?:titled|called|named|title\s*[:=])\s+([A-Za-z][A-Za-z0-9 _-]{2,80})"
    r"(?=\s+(?:about|with|containing|including|for)\b|[.;,\n]|$)",
    re.I,
)
_FEATURE_WORDS = frozenset(
    {
        "title",
        "titles",
        "summary",
        "summaries",
        "section",
        "sections",
        "table",
        "tables",
        "image",
        "images",
        "picture",
        "pictures",
        "photo",
        "photos",
        "chart",
        "charts",
        "heading",
        "headings",
        "paragraph",
        "paragraphs",
        "bullet",
        "bullets",
        "bullet point",
        "bullet points",
        "list",
        "lists",
        "text",
        "css",
        "styling",
        "style",
        "styles",
        "custom css styling",
    }
)
_NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}
_NUMERIC = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?$")
_PIPE_LINE = re.compile(r"^\s*\|.+\|\s*$")


@dataclass(frozen=True, slots=True)
class DocumentRequest:
    intent: bool
    complete: bool
    format: str | None = None
    question: str | None = None
    payload: dict[str, Any] | None = None
    title: str | None = None
    error_code: str | None = None


def _flat(text: str) -> str:
    return " ".join(str(text or "").split())


def _clean_phrase(value: str) -> str:
    text = str(value or "").strip().strip("`'\"“”‘’").strip(" .:;-–—")
    text = re.sub(r"^(?:and|&|a|an|the)\s+", "", text, flags=re.I).strip()
    text = re.sub(r"\s+(?:and|&)$", "", text, flags=re.I).strip()
    return text


def _title_phrase(value: str) -> str:
    text = _clean_phrase(value)
    if not text:
        return ""
    # Keep short phrases readable without changing identifiers or inline data.
    return " ".join(word[:1].upper() + word[1:] if word else word for word in text.split())


# Words that name the container/request rather than the document content.  A
# request with only these words ("Create an Excel sheet.", "Generate a PDF.")
# still knows its format but must ask what the document should contain.
_CONTENT_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "this",
        "that",
        "these",
        "those",
        "some",
        "any",
        "all",
        "my",
        "our",
        "your",
        "me",
        "i",
        "we",
        "you",
        "please",
        "can",
        "could",
        "would",
        "will",
        "create",
        "make",
        "generate",
        "build",
        "produce",
        "prepare",
        "export",
        "give",
        "send",
        "need",
        "want",
        "convert",
        "turn",
        "save",
        "download",
        "provide",
        "render",
        "write",
        "put",
        "draft",
        "compile",
        "organize",
        "organise",
        "summarize",
        "summarise",
        "as",
        "in",
        "to",
        "into",
        "of",
        "for",
        "about",
        "on",
        "with",
        "from",
        "and",
        "or",
        "containing",
        "including",
        "having",
        "covering",
        "featuring",
        "titled",
        "called",
        "named",
        "new",
        "simple",
        "basic",
        "nice",
        "good",
        "proper",
        "complete",
        "full",
        "doc",
        "docs",
        "docx",
        "document",
        "documents",
        "word",
        "report",
        "reports",
        "file",
        "files",
        "pdf",
        "pdfs",
        "portable",
        "excel",
        "xlsx",
        "spreadsheet",
        "spreadsheets",
        "sheet",
        "sheets",
        "workbook",
        "workbooks",
        "worksheet",
        "worksheets",
        "csv",
        "csvs",
        "comma",
        "separated",
        "delimited",
        "values",
        "powerpoint",
        "power",
        "point",
        "ppt",
        "pptx",
        "presentation",
        "presentations",
        "slide",
        "slides",
        "slideshow",
        "show",
        "deck",
        "html",
        "web",
        "webpage",
        "webpages",
        "page",
        "json",
        "structured",
        "data",
        "details",
        "information",
        "content",
        "contents",
        "attached",
        "attachment",
        "attachments",
        "actually",
        "instead",
        "change",
        "changed",
        "switch",
        "update",
        "replace",
        "output",
        "format",
        "formats",
        "use",
        "using",
        "return",
        "deliver",
        "it",
        "its",
        "they",
        "them",
        "their",
    }
)
_SOURCE_REFERENCE = re.compile(
    r"\bfrom\s+(?:the\s+|an?\s+)?(?:attached\s+|uploaded\s+|provided\s+)?"
    r"(?:txt|text|csv|xlsx|pdf|docx|pptx|html|json|file|spreadsheets?|"
    r"workbooks?|worksheets?|presentations?|slideshows?|web\s*pages?)\b",
    re.I,
)


_FORMAT_CHANGE_STOPWORDS = frozenset(
    {
        "actually",
        "instead",
        "rather",
        "than",
        "change",
        "changed",
        "switch",
        "update",
        "replace",
        "output",
        "format",
        "formats",
        "use",
        "using",
        "keep",
        "please",
        "now",
        "sorry",
        "it",
        "its",
        "they",
        "them",
        "their",
    }
)


def _format_change_content_words(flat: str) -> list[str]:
    return [
        word
        for word in _content_words(flat)
        if word not in _FORMAT_CHANGE_STOPWORDS
    ]


def _content_words(flat: str) -> list[str]:
    text = re.sub(r"[^a-z0-9]+", " ", flat.casefold())
    return [
        word
        for word in text.split()
        if word
        and word not in _CONTENT_STOPWORDS
        and (len(word) > 1 or word.isdigit())
    ]


def _has_substantive_content(raw: str, flat: str) -> bool:
    if _SOURCE_REFERENCE.search(flat):
        return True
    if _QUOTED_TITLE.search(flat):
        return True
    if re.search(r"<[a-zA-Z][^>]*>", raw):
        return True
    if re.search(r"\{[^{}]*\S[^{}]*\}", raw, re.S):
        return True
    return bool(_content_words(flat))


def _missing_content_question(fmt: str) -> str:
    return _CONTENT_QUESTIONS.get(
        fmt, "What should this document contain? Please include the details you want."
    )


def _unsupported_format(flat: str) -> str | None:
    for pattern in _UNSUPPORTED_PATTERNS:
        for match in pattern.finditer(flat):
            prefix = flat[max(0, match.start() - 40) : match.start()]
            if re.search(
                r"\b(?:from|using|attached|source|input|of|read|based\s+on)\s+"
                r"(?:the\s+|an?\s+)?$",
                prefix,
                re.I,
            ):
                # "Generate a PDF from the attached TXT file" names a source,
                # not the requested output format.
                continue
            return match.group(0)
    return None


def _extract_topics(flat: str) -> list[str]:
    match = _LIST_MARKER.search(flat)
    if not match:
        return []
    raw = match.group(1)
    raw = re.sub(
        r"^(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
        r"(?:[A-Za-z]+\s+){0,2}slides?\s+containing\s+",
        "",
        raw,
        flags=re.I,
    )
    raw = re.sub(
        r"\s+in\s+(?:separate|different|individual|multiple)\s+"
        r"(?:worksheets?|sheets?|tabs?)\s*$",
        "",
        raw,
        flags=re.I,
    )
    raw = re.sub(r",\s*(?:and|&)\s+", ", ", raw, flags=re.I)
    parts = re.split(r"\s*,\s*|\s+(?:and|&)\s+", raw, flags=re.I)
    topics: list[str] = []
    for part in parts:
        cleaned = _clean_phrase(part)
        if not cleaned or len(cleaned) > 80:
            continue
        if cleaned.casefold() not in {item.casefold() for item in topics}:
            topics.append(cleaned)
    return topics[:8]


def _subject_topics(topics: list[str]) -> list[str]:
    return [topic for topic in topics if topic.casefold() not in _FEATURE_WORDS]


def _extract_title(flat: str, fmt: str) -> str:
    quoted = _QUOTED_TITLE.search(flat)
    if quoted:
        return _clean_phrase(quoted.group(1))[:100]
    plain = _PLAIN_TITLE.search(flat)
    if plain:
        return _clean_phrase(plain.group(1))[:100]
    about = _TOPIC_AFTER_ABOUT.search(flat)
    if about:
        candidate = _clean_phrase(about.group(1))
        candidate = re.split(r"\b(?:containing|with|including|for)\b", candidate, maxsplit=1, flags=re.I)[0]
        if candidate:
            return _title_phrase(candidate)[:100]
    return DEFAULT_TITLES.get(fmt, "Document")


def _parse_cell(value: str) -> Any:
    text = str(value or "").strip().strip("`'\"“”‘’")
    if not text:
        return ""
    if text.endswith(".") and _NUMERIC.fullmatch(text[:-1]):
        text = text[:-1]
    if _NUMERIC.fullmatch(text):
        return float(text) if "." in text else int(text)
    if text.casefold() in {"true", "false"}:
        return text.casefold() == "true"
    return text


def _split_list(raw: str) -> list[str]:
    text = re.sub(r",\s*(?:and|&)\s+", ", ", str(raw or "").strip(), flags=re.I)
    parts = re.split(r"\s*[,;]\s*|\s+(?:and|&)\s+", text, flags=re.I)
    result: list[str] = []
    for part in parts:
        cleaned = _clean_phrase(part)
        if cleaned:
            result.append(cleaned)
    return result


def _split_row(raw: str) -> list[Any]:
    text = str(raw or "").strip()
    text = re.sub(r"^(?:rows?|records?|entries)\s*\d*\s*[:=-]\s*", "", text, flags=re.I)
    text = re.sub(r"^(?:[-*•]|\d+[.)])\s+", "", text)
    text = text.strip().strip("`'\"“”‘’").strip(" .")
    if not text:
        return []
    if "|" in text:
        cells = [part.strip() for part in text.strip("|").split("|")]
    elif "\t" in text:
        cells = [part.strip() for part in text.split("\t")]
    else:
        cells = [part.strip() for part in text.split(",")]
    return [_parse_cell(cell) for cell in cells]


def _extract_explicit_table(text: str) -> tuple[list[str], list[list[Any]]]:
    flat = _flat(text)
    headers: list[str] = []
    header_match = re.search(
        r"\b(?:columns?|headers?|fields?)\b\s*"
        r"(?:are|is|include|includes|including|containing|named|called|:|=|-)?\s*"
        r"(.+?)(?=\b(?:rows?|records?|entries|data)\b|$)",
        flat,
        re.I,
    )
    if header_match:
        headers = _split_list(header_match.group(1))
    rows: list[list[Any]] = []
    row_match = re.search(
        r"\b(?:rows?|records?|entries|data)\b\s*"
        r"(?:are|is|include|includes|including|containing|:|=|-)?\s*(.+)$",
        text,
        re.I | re.S,
    )
    if row_match:
        raw = re.split(
            r"\n\s*(?:please|send|deliver|thank|thanks)\b",
            row_match.group(1),
            maxsplit=1,
            flags=re.I,
        )[0]
        raw = raw.strip().rstrip(".")
        if ";" in raw:
            segments = [part.strip() for part in raw.split(";") if part.strip()]
        elif "\n" in raw:
            segments = [part.strip() for part in raw.splitlines() if part.strip()]
        else:
            segments = [raw] if raw else []
        rows = [cells for segment in segments if (cells := _split_row(segment))]
    if not headers:
        pipe_lines = [
            line.strip()
            for line in text.splitlines()
            if _PIPE_LINE.match(line)
        ]
        if pipe_lines:
            first = _split_row(pipe_lines[0])
            headers = [str(cell) for cell in first if str(cell)]
            rows = [
                cells
                for line in pipe_lines[1:]
                if (cells := _split_row(line))
                and not all(re.fullmatch(r":?-{2,}:?", str(cell)) for cell in cells)
            ]
    return headers, rows


def _header_name(topic: str) -> str:
    text = _clean_phrase(topic)
    if not text:
        return "Item"
    words = text.split()
    if words:
        last = words[-1]
        lower = last.casefold()
        if lower.endswith("ies") and len(last) > 3:
            words[-1] = last[:-3] + "y"
        elif lower.endswith("s") and not lower.endswith("ss") and len(last) > 1:
            words[-1] = last[:-1]
    return _title_phrase(" ".join(words))


def _topics_headers(topics: list[str]) -> list[str]:
    names: list[str] = []
    for topic in _subject_topics(topics):
        name = _header_name(topic)
        if name and name.casefold() not in {item.casefold() for item in names}:
            names.append(name)
    return names[:8]


def _placeholder_png(title: str) -> str:
    """Build a small embedded illustration so a requested image is real."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (640, 360), (31, 78, 121))
    draw = ImageDraw.Draw(image)
    draw.rectangle((24, 24, 616, 336), outline=(191, 219, 254), width=4)
    draw.rectangle((60, 210, 180, 300), fill=(59, 130, 246))
    draw.rectangle((210, 160, 330, 300), fill=(96, 165, 250))
    draw.rectangle((360, 110, 480, 300), fill=(147, 197, 253))
    draw.ellipse((500, 80, 580, 160), fill=(253, 224, 71))
    label = "Generated illustration"
    draw.text((60, 48), label, fill=(255, 255, 255))
    draw.text((60, 72), str(title or "Document")[:48], fill=(219, 234, 254))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _image_block(title: str) -> dict[str, Any]:
    return {
        "type": "image",
        "data": _placeholder_png(title),
        "mimeType": "image/png",
        "width": 4.5,
        "align": "center",
        "alt": f"Generated illustration for {title or 'document'}",
    }


def _summary_text(flat: str) -> str:
    return (
        "This document was generated from the request: "
        f"{flat[:700]}"
    )


def _section_text(topic: str, flat: str) -> str:
    return (
        f"{_title_phrase(topic)} is included as requested. "
        f"Source request: {flat[:500]}"
    )


def _pdf_docx_html_payload(
    raw: str, flat: str, title: str, topics: list[str]
) -> dict[str, Any]:
    wants_details = bool(
        re.search(
            r"\b(?:summ(?:ary|aries|arise)|sections?|headings?|paragraphs?)\b",
            flat,
            re.I,
        )
    )
    explicit_headers, explicit_rows = _extract_explicit_table(raw)
    wants_table = bool(
        re.search(r"\btables?\b", flat, re.I) or explicit_headers or explicit_rows
    )
    wants_image = bool(re.search(r"\b(?:images?|pictures?|photos?|charts?|figures?)\b", flat, re.I))
    wants_bullets = bool(re.search(r"\b(?:bullets?|bullet\s+points?|lists?)\b", flat, re.I))
    wants_css = bool(re.search(r"\b(?:css|styling|styles?)\b", flat, re.I))
    multi_page = bool(re.search(r"\b(?:multi[- ]?page|multiple\s+pages|pages?)\b", flat, re.I))

    content: list[dict[str, Any]] = []
    content.append({"type": "heading", "level": 2, "text": "Summary"})
    content.append({"type": "paragraph", "text": _summary_text(flat)})
    if wants_details:
        content.append({"type": "heading", "level": 2, "text": "Sections"})
        sections = _subject_topics(topics) or ["Overview", "Details"]
        section_type = (
            "subheading"
            if re.search(r"\bheadings?\b", flat, re.I)
            else "heading"
        )
        for index, section in enumerate(sections[:6], start=1):
            content.append(
                {
                    "type": section_type,
                    "level": 3,
                    "text": _title_phrase(section),
                }
            )
            content.append(
                {
                    "type": "paragraph",
                    "text": _section_text(section, flat),
                }
            )
            if index == 1 and multi_page:
                content.append({"type": "pagebreak"})
    if wants_bullets:
        content.append({"type": "heading", "level": 2, "text": "Key Points"})
        points = _subject_topics(topics) or ["Overview", "Details", "Next steps"]
        content.append(
            {
                "type": "list",
                "ordered": False,
                "items": [_title_phrase(point) for point in points[:6]],
            }
        )
    if wants_table:
        headers = explicit_headers or ["Section", "Details"]
        rows = explicit_rows or [
            [
                _title_phrase(section),
                _section_text(section, flat)[:160],
            ]
            for section in (_subject_topics(topics) or ["Summary", "Details"])
        ][:6]
        content.append({"type": "table", "headers": headers, "rows": rows})
    if wants_image:
        content.append(_image_block(title))
    if multi_page and not any(block.get("type") == "pagebreak" for block in content):
        content.append({"type": "pagebreak"})
        content.append({"type": "paragraph", "text": "Additional details for this document."})

    payload: dict[str, Any] = {
        "title": title,
        "subtitle": "Generated from the request",
        "content": content,
    }
    if wants_css:
        payload["css"] = (
            "body{color:#1f2937;font-family:Arial,sans-serif;background:#ffffff}"
            "h1{color:#1f4e79}"
            "table{border-collapse:collapse;width:100%}"
            "th,td{border:1px solid #cbd5e1;padding:6px 8px;text-align:left}"
            "th{background:#f1f5f9}"
        )
    return payload


def _csv_payload(raw: str, title: str, topics: list[str]) -> dict[str, Any]:
    headers, rows = _extract_explicit_table(raw)
    if not headers:
        headers = _topics_headers(topics) or ["Item", "Details"]
    if not rows:
        rows = [["Not provided" for _ in headers]]
    return {"title": title, "headers": headers, "rows": rows}


def _slide_count(flat: str) -> int:
    match = re.search(
        r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
        r"(?:[A-Za-z]+\s+){0,2}slides?\b",
        flat,
        re.I,
    )
    if not match:
        return 3 if re.search(r"\bslides?\b", flat, re.I) else 1
    raw = match.group(1).casefold()
    value = int(raw) if raw.isdigit() else _NUMBER_WORDS.get(raw, 3)
    return max(1, min(20, value))


def _pptx_payload(raw: str, flat: str, title: str, topics: list[str]) -> dict[str, Any]:
    count = _slide_count(flat)
    wants_table = bool(re.search(r"\btables?\b", flat, re.I))
    wants_image = bool(re.search(r"\b(?:images?|pictures?|photos?|charts?|figures?)\b", flat, re.I))
    headers, rows = _extract_explicit_table(raw)
    if not headers:
        headers = ["Section", "Details"]
    if not rows:
        rows = [
            [_title_phrase(topic), _section_text(topic, flat)[:120]]
            for topic in (_subject_topics(topics) or ["Overview", "Details"])
        ][:5]
    slides: list[dict[str, Any]] = []
    points = [_title_phrase(point) for point in (_subject_topics(topics) or ["Overview", "Details"])][:6]
    for index in range(count):
        slide: dict[str, Any] = {
            "title": title if index == 0 else f"Section {index + 1}",
            "items": points if index == 0 else [f"Point {index + 1}", "Details from the request"],
        }
        if index == 0:
            slide["subtitle"] = "Generated from the request"
        if wants_table and (index == min(1, count - 1)):
            slide["table"] = {"headers": headers, "rows": rows}
        if wants_image and (index == min(2, count - 1)):
            slide["image"] = _image_block(title)
        slides.append(slide)
    return {"title": title, "slides": slides}


def _json_key(topic: str) -> str:
    text = _clean_phrase(topic).casefold()
    text = re.sub(r"\b(?:information|details|data)\b", "", text).strip()
    text = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    return text or "item"


def _json_payload(raw: str, flat: str, title: str, topics: list[str]) -> dict[str, Any]:
    # A request may carry an explicit JSON object; preserve it exactly.
    start = flat.find("{")
    end = flat.rfind("}")
    if start >= 0:
        if end <= start:
            return {}
        try:
            value = json.loads(flat[start : end + 1])
        except (TypeError, ValueError):
            return {}
        if isinstance(value, dict) and value:
            return {"title": title, "content": value}
        return {}
    nested = bool(re.search(r"\bnested\b", flat, re.I))
    content: dict[str, Any] = {}
    for topic in _subject_topics(topics):
        key = _json_key(topic)
        if "customer" in key:
            content["customer"] = {
                "name": "Not provided",
                "contact": {
                    "email": "Not provided",
                    "phone": "Not provided",
                },
            }
        elif "order" in key:
            content["orders"] = [
                {
                    "orderId": "Not provided",
                    "items": [
                        {"name": "Not provided", "quantity": 0},
                    ],
                }
            ]
        elif "record" in key:
            details: dict[str, Any] = {
                "status": "Not provided",
                "notes": "No data supplied",
            }
            if nested:
                details["nested"] = {"tags": [], "history": []}
            content["records"] = [{"id": "Not provided", "details": details}]
        else:
            value: Any = "Not provided"
            if nested:
                value = {"details": {"note": "No data supplied"}}
            content[key] = value
    if not content:
        content = {
            "request": flat[:500],
            "records": [
                {
                    "id": "Not provided",
                    "details": {
                        "status": "Not provided",
                        "nested": {"notes": "No data supplied"},
                    },
                }
            ],
        }
    elif nested:
        content.setdefault("nested", {"records": content.get("records", [])})
    return {"title": title, "content": content}


def _build_payload(
    fmt: str, raw: str, flat: str, title: str, topics: list[str]
) -> dict[str, Any]:
    if fmt == "XLSX":
        from .spreadsheet import parse_spreadsheet_request

        parsed = parse_spreadsheet_request(flat)
        if parsed.intent and parsed.complete and parsed.payload is not None:
            return parsed.payload
        # A workbook request that names separate sheets without columns/rows is
        # still a real workbook request: give each named sheet honest headers
        # and a "Not provided" row instead of silently asking for a different
        # format.
        skip = {
            "title",
            "titles",
            "table",
            "tables",
            "image",
            "images",
            "picture",
            "pictures",
            "photo",
            "photos",
            "chart",
            "charts",
        }
        names = [
            _title_phrase(topic)
            for topic in topics
            if topic.casefold() not in skip and _title_phrase(topic)
        ]
        if len(names) >= 2:
            sheets = []
            for name in names[:8]:
                sheet_name = name[:31]
                sheets.append(
                    {
                        "name": sheet_name,
                        "headers": ["Item", "Details"],
                        "rows": [[sheet_name, "Not provided"]],
                    }
                )
            return {"title": title, "sheets": sheets}
        return {}
    if fmt in {"PDF", "DOCX", "HTML"}:
        return _pdf_docx_html_payload(raw, flat, title, topics)
    if fmt == "CSV":
        return _csv_payload(raw, title, topics)
    if fmt == "PPTX":
        return _pptx_payload(raw, flat, title, topics)
    if fmt == "JSON":
        return _json_payload(raw, flat, title, topics)
    return {}


def parse_document_request(text: str) -> DocumentRequest:
    raw = str(text or "").strip()
    if not raw:
        return DocumentRequest(intent=False, complete=False)
    flat = _flat(raw)
    formats = detect_document_formats(flat)
    verbs = bool(_REQUEST_VERB.search(flat))
    if not formats and not verbs:
        return DocumentRequest(intent=False, complete=False)
    if verbs:
        unsupported = _unsupported_format(flat)
        if unsupported:
            return DocumentRequest(
                intent=True,
                complete=False,
                question=UNSUPPORTED_FORMAT_MESSAGE,
                error_code="UNSUPPORTED_DOCUMENT_FORMAT",
            )
    if not formats:
        if _MISSING_FORMAT_PATTERN.search(flat) and not _WORKFLOW_WORD.search(flat):
            return DocumentRequest(
                intent=True,
                complete=False,
                question=SUPPORTED_FORMATS_QUESTION,
                error_code="DOCUMENT_FORMAT_REQUIRED",
            )
        return DocumentRequest(intent=False, complete=False)
    if not verbs:
        # Bare format phrases ("PDF report", "Word document") still carry a
        # format, but declarative uses such as "The door slides open" do not.
        if _content_words(flat) or not _DOCUMENT_NOUN.search(flat):
            return DocumentRequest(intent=False, complete=False)
    if len(formats) > 1:
        return DocumentRequest(
            intent=True,
            complete=False,
            question=AMBIGUOUS_FORMAT_MESSAGE,
            error_code="DOCUMENT_FORMAT_AMBIGUOUS",
        )
    fmt = formats[0]
    topics = _extract_topics(flat)
    title = _extract_title(flat, fmt)
    if not _has_substantive_content(raw, flat):
        return DocumentRequest(
            intent=True,
            complete=False,
            format=fmt,
            question=_missing_content_question(fmt),
            title=title,
        )
    payload = _build_payload(fmt, raw, flat, title, topics)
    if not payload:
        return DocumentRequest(
            intent=True,
            complete=False,
            format=fmt,
            question=_missing_content_question(fmt),
            title=title,
        )
    try:
        from ..workflow.document_formats import validate_custom_payload

        validate_custom_payload(fmt, payload)
    except Exception:
        return DocumentRequest(
            intent=True,
            complete=False,
            format=fmt,
            question="The generated document details were not valid. Please restate the content.",
            title=title,
        )
    return DocumentRequest(
        intent=True,
        complete=True,
        format=fmt,
        payload=payload,
        title=title,
    )


def build_document_draft(
    request: DocumentRequest,
    *,
    source: str | None = None,
    from_attachment: bool = False,
) -> dict[str, Any]:
    """Build the grounded workflow draft for an explicit document request."""
    channel = str(source or "TELEGRAM").strip().upper()
    fmt = str(request.format or "PDF").upper()
    label = FORMAT_LABELS.get(fmt, "Document")
    title = request.title or DEFAULT_TITLES.get(fmt, "Document")
    if channel == "GMAIL":
        trigger_type = "trigger_email"
        trigger_config = {"senderScope": "ANY_WHITELISTED", "whitelistEntryId": ""}
        terminal = {
            "id": "send-1",
            "name": f"Send {label}",
            "type": "gmail",
            "config": {
                "recipientMode": "manual",
                "emailRecipient": "{{sender}}",
                "subject": f"Your {label}",
                "body": f"Your {label} is attached.",
                "attachments": [],
                "attachGenerated": True,
            },
        }
    else:
        trigger_type = "trigger_telegram"
        trigger_config = {"senderScope": "ANY_WHITELISTED", "whitelistEntryId": ""}
        terminal = {
            "id": "send-1",
            "name": f"Send {label}",
            "type": "telegram",
            "config": {
                "recipientMode": "manual",
                "telegramChatId": "{{sender}}",
                "telegramMessage": f"Your {label} is attached.",
                "attachments": [],
                "attachGenerated": True,
            },
        }
    instructions = (
        (
            f"Summarise or transform the source document read at intake into the "
            f"requested {label}. Use only the source document content. Preserve "
            "the requested format. Do not substitute another format."
        )
        if from_attachment
        else (
            "Generate the requested Excel workbook from the worksheet names, headers "
            "and data rows."
            if fmt == "XLSX"
            else (
                f"Generate the requested {label} from the request. Preserve the "
                "requested title, sections, tables, images, lists and styling. Do not "
                "substitute another format."
            )
        )
    )
    steps: list[dict[str, Any]] = [
        {
            "id": "trigger-1",
            "name": "Telegram request" if trigger_type == "trigger_telegram" else "Email request",
            "type": trigger_type,
            "config": trigger_config,
        },
    ]
    if from_attachment:
        steps.append(
            {
                "id": "intake-1",
                "name": "Read source document",
                "type": "intake",
                "config": {
                    "instruction": "Read the attached source document as source material.",
                },
            }
        )
    steps.extend([
        {
            "id": "doc-1",
            "name": f"Generate {label}",
            "type": "document",
            "config": {
                "templateId": "CUSTOM_FORMAT",
                "outputFormat": fmt,
                "outputScope": "PERSONAL",
                "filenamePattern": "",
                "title": title,
                "instructions": instructions,
            },
        },
        terminal,
    ])
    return {
        "name": f"Create {label} from attached source" if from_attachment else f"Create {label}",
        "purpose": (
            f"Generate a {label} from the attached source document and send it to the sender."
            if from_attachment
            else f"Generate a {label} from the request and send it to the sender."
        ),
        "steps": steps,
    }


__all__ = [
    "AMBIGUOUS_FORMAT_MESSAGE",
    "DEFAULT_TITLES",
    "DocumentRequest",
    "FORMAT_LABELS",
    "SUPPORTED_DOCUMENT_FORMATS",
    "SUPPORTED_FORMATS_QUESTION",
    "UNSUPPORTED_FORMAT_MESSAGE",
    "FORMAT_SOURCE_AI_INFERENCE",
    "FORMAT_SOURCE_CLARIFICATION_ANSWER",
    "FORMAT_SOURCE_CONFIRMED_REQUEST",
    "FORMAT_SOURCE_CURRENT_INSTRUCTION",
    "FORMAT_SOURCE_DEFAULT",
    "FORMAT_SOURCE_TEMPLATE",
    "FormatResolution",
    "build_document_draft",
    "detect_document_format",
    "detect_document_formats",
    "document_source_attachment_names",
    "explicit_document_formats",
    "input_document_format",
    "parse_document_request",
    "parse_format_change",
    "parse_format_choice",
    "resolve_requested_format",
    "refers_to_source_document",
    "with_selected_format",
]
