"""CASE — deterministic Excel request understanding.

The parser handles the common chat requests:

* ``Create an Excel sheet with columns Name, Age and rows: Ali, 30; Siti, 25``
* ``Create an Excel workbook with two worksheets named Sales and Expenses.
  Sales columns: Product, Amount; rows: Widget, 100. Expenses columns: Item,
  Cost; rows: Rent, 500.``
* a named single worksheet, newline rows, or a simple pipe table.

It never invents cells. An incomplete request returns a clarification question;
a complete request returns a grounded payload for the existing XLSX compiler.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_SPREADSHEET_WORD = re.compile(
    r"\b(?:excel|spreadsheet|xlsx|workbook|worksheet)\b", re.I
)
_CREATE_WORD = re.compile(
    r"\b(?:create|make|generate|build|produce|prepare|export|give|send|need|want|"
    r"please|convert|turn|save)\b",
    re.I,
)
_SOURCE_EXTENSIONS = (".csv", ".xlsx")
_SOURCE_MIMES = frozenset(
    {
        "text/csv",
        "application/csv",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
)
_BARE_SHEET = re.compile(
    r"\b(?:excel\s+(?:sheet|spreadsheet|workbook|file)|spreadsheet|xlsx)\b", re.I
)
_GENERIC_SHEET_NAMES = frozenset(
    {
        "sheet",
        "sheets",
        "worksheet",
        "worksheets",
        "workbook",
        "spreadsheet",
        "excel",
        "table",
        "tables",
        "data",
        "the",
        "a",
        "an",
        "with",
        "and",
        "for",
        "my",
        "new",
        "one",
        "two",
        "three",
        "multiple",
        "separate",
        "different",
        "each",
        "every",
        "all",
        "named",
        "called",
        "titled",
    }
)
_BAD_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")
_NUMERIC = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?$")
_NAME_STOP = (
    r"(?=\s+(?:with|containing|having|including|columns?|headers?|fields?|"
    r"rows?|data)\b|\.(?:\s|$)|[\n;]|$)"
)
_HEADER_STOP = re.compile(
    r"(?:\s+and\s+|\s+)?(?:rows?|records?|entries)\b\s*"
    r"(?:[:=-]|are\b|is\b|include\b|includes\b|including\b|containing\b|with\b)?|"
    r"(?:\s+and\s+|\s+)?(?:data|values?)\b\s*"
    r"(?:[:=-]|are\b|is\b|include\b|includes\b)|"
    r"\bwith\s+(?:data|rows?)\b|[\n;]|\.(?:\s|$)",
    re.I,
)

CLARIFICATION_QUESTION = (
    "What should the Excel spreadsheet include? "
    "Please send the worksheet name(s), column headers and data rows "
    "(for example: columns Name, Age; rows: Ali, 30; Siti, 25)."
)

_IMAGE_WORD = re.compile(r"\b(?:images?|pictures?|photos?|pics?)\b", re.I)
_IMAGE_SUBJECT_STOP = frozenset(
    {
        "a",
        "an",
        "the",
        "of",
        "with",
        "containing",
        "showing",
        "featuring",
        "including",
        "having",
        "in",
        "on",
        "for",
        "and",
        "or",
        "some",
        "multiple",
        "several",
        "few",
        "excel",
        "spreadsheet",
        "workbook",
        "worksheet",
        "sheet",
        "file",
        "table",
        "data",
        "rows",
        "columns",
        "headers",
        "images",
        "image",
        "pictures",
        "picture",
        "photos",
        "photo",
        "pics",
        "pic",
        "please",
        "can",
        "you",
        "i",
        "need",
        "want",
        "make",
        "build",
        "produce",
        "prepare",
        "export",
        "give",
        "send",
        "convert",
        "turn",
        "save",
        "put",
        "add",
        "insert",
        "embed",
        "include",
        "generate",
        "create",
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


def _image_count(text: str) -> int:
    match = re.search(
        r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
        r"(?:[A-Za-z]+\s+){0,2}(?:images?|pictures?|photos?|pics?)\b",
        text,
        re.I,
    )
    if not match:
        return 4
    raw = match.group(1).casefold()
    value = int(raw) if raw.isdigit() else _NUMBER_WORDS.get(raw, 4)
    return max(2, min(8, value))


def _image_subject(text: str) -> str | None:
    patterns = (
        r"\b(?:images?|pictures?|photos?|pics?)\s+(?:of|showing|featuring)\s+"
        r"([A-Za-z][A-Za-z0-9 _-]{0,60})",
        r"\b([A-Za-z][A-Za-z0-9 _-]{0,60})\s+"
        r"(?:images?|pictures?|photos?|pics?)\b",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if not match:
            continue
        raw = re.split(r"[.,;:!?()\[\]{}]", match.group(1), maxsplit=1)[0]
        words: list[str] = []
        for word in raw.split():
            if word.casefold() in _IMAGE_SUBJECT_STOP:
                if words:
                    break
                continue
            words.append(word)
        subject = " ".join(words[:4]).strip(" -_")
        if subject:
            return subject
    return None


def _singularize(subject: str) -> str:
    words = subject.split()
    if not words:
        return subject
    last = words[-1]
    lower = last.casefold()
    if lower.endswith("ies") and len(last) > 3:
        last = last[:-3] + "y"
    elif lower.endswith(("ches", "shes", "xes", "zes", "ses")) and len(last) > 3:
        last = last[:-2]
    elif lower.endswith("s") and not lower.endswith("ss") and len(last) > 1:
        last = last[:-1]
    words[-1] = last
    return " ".join(words)


def _image_request_from_text(text: str) -> tuple[str, int] | None:
    if not _IMAGE_WORD.search(text):
        return None
    subject = _image_subject(text)
    if not subject:
        return None
    return subject, _image_count(text)


def _build_image_request_payload(subject: str, count: int) -> dict[str, Any]:
    singular = _singularize(subject)
    label = singular.title()
    title = f"{label} Images"
    sheet_name = title[:31]
    slug = re.sub(r"[^a-z0-9]+", "_", singular.casefold()).strip("_") or "image"
    rows = [
        ["", f"{label} image {index}", "Wikimedia Commons", "Recorded after retrieval"]
        for index in range(1, count + 1)
    ]
    return {
        "title": title,
        "_suggested_filename": f"{slug}_images",
        "imageRequest": {
            "query": singular,
            "subject": subject,
            "count": count,
            "label": label,
        },
        "sheets": [
            {
                "name": sheet_name,
                "title": title,
                "headers": ["Image", "Description", "Source", "License"],
                "rows": rows,
            }
        ],
    }


@dataclass(frozen=True, slots=True)
class SpreadsheetRequest:
    intent: bool
    complete: bool
    question: str | None = None
    payload: dict[str, Any] | None = None
    sheet_names: tuple[str, ...] = ()
    title: str | None = None


def spreadsheet_source_attachment_names(attachments: Any) -> tuple[str, ...]:
    """Return metadata names of attached CSV/XLSX files; content is not read."""
    names: list[str] = []
    for item in attachments or ():
        if isinstance(item, dict):
            file_name = item.get("filename") or item.get("fileName") or item.get("file_name")
            mime_type = item.get("mime_type") or item.get("mimeType") or ""
        else:
            file_name = getattr(item, "filename", None) or getattr(item, "fileName", None)
            mime_type = getattr(item, "mime_type", None) or getattr(item, "mimeType", None) or ""
        name = str(file_name or "").strip()
        mime = str(mime_type or "").strip().lower()
        lowered = name.lower()
        if lowered.endswith(_SOURCE_EXTENSIONS) or mime in _SOURCE_MIMES:
            if not lowered.endswith(_SOURCE_EXTENSIONS):
                name = name + (".csv" if mime in {"text/csv", "application/csv"} else ".xlsx")
            if name and name not in names:
                names.append(name)
    return tuple(names)


def _clean_name(raw: str) -> str | None:
    name = str(raw or "").strip().strip("`'\"“”‘’").strip(" .:-")
    name = re.sub(r"^(?:and|&)\s+", "", name, flags=re.I).strip()
    if not name or len(name) > 31 or name.casefold() in _GENERIC_SHEET_NAMES:
        return None
    if _BAD_SHEET_CHARS.search(name) or re.match(
        r"^(?:with|containing|having|including|columns?|headers?|fields?|"
        r"rows?|data|and|the|a|an|each|every|all|multiple|separate|different)\b",
        name,
        re.I,
    ):
        return None
    return name


def _split_names(raw: str) -> list[str]:
    text = re.sub(r",\s*(?:and|&)\s+", ", ", str(raw or "").strip(), flags=re.I)
    parts = re.split(r"\s*,\s*|\s+(?:and|&)\s+", text, flags=re.I)
    names: list[str] = []
    for part in parts:
        cleaned = _clean_name(part)
        if cleaned and cleaned.casefold() not in {name.casefold() for name in names}:
            names.append(cleaned)
    return names


def _extract_sheet_names(text: str) -> tuple[list[str], int]:
    """Return sheet names and where their block search should start."""
    patterns = (
        r"(?:worksheets?|sheets?|tabs?)\s+(?:named|called|titled|with\s+names?)\s+(.+?)"
        + _NAME_STOP,
        r"(?:worksheets?|sheets?|tabs?)\s*[:=-]\s*(.+?)" + _NAME_STOP,
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if not match:
            continue
        raw = match.group(1)
        # "sheet: columns Name, Age" starts column details, not a sheet name.
        if re.search(
            r"\b(?:columns?|headers?|fields?|rows?|records?|data|values?)\b",
            raw,
            re.I,
        ):
            continue
        names = _split_names(raw)
        if names:
            single_named = len(names) == 1
            return names, 0 if single_named else match.end()
    quoted = re.search(
        r"(?:worksheets?|sheets?|tabs?)\s+['\"“”‘’]([^'\"“”‘’]{1,31})['\"“”‘’]",
        text,
        re.I,
    )
    if quoted:
        cleaned = _clean_name(quoted.group(1))
        if cleaned:
            return [cleaned], 0
    return [], 0


def _sheet_blocks(
    text: str, names: list[str], search_start: int
) -> list[tuple[str, str]]:
    if not names:
        return [("Sheet1", text)]
    if len(names) == 1:
        return [(names[0], text)]
    starts: list[tuple[int | None, str]] = []
    cursor = max(0, search_start)
    for name in names:
        found = re.search(r"\b" + re.escape(name) + r"\b", text[cursor:], re.I)
        if found is None:
            starts.append((None, name))
            continue
        position = cursor + found.start()
        starts.append((position, name))
        cursor = cursor + found.end()
    starts.sort(key=lambda item: (item[0] is None, item[0] or 0))
    blocks: list[tuple[str, str]] = []
    for index, (position, name) in enumerate(starts):
        if position is None:
            blocks.append((name, ""))
            continue
        next_position = next(
            (
                pos
                for pos, _ in starts[index + 1 :]
                if pos is not None
            ),
            len(text),
        )
        blocks.append((name, text[position:next_position]))
    return blocks


def _clean_header(raw: str) -> str:
    value = str(raw or "").strip().strip("`'\"“”‘’")
    value = re.sub(r"^(?:and|&)\s+", "", value, flags=re.I)
    value = re.sub(r"^(?:[-*•]|\d+[.)])\s+", "", value).strip(" .:-")
    return re.sub(r"\s+and$", "", value, flags=re.I).strip()


def _split_headers(tail: str) -> list[str]:
    tail = tail.strip().strip(":=-–— ").strip()
    tail = re.sub(
        r"^(?:are|is|include|includes|including|containing|named|called)\s+",
        "",
        tail,
        flags=re.I,
    ).strip()
    if not tail:
        return []
    if "|" in tail:
        parts = [part.strip() for part in tail.strip("|").split("|")]
    else:
        parts = re.split(r"\s*[,;]\s*", tail)
        if len(parts) == 1:
            parts = re.split(r"\s+and\s+", parts[0], flags=re.I)
    return [
        cleaned
        for part in parts
        if (cleaned := _clean_header(part))
        and cleaned.casefold() not in {"and", "etc", "etc."}
    ]


def _pipe_lines(block: str) -> list[str]:
    return [
        line.strip()
        for line in block.splitlines()
        if line.strip().startswith("|") and line.strip().endswith("|")
    ]


def _extract_headers(block: str) -> list[str]:
    match = re.search(
        r"\b(?:columns?|headers?|fields?)\b\s*"
        r"(?:are|is|include|includes|including|containing|named|called|"
        r":|=|-|–|—)?\s*",
        block,
        re.I,
    )
    if match:
        tail = block[match.end() :]
        stop = _HEADER_STOP.search(tail)
        if stop:
            tail = tail[: stop.start()]
        headers = _split_headers(tail)
        if headers:
            return headers
    lines = _pipe_lines(block)
    if lines:
        cells = [_clean_header(cell) for cell in _split_cells(lines[0])]
        cells = [cell for cell in cells if cell]
        if cells and not all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells):
            return cells
    return []


def _split_cells(segment: str) -> list[Any]:
    text = str(segment or "").strip()
    text = re.sub(r"^(?:rows?|records?|entries)\s*\d+\s*[:=-]\s*", "", text, flags=re.I)
    text = re.sub(r"^(?:[-*•]|\d+[.)])\s+", "", text).strip()
    if not text:
        return []
    if "|" in text:
        raw_cells = [part.strip() for part in text.strip("|").split("|")]
    elif "\t" in text:
        raw_cells = [part.strip() for part in text.split("\t")]
    elif "," in text:
        raw_cells = [part.strip() for part in text.split(",")]
    elif ";" in text:
        raw_cells = [part.strip() for part in text.split(";")]
    else:
        raw_cells = [text]
    cells: list[Any] = []
    for raw in raw_cells:
        value = raw.strip().strip("`'\"“”‘’").strip()
        if not value:
            cells.append("")
            continue
        if value.endswith(".") and _NUMERIC.fullmatch(value[:-1]):
            value = value[:-1]
        if _NUMERIC.fullmatch(value):
            cells.append(float(value) if "." in value else int(value))
        elif value.casefold() in {"true", "false"}:
            cells.append(value.casefold() == "true")
        else:
            cells.append(value)
    while cells and cells[-1] == "":
        cells.pop()
    return cells


def _rows_from_text(raw: str, header_count: int) -> list[list[Any]]:
    text = str(raw or "").strip()
    if text.endswith("."):
        text = text.rstrip(".").strip()
    if not text:
        return []
    if ";" in text:
        segments = [part.strip() for part in text.split(";") if part.strip()]
        if len(segments) >= 2:
            return [cells for segment in segments if (cells := _split_cells(segment))]
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) > 1:
        return [cells for line in lines if (cells := _split_cells(line))]
    cells = _split_cells(text)
    return [cells] if cells else []


def _extract_rows(block: str, header_count: int) -> tuple[list[list[Any]], bool]:
    match = re.search(
        r"\b(?:rows?|records?|entries)\b\s*"
        r"(?:are|is|include|includes|including|containing|:|=|-|–|—)?\s*",
        block,
        re.I,
    )
    if match is None:
        match = re.search(
            r"\b(?:data|values?)\b\s*"
            r"(?:[:=-]|are\b|is\b|include\b|includes\b|including\b|containing\b)\s*",
            block,
            re.I,
        )
    if match is not None:
        raw = block[match.end() :]
        raw = re.split(
            r"\n\s*(?:please|send|deliver|thank|thanks)\b", raw, maxsplit=1, flags=re.I
        )[0]
        return _rows_from_text(raw, header_count), True
    lines = _pipe_lines(block)
    if lines:
        rows = [
            cells
            for line in lines[1:]
            if (cells := _split_cells(line))
            and not all(re.fullmatch(r":?-{2,}:?", str(cell)) for cell in cells)
        ]
        if rows:
            return rows, True
    return [], False


def parse_spreadsheet_request(text: str) -> SpreadsheetRequest:
    raw_text = str(text or "").strip()
    if not raw_text or not _SPREADSHEET_WORD.search(raw_text):
        return SpreadsheetRequest(intent=False, complete=False)
    if not (_CREATE_WORD.search(raw_text) or _BARE_SHEET.search(raw_text)):
        return SpreadsheetRequest(intent=False, complete=False)
    image_request = _image_request_from_text(raw_text)
    if image_request is not None:
        subject, count = image_request
        payload = _build_image_request_payload(subject, count)
        try:
            from ..workflow.document_formats import validate_custom_payload

            validate_custom_payload("XLSX", payload)
        except Exception:
            return SpreadsheetRequest(
                intent=True,
                complete=False,
                question=CLARIFICATION_QUESTION,
            )
        return SpreadsheetRequest(
            intent=True,
            complete=True,
            payload=payload,
            sheet_names=(payload["sheets"][0]["name"],),
            title=payload["title"],
        )
    # "Write a report from the spreadsheet" asks for a report, not a workbook.
    if re.search(r"\breport\b", raw_text, re.I) and not re.search(
        r"\b(?:excel\s+(?:sheet|spreadsheet|workbook|file)|xlsx|"
        r"spreadsheet\s+with|workbook\s+with|sheet\s+with)\b",
        raw_text,
        re.I,
    ):
        return SpreadsheetRequest(intent=False, complete=False)

    names, search_start = _extract_sheet_names(raw_text)
    blocks = _sheet_blocks(raw_text, names, search_start)
    sheets: list[dict[str, Any]] = []
    incomplete = False
    for name, block in blocks:
        headers = _extract_headers(block)
        rows, had_row_section = _extract_rows(block, len(headers))
        if not headers or (had_row_section and not rows):
            incomplete = True
            continue
        sheets.append({"name": name, "headers": headers, "rows": rows})

    if not sheets or incomplete:
        return SpreadsheetRequest(
            intent=True,
            complete=False,
            question=CLARIFICATION_QUESTION,
            sheet_names=tuple(names),
        )

    title = sheets[0]["name"] if len(sheets) == 1 else "Excel workbook"
    payload_sheets: list[dict[str, Any]] = []
    for sheet in sheets:
        item: dict[str, Any] = {
            "name": sheet["name"],
            "headers": sheet["headers"],
            "rows": sheet["rows"],
        }
        if len(sheets) == 1:
            item["title"] = title
        payload_sheets.append(item)
    payload = {"title": title, "sheets": payload_sheets}
    try:
        from ..workflow.document_formats import validate_custom_payload

        validate_custom_payload("XLSX", payload)
    except Exception:
        return SpreadsheetRequest(
            intent=True,
            complete=False,
            question=CLARIFICATION_QUESTION,
            sheet_names=tuple(sheet["name"] for sheet in sheets),
        )
    return SpreadsheetRequest(
        intent=True,
        complete=True,
        payload=payload,
        sheet_names=tuple(sheet["name"] for sheet in sheets),
        title=title,
    )


def build_spreadsheet_draft(
    request: SpreadsheetRequest,
    *,
    source: str | None = None,
    from_attachment: bool = False,
) -> dict[str, Any]:
    """Build the grounded workflow draft for a spreadsheet request."""
    channel = str(source or "TELEGRAM").strip().upper()
    title = request.title or "Excel workbook"
    image_request = (
        request.payload.get("imageRequest")
        if isinstance(request.payload, dict)
        else None
    )
    image_subject = ""
    image_label = ""
    if isinstance(image_request, dict):
        image_subject = str(
            image_request.get("subject") or image_request.get("query") or ""
        ).strip()
        image_label = str(
            image_request.get("query") or image_subject or "image"
        ).strip()
    confirmation = (
        f"Your {image_label} images workbook is attached."
        if image_subject
        else "Your Excel workbook is attached."
    )
    if channel == "GMAIL":
        trigger_type = "trigger_email"
        trigger_config = {"senderScope": "ANY_WHITELISTED", "whitelistEntryId": ""}
        terminal = {
            "id": "send-1",
            "name": "Send Excel workbook",
            "type": "gmail",
            "config": {
                "recipientMode": "manual",
                "emailRecipient": "{{sender}}",
                "subject": (
                    f"Your {image_label} images workbook"
                    if image_subject
                    else "Your Excel workbook"
                ),
                "body": confirmation,
                "attachments": [],
                "attachGenerated": True,
            },
        }
    else:
        trigger_type = "trigger_telegram"
        trigger_config = {"senderScope": "ANY_WHITELISTED", "whitelistEntryId": ""}
        terminal = {
            "id": "send-1",
            "name": "Send Excel workbook",
            "type": "telegram",
            "config": {
                "recipientMode": "manual",
                "telegramChatId": "{{sender}}",
                "telegramMessage": confirmation,
                "attachments": [],
                "attachGenerated": True,
            },
        }
    steps: list[dict[str, Any]] = [
        {
            "id": "trigger-1",
            "name": "Telegram request"
            if trigger_type == "trigger_telegram"
            else "Email request",
            "type": trigger_type,
            "config": trigger_config,
        }
    ]
    if from_attachment:
        steps.append(
            {
                "id": "intake-1",
                "name": "Read source spreadsheet",
                "type": "intake",
                "config": {
                    "acceptedFileTypes": ["csv", "xlsx"],
                    "instruction": "Read the attached CSV or XLSX file as source data.",
                    "spreadsheetSource": True,
                },
            }
        )
    steps.extend(
        [
            {
                "id": "doc-1",
                "name": "Generate Excel workbook",
                "type": "document",
                "config": {
                    "templateId": "CUSTOM_FORMAT",
                    "outputFormat": "XLSX",
                    "outputScope": "PERSONAL",
                    "filenamePattern": "",
                    "title": title,
                    "instructions": (
                        f"Generate an Excel workbook with embedded images of "
                        f"{image_subject}. Retrieve the images only after approval "
                        "and include their labels and credits."
                        if image_subject
                        else (
                            "Convert the attached CSV or XLSX source data into the "
                            "requested Excel workbook."
                            if from_attachment
                            else "Create the Excel workbook from the requested worksheet "
                            "names, columns, headers and rows."
                        )
                    ),
                },
            },
            terminal,
        ]
    )
    return {
        "name": (
            f"Create {image_label} image workbook"
            if image_subject
            else "Create Excel workbook"
        ),
        "purpose": (
            f"Generate an Excel workbook with embedded images of {image_subject} "
            "and send it to the sender."
            if image_subject
            else (
                "Convert an attached CSV or XLSX source file into an Excel workbook "
                "and send it to the sender."
                if from_attachment
                else "Generate an Excel workbook from the requested worksheet names, "
                "columns, headers and rows, then send it to the sender."
            )
        ),
        "steps": steps,
    }


__all__ = [
    "CLARIFICATION_QUESTION",
    "SpreadsheetRequest",
    "build_spreadsheet_draft",
    "parse_spreadsheet_request",
    "spreadsheet_source_attachment_names",
]
