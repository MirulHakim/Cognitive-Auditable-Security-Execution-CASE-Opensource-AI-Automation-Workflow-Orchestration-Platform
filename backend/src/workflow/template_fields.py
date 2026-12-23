"""CASE — universal template field recognition and safe text filling.

This module is shared by the document extractors and compilers.  It recognises
common template conventions beyond Jinja ``{{field}}`` syntax:

* ``${field_name}``
* ``[FIELD NAME]`` and instruction brackets such as ``[Insert date here]``
* labelled fill blanks such as ``Tarikh: __________``
* bare fill blanks ``__________``

Recognised fields carry their exact token and style in the schema so the
compiler replaces only fillable areas.  Ordinary headings, prose and bracketed
decorative text are left untouched. Template text is always data; values are
escaped by the format-specific compiler before they are written.
"""

from __future__ import annotations

import re
from typing import Any, Callable

_BRACE = re.compile(r"{{\s*([^{}]+?)\s*}}")
_DOLLAR = re.compile(r"\$\{\s*([^{}]+?)\s*\}")
_BRACKET = re.compile(r"\[([^\[\]\n]{1,60})\]")
_BLANK = re.compile(r"_{3,}")
_LABELED_BLANK = re.compile(
    r"(?P<label>[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ0-9 .()/&'-]{1,48}?)\s*"
    r"(?P<sep>[:：])\s*(?P<blank>_{3,})"
)
_INSTRUCTION_WORD = re.compile(
    r"^(?:insert|enter|fill(?:\s+in)?|type|your|please|state|sila|masukkan)\b",
    re.I,
)
_LABEL_STRIP = re.compile(
    r"^(?:insert|enter|fill(?:\s+in)?|type|your|please|state|sila|masukkan)\s+",
    re.I,
)
_TRAILING_HERE = re.compile(r"\s+(?:here|di\s*sini)$", re.I)


def key_from_label(value: str) -> str:
    """Turn a field label into one stable, safe schema key."""
    text = str(value or "").strip().strip("[]{}<>:：._-")
    text = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower()
    text = re.sub(r"_+", "_", text)[:64].strip("_")
    if not text:
        return "field"
    if text[0].isdigit():
        text = f"field_{text}"
    return text


def clean_label(value: str) -> str:
    """Human label for a placeholder or bracket instruction."""
    text = " ".join(str(value or "").replace("_", " ").split()).strip(" .:：")
    if not text:
        return "Field"
    return text[:1].upper() + text[1:]


def bracket_field(content: str) -> tuple[str, str] | None:
    """Return (key, label) when a bracket is an identifiable fillable field.

    Refuses prose, citations and ordinary bracketed text. All-uppercase field
    names, instruction brackets and snake_case field names qualify.
    """
    raw = " ".join(str(content or "").split()).strip()
    if not raw or len(raw) > 60:
        return None
    if raw.startswith(("^", "!", "#")) or re.search(r"[.!?;]$", raw):
        return None
    if "_" in raw and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", raw):
        return key_from_label(raw), clean_label(raw)
    if _INSTRUCTION_WORD.match(raw):
        core = _LABEL_STRIP.sub("", raw).strip()
        core = _TRAILING_HERE.sub("", core).strip()
        if not core:
            return None
        return key_from_label(core), clean_label(core)
    letters = [char for char in raw if char.isalpha()]
    if len(letters) >= 2 and all(char.isupper() for char in letters):
        if re.fullmatch(r"[A-Z0-9][A-Z0-9 &/()_.'-]*", raw):
            return key_from_label(raw), clean_label(raw)
    return None


def detect_placeholders(
    text: str,
    *,
    existing_keys: set[str] | None = None,
    start_index: int = 0,
) -> list[dict[str, Any]]:
    """Return new fillable fields found in text, in document order."""
    source = str(text or "")
    known = set(existing_keys or ())
    found: list[dict[str, Any]] = []
    blank_number = start_index

    def add(key: str, label: str, token: str, style: str, **extra: Any) -> None:
        if not key or key in known:
            return
        known.add(key)
        found.append(
            {
                "key": key,
                "label": label or clean_label(key),
                "token": token,
                "style": style,
                "type": "string",
                "hint": "",
                "required": True,
                **extra,
            }
        )

    # {{...}} is already collected by the legacy schema extractor, including
    # repeated-block fields; only the additional conventions are detected here.
    for match in _DOLLAR.finditer(source):
        raw = match.group(1).strip()
        if raw:
            add(key_from_label(raw), clean_label(raw), match.group(0), "dollar")
    for match in _LABELED_BLANK.finditer(source):
        label = match.group("label").strip()
        key = key_from_label(label)
        add(
            key,
            clean_label(label),
            match.group("blank"),
            "labeled_blank",
            blank_label=label,
        )
    # Brackets are checked after masking brace expressions (so a loop token
    # such as {{items[].name}} is never read as a bracket field) and only when
    # they look like fillable fields.
    masked = _BRACE.sub(lambda match: " " * len(match.group(0)), source)
    for match in _BRACKET.finditer(masked):
        parsed = bracket_field(match.group(1))
        if parsed is None:
            continue
        key, label = parsed
        add(key, label, match.group(0), "bracket")
    for match in _BLANK.finditer(source):
        before = masked[max(0, match.start() - 80) : match.start()]
        if re.search(r"[:：]\s*$", before):
            # Already captured as a labelled blank (or a label without a safe
            # key); never double-fill it as a bare blank.
            continue
        blank_number += 1
        add(
            f"blank_field_{blank_number}",
            f"Blank field {blank_number}",
            match.group(0),
            "blank",
            occurrence=blank_number,
        )
    return found


