"""CASE — ingress listener status (the read model behind `GET /api/ingress/status`).

The dashboard needs to answer one question honestly: *is this listener
receiving mail, or is it simply quiet?* A listener that stopped polling because
its token was revoked and a listener with an empty inbox both have no recent
messages, so the two are separated by the stored health columns:

* ``IDLE``         — polling works; nothing arrived (healthy).
* ``ACTIVE``       — a poll succeeded (healthy).
* ``ERROR``        — the poll or a message failed; the code says why.
* ``UNAUTHORIZED`` — the provider rejected the credential.
* ``CONFLICT``     — another getUpdates consumer owns the Telegram bot.
* ``DISCONNECTED`` — no credential is connected for this channel.

Nothing here reads a credential, a token, a message body or a sender address.
Every field is either an enum, a timestamp or a bounded error code.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from psycopg.rows import dict_row

from ..storage.database import Database
from .config import IngressSettings
from .state import (
    OPERATOR_CHANNELS,
    STATUS_ACTIVE,
    STATUS_CONFLICT,
    STATUS_DISCONNECTED,
    STATUS_ERROR,
    STATUS_IDLE,
    STATUS_UNAUTHORIZED,
)

logger = logging.getLogger(__name__)

HEALTHY_STATES = frozenset({STATUS_IDLE, STATUS_ACTIVE})
CHANNEL_LABELS = {"GMAIL": "Gmail", "TELEGRAM": "Telegram"}
# How long a listener may go without a poll before it is reported stale. Three
# cycles tolerates one slow IMAP login without flapping.
STALE_INTERVALS = 3


@dataclass(frozen=True, slots=True)
class _Row:
    channel: str
    account_key: str
    status: str
    last_poll_at: datetime | None
    last_success_at: datetime | None
    last_error_code: str | None
    last_error_at: datetime | None


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


class IngressStatusStore:
    """Reads the health rows and the claim queue counts for one operator."""

    def __init__(self, database: Database) -> None:
        self._db = database

    async def listener_rows(self, operator_id: str) -> list[_Row]:
        async with self._db.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT channel, account_key, status, last_poll_at, last_success_at, "
                    "       last_error_code, last_error_at "
                    "  FROM ingress_listener_cursors "
                    " WHERE operator_id = %s",
                    (operator_id,),
                )
                rows = await cur.fetchall()
        return [
            _Row(
                channel=str(row["channel"]),
                account_key=str(row["account_key"]),
                status=str(row["status"]),
                last_poll_at=row["last_poll_at"],
                last_success_at=row["last_success_at"],
                last_error_code=row["last_error_code"],
                last_error_at=row["last_error_at"],
            )
            for row in rows
        ]

    async def queue(self, workspace_id: str, operator_id: str) -> dict[str, dict[str, int]]:
        """Claim counts per channel; identity and content are never selected."""
        async with self._db.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT channel, status, count(*) AS total "
                    "  FROM ingress_message_claims "
                    " WHERE workspace_id = %s AND operator_id = %s "
                    " GROUP BY channel, status",
                    (workspace_id, operator_id),
                )
                rows = await cur.fetchall()
        counts: dict[str, dict[str, int]] = {}
        for row in rows:
            counts.setdefault(str(row["channel"]), {})[str(row["status"])] = int(row["total"])
        return counts


def _interval(settings: IngressSettings, channel: str) -> int:
    return (
        settings.telegram_interval_seconds
        if channel == "TELEGRAM"
        else settings.gmail_interval_seconds
    )


def _listener(
    channel: str,
    row: _Row | None,
    settings: IngressSettings,
    queue: dict[str, dict[str, int]],
) -> dict[str, Any]:
    state = row.status if row else STATUS_DISCONNECTED
    if not settings.enabled:
        state = "DISABLED"
    last_poll = row.last_poll_at if row else None
    stale = False
    if state in HEALTHY_STATES and last_poll is not None:
        age = (datetime.now(timezone.utc) - last_poll.astimezone(timezone.utc)).total_seconds()
        stale = age > STALE_INTERVALS * _interval(settings, channel)
    healthy = state in HEALTHY_STATES and not stale
    return {
        "channel": channel,
        "label": CHANNEL_LABELS[channel],
        "state": state,
        # A listener that is enabled, polling successfully and merely idle is
        # healthy; one that stopped polling or is erroring is not.
        "healthy": healthy,
        "stale": stale,
        "connected": row is not None,
        "pollIntervalSeconds": _interval(settings, channel),
        "lastPollAt": _iso(last_poll),
        "lastSuccessAt": _iso(row.last_success_at if row else None),
        "lastErrorCode": (row.last_error_code if row else None) or None,
        "lastErrorAt": _iso(row.last_error_at if row else None),
        "queue": {
            "claimed": int(queue.get("CLAIMED", 0)),
            "failed": int(queue.get("FAILED", 0)),
            "deadLetter": int(queue.get("DEAD_LETTER", 0)),
        },
    }


async def build_status(
    database: Database,
    *,
    workspace_id: str,
    operator_id: str,
    settings: IngressSettings,
) -> dict[str, Any]:
    """The status payload: two listeners, their health and their queue counts."""
    store = IngressStatusStore(database)
    try:
        rows = await store.listener_rows(operator_id)
    except Exception:
        logger.warning("ingress status: listener rows unavailable")
        rows = []
    try:
        queue = await store.queue(workspace_id, operator_id)
    except Exception:
        logger.warning("ingress status: claim counts unavailable")
        queue = {}

    # A Gmail credential change leaves the old mailbox row behind; report the
    # newest one per channel, not a history of mailboxes.
    by_channel: dict[str, _Row] = {}
    for row in rows:
        current = by_channel.get(row.channel)
        if current is None or (row.last_poll_at or datetime.min.replace(tzinfo=timezone.utc)) > (
            current.last_poll_at or datetime.min.replace(tzinfo=timezone.utc)
        ):
            by_channel[row.channel] = row

    listeners = [
        _listener(channel, by_channel.get(channel), settings, queue.get(channel, {}))
        for channel in OPERATOR_CHANNELS
    ]
    return {
        "enabled": settings.enabled,
        "listeners": listeners,
        "reliability": {
            "leaseSeconds": settings.lease_seconds,
            "claimStaleSeconds": settings.claim_stale_seconds,
            "maxClaimAttempts": settings.max_claim_attempts,
            "gmailAuthRequired": settings.gmail_auth_required,
        },
        "checkedAt": datetime.now(timezone.utc).isoformat(),
    }


__all__ = [
    "HEALTHY_STATES",
    "IngressStatusStore",
    "STALE_INTERVALS",
    "build_status",
]
