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

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from psycopg.rows import dict_row

from ..storage.database import Database
from .config import IngressSettings
from .identity import AI_REQUEST_KEY, instance_id_for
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


# ---------------------------------------------------------------------------
# Recent requests: what happened to each inbound message, before a run exists
# ---------------------------------------------------------------------------

RECENT_REQUEST_LIMIT = 20
RECENT_REQUEST_HOURS = 24

# Where an in-flight AI request is, read from the audit events already written
# under its execution id. The latest of these wins.
STAGE_CLASSIFYING = "CLASSIFYING"
STAGE_DRAFTING = "DRAFTING"
STAGE_STARTING_RUN = "STARTING_RUN"
STAGE_PROCESSING = "PROCESSING"
_STAGE_BY_ACTION = {
    "AI_TEMPLATE_SELECTED": STAGE_STARTING_RUN,
    "AI_TEMPLATE_NO_MATCH": STAGE_DRAFTING,
    "TEMPLATE_REQUESTED": STAGE_DRAFTING,
    "TEMPLATE_CREATED": STAGE_STARTING_RUN,
    "AI_TEMPLATE_DRAFTED": STAGE_STARTING_RUN,
}


async def recent_requests(
    database: Database,
    *,
    workspace_id: str,
    operator_id: str,
    claim_stale_seconds: int,
    operator_timeout_seconds: int,
    limit: int = RECENT_REQUEST_LIMIT,
) -> list[dict[str, Any]]:
    """The operator's latest inbound messages and what became of each.

    A message is visible from the moment it is claimed, so the operator can
    see it being classified or drafted before any run exists, and can see one
    that ended without a run (no match, blocked, failed). Like the status
    payload, this never selects a message body, a sender or a credential: only
    codes, counts, timestamps, run ids and the AI's short intent label.
    """
    async with database.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT claim_id, channel, status, attempts, outcome_code, last_error, "
                "       execution_ids, claimed_at, updated_at, completed_at "
                "  FROM ingress_message_claims "
                " WHERE workspace_id = %s AND operator_id = %s "
                "   AND claimed_at > now() - make_interval(hours => %s) "
                " ORDER BY claimed_at DESC "
                " LIMIT %s",
                (workspace_id, operator_id, RECENT_REQUEST_HOURS, limit),
            )
            claims = list(await cur.fetchall())
            # The AI request id is derived from the claim, so the AI events
            # already written for it show how far an in-flight request got.
            ai_ids = {
                str(row["claim_id"]): instance_id_for(str(row["claim_id"]), AI_REQUEST_KEY)
                for row in claims
            }
            stages: dict[str, str] = {}
            labels: dict[str, str] = {}
            reasons: dict[str, str] = {}
            if ai_ids:
                await cur.execute(
                    "SELECT DISTINCT ON (execution_id) execution_id, action "
                    "  FROM audit_events "
                    " WHERE execution_id = ANY(%s::text[]) AND action = ANY(%s::text[]) "
                    " ORDER BY execution_id, seq DESC",
                    (list(ai_ids.values()), list(_STAGE_BY_ACTION)),
                )
                stages = {
                    str(row["execution_id"]): _STAGE_BY_ACTION[str(row["action"])]
                    for row in await cur.fetchall()
                }
                # The intent label and the refusal reason are written once, on
                # the AI decision event. The reason is a code, never request text.
                await cur.execute(
                    "SELECT DISTINCT ON (execution_id) execution_id, "
                    "       details->>'intent_label' AS intent_label, "
                    "       details->>'reason_code' AS reason_code "
                    "  FROM audit_events "
                    " WHERE execution_id = ANY(%s::text[]) "
                    "   AND action IN ('AI_TEMPLATE_SELECTED', 'AI_TEMPLATE_NO_MATCH') "
                    "   AND (details->>'intent_label' IS NOT NULL "
                    "        OR details->>'reason_code' IS NOT NULL) "
                    " ORDER BY execution_id, seq DESC",
                    (list(ai_ids.values()),),
                )
                ai_rows = list(await cur.fetchall())
                labels = {
                    str(row["execution_id"]): str(row["intent_label"])
                    for row in ai_rows
                    if row["intent_label"] is not None
                }
                # Only a refusal has a reason; the selected event has none.
                reasons = {
                    str(row["execution_id"]): str(row["reason_code"])
                    for row in ai_rows
                    if row["reason_code"] is not None
                }

    now = datetime.now(timezone.utc)
    items: list[dict[str, Any]] = []
    for row in claims:
        claim_id = str(row["claim_id"])
        ai_id = ai_ids[claim_id]
        status = str(row["status"])
        updated = row["updated_at"]
        stage: str | None = None
        stalled = False
        retry_at: datetime | None = None
        if status == "CLAIMED":
            stage = stages.get(ai_id, STAGE_CLASSIFYING)
            # The worker gave up waiting after its timeout; the claim is picked
            # up again once it is stale.
            age = (now - updated.astimezone(timezone.utc)).total_seconds() if updated else 0
            stalled = age > operator_timeout_seconds
            if updated is not None:
                retry_at = updated.astimezone(timezone.utc) + timedelta(seconds=claim_stale_seconds)
        raw_ids = row["execution_ids"]
        if isinstance(raw_ids, str):
            raw_ids = json.loads(raw_ids)
        items.append(
            {
                "id": claim_id,
                "channel": str(row["channel"]),
                "label": CHANNEL_LABELS.get(str(row["channel"]), str(row["channel"])),
                "status": status,
                "stage": stage,
                "stalled": stalled,
                "retryAt": _iso(retry_at) if stalled else None,
                "attempts": int(row["attempts"]),
                "outcome": row["outcome_code"] or None,
                "error": row["last_error"] or None,
                "executionIds": [str(item) for item in (raw_ids or [])],
                "intentLabel": labels.get(ai_id),
                # Why matching refused, when it did. Absent on an old claim.
                "reasonCode": reasons.get(ai_id),
                "receivedAt": _iso(row["claimed_at"]),
                "updatedAt": _iso(updated),
                "completedAt": _iso(row["completed_at"]),
            }
        )
    return items


__all__ = [
    "HEALTHY_STATES",
    "IngressStatusStore",
    "STALE_INTERVALS",
    "build_status",
    "recent_requests",
]