def merge_placeholders(
    schema: dict[str, Any],
    fields: list[dict[str, Any]],
    *,
    key_prefix: str = "",
) -> dict[str, Any]:
    """Append newly detected fields without changing existing schema items."""
    placeholders = list(schema.get("placeholders") or [])
    seen = {str(item.get("key") or "") for item in placeholders}
    for item in fields:
        entry = dict(item)
        if key_prefix:
            entry["key"] = f"{key_prefix}{entry['key']}"
            entry["label"] = f"{key_prefix.rstrip('.')} {entry.get('label') or ''}".strip()
        if entry["key"] in seen:
            continue
        seen.add(entry["key"])
        placeholders.append(entry)
    schema["placeholders"] = placeholders
    schema["placeholder_count"] = len(placeholders)
    return schema


def _escape_text(value: Any, escape: Callable[[str], str] | None) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        import json

        text = json.dumps(value, ensure_ascii=False)
    elif isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = str(value)
    return escape(text) if escape else text


def _lookup_value(payload: dict[str, Any], key: str) -> Any:
    current: Any = payload
    for part in str(key).replace("[]", "").split("."):
        if not part:
            continue
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return ""
    return current


def replacement_spans(
    text: str,
    payload: dict[str, Any],
    *,
    schema: dict[str, Any] | None = None,
    escape: Callable[[str], str] | None = None,
) -> list[tuple[int, int, str]]:
    """Return non-overlapping (start, end, replacement) spans for one text.

    The spans refer to the original text. They let a run-based compiler replace
    a token that Word or PowerPoint split across runs without flattening the
    paragraph or losing formatting around the token.
    """
    source = str(text or "")
    if not source:
        return []
    accepted: list[tuple[int, int, str]] = []

    def overlaps(start: int, end: int) -> bool:
        return any(not (end <= left or start >= right) for left, right, _ in accepted)

    def add(start: int, end: int, replacement: str) -> bool:
        if start >= end or overlaps(start, end):
            return False
        accepted.append((start, end, replacement))
        return True

    for match in _BRACE.finditer(source):
        add(
            match.start(),
            match.end(),
            _escape_text(_lookup_value(payload, match.group(1).strip()), escape),
        )
    for match in _DOLLAR.finditer(source):
        add(
            match.start(),
            match.end(),
            _escape_text(_lookup_value(payload, match.group(1).strip()), escape),
        )

    def labelled(match: re.Match[str]) -> str:
        label = match.group("label")
        value = _lookup_value(payload, key_from_label(label))
        return f"{label}{match.group('sep')} {_escape_text(value, escape)}"

    for match in _LABELED_BLANK.finditer(source):
        add(match.start(), match.end(), labelled(match))

    placeholders = (schema or {}).get("placeholders") or []
    for item in placeholders:
        key = str(item.get("key") or "")
        token = item.get("token")
        style = str(item.get("style") or "")
        if not key or style != "bracket" or not isinstance(token, str) or not token:
            continue
        value = _escape_text(_lookup_value(payload, key), escape)
        search_from = 0
        while True:
            found = source.find(token, search_from)
            if found < 0:
                break
            add(found, found + len(token), value)
            search_from = found + len(token)

    for item in placeholders:
        key = str(item.get("key") or "")
        token = item.get("token")
        style = str(item.get("style") or "")
        if not key or style != "blank" or not isinstance(token, str) or not token:
            continue
        value = _escape_text(_lookup_value(payload, key), escape)
        search_from = 0
        while True:
            found = source.find(token, search_from)
            if found < 0:
                break
            if add(found, found + len(token), value):
                break
            search_from = found + 1

    for match in _BRACKET.finditer(source):
        parsed = bracket_field(match.group(1))
        if parsed is None:
            continue
        key, _label = parsed
        if key not in payload:
            continue
        add(
            match.start(),
            match.end(),
            _escape_text(_lookup_value(payload, key), escape),
        )

    accepted.sort(key=lambda item: item[0])
    return accepted


def render_text(
    text: str,
    payload: dict[str, Any],
    *,
    schema: dict[str, Any] | None = None,
    escape: Callable[[str], str] | None = None,
) -> str:
    """Fill recognised template conventions in one text value.

    Only templates' own fillable conventions are replaced. Values that are not
    present stay empty; a missing required value is rejected before compile.
    """
    rendered = str(text or "")
    if not rendered:
        return rendered
    spans = replacement_spans(rendered, payload, schema=schema, escape=escape)
    if not spans:
        return rendered
    pieces: list[str] = []
    last = 0
    for start, end, replacement in spans:
        pieces.append(rendered[last:start])
        pieces.append(replacement)
        last = end
    pieces.append(rendered[last:])
    return "".join(pieces)


__all__ = [
    "bracket_field",
    "clean_label",
    "detect_placeholders",
    "key_from_label",
    "merge_placeholders",
    "render_text",
    "replacement_spans",
]
