"""CASE — ingress persistence: message claims, listener leases and cursors.

Only identity and position live here. Message content, senders and tokens stay
in the vault (encrypted) or in memory for the duration of one cycle.

Three durable facts:

* A **claim** (`ingress_message_claims`) records that one provider message was
  taken by one worker. Its unique key is (workspace, channel, account_key,
  message_key), so a replayed message can never start a second run. Rows are
  only ever updated through the atomic statements below, so two workers that
  race for the same message cannot both win.
* A **lease** (`ingress_listener_leases`) makes sure only one process polls a
  mailbox at a time. A crashed process leaves an expiring row; the next process
  takes it over with a higher fencing token and the old owner stops.
* A **cursor** is keyed by the mailbox/bot identity, so a changed credential
  does not inherit the previous mailbox's position.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from psycopg.rows import dict_row

from ..storage.database import Database

OPERATOR_CHANNELS = ("TELEGRAM", "GMAIL")

# Claim statuses (the migration's CHECK constraint).
CLAIM_CLAIMED = "CLAIMED"
CLAIM_COMPLETED = "COMPLETED"
CLAIM_FAILED = "FAILED"
CLAIM_DEAD_LETTER = "DEAD_LETTER"

# Why `ClaimStore.acquire` did or did not hand out the message.
REASON_NEW = "NEW"
REASON_RETRY = "RETRY"
REASON_IN_PROGRESS = "IN_PROGRESS"
REASON_COMPLETED = "COMPLETED"
REASON_DEAD_LETTER = "DEAD_LETTER"

# Listener health states (the migration's CHECK constraint).
STATUS_IDLE = "IDLE"
STATUS_ACTIVE = "ACTIVE"
STATUS_ERROR = "ERROR"
STATUS_UNAUTHORIZED = "UNAUTHORIZED"
STATUS_CONFLICT = "CONFLICT"
STATUS_DISCONNECTED = "DISCONNECTED"

DEFAULT_CLAIM_STALE_SECONDS = 600
DEFAULT_MAX_CLAIM_ATTEMPTS = 3
DEFAULT_LEASE_SECONDS = 60


@dataclass(frozen=True, slots=True)
class ClaimResult:
    """The answer to "may this worker process this message?"."""

    acquired: bool
    reason: str
    claim_id: str | None = None
    attempts: int = 0
    # `busy` means another worker is handling it right now.
    busy: bool = False
    # `duplicate` means it was already finished (or dead-lettered).
    duplicate: bool = False


class ClaimStore:
    """One row per provider message; the database decides who wins."""

    def __init__(
        self,
        database: Database,
        *,
        stale_seconds: int = DEFAULT_CLAIM_STALE_SECONDS,
        max_attempts: int = DEFAULT_MAX_CLAIM_ATTEMPTS,
    ) -> None:
        self._db = database
        self._stale_seconds = max(int(stale_seconds), 1)
        self._max_attempts = max(int(max_attempts), 1)

    async def acquire(
        self,
        *,
        workspace_id: str,
        operator_id: str,
        channel: str,
        account_key: str,
        message_key: str,
        message_kind: str,
        request_ref: str,
    ) -> ClaimResult:
        """Claim the message, or explain why it was already taken.

        The insert and the conditional update are one statement, so the unique
        row is the lock: of two racing workers exactly one receives a row.
        """
        async with self._db.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    INSERT INTO ingress_message_claims (
                        workspace_id, operator_id, channel, account_key,
                        message_key, message_kind, request_ref, status, attempts
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'CLAIMED', 1)
                    ON CONFLICT (workspace_id, channel, account_key, message_key)
                    DO UPDATE SET
                        operator_id = EXCLUDED.operator_id,
                        message_kind = EXCLUDED.message_kind,
                        request_ref = EXCLUDED.request_ref,
                        status = 'CLAIMED',
                        attempts = ingress_message_claims.attempts + 1,
                        claimed_at = now(),
                        updated_at = now(),
                        last_error = NULL
                    WHERE (
                        ingress_message_claims.status = 'FAILED'
                        OR (
                            ingress_message_claims.status = 'CLAIMED'
                            AND ingress_message_claims.updated_at
                                < now() - make_interval(secs => %s)
                        )
                    )
                    AND ingress_message_claims.attempts < %s
                    RETURNING claim_id, attempts
                    """,
                    (
                        workspace_id,
                        operator_id,
                        channel,
                        account_key,
                        message_key,
                        message_kind,
                        request_ref,
                        self._stale_seconds,
                        self._max_attempts,
                    ),
                )
                row = await cur.fetchone()
                if row is not None:
                    # NEW and RETRY are distinguished by the attempt count: the
                    # first insert is 1, a takeover of an existing row is higher.
                    reason = REASON_NEW if int(row["attempts"]) == 1 else REASON_RETRY
                    return ClaimResult(
                        acquired=True,
                        reason=reason,
                        claim_id=str(row["claim_id"]),
                        attempts=int(row["attempts"]),
                    )

                # The statement returned nothing: read the row to classify it.
                await cur.execute(
                    "SELECT claim_id, status, attempts "
                    "  FROM ingress_message_claims "
                    " WHERE workspace_id = %s AND channel = %s "
                    "   AND account_key = %s AND message_key = %s",
                    (workspace_id, channel, account_key, message_key),
                )
                existing = await cur.fetchone()

        if existing is None:
            # Another worker's row was removed between the two statements; the
            # caller treats this as "busy" and tries again next cycle.
            return ClaimResult(acquired=False, reason=REASON_IN_PROGRESS, busy=True)
        status = str(existing["status"])
        claim_id = str(existing["claim_id"])
        attempts = int(existing["attempts"])
        if status == CLAIM_COMPLETED:
            return ClaimResult(
                acquired=False,
                reason=REASON_COMPLETED,
                claim_id=claim_id,
                attempts=attempts,
                duplicate=True,
            )
        if status == CLAIM_DEAD_LETTER:
            return ClaimResult(
                acquired=False,
                reason=REASON_DEAD_LETTER,
                claim_id=claim_id,
                attempts=attempts,
                duplicate=True,
            )
        if status == CLAIM_CLAIMED:
            return ClaimResult(
                acquired=False,
                reason=REASON_IN_PROGRESS,
                claim_id=claim_id,
                attempts=attempts,
                busy=True,
            )
        # FAILED but the retry budget is spent (or the row changed state
        # between the two statements): it is parked, never retried forever.
        return ClaimResult(
            acquired=False,
            reason=REASON_DEAD_LETTER,
            claim_id=claim_id,
            attempts=attempts,
            duplicate=True,
        )

    async def complete(
        self,
        claim_id: str,
        *,
        execution_ids: list[str],
        std_message_output_hash: str | None,
        outcome_code: str | None,
        attempts: int | None = None,
    ) -> bool:
        """Mark the message as handled. This is the only success boundary.

        `attempts` is the ownership value handed out by `acquire`; the update
        only lands while the row still carries it. A worker whose claim was
        taken over gets `False`, so it cannot close the row a newer worker owns.
        """
        async with self._db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE ingress_message_claims
                       SET status = 'COMPLETED',
                           execution_ids = %s::jsonb,
                           std_message_output_hash = %s,
                           outcome_code = %s,
                           completed_at = now(),
                           updated_at = now()
                     WHERE claim_id = %s AND status = 'CLAIMED'
                       AND (%s::integer IS NULL OR attempts = %s)
                    RETURNING 1
                    """,
                    (
                        _json_list(execution_ids),
                        std_message_output_hash,
                        outcome_code,
                        claim_id,
                        attempts,
                        attempts,
                    ),
                )
                return await cur.fetchone() is not None

    async def fail(
        self, claim_id: str, *, error_code: str, attempts: int | None = None
    ) -> str | None:
        """Record a failure; the last allowed attempt becomes DEAD_LETTER.

        None means the claim was taken over: this worker no longer owns it and
        must not change its status.
        """
        async with self._db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE ingress_message_claims
                       SET status = CASE WHEN attempts >= %s
                                         THEN 'DEAD_LETTER' ELSE 'FAILED' END,
                           last_error = %s,
                           updated_at = now()
                     WHERE claim_id = %s AND status = 'CLAIMED'
                       AND (%s::integer IS NULL OR attempts = %s)
                    RETURNING status
                    """,
                    (
                        self._max_attempts,
                        error_code,
                        claim_id,
                        attempts,
                        attempts,
                    ),
                )
                row = await cur.fetchone()
        return str(row[0]) if row else None

    async def summary(self, *, workspace_id: str) -> dict[str, dict[str, int]]:
        """Counts per channel and status; identity and content are not read."""
        async with self._db.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT channel, status, count(*) AS total "
                    "  FROM ingress_message_claims "
                    " WHERE workspace_id = %s GROUP BY channel, status",
                    (workspace_id,),
                )
                rows = await cur.fetchall()
        counts: dict[str, dict[str, int]] = {}
        for row in rows:
            counts.setdefault(str(row["channel"]), {})[str(row["status"])] = int(
                row["total"]
            )
        return counts


