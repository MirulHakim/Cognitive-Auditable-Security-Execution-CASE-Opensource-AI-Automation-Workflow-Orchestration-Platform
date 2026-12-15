"""CASE — workflow execution leases (Phase 1)

One row per run in `workflow_run_leases`. `generation` is the fencing token:
it increases on every takeover, and the checkpoint trigger
(`case_checkpoint_fence`, migration 017) rejects any writer that presents an
older generation, the wrong owner, a released lease or a lapsed lease.

The lease is an accident-safety boundary, not a security boundary: the
application role can update the table, so a compromised process can defeat
it. It stops stale workers and operator mistakes, which is what it is for.

Every timestamp decision uses `clock_timestamp()`, never `now()`: `now()` is
fixed at transaction start, so a statement that waited on a row lock would
otherwise compare against a stale time.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator
from uuid import uuid4

from psycopg import AsyncConnection

from ..storage.database import Database
from .errors import ownership_lost

logger = logging.getLogger(__name__)

# One identity per process. The random suffix keeps two containers with the
# same hostname and pid apart; without it a generation check could pass for
# the wrong worker.
PROCESS_OWNER = f"{socket.gethostname()}:{os.getpid()}:{uuid4()}"

LEASE_COLUMNS = (
    "instance_id, generation, owner, acquired_at, heartbeat_at, expires_at, "
    "released_at, release_reason, recovery_attempts"
)


@dataclass(frozen=True, slots=True)
class LeaseToken:
    """The fencing token a worker presents to the fence."""

    generation: int
    owner: str


def lease_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "instanceId": str(row[0]),
        "generation": int(row[1]),
        "owner": row[2],
        "acquiredAt": row[3],
        "heartbeatAt": row[4],
        "expiresAt": row[5],
        "releasedAt": row[6],
        "releaseReason": row[7],
        "recoveryAttempts": int(row[8]),
    }


class LeaseRepo:
    def __init__(
        self,
        database: Database,
        *,
        ttl_seconds: int = 60,
        owner: str = PROCESS_OWNER,
    ) -> None:
        self._db = database
        self.ttl_seconds = max(1, int(ttl_seconds))
        self.owner = owner

    # -- helpers ---------------------------------------------------------

    async def _fetch(
        self, conn: AsyncConnection, sql: str, params: Any
    ) -> tuple[Any, ...] | None:
        async with conn.cursor() as cur:
            await cur.execute(sql, params)
            return await cur.fetchone()

    @asynccontextmanager
    async def _connection(
        self, session: AsyncConnection | None
    ) -> AsyncIterator[AsyncConnection]:
        if session is not None:
            yield session
            return
        async with self._db.connection() as conn:
            yield conn

    async def current(self, instance_id: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await self._fetch(
                conn,
                f"SELECT {LEASE_COLUMNS} FROM workflow_run_leases WHERE instance_id = %s",
                (instance_id,),
            )
        return lease_row(row) if row else None

    # -- lifecycle -------------------------------------------------------

    async def acquire_new(
        self, instance_id: str, *, session: AsyncConnection
    ) -> LeaseToken:
        """Generation 1, in the same transaction as the run's insert."""
        row = await self._fetch(
            session,
            "INSERT INTO workflow_run_leases "
            "  (instance_id, generation, owner, acquired_at, heartbeat_at, expires_at) "
            "VALUES (%s, 1, %s, clock_timestamp(), clock_timestamp(), "
            "        clock_timestamp() + (%s * interval '1 second')) "
            "ON CONFLICT (instance_id) DO NOTHING "
            "RETURNING generation, owner",
            (instance_id, self.owner, self.ttl_seconds),
        )
        if row is None:
            # The run id is unique, so this means a lease already exists for
            # it: starting over a run that is already leased is refused.
            raise ownership_lost(
                "This execution already has an owner.", {"instanceId": instance_id}
            )
        return LeaseToken(generation=int(row[0]), owner=str(row[1]))

    async def takeover(
        self, instance_id: str, *, session: AsyncConnection | None = None
    ) -> LeaseToken | None:
        """Take a released or lapsed lease; bump the generation.

        Returns None when another worker still holds a live lease.
        `clock_timestamp()` makes the expiry condition correct even when this
        statement waited on the current owner's FOR SHARE lock. Passing the
        caller's transaction makes a refusal roll back with it, so a refused
        request never leaves a bumped generation behind.
        """
        async with self._connection(session) as conn:
            row = await self._fetch(
                conn,
                "UPDATE workflow_run_leases "
                "   SET generation = generation + 1, "
                "       owner = %s, "
                "       acquired_at = clock_timestamp(), "
                "       heartbeat_at = clock_timestamp(), "
                "       expires_at = clock_timestamp() + (%s * interval '1 second'), "
                "       released_at = NULL, "
                "       release_reason = NULL, "
                "       recovery_attempts = recovery_attempts + 1 "
                " WHERE instance_id = %s "
                "   AND (released_at IS NOT NULL OR expires_at <= clock_timestamp()) "
                "RETURNING generation, owner",
                (self.owner, self.ttl_seconds, instance_id),
            )
        if row is None:
            return None
        return LeaseToken(generation=int(row[0]), owner=str(row[1]))

    async def heartbeat(self, instance_id: str, token: LeaseToken) -> bool:
        """Extend a live lease. Never revives a lapsed or released one."""
        async with self._db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE workflow_run_leases "
                    "   SET heartbeat_at = clock_timestamp(), "
                    "       expires_at = clock_timestamp() + (%s * interval '1 second') "
                    " WHERE instance_id = %s AND generation = %s AND owner = %s "
                    "   AND released_at IS NULL "
                    "   AND expires_at > clock_timestamp()",
                    (self.ttl_seconds, instance_id, token.generation, token.owner),
                )
                return cur.rowcount > 0

    async def renew(
        self,
        instance_id: str,
        token: LeaseToken,
        *,
        seconds: int,
        session: AsyncConnection,
    ) -> None:
        """Extend the lease for one bounded reconciliation window.

        Called by `InstanceService._reconcile` after `verify()` has locked the
        row FOR SHARE, inside the reconciliation transaction. It gives the
        writes that follow a fresh window, so a reconcile that started near the
        end of a lease is not rejected halfway through by the checkpoint
        trigger. The window is clamped to the configured TTL, so it can never
        be longer than a normal lease, and it is bounded by
        WORKFLOW_RECONCILE_SECONDS in the service.

        It cannot revive anything: the same generation and owner must still
        hold an unreleased lease. A missing row is a lost ownership, not a
        silent no-op.
        """
        window = max(1, min(int(seconds), self.ttl_seconds))
        row = await self._fetch(
            session,
            "UPDATE workflow_run_leases "
            "   SET heartbeat_at = clock_timestamp(), "
            "       expires_at = clock_timestamp() + (%s * interval '1 second') "
            " WHERE instance_id = %s AND generation = %s AND owner = %s "
            "   AND released_at IS NULL "
            "RETURNING generation",
            (window, instance_id, token.generation, token.owner),
        )
        if row is None:
            raise ownership_lost(
                "This worker no longer owns the execution.",
                {"instanceId": instance_id, "generation": token.generation},
            )

    async def release(
        self, instance_id: str, token: LeaseToken, reason: str
    ) -> bool:
        """Ownership-checked and idempotent."""
        async with self._db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE workflow_run_leases "
                    "   SET released_at = clock_timestamp(), release_reason = %s "
                    " WHERE instance_id = %s AND generation = %s AND owner = %s "
                    "   AND released_at IS NULL",
                    (reason, instance_id, token.generation, token.owner),
                )
                return cur.rowcount > 0

    async def release_owned(
        self, instance_id: str, token: LeaseToken, reason: str, *, session: AsyncConnection
    ) -> None:
        """Release inside an existing transaction (terminal writes)."""
        await session.execute(
            "UPDATE workflow_run_leases "
            "   SET released_at = clock_timestamp(), release_reason = %s "
            " WHERE instance_id = %s AND generation = %s AND owner = %s "
            "   AND released_at IS NULL",
            (reason, instance_id, token.generation, token.owner),
        )

    async def revoke(
        self, instance_id: str, reason: str, *, session: AsyncConnection | None = None
    ) -> bool:
        """Cancellation: revoke whoever holds the run, unconditionally.

        Cancellation must work while a worker is executing, so it does not
        check the generation. It waits for the worker's FOR SHARE lock at
        most, then the worker's next checkpoint write is rejected. Passing the
        cancellation transaction keeps the lock order instance -> lease.
        """
        async with self._connection(session) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE workflow_run_leases "
                    "   SET released_at = clock_timestamp(), release_reason = %s "
                    " WHERE instance_id = %s AND released_at IS NULL",
                    (reason, instance_id),
                )
                return cur.rowcount > 0

    # -- verification ----------------------------------------------------

    async def verify(
        self, instance_id: str, token: LeaseToken, *, session: AsyncConnection
    ) -> None:
        """Lock and check ownership; raise OwnershipLost on any mismatch.

        Called inside the caller's transaction. The FOR SHARE lock stays held
        until commit, so takeover and cancellation cannot slip in between the
        check and the writes that follow.
        """
        row = await self._fetch(
            session,
            "SELECT generation, owner, released_at, (expires_at <= clock_timestamp()) "
            "  FROM workflow_run_leases WHERE instance_id = %s FOR SHARE",
            (instance_id,),
        )
        if row is None:
            raise ownership_lost(
                "This execution has no owner lease.", {"instanceId": instance_id}
            )
        generation, owner, released_at, expired = row
        if (
            int(generation) != int(token.generation)
            or str(owner) != token.owner
            or released_at is not None
            or bool(expired)
        ):
            raise ownership_lost(
                "This worker no longer owns the execution.",
                {"instanceId": instance_id, "generation": int(generation)},
            )


