"""CASE — durable external delivery (outbox) for terminal steps.

A crash after the provider accepted a message but before the LangGraph
checkpoint used to resend it. The outbox removes that blind resend:

* a row exists **before** the provider call, with a stable `delivery_id`
  derived from the instance and step (so a retry reaches the same row);
* `claim` is one atomic UPDATE that only moves PENDING -> ATTEMPTING, so two
  workers cannot both send;
* every attempt is recorded, retries are bounded by `max_attempts`;
* a definite failure is FAILED (safe to retry later by an operator), while a
  provider error that may have been accepted is UNCERTAIN and is **never**
  resent automatically;
* a claim whose owner disappeared is expired to UNCERTAIN, not retried, because
  the process may have died after the send.

Neither Gmail (SMTP) nor the Telegram Bot API offers a client-supplied
idempotency key, so provider idempotency is not used. This is why an expired
claim becomes UNCERTAIN: without provider idempotency, resending could
duplicate the message. The exact-once limitation is therefore documented:
delivery is at-most-once for uncertain outcomes, and a person resolves it.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from ..storage.database import Database

LEASE_SECONDS = 300
MAX_ATTEMPTS = 3
STABLE_NAMESPACE = uuid5(NAMESPACE_URL, "case:workflow-delivery")

COLUMNS = (
    "delivery_id, instance_id, step_id, provider, recipient, subject, body, "
    "attachment_ids, mode, status, attempts, max_attempts, last_error, "
    "claimed_at, delivered_at, uncertain_at, created_at, updated_at"
)


def delivery_id_for(instance_id: str, step_id: str) -> str:
    """Stable id for this intended delivery: the same request, the same row."""
    return str(uuid5(STABLE_NAMESPACE, f"{instance_id}:{step_id}"))


def _record(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    payload = dict(row)
    payload["delivery_id"] = str(payload["delivery_id"])
    payload["instance_id"] = str(payload["instance_id"])
    payload["attachment_ids"] = list(payload.get("attachment_ids") or [])
    for key in ("claimed_at", "delivered_at", "uncertain_at", "created_at", "updated_at"):
        value = payload.get(key)
        if isinstance(value, datetime):
            payload[key] = value.astimezone(timezone.utc).isoformat()
    return payload


class DeliveryOutbox:
    """Owns the delivery ledger; the integration service still sends."""

    def __init__(
        self,
        database: Database,
        delivery: Any,
        *,
        lease_seconds: int = LEASE_SECONDS,
        max_attempts: int = MAX_ATTEMPTS,
    ) -> None:
        self._db = database
        self._delivery = delivery
        self.lease_seconds = max(0, int(lease_seconds))
        self.max_attempts = max(1, int(max_attempts))

    @property
    def delivery(self) -> Any:
        return self._delivery

    async def _one(self, sql: str, params: Any) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, params)
                row = await cur.fetchone()
                names = [item.name for item in cur.description or []]
                if row is None:
                    return None
                return _record(dict(zip(names, row)))

    async def _all(self, sql: str, params: Any) -> list[dict[str, Any]]:
        async with self._db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, params)
                rows = await cur.fetchall()
                names = [item.name for item in cur.description or []]
        return [_record(dict(zip(names, row))) for row in rows if row is not None]  # type: ignore[misc]

    async def instance_open(self, instance_id: str) -> bool:
        """True only while the run has not been closed by cancel or failure."""
        async with self._db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT closed_at FROM workflow_instances WHERE instance_id = %s",
                    (instance_id,),
                )
                row = await cur.fetchone()
        return row is not None and row[0] is None

    async def prepare(
        self,
        *,
        instance_id: str,
        step_id: str,
        plan: Any,
        attachment_ids: list[str],
    ) -> dict[str, Any]:
        """Create the intended delivery once; a retry reaches the same row."""
        delivery_id = delivery_id_for(instance_id, step_id)
        async with self._db.connection() as conn:
            await conn.execute(
                "INSERT INTO workflow_deliveries "
                "  (delivery_id, instance_id, step_id, provider, recipient, subject, body, "
                "   attachment_ids, mode, max_attempts) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, 'live', %s) "
                "ON CONFLICT (instance_id, step_id) DO NOTHING",
                (
                    delivery_id,
                    instance_id,
                    step_id,
                    plan.provider,
                    plan.recipient,
                    plan.subject,
                    plan.body,
                    json.dumps(attachment_ids),
                    self.max_attempts,
                ),
            )
        record = await self.get(instance_id, step_id)
        assert record is not None
        return record

    async def get(self, instance_id: str, step_id: str) -> dict[str, Any] | None:
        return await self._one(
            f"SELECT {COLUMNS} FROM workflow_deliveries "
            " WHERE instance_id = %s AND step_id = %s",
            (instance_id, step_id),
        )

    async def claim(
        self,
        instance_id: str,
        step_id: str,
        *,
        lease_seconds: int | None = None,
    ) -> dict[str, Any] | None:
        """Atomically claim a PENDING delivery; None means someone else owns it.

        The run row is locked FOR SHARE in the same transaction. Cancel locks
        the same row FOR UPDATE, so either the claim commits first (then cancel
        sees an ATTEMPTING row and refuses) or the cancel commits first (then
        the claim sees closed_at and refuses to send). A claim older than the
        lease is expired to UNCERTAIN in the same statement: its owner may have
        crashed after the provider accepted the message, so it is never handed
        to another worker as if it were safe.
        """
        lease = self.lease_seconds if lease_seconds is None else int(lease_seconds)
        lease = max(0, lease)
        async with self._db.transaction() as tx:
            async with tx.cursor() as cur:
                await cur.execute(
                    "SELECT closed_at FROM workflow_instances "
                    " WHERE instance_id = %s FOR SHARE",
                    (instance_id,),
                )
                instance = await cur.fetchone()
                if instance is None or instance[0] is not None:
                    await cur.execute(
                        "UPDATE workflow_deliveries "
                        "   SET status = 'FAILED', last_error = 'DELIVERY_CANCELLED', "
                        "       updated_at = now() "
                        " WHERE instance_id = %s AND step_id = %s AND status = 'PENDING'",
                        (instance_id, step_id),
                    )
                    return None
                await cur.execute(
                    "WITH expired AS ("
                    "  UPDATE workflow_deliveries "
                    "     SET status = 'UNCERTAIN', last_error = 'LEASE_EXPIRED_BEFORE_OUTCOME', "
                    "         uncertain_at = now(), updated_at = now() "
                    "   WHERE instance_id = %s AND step_id = %s AND status = 'ATTEMPTING' "
                    "     AND (%s = 0 OR claimed_at < now() - (%s * interval '1 second')) "
                    "   RETURNING delivery_id"
                    ") "
                    "UPDATE workflow_deliveries "
                    "   SET status = 'ATTEMPTING', attempts = attempts + 1, claimed_at = now(), "
                    "       last_error = NULL, updated_at = now() "
                    " WHERE instance_id = %s AND step_id = %s AND status = 'PENDING' "
                    f"RETURNING {COLUMNS}",
                    (instance_id, step_id, lease, lease, instance_id, step_id),
                )
                row = await cur.fetchone()
                if row is None:
                    return None
                names = [item.name for item in cur.description or []]
                return _record(dict(zip(names, row)))

    async def mark_delivered(
        self, instance_id: str, step_id: str, attempts: int
    ) -> dict[str, Any]:
        record = await self._one(
            "UPDATE workflow_deliveries "
            "   SET status = 'DELIVERED', delivered_at = now(), uncertain_at = NULL, "
            "       last_error = NULL, updated_at = now() "
            " WHERE instance_id = %s AND step_id = %s AND attempts = %s "
            "   AND status IN ('ATTEMPTING', 'UNCERTAIN') "
            f"RETURNING {COLUMNS}",
            (instance_id, step_id, attempts),
        )
        if record is not None:
            return record
        current = await self.get(instance_id, step_id)
        if current is not None and current["status"] == "DELIVERED":
            return current
        raise RuntimeError("the delivery row is not owned by this attempt")

    async def mark_retryable(
        self, instance_id: str, step_id: str, attempts: int, code: str
    ) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                "UPDATE workflow_deliveries "
                "   SET status = 'PENDING', claimed_at = NULL, last_error = %s, updated_at = now() "
                " WHERE instance_id = %s AND step_id = %s AND attempts = %s AND status = 'ATTEMPTING'",
                (code, instance_id, step_id, attempts),
            )

    async def mark_failed(
        self, instance_id: str, step_id: str, attempts: int, code: str
    ) -> dict[str, Any] | None:
        return await self._one(
            "UPDATE workflow_deliveries "
            "   SET status = 'FAILED', last_error = %s, updated_at = now() "
            " WHERE instance_id = %s AND step_id = %s AND attempts = %s AND status = 'ATTEMPTING' "
            f"RETURNING {COLUMNS}",
            (code, instance_id, step_id, attempts),
        )

    async def mark_uncertain(
        self, instance_id: str, step_id: str, attempts: int, code: str
    ) -> dict[str, Any] | None:
        return await self._one(
            "UPDATE workflow_deliveries "
            "   SET status = 'UNCERTAIN', last_error = %s, uncertain_at = now(), updated_at = now() "
            " WHERE instance_id = %s AND step_id = %s AND attempts = %s "
            "   AND status IN ('ATTEMPTING', 'UNCERTAIN') "
            f"RETURNING {COLUMNS}",
            (code, instance_id, step_id, attempts),
        )

    async def list_for_instance(self, instance_id: str) -> list[dict[str, Any]]:
        return await self._all(
            f"SELECT {COLUMNS} FROM workflow_deliveries "
            " WHERE instance_id = %s ORDER BY created_at ASC",
            (instance_id,),
        )

    async def resolve(
        self, instance_id: str, delivery_id: str, resolution: str
    ) -> dict[str, Any] | None:
        """A person resolves an uncertain or failed delivery; nothing is sent."""
        choice = resolution.strip().upper()
        if choice not in {"DELIVERED", "FAILED"}:
            raise ValueError("resolution must be DELIVERED or FAILED")
        return await self._one(
            "UPDATE workflow_deliveries "
            "   SET status = %s, "
            "       delivered_at = CASE WHEN %s = 'DELIVERED' THEN now() ELSE delivered_at END, "
            "       uncertain_at = NULL, "
            "       last_error = CASE WHEN %s = 'FAILED' THEN 'OPERATOR_CONFIRMED_FAILED' ELSE NULL END, "
            "       updated_at = now() "
            " WHERE instance_id = %s AND delivery_id = %s "
            "   AND status IN ('UNCERTAIN', 'FAILED') "
            f"RETURNING {COLUMNS}",
            (choice, choice, choice, instance_id, delivery_id),
        )


__all__ = [
    "DeliveryOutbox",
    "LEASE_SECONDS",
    "MAX_ATTEMPTS",
    "delivery_id_for",
]
