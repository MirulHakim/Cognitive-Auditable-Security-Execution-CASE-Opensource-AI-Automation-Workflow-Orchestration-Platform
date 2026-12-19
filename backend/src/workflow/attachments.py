"""CASE — documents attached to a terminal Gmail/Telegram send.

Files are uploaded while the operator configures the node and stored under the
existing documents folder (`document_generators/attachments`). The node config
keeps only an opaque id and the display metadata; the bytes are read again, just
in time, when the step actually delivers.

Nothing here exposes a path to the client: ids are generated server-side and
must match `_ID_RE` before they are resolved inside the attachments folder.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from .config import get_workflow_settings

MAX_ATTACHMENTS = 5
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024

# Extension -> MIME type. The client's content type is never trusted.
MIME_BY_EXTENSION = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "doc": "application/msword",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "csv": "text/csv",
    "txt": "text/plain",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
}

_ID_RE = re.compile(r"^[0-9a-f]{32}\.[a-z0-9]{1,8}$")
_NAME_RE = re.compile(r"^[^\r\n\t]{1,120}$")


class AttachmentError(Exception):
    """An attachment could not be stored or read; `code` is safe to expose."""

    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class StoredAttachment:
    """What the node config remembers about one uploaded file."""

    id: str
    name: str
    mime_type: str
    size: int


def attachments_root() -> Path:
    root = (get_workflow_settings().documents_root / "attachments").resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _extension(filename: str) -> str:
    return Path(filename).suffix.lower().lstrip(".")


def save_attachment(*, filename: str, data: bytes) -> dict[str, Any]:
    """Validate and store one upload; returns the metadata the node config keeps."""
    name = Path(filename or "document").name.strip()
    if not _NAME_RE.match(name):
        raise AttachmentError("ATTACHMENT_NAME_INVALID", "That file name cannot be used.")
    extension = _extension(name)
    mime_type = MIME_BY_EXTENSION.get(extension)
    if mime_type is None:
        raise AttachmentError(
            "ATTACHMENT_TYPE_NOT_ALLOWED",
            "Attach a PDF, Word, Excel, CSV, text or image file.",
        )
    if not data:
        raise AttachmentError("ATTACHMENT_EMPTY", "That file is empty.")
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise AttachmentError(
            "ATTACHMENT_TOO_LARGE", "Each attachment must be 10 MB or smaller.", 413
        )

    stored_id = f"{uuid4().hex}.{extension}"
    (attachments_root() / stored_id).write_bytes(data)
    return {
        "id": stored_id,
        "name": name,
        "mimeType": mime_type,
        "bytes": len(data),
    }


def remove_attachment(stored_id: str) -> None:
    """Remove one stored upload; unsafe ids are ignored, never resolved."""
    if not _ID_RE.match(str(stored_id or "")):
        return
    try:
        (attachments_root() / stored_id).unlink(missing_ok=True)
    except OSError:
        pass


def attachment_items(raw: Any) -> list[StoredAttachment]:
    """Read the attachment metadata from a node config (no disk access)."""
    if raw in (None, "", []):
        return []
    if not isinstance(raw, list):
        raise AttachmentError("ATTACHMENT_CONFIG_INVALID", "The attachment list is invalid.")
    if len(raw) > MAX_ATTACHMENTS:
        raise AttachmentError(
            "TOO_MANY_ATTACHMENTS", f"At most {MAX_ATTACHMENTS} documents can be attached."
        )

    items: list[StoredAttachment] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise AttachmentError("ATTACHMENT_CONFIG_INVALID", "The attachment list is invalid.")
        stored_id = str(entry.get("id") or "")
        if not _ID_RE.match(stored_id):
            raise AttachmentError("ATTACHMENT_CONFIG_INVALID", "The attachment list is invalid.")
        name = str(entry.get("name") or "document")
        extension = stored_id.rsplit(".", 1)[-1]
        items.append(
            StoredAttachment(
                id=stored_id,
                name=name[:120],
                mime_type=MIME_BY_EXTENSION.get(extension, "application/octet-stream"),
                size=int(entry.get("bytes") or 0),
            )
        )
    return items


def read_attachment(item: StoredAttachment) -> bytes:
    """Load one stored file, refusing anything outside the attachments folder."""
    root = attachments_root()
    path = (root / item.id).resolve()
    if path.parent != root or not path.is_file():
        raise AttachmentError(
            "ATTACHMENT_UNAVAILABLE",
            "An attached document is no longer available. Upload it again.",
        )
    return path.read_bytes()


__all__ = [
    "AttachmentError",
    "MAX_ATTACHMENTS",
    "MAX_ATTACHMENT_BYTES",
    "MIME_BY_EXTENSION",
    "StoredAttachment",
    "attachment_items",
    "attachments_root",
    "read_attachment",
    "remove_attachment",
    "save_attachment",
]
