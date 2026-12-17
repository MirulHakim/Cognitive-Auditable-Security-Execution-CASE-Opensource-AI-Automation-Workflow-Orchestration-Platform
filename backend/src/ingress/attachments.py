"""CASE — raw files that arrived with an authorized inbound message.

Ingress receives the whole Gmail message (IMAP raw RFC 822) and the Telegram
update. After the whitelist gate accepts the message, this module turns the
attachment parts into raw bytes and stages them under opaque ids. It never
parses document content: the Workflow intake step reads each staged file with
the shared bounded reader only after Gate 1 is approved.
"""

from __future__ import annotations

from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from typing import Any, Awaitable, Callable

from ..standardization.utils import decode_b64url
from ..workflow.inbound_attachments import (
    MAX_INBOUND_ATTACHMENTS,
    stage_inbound_attachments,
)
from . import sources

_MIME_EXTENSIONS = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/msword": ".doc",
    "application/vnd.ms-excel": ".xls",
    "text/plain": ".txt",
    "text/csv": ".csv",
    "application/csv": ".csv",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
}


class InboundAttachmentError(Exception):
    """A classified attachment failure; the code is safe to log."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class RawAttachment:
    file_name: str
    mime_type: str
    data: bytes


@dataclass(frozen=True, slots=True)
class TelegramAttachmentSpec:
    file_id: str
    file_name: str
    mime_type: str
    size_bytes: int


def _with_extension(file_name: str | None, mime_type: str, fallback: str) -> str:
    name = str(file_name or fallback).strip() or fallback
    if "." not in name:
        name += _MIME_EXTENSIONS.get((mime_type or "").lower(), "")
    return name[:255]


def _gmail_raw_attachments(raw: dict[str, Any]) -> list[RawAttachment]:
    value = raw.get("raw")
    if not isinstance(value, str) or not value:
        return []
    try:
        raw_bytes = decode_b64url(value)
        message = BytesParser(policy=policy.default).parsebytes(raw_bytes)
    except Exception:
        return []
    found: list[RawAttachment] = []
    try:
        parts = list(message.iter_attachments())
    except Exception:
        return []
    for part in parts:
        try:
            data = part.get_payload(decode=True)
        except Exception:
            data = None
        if not isinstance(data, bytes):
            continue
        mime_type = part.get_content_type() or "application/octet-stream"
        found.append(
            RawAttachment(
                file_name=_with_extension(part.get_filename(), mime_type, "attachment"),
                mime_type=mime_type,
                data=data,
            )
        )
    return found


def _walk_gmail_payload(part: dict[str, Any], found: list[RawAttachment]) -> None:
    if not isinstance(part, dict):
        return
    filename = part.get("filename")
    mime_type = str(part.get("mimeType") or "application/octet-stream")
    body = part.get("body") or {}
    data = body.get("data") if isinstance(body, dict) else None
    if filename and isinstance(data, str) and data:
        try:
            raw = decode_b64url(data)
        except ValueError:
            raw = b""
        if raw:
            found.append(
                RawAttachment(
                    file_name=_with_extension(str(filename), mime_type, "attachment"),
                    mime_type=mime_type,
                    data=raw,
                )
            )
    for child in part.get("parts") or []:
        _walk_gmail_payload(child, found)


def gmail_attachments(raw: dict[str, Any]) -> list[RawAttachment]:
    """Return the attachment bytes from a Gmail raw or full-format message."""
    if not isinstance(raw, dict):
        return []
    if "raw" in raw:
        return _gmail_raw_attachments(raw)
    if "payload" in raw:
        found: list[RawAttachment] = []
        _walk_gmail_payload(raw.get("payload") or {}, found)
        return found
    return []


def _telegram_message(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    message = raw.get("message")
    if isinstance(message, dict):
        return message
    if "message_id" in raw and "chat" in raw:
        return raw
    return {}


def has_telegram_attachments(raw: dict[str, Any]) -> bool:
    """True when this Telegram message carries a document or photo."""
    message = _telegram_message(raw)
    return bool(message.get("document") or message.get("photo"))


def telegram_attachment_specs(raw: dict[str, Any]) -> list[TelegramAttachmentSpec]:
    """Read fetchable file descriptors from one Telegram update."""
    message = _telegram_message(raw)
    specs: list[TelegramAttachmentSpec] = []
    document = message.get("document")
    if isinstance(document, dict) and str(document.get("file_id") or "").strip():
        mime_type = str(document.get("mime_type") or "application/octet-stream")
        specs.append(
            TelegramAttachmentSpec(
                file_id=str(document["file_id"]),
                file_name=_with_extension(
                    document.get("file_name") or "document", mime_type, "document"
                ),
                mime_type=mime_type,
                size_bytes=int(document.get("file_size") or 0),
            )
        )
    photos = message.get("photo")
    if isinstance(photos, list) and photos:
        valid = [item for item in photos if isinstance(item, dict)]
        if valid:
            biggest = max(valid, key=lambda item: int(item.get("file_size") or 0))
            file_id = str(biggest.get("file_id") or "").strip()
            if file_id:
                specs.append(
                    TelegramAttachmentSpec(
                        file_id=file_id,
                        file_name="photo.jpg",
                        mime_type="image/jpeg",
                        size_bytes=int(biggest.get("file_size") or 0),
                    )
                )
    return specs


async def telegram_attachments(
    raw: dict[str, Any],
    token: str | None,
    *,
    fetch_file: Callable[..., Awaitable[bytes]] | None = None,
) -> list[RawAttachment]:
    """Download the document/photo files from an already-authorized update."""
    specs = telegram_attachment_specs(raw)
    if not specs:
        return []
    if not token:
        raise InboundAttachmentError("TELEGRAM_TOKEN_MISSING")
    loader = fetch_file or sources.fetch_telegram_file
    found: list[RawAttachment] = []
    for spec in specs[:MAX_INBOUND_ATTACHMENTS]:
        data = await loader(token, spec.file_id)
        found.append(
            RawAttachment(
                file_name=spec.file_name,
                mime_type=spec.mime_type,
                data=data,
            )
        )
    return found


def stage_attachments(raw_attachments: list[RawAttachment]) -> list[dict[str, Any]]:
    """Stage raw attachment bytes only; no document content is read here.

    A failed file becomes an error reference instead of raising, so ingress can
    still start the run; the intake step then fails cleanly after Gate 1 with
    the reader's stable code. Every reference carries the SHA-256 of its bytes
    for the later audit event, never the file content.
    """
    return stage_inbound_attachments(raw_attachments)


__all__ = [
    "InboundAttachmentError",
    "MAX_INBOUND_ATTACHMENTS",
    "RawAttachment",
    "TelegramAttachmentSpec",
    "gmail_attachments",
    "has_telegram_attachments",
    "stage_attachments",
    "telegram_attachment_specs",
    "telegram_attachments",
]
