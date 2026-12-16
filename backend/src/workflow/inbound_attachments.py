"""CASE — staged raw bytes for Gmail/Telegram attachments.

Ingress must not read attachment content before Gate 1. After the whitelist gate
accepts a message, ingress stages each file under an opaque id and passes only
metadata and that id to the run. The Workflow intake step reads the bytes with
the shared ``read_upload`` reader after Gate 1 and discards the staged file.

Nothing here accepts a client-supplied path: ids are server-generated and must
match ``_ID_RE`` before they are resolved inside the inbound attachments folder.
"""

from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Iterable
from uuid import uuid4

from ..standardization.utils import sha256_hex
from .config import get_workflow_settings

logger = logging.getLogger(__name__)

MAX_INBOUND_ATTACHMENTS = 10
MAX_INBOUND_ATTACHMENT_BYTES = 15 * 1024 * 1024
# Files left by a run rejected or cancelled before intake are pruned after this
# age. A file consumed by the intake step is deleted immediately.
STAGING_TTL_SECONDS = 7 * 24 * 60 * 60

_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class StagedAttachmentError(Exception):
    """A staged attachment could not be loaded; ``code`` is safe to expose."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def inbound_root() -> Path:
    root = (get_workflow_settings().documents_root / "inbound_attachments").resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _safe_name(file_name: str | None) -> str:
    return (Path(str(file_name or "attachment")).name.strip() or "attachment")[:255]


def _error_ref(
    *,
    file_name: str | None,
    mime_type: str | None,
    digest: str | None,
    code: str,
    message: str,
) -> dict[str, Any]:
    return {
        "stagingId": None,
        "fileName": file_name,
        "mimeType": mime_type,
        "bytes": 0,
        "fileHash": digest,
        "errorCode": code,
        "error": message,
    }


def stage_inbound_attachment(
    *, file_name: str | None, mime_type: str | None, data: bytes
) -> dict[str, Any]:
    """Store one raw attachment under an opaque id, or return an error ref."""
    name = _safe_name(file_name)
    mime = str(mime_type or "application/octet-stream")[:127]
    digest = sha256_hex(data)
    if not data:
        return _error_ref(
            file_name=name,
            mime_type=mime,
            digest=digest,
            code="EMPTY_FILE",
            message="That file is empty.",
        )
    if len(data) > MAX_INBOUND_ATTACHMENT_BYTES:
        return _error_ref(
            file_name=name,
            mime_type=mime,
            digest=digest,
            code="FILE_TOO_LARGE",
            message="Each attachment must be 15 MB or smaller.",
        )

    staging_id = uuid4().hex
    root = inbound_root()
    target = root / staging_id
    temporary = root / f".{staging_id}.tmp"
    try:
        temporary.write_bytes(data)
        os.replace(temporary, target)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise
    return {
        "stagingId": staging_id,
        "fileName": name,
        "mimeType": mime,
        "bytes": len(data),
        "fileHash": digest,
    }


def stage_inbound_attachments(raw_attachments: Iterable[Any]) -> list[dict[str, Any]]:
    """Stage a message's raw attachments, bounding count and total per-file size."""
    items = list(raw_attachments)
    prune_staged_attachments()
    staged: list[dict[str, Any]] = []
    try:
        for item in items[:MAX_INBOUND_ATTACHMENTS]:
            if isinstance(item, dict):
                file_name = item.get("fileName") or item.get("file_name")
                mime_type = item.get("mimeType") or item.get("mime_type")
                data = item.get("data")
            else:
                file_name = getattr(item, "file_name", None)
                mime_type = getattr(item, "mime_type", None)
                data = getattr(item, "data", None)
            staged.append(
                stage_inbound_attachment(
                    file_name=file_name,
                    mime_type=mime_type,
                    data=data if isinstance(data, bytes) else b"",
                )
            )
    except BaseException:
        discard_staged_attachments(staged)
        raise
    if len(items) > MAX_INBOUND_ATTACHMENTS:
        staged.append(
            _error_ref(
                file_name=None,
                mime_type=None,
                digest=None,
                code="TOO_MANY_ATTACHMENTS",
                message="Too many attachments arrived in one message.",
            )
        )
    return staged


def load_staged_attachment(ref: dict[str, Any]) -> bytes:
    """Read one staged file after validating its id and integrity hash."""
    staging_id = str((ref or {}).get("stagingId") or "")
    if not _ID_RE.fullmatch(staging_id):
        raise StagedAttachmentError(
            "ATTACHMENT_UNAVAILABLE", "An inbound attachment is no longer available."
        )
    root = inbound_root()
    path = (root / staging_id).resolve()
    if path.parent != root or not path.is_file():
        raise StagedAttachmentError(
            "ATTACHMENT_UNAVAILABLE", "An inbound attachment is no longer available."
        )
    try:
        data = path.read_bytes()
    except OSError:
        raise StagedAttachmentError(
            "ATTACHMENT_UNAVAILABLE", "An inbound attachment is no longer available."
        ) from None
    expected = str(ref.get("fileHash") or "")
    if expected and sha256_hex(data) != expected:
        raise StagedAttachmentError(
            "ATTACHMENT_INTEGRITY_FAILED",
            "An inbound attachment failed its integrity check.",
        )
    return data


def discard_staged_attachment(ref: dict[str, Any]) -> None:
    """Remove one staged file, ignoring ids that are not ours."""
    staging_id = str((ref or {}).get("stagingId") or "")
    if not _ID_RE.fullmatch(staging_id):
        return
    root = inbound_root()
    path = (root / staging_id).resolve()
    if path.parent != root:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("could not discard staged inbound attachment")


def discard_staged_attachments(refs: Iterable[Any]) -> None:
    for ref in refs or []:
        if isinstance(ref, dict):
            discard_staged_attachment(ref)


def prune_staged_attachments(*, max_age_seconds: int = STAGING_TTL_SECONDS) -> int:
    """Remove staged files older than the TTL; returns how many were removed."""
    root = inbound_root()
    cutoff = time.time() - max(0, int(max_age_seconds))
    removed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for path in entries:
        try:
            if not path.is_file() or path.stat().st_mtime >= cutoff:
                continue
            path.unlink(missing_ok=True)
            removed += 1
        except OSError:
            logger.warning("could not prune staged inbound attachment")
    return removed


__all__ = [
    "MAX_INBOUND_ATTACHMENTS",
    "MAX_INBOUND_ATTACHMENT_BYTES",
    "STAGING_TTL_SECONDS",
    "StagedAttachmentError",
    "discard_staged_attachment",
    "discard_staged_attachments",
    "inbound_root",
    "load_staged_attachment",
    "prune_staged_attachments",
    "stage_inbound_attachment",
    "stage_inbound_attachments",
]