class LeaseHeartbeat:
    """Keep a lease alive while an engine call runs.

    One failed beat marks the worker invalid and stops the task. It never
    cancels the node: a half-finished send is worse than a rejected write, and
    the checkpoint fence is the real gate.

    The caller stops the heartbeat (and awaits it) right after the engine call
    returns and before reconciliation starts: no beat may race the
    reconciliation transaction. `InstanceService._engine_then_reconcile` owns
    that order; a worker whose beat failed does not reconcile at all.
    """

    def __init__(
        self, leases: LeaseRepo, instance_id: str, token: LeaseToken, interval: float
    ) -> None:
        self._leases = leases
        self._instance_id = instance_id
        self._token = token
        self._interval = max(0.05, float(interval))
        self._task: asyncio.Task[None] | None = None
        self.lost = False

    async def _beat(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._interval)
                if not await self._leases.heartbeat(self._instance_id, self._token):
                    self.lost = True
                    logger.warning(
                        "workflow lease heartbeat lost instance=%s generation=%s",
                        self._instance_id,
                        self._token.generation,
                    )
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            self.lost = True
            logger.warning(
                "workflow lease heartbeat failed instance=%s generation=%s",
                self._instance_id,
                self._token.generation,
                exc_info=True,
            )

    async def start(self) -> None:
        self._task = asyncio.create_task(self._beat())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def __aenter__(self) -> "LeaseHeartbeat":
        await self.start()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.stop()


__all__ = [
    "LeaseHeartbeat",
    "LeaseRepo",
    "LeaseToken",
    "PROCESS_OWNER",
    "lease_row",
]
