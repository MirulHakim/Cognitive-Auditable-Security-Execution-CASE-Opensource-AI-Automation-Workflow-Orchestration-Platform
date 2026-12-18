"""CASE — bounded clarification context for inbound requests.

When a sender asks for something that is missing content (for example "create
an Excel sheet" without columns or data), the dispatcher asks the sender a
question and remembers the original request so the next message from the same
sender continues it.

Two stores share the same small interface:

* `PendingClarifications` is the bounded in-memory store used by unit tests and
  by a dispatcher built without a database.
* `DatabaseClarifications` is the bounded PostgreSQL store used by the running
  ingress listeners.  A backend restart keeps the pending request, its expiry
  and its replay position.  The table stores only a SHA-256 sender reference,
  never a raw chat id, and writes no audit rows.

Entries expire after 30 minutes by default.  The persistent store keeps at
most `max_entries` rows per workspace and purges expired rows on write.  Both
limits can be set with `INGRESS_CLARIFICATION_TTL_SECONDS` and
`INGRESS_CLARIFICATION_MAX_ENTRIES` (or passed to the store directly).

Stored text is deliberately small: the original request is capped at 4,000
characters, the clarification question at 500 characters, and attachment
records keep only the metadata the intake step needs.  Unknown attachment
fields are dropped so message content is not copied into this table.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from psycopg.rows import dict_row

from .config import (
    DEFAULT_CLARIFICATION_MAX_ENTRIES,
    DEFAULT_CLARIFICATION_TTL_SECONDS,
    get_ingress_settings,
)

DEFAULT_TTL_SECONDS = DEFAULT_CLARIFICATION_TTL_SECONDS
DEFAULT_MAX_ENTRIES = DEFAULT_CLARIFICATION_MAX_ENTRIES
MAX_REQUEST_TEXT_CHARS = 4_000
MAX_QUESTION_CHARS = 500
MAX_STORED_ATTACHMENTS = 10
DEFAULT_CLARIFICATION_QUESTION = (
    "What should the request include? Please send the missing details."
)
_ATTACHMENT_TEXT_LIMITS = {
    "id": 128,
    "stagingId": 64,
    "fileName": 255,
    "mimeType": 127,
    "fileHash": 128,
    "errorCode": 64,
    "error": 500,
}


def _clean_request_text(text: Any) -> str:
    return str(text or "").strip()[:MAX_REQUEST_TEXT_CHARS]


def _clean_question(question: Any) -> str:
    cleaned = str(question or "").strip()[:MAX_QUESTION_CHARS]
    return cleaned or DEFAULT_CLARIFICATION_QUESTION


def _safe_attachments(attachments: Any) -> list[dict[str, Any]]:
    """Keep only bounded attachment metadata, never file content fields."""
    if not isinstance(attachments, (list, tuple)):
        return []
    safe: list[dict[str, Any]] = []
    for item in attachments[:MAX_STORED_ATTACHMENTS]:
        if not isinstance(item, dict):
            continue
        cleaned: dict[str, Any] = {}
        for key, limit in _ATTACHMENT_TEXT_LIMITS.items():
            value = item.get(key)
            if value is not None:
                cleaned[key] = str(value)[:limit]
        if item.get("bytes") is not None:
            try:
                cleaned["bytes"] = max(0, int(item["bytes"]))
            except (TypeError, ValueError):
                pass
        if cleaned:
            safe.append(cleaned)
    return safe


def _resolve_limits(
    ttl_seconds: int | None, max_entries: int | None
) -> tuple[int, int]:
    if ttl_seconds is None or max_entries is None:
        settings = get_ingress_settings()
        if ttl_seconds is None:
            ttl_seconds = settings.clarification_ttl_seconds
        if max_entries is None:
            max_entries = settings.clarification_max_entries
    return max(0, int(ttl_seconds)), max(1, int(max_entries))


@dataclass(slots=True)
class PendingRequest:
    text: str
    origin_ref: str
    question: str
    attachments: list[dict[str, Any]] = field(default_factory=list)
    expires_at: float = 0.0


class PendingClarifications:
    """The original bounded in-memory store (unit tests / no database)."""

    def __init__(
        self,
        *,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        max_entries: int = DEFAULT_MAX_ENTRIES,
    ) -> None:
        self._ttl = max(0, int(ttl_seconds))
        self._max = max(1, int(max_entries))
        self._entries: OrderedDict[tuple[str, ...], PendingRequest] = OrderedDict()

    def _purge(self, now: float) -> None:
        expired = [key for key, entry in self._entries.items() if entry.expires_at <= now]
        for key in expired:
            self._entries.pop(key, None)

    def get(self, key: tuple[str, ...]) -> PendingRequest | None:
        now = time.monotonic()
        self._purge(now)
        entry = self._entries.get(key)
        if entry is None:
            return None
        self._entries.move_to_end(key)
        return entry

    def put(
        self,
        key: tuple[str, ...],
        *,
        text: str,
        origin_ref: str,
        question: str,
        attachments: list[dict[str, Any]] | None = None,
    ) -> PendingRequest:
        now = time.monotonic()
        self._purge(now)
        entry = PendingRequest(
            text=_clean_request_text(text),
            origin_ref=str(origin_ref or "")[:128],
            question=_clean_question(question),
            attachments=_safe_attachments(attachments),
            expires_at=now + self._ttl,
        )
        self._entries[key] = entry
        self._entries.move_to_end(key)
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)
        return entry

    def pop(self, key: tuple[str, ...]) -> PendingRequest | None:
        self._purge(time.monotonic())
        return self._entries.pop(key, None)


def _sender_hash(sender: str) -> str:
    return hashlib.sha256(str(sender or "").encode("utf-8")).hexdigest()


def _key_values(key: tuple[str, ...]) -> tuple[str, str, str, str]:
    if len(key) != 4:
        raise ValueError("clarification key must be (workspace, operator, channel, sender)")
    workspace_id, operator_id, channel, sender = (str(part) for part in key)
    return workspace_id, operator_id, channel, _sender_hash(sender)


def _row_to_pending(row: dict[str, Any]) -> PendingRequest:
    attachments = row.get("attachments")
    if not isinstance(attachments, list):
        attachments = []
    remaining = max(0.0, float(row.get("ttl_left") or 0))
    return PendingRequest(
        text=_clean_request_text(row.get("request_text")),
        origin_ref=str(row.get("origin_ref") or "")[:128],
        question=_clean_question(row.get("question")),
        attachments=_safe_attachments(attachments),
        expires_at=time.monotonic() + remaining,
    )


class DatabaseClarifications:
    """Bounded PostgreSQL-backed clarification context.

    The primary key is the same sender key the dispatcher uses, with the raw
    sender replaced by its SHA-256 digest.  This store writes only its own
    table and never writes audit events.
    """

    def __init__(
        self,
        database: Any,
        *,
        ttl_seconds: int | None = None,
        max_entries: int | None = None,
    ) -> None:
        self._db = database
        self._ttl, self._max = _resolve_limits(ttl_seconds, max_entries)

    @property
    def ttl_seconds(self) -> int:
        return self._ttl

    @property
    def max_entries(self) -> int:
        return self._max

    async def get(self, key: tuple[str, ...]) -> PendingRequest | None:
        workspace_id, operator_id, channel, sender_hash = _key_values(key)
        async with self._db.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT request_text, origin_ref, question, attachments,
                           EXTRACT(EPOCH FROM (expires_at - now()))::double precision
                               AS ttl_left
                      FROM ingress_clarifications
                     WHERE workspace_id = %s AND operator_id = %s
                       AND channel = %s AND sender_hash = %s
                       AND expires_at > now()
                    """,
                    (workspace_id, operator_id, channel, sender_hash),
                )
                row = await cur.fetchone()
        if row is None:
            return None
        return _row_to_pending(row)

    async def put(
        self,
        key: tuple[str, ...],
        *,
        text: str,
        origin_ref: str,
        question: str,
        attachments: list[dict[str, Any]] | None = None,
    ) -> PendingRequest:
        workspace_id, operator_id, channel, sender_hash = _key_values(key)
        request_text = _clean_request_text(text)
        cleaned_question = _clean_question(question)
        safe_attachments = _safe_attachments(attachments)
        attachment_json = json.dumps(safe_attachments, ensure_ascii=False)
        async with self._db.transaction() as tx:
            async with tx.cursor() as cur:
                # Expired rows are never returned; clean them on every write so
                # the table stays bounded even when old senders never return.
                await cur.execute(
                    "DELETE FROM ingress_clarifications WHERE expires_at <= now()"
                )
                await cur.execute(
                    """
                    INSERT INTO ingress_clarifications (
                        workspace_id, operator_id, channel, sender_hash,
                        origin_ref, request_text, question, attachments,
                        created_at, updated_at, expires_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb,
                        now(), now(), now() + make_interval(secs => %s)
                    )
                    ON CONFLICT (workspace_id, operator_id, channel, sender_hash)
                    DO UPDATE SET
                        origin_ref = EXCLUDED.origin_ref,
                        request_text = EXCLUDED.request_text,
                        question = EXCLUDED.question,
                        attachments = EXCLUDED.attachments,
                        updated_at = now(),
                        expires_at = EXCLUDED.expires_at
                    """,
                    (
                        workspace_id,
                        operator_id,
                        channel,
                        sender_hash,
                        str(origin_ref or "")[:128],
                        request_text,
                        cleaned_question,
                        attachment_json,
                        self._ttl,
                    ),
                )
                # Keep at most max_entries rows for this workspace.  The
                # oldest updated keys are removed first.
                await cur.execute(
                    """
                    DELETE FROM ingress_clarifications
                     WHERE workspace_id = %s
                       AND (operator_id, channel, sender_hash) NOT IN (
                           SELECT operator_id, channel, sender_hash
                             FROM ingress_clarifications
                            WHERE workspace_id = %s
                            ORDER BY updated_at DESC, operator_id, channel, sender_hash
                            LIMIT %s
                       )
                    """,
                    (workspace_id, workspace_id, self._max),
                )
        return PendingRequest(
            text=request_text,
            origin_ref=str(origin_ref or "")[:128],
            question=cleaned_question,
            attachments=safe_attachments,
            expires_at=time.monotonic() + self._ttl,
        )

    async def pop(self, key: tuple[str, ...]) -> PendingRequest | None:
        workspace_id, operator_id, channel, sender_hash = _key_values(key)
        async with self._db.transaction() as tx:
            async with tx.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    DELETE FROM ingress_clarifications
                     WHERE workspace_id = %s AND operator_id = %s
                       AND channel = %s AND sender_hash = %s
                    RETURNING request_text, origin_ref, question, attachments,
                              (expires_at > now()) AS active,
                              EXTRACT(EPOCH FROM (expires_at - now()))::double precision
                                  AS ttl_left
                    """,
                    (workspace_id, operator_id, channel, sender_hash),
                )
                row = await cur.fetchone()
        if row is None or not row.get("active"):
            return None
        return _row_to_pending(row)


async def maybe_await(value: Any) -> Any:
    """Let one dispatcher work with both sync and async stores."""
    if inspect.isawaitable(value):
        return await value
    return value


__all__ = [
    "DEFAULT_CLARIFICATION_QUESTION",
    "DEFAULT_MAX_ENTRIES",
    "DEFAULT_TTL_SECONDS",
    "DatabaseClarifications",
    "MAX_QUESTION_CHARS",
    "MAX_REQUEST_TEXT_CHARS",
    "MAX_STORED_ATTACHMENTS",
    "PendingClarifications",
    "PendingRequest",
    "maybe_await",
]