class LeaseStore:
    """One poller per mailbox/bot, held in a table and fenced by a token."""

    def __init__(self, database: Database, *, ttl_seconds: int = DEFAULT_LEASE_SECONDS) -> None:
        self._db = database
        self._ttl_seconds = max(int(ttl_seconds), 1)

    async def acquire(
        self,
        *,
        workspace_id: str,
        operator_id: str,
        channel: str,
        account_key: str,
        owner: str,
    ) -> int | None:
        """Take the lease (or keep it) and return its fencing token."""
        async with self._db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO ingress_listener_leases (
                        workspace_id, operator_id, channel, account_key,
                        lease_owner, fencing_token, acquired_at, renewed_at, expires_at
                    ) VALUES (%s, %s, %s, %s, %s, 1, now(), now(),
                              now() + make_interval(secs => %s))
                    ON CONFLICT (workspace_id, operator_id, channel, account_key)
                    DO UPDATE SET
                        lease_owner = EXCLUDED.lease_owner,
                        fencing_token = ingress_listener_leases.fencing_token + 1,
                        acquired_at = now(),
                        renewed_at = now(),
                        expires_at = EXCLUDED.expires_at
                    WHERE ingress_listener_leases.expires_at < now()
                       OR ingress_listener_leases.lease_owner = EXCLUDED.lease_owner
                    RETURNING fencing_token
                    """,
                    (
                        workspace_id,
                        operator_id,
                        channel,
                        account_key,
                        owner,
                        self._ttl_seconds,
                    ),
                )
                row = await cur.fetchone()
        return int(row[0]) if row else None

    async def renew(
        self,
        *,
        workspace_id: str,
        operator_id: str,
        channel: str,
        account_key: str,
        owner: str,
        token: int,
    ) -> bool:
        """Extend the lease only while this owner still holds this token."""
        async with self._db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE ingress_listener_leases
                       SET renewed_at = now(),
                           expires_at = now() + make_interval(secs => %s)
                     WHERE workspace_id = %s AND operator_id = %s
                       AND channel = %s AND account_key = %s
                       AND lease_owner = %s AND fencing_token = %s
                       AND expires_at > now()
                    RETURNING 1
                    """,
                    (
                        self._ttl_seconds,
                        workspace_id,
                        operator_id,
                        channel,
                        account_key,
                        owner,
                        int(token),
                    ),
                )
                row = await cur.fetchone()
        return row is not None

    async def release(
        self,
        *,
        workspace_id: str,
        operator_id: str,
        channel: str,
        account_key: str,
        owner: str,
        token: int,
    ) -> None:
        """Give the lease up immediately (expiry, not deletion, so tokens keep rising)."""
        async with self._db.connection() as conn:
            await conn.execute(
                """
                UPDATE ingress_listener_leases
                   SET expires_at = now() - interval '1 second'
                 WHERE workspace_id = %s AND operator_id = %s
                   AND channel = %s AND account_key = %s
                   AND lease_owner = %s AND fencing_token = %s
                """,
                (workspace_id, operator_id, channel, account_key, owner, int(token)),
            )


class CursorStore:
    def __init__(self, database: Database) -> None:
        self._db = database

    async def get(self, operator_id: str, channel: str, account_key: str = "") -> int:
        async with self._db.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT cursor_value FROM ingress_listener_cursors "
                    " WHERE operator_id = %s AND channel = %s AND account_key = %s",
                    (operator_id, channel, account_key),
                )
                row = await cur.fetchone()
        return int(row["cursor_value"]) if row else 0

    async def set(
        self, operator_id: str, channel: str, value: int, account_key: str = ""
    ) -> None:
        """Advance a cursor; it never moves backwards after a restart race."""
        async with self._db.connection() as conn:
            await conn.execute(
                "INSERT INTO ingress_listener_cursors "
                "  (operator_id, channel, account_key, cursor_value) "
                "VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (operator_id, channel, account_key) DO UPDATE "
                "   SET cursor_value = GREATEST(ingress_listener_cursors.cursor_value, EXCLUDED.cursor_value), "
                "       updated_at = now()",
                (operator_id, channel, account_key, max(int(value), 0)),
            )

    async def adopt_legacy(self, operator_id: str, channel: str, account_key: str) -> int:
        """Move a pre-015 row (account_key = '') onto the mailbox identity once."""
        async with self._db.transaction() as tx:
            async with tx.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT cursor_value FROM ingress_listener_cursors "
                    " WHERE operator_id = %s AND channel = %s AND account_key = '' "
                    " FOR UPDATE",
                    (operator_id, channel),
                )
                row = await cur.fetchone()
            if row is None:
                return 0
            value = int(row["cursor_value"])
            await tx.execute(
                "INSERT INTO ingress_listener_cursors "
                "  (operator_id, channel, account_key, cursor_value) "
                "VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (operator_id, channel, account_key) DO UPDATE "
                "   SET cursor_value = GREATEST(ingress_listener_cursors.cursor_value, EXCLUDED.cursor_value)",
                (operator_id, channel, account_key, value),
            )
            await tx.execute(
                "DELETE FROM ingress_listener_cursors "
                " WHERE operator_id = %s AND channel = %s AND account_key = ''",
                (operator_id, channel),
            )
        return value

    async def record_health(
        self,
        operator_id: str,
        channel: str,
        account_key: str,
        *,
        status: str,
        error_code: str | None = None,
        polled: bool = False,
    ) -> None:
        """Write only enums, timestamps and a bounded code; never content."""
        async with self._db.connection() as conn:
            await conn.execute(
                "INSERT INTO ingress_listener_cursors "
                "  (operator_id, channel, account_key, cursor_value, status, "
                "   last_poll_at, last_success_at, last_error_code, last_error_at) "
                "VALUES (%s, %s, %s, 0, %s, "
                "        CASE WHEN %s THEN now() END, "
                "        CASE WHEN %s THEN now() END, "
                "        %s, CASE WHEN %s THEN now() END) "
                "ON CONFLICT (operator_id, channel, account_key) DO UPDATE SET "
                "   status = EXCLUDED.status, "
                "   last_poll_at = COALESCE(EXCLUDED.last_poll_at, ingress_listener_cursors.last_poll_at), "
                "   last_success_at = COALESCE(EXCLUDED.last_success_at, ingress_listener_cursors.last_success_at), "
                "   last_error_code = EXCLUDED.last_error_code, "
                "   last_error_at = EXCLUDED.last_error_at, "
                "   updated_at = now()",
                (
                    operator_id,
                    channel,
                    account_key,
                    status,
                    polled,
                    status in {STATUS_IDLE, STATUS_ACTIVE},
                    error_code,
                    error_code is not None,
                ),
            )


class IngressOperatorStore:
    """Operators with a connected credential for one channel."""

    def __init__(self, database: Database) -> None:
        self._db = database

    async def operators_for(self, channel: str) -> list[dict[str, Any]]:
        if channel not in OPERATOR_CHANNELS:
            return []
        provider = channel.lower()
        async with self._db.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT o.operator_id, o.display_name, o.email, o.role "
                    "  FROM operators o "
                    "  JOIN auth_vault_secrets v ON v.operator_id = o.operator_id "
                    " WHERE v.provider = %s AND o.revoked_at IS NULL "
                    "   AND o.role IN ('admin', 'operator') "
                    " ORDER BY o.operator_id",
                    (provider,),
                )
                rows = await cur.fetchall()
        return [dict(row) for row in rows]


def _json_list(values: list[str]) -> str:
    import json

    return json.dumps([str(value) for value in values])


__all__ = [
    "CLAIM_CLAIMED",
    "CLAIM_COMPLETED",
    "CLAIM_DEAD_LETTER",
    "CLAIM_FAILED",
    "ClaimResult",
    "ClaimStore",
    "CursorStore",
    "DEFAULT_CLAIM_STALE_SECONDS",
    "DEFAULT_LEASE_SECONDS",
    "DEFAULT_MAX_CLAIM_ATTEMPTS",
    "IngressOperatorStore",
    "LeaseStore",
    "OPERATOR_CHANNELS",
    "REASON_COMPLETED",
    "REASON_DEAD_LETTER",
    "REASON_IN_PROGRESS",
    "REASON_NEW",
    "REASON_RETRY",
    "STATUS_ACTIVE",
    "STATUS_CONFLICT",
    "STATUS_DISCONNECTED",
    "STATUS_ERROR",
    "STATUS_IDLE",
    "STATUS_UNAUTHORIZED",
]
