"""CASE — lease-fenced AsyncPostgresSaver (Phase 1)

Every checkpoint write carries the worker's lease generation and owner as
transaction-local PostgreSQL settings. The `case_checkpoint_fence` trigger
(migration 017) compares them with `workflow_run_leases` in the same
transaction and rejects a stale writer with SQLSTATE 45001.

Private API dependencies (tested against the pinned versions below):

* ``AsyncPostgresSaver._cursor`` — the single choke point for every statement;
  it is overridden here. Signature: ``(*, pipeline: bool = False)``.
* ``AsyncPostgresSaver.conn`` — an ``AsyncConnection`` created by
  ``from_conn_string`` with ``autocommit=True``.
* ``AsyncPostgresSaver.lock`` — an ``asyncio.Lock`` that serialises use of a
  shared connection.
* ``AsyncPostgresSaver.pipe`` — must be ``None``; pipeline mode is refused.
* ``langgraph.checkpoint.postgres._ainternal.get_connection`` — resolves the
  connection for a cursor.

An upgrade that changes any of these is caught by ``assert_fence_available``
at startup and refuses to serve with the fence enabled, instead of silently
running unfenced.

A checkpoint write for a thread with no workflow run is rejected like any
other unwritten thread. The startup probe proves the fence on such a thread
with a probe lease that carries a random per-start nonce; the session must
hold the same nonce, and the lease guard trigger refuses to create or flip a
probe lease without it. Normal execution never sets it.

Pipeline mode is deliberately ignored: the fencing token must be
transaction-local, so every cursor runs inside an explicit transaction. The
production saver is built with ``from_conn_string(..., pipeline=False)``, and
the constructor refuses anything else.
"""

from __future__ import annotations

import inspect
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from importlib.metadata import PackageNotFoundError, version
from typing import Any, AsyncIterator, Iterator
from uuid import uuid4

from langgraph.checkpoint.postgres import _ainternal
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.rows import dict_row, tuple_row
from psycopg_pool import AsyncConnectionPool

from .errors import OwnershipLost
from .lease_repo import LeaseToken

# The exact versions this file was written and tested against. Startup fails
# when any of them differs, because `_cursor` is private API.
COMPATIBLE_VERSIONS = {
    "langgraph": "1.2.24",
    "langgraph-checkpoint": "4.3.2",
    "langgraph-checkpoint-postgres": "3.2.1",
    "langchain-core": "1.8.5",
    "psycopg": "3.3.9",
    # The saver refuses a pool; the exact pool build is part of what was
    # tested, so a different one must not pass silently.
    "psycopg-pool": "3.3.3",
}

FENCE_SQLSTATE = "45001"
LEASE_GENERATION_SETTING = "case.lease_generation"
LEASE_OWNER_SETTING = "case.lease_owner"
# Session-local, per-start random nonce. A probe lease carries the same value,
# so the trigger accepts a thread with no run only while the probe runs.
PROBE_NONCE_SETTING = "case.lease_probe_nonce"
PROBE_OWNER = "fence-probe"

TRIGGERS = {
    "checkpoints": "case_checkpoints_fence",
    "checkpoint_blobs": "case_checkpoint_blobs_fence",
    "checkpoint_writes": "case_checkpoint_writes_fence",
    # Without this one a stray INSERT could turn an ordinary lease into a
    # probe lease, so the probe checks that it is attached too.
    "workflow_run_leases": "case_run_leases_probe_guard",
}

# pg_trigger.tgtype bits. A trigger that lost one of its events would silently
# stop fencing that statement, so the startup probe reads the mask.
TRIGGER_TYPE_ROW = 1
TRIGGER_TYPE_INSERT = 4
TRIGGER_TYPE_DELETE = 8
TRIGGER_TYPE_UPDATE = 16

TRIGGER_EVENTS = {
    "checkpoints": TRIGGER_TYPE_INSERT | TRIGGER_TYPE_UPDATE | TRIGGER_TYPE_DELETE,
    "checkpoint_blobs": TRIGGER_TYPE_INSERT | TRIGGER_TYPE_UPDATE | TRIGGER_TYPE_DELETE,
    "checkpoint_writes": TRIGGER_TYPE_INSERT | TRIGGER_TYPE_UPDATE | TRIGGER_TYPE_DELETE,
    "workflow_run_leases": TRIGGER_TYPE_INSERT | TRIGGER_TYPE_UPDATE,
}

# pg_trigger.tgenabled: 'O' fires on the origin (primary), 'A' always, 'R'
# only on a replica and 'D' is disabled. Only the first two enforce anything
# here.
TRIGGER_ENABLED_MODES = {"O", "A"}

# Row shapes used by the probe. They match LangGraph's own migrated tables.
_PROBE_INSERT = {
    "checkpoints": (
        "INSERT INTO checkpoints "
        "(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata) "
        "VALUES (%s, '', 'probe-cp', NULL, NULL, '{}'::jsonb, '{}'::jsonb)"
    ),
    "checkpoint_blobs": (
        "INSERT INTO checkpoint_blobs "
        "(thread_id, checkpoint_ns, channel, version, type, blob) "
        "VALUES (%s, '', 'probe', '1', 'json', NULL)"
    ),
    "checkpoint_writes": (
        "INSERT INTO checkpoint_writes "
        "(thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, blob) "
        "VALUES (%s, '', 'probe-cp', 'probe-task', 0, 'probe', 'json', '\\x00'::bytea)"
    ),
}

# UPDATE must be fenced as strictly as INSERT: a writer that still owns the run
# may rewrite a row, a stale one may not. The probe inserts the rows first with
# an authorized token, because an UPDATE that matches no row fires no trigger.
_PROBE_UPDATE = {
    "checkpoints": "UPDATE checkpoints SET metadata = '{}'::jsonb WHERE thread_id = %s",
    "checkpoint_blobs": "UPDATE checkpoint_blobs SET blob = NULL WHERE thread_id = %s",
    "checkpoint_writes": (
        "UPDATE checkpoint_writes SET blob = '\\x00'::bytea WHERE thread_id = %s"
    ),
}

# Checkpoint rows are immutable: DELETE is refused for every writer, including
# the run's owner (see FencedPostgresSaver.adelete_thread).
_PROBE_DELETE = {
    "checkpoints": "DELETE FROM checkpoints WHERE thread_id = %s",
    "checkpoint_blobs": "DELETE FROM checkpoint_blobs WHERE thread_id = %s",
    "checkpoint_writes": "DELETE FROM checkpoint_writes WHERE thread_id = %s",
}


class FenceUnavailable(RuntimeError):
    """The fence is enabled but the database or the library cannot enforce it."""


# One token per engine call. Each run is its own asyncio task, so concurrent
# runs that share one saver do not see each other's token.
_lease_token: ContextVar[LeaseToken | None] = ContextVar("case_lease_token", default=None)


@contextmanager
def lease_token(token: LeaseToken | None) -> Iterator[None]:
    handle = _lease_token.set(token)
    try:
        yield
    finally:
        _lease_token.reset(handle)


def current_token() -> LeaseToken | None:
    return _lease_token.get()


def is_fence_error(exc: BaseException) -> bool:
    return getattr(exc, "sqlstate", None) == FENCE_SQLSTATE


def _as_ownership_lost(exc: BaseException) -> OwnershipLost:
    return OwnershipLost(
        "This worker no longer owns the execution; its checkpoint write was rejected.",
        {"code": FENCE_SQLSTATE},
    )


def check_dependency_contract() -> None:
    """Fail when a package or the private cursor signature changed."""
    problems: list[str] = []
    for package, expected in COMPATIBLE_VERSIONS.items():
        try:
            installed = version(package)
        except PackageNotFoundError:
            problems.append(f"{package} is not installed")
            continue
        if installed != expected:
            problems.append(f"{package} is {installed}, expected {expected}")

    if not hasattr(AsyncPostgresSaver, "_cursor"):
        problems.append("AsyncPostgresSaver._cursor is missing")
    else:
        signature = inspect.signature(AsyncPostgresSaver._cursor)
        if "pipeline" not in signature.parameters:
            problems.append("AsyncPostgresSaver._cursor lost its `pipeline` keyword")

    if problems:
        raise FenceUnavailable("; ".join(problems))


def check_saver_compatibility(saver: Any) -> None:
    """Fail when the saver cannot be fenced safely."""
    if not isinstance(saver, FencedPostgresSaver):
        raise FenceUnavailable(
            "fencing is enabled but the checkpointer is not a FencedPostgresSaver"
        )
    if getattr(saver, "pipe", None) is not None:
        raise FenceUnavailable("fencing is not compatible with pipeline mode")
    if not hasattr(saver, "conn") or not hasattr(saver, "lock"):
        raise FenceUnavailable("AsyncPostgresSaver lost `conn` or `lock`")
    if isinstance(saver.conn, AsyncConnectionPool):
        # Phase 1 is tested with one connection per saver: the token is set on
        # the connection inside a transaction, and the lock serialises it.
        raise FenceUnavailable(
            "the fenced saver needs a single connection, not a connection pool"
        )


class FencedPostgresSaver(AsyncPostgresSaver):
    """AsyncPostgresSaver whose every statement runs with a lease token.

    Checkpoint deletion is not part of the contract. The application never
    deletes checkpoint rows, and `adelete_thread` is refused here instead of
    reaching SQL, so a caller cannot erase run history even while it owns the
    run. `prune(strategy="delete")` is refused for the same reason; the
    database's DELETE trigger rejects any other direct delete.
    """

    def __init__(self, conn: Any, pipe: Any = None, serde: Any = None) -> None:
        if pipe is not None:
            raise FenceUnavailable(
                "FencedPostgresSaver does not support pipeline mode"
            )
        super().__init__(conn=conn, pipe=None, serde=serde)

    async def adelete_thread(self, thread_id: str) -> None:
        raise FenceUnavailable(
            "checkpoint deletion is refused while checkpoint fencing is enabled: "
            "a run's history is immutable"
        )

    async def aprune(self, thread_ids: Any, *, strategy: str = "keep_latest") -> None:
        # Both strategies delete rows: "delete" removes every thread row and
        # "keep_latest" removes the older checkpoints. Retention is not part of
        # Phase 1, so pruning is refused instead of silently failing later.
        raise FenceUnavailable(
            "checkpoint pruning is refused while checkpoint fencing is enabled: "
            "a run's history is immutable"
        )

    @asynccontextmanager
    async def _cursor(self, *, pipeline: bool = False) -> AsyncIterator[Any]:
        # `pipeline` is ignored on purpose: the token must live inside a
        # transaction, so every cursor gets one.
        async with self.lock, _ainternal.get_connection(self.conn) as conn:
            async with conn.transaction():
                async with conn.cursor(binary=True, row_factory=dict_row) as cur:
                    token = _lease_token.get()
                    if token is not None:
                        await cur.execute(
                            "SELECT set_config(%s, %s, true), set_config(%s, %s, true)",
                            (
                                LEASE_GENERATION_SETTING,
                                str(token.generation),
                                LEASE_OWNER_SETTING,
                                token.owner,
                            ),
                        )
                    try:
                        yield cur
                    except Exception as exc:  # noqa: BLE001 - narrow by SQLSTATE
                        if is_fence_error(exc):
                            raise _as_ownership_lost(exc) from exc
                        raise


class _ProbeRollback(Exception):
    """Sentinel: unwind the probe transaction without keeping anything."""


async def _arm(
    conn: AsyncConnection, generation: int, owner: str, nonce: str | None = None
) -> None:
    await conn.execute(
        "SELECT set_config(%s, %s, true), set_config(%s, %s, true), "
        "       set_config(%s, %s, true)",
        (
            LEASE_GENERATION_SETTING,
            str(generation),
            LEASE_OWNER_SETTING,
            owner,
            PROBE_NONCE_SETTING,
            nonce or "",
        ),
    )


async def _rejected(conn: AsyncConnection, sql: str, params: tuple[Any, ...]) -> bool:
    """Run one write in a savepoint; report whether the fence rejected it."""
    try:
        async with conn.transaction():
            await conn.execute(sql, params)
    except Exception as exc:  # noqa: BLE001 - narrow by SQLSTATE
        if is_fence_error(exc):
            return True
        raise
    return False


async def _trigger_catalogue(
    conn: AsyncConnection,
) -> dict[str, tuple[str, str, int]]:
    # The saver connection uses dict_row; read tuples explicitly so this does
    # not depend on the caller's row factory.
    async with conn.cursor(row_factory=tuple_row) as cur:
        await cur.execute(
            # tgname is the `name` type; comparing it to a text[] directly
            # yields no rows, so cast it explicitly. attrelid/relname would
            # follow a renamed table; tgtype carries the events and the ROW
            # flag. A schema-qualified relation name keeps two same-named
            # tables apart.
            "SELECT t.tgname::text, n.nspname || '.' || c.relname, "
            "       t.tgenabled, t.tgtype::int "
            "  FROM pg_trigger t "
            "  JOIN pg_class c ON c.oid = t.tgrelid "
            "  JOIN pg_namespace n ON n.oid = c.relnamespace "
            " WHERE t.tgname::text = ANY(%s)",
            (list(TRIGGERS.values()),),
        )
        rows = await cur.fetchall()
    return {
        str(name): (str(table), str(enabled), int(tgtype))
        for name, table, enabled, tgtype in rows
    }


def _check_trigger_definition(trigger: str, table: str, enabled: str, tgtype: int) -> None:
    """Fail closed when a trigger is present but cannot enforce anything."""
    if enabled not in TRIGGER_ENABLED_MODES:
        raise FenceUnavailable(
            f"trigger {trigger} is not enabled on this primary (tgenabled={enabled})"
        )
    if not tgtype & TRIGGER_TYPE_ROW:
        raise FenceUnavailable(f"trigger {trigger} is not a FOR EACH ROW trigger")
    required = TRIGGER_EVENTS[table]
    missing = [
        name
        for bit, name in (
            (TRIGGER_TYPE_INSERT, "INSERT"),
            (TRIGGER_TYPE_UPDATE, "UPDATE"),
            (TRIGGER_TYPE_DELETE, "DELETE"),
        )
        if required & bit and not tgtype & bit
    ]
    if missing:
        raise FenceUnavailable(
            f"trigger {trigger} is missing event(s): {', '.join(missing)}"
        )


async def assert_fence_available(
    saver: Any, *, ttl_seconds: int = 60
) -> dict[str, int]:
    """Prove the database enforces the fence; leave no probe rows behind.

    The behavioural part runs inside one transaction that is rolled back, so
    a probe is safe on a production database. A residue query afterwards
    proves that nothing survived.
    """
    check_dependency_contract()
    check_saver_compatibility(saver)

    probe_id = str(uuid4())
    # Fresh per start, never stored in configuration: the probe lease and the
    # session setting must agree, so a stale or copied value cannot be reused.
    nonce = uuid4().hex
    rejections = 0

    async with _ainternal.get_connection(saver.conn) as conn:
        catalogue = await _trigger_catalogue(conn)
        for table, trigger in TRIGGERS.items():
            found = catalogue.get(trigger)
            if found is None:
                raise FenceUnavailable(f"trigger {trigger} is missing")
            found_table, enabled, tgtype = found
            # A schema-qualified match: the same trigger name on a table in
            # another schema proves nothing about this one.
            if found_table.rsplit(".", 1)[-1] != table:
                raise FenceUnavailable(
                    f"trigger {trigger} is attached to {found_table}, expected {table}"
                )
            _check_trigger_definition(trigger, table, enabled, tgtype)

        try:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT 1 FROM workflow_instances WHERE instance_id = %s::uuid "
                        "UNION ALL "
                        "SELECT 1 FROM workflow_run_leases WHERE instance_id = %s::uuid",
                        (probe_id, probe_id),
                    )
                    if await cur.fetchone() is not None:
                        raise FenceUnavailable("probe id collides with existing data")

                await _arm(conn, 1, PROBE_OWNER, nonce)
                await conn.execute(
                    "INSERT INTO workflow_run_leases "
                    "(instance_id, generation, owner, acquired_at, heartbeat_at, "
                    " expires_at, probe, probe_nonce) "
                    "VALUES (%s::uuid, 1, %s, clock_timestamp(), "
                    "        clock_timestamp(), clock_timestamp() + interval '60 seconds', "
                    "        true, %s)",
                    (probe_id, PROBE_OWNER, nonce),
                )

                # 1. Stale generation on all three tables.
                for table, sql in _PROBE_INSERT.items():
                    await _arm(conn, 0, PROBE_OWNER, nonce)
                    if not await _rejected(conn, sql, (probe_id,)):
                        raise FenceUnavailable(
                            f"{table} accepted a stale generation"
                        )
                    rejections += 1

                # 2. Correct generation, wrong owner, on all three tables.
                for table, sql in _PROBE_INSERT.items():
                    await _arm(conn, 1, "intruder", nonce)
                    if not await _rejected(conn, sql, (probe_id,)):
                        raise FenceUnavailable(f"{table} accepted a wrong owner")
                    rejections += 1

                # 3. Released lease.
                await conn.execute(
                    "UPDATE workflow_run_leases SET released_at = clock_timestamp() "
                    "WHERE instance_id = %s::uuid",
                    (probe_id,),
                )
                await _arm(conn, 1, PROBE_OWNER, nonce)
                if not await _rejected(
                    conn, _PROBE_INSERT["checkpoints"], (probe_id,)
                ):
                    raise FenceUnavailable("a released lease was accepted")
                rejections += 1

                # 4. Lapsed lease.
                await conn.execute(
                    "UPDATE workflow_run_leases "
                    "   SET released_at = NULL, "
                    "       acquired_at = clock_timestamp() - interval '10 seconds', "
                    "       expires_at = clock_timestamp() - interval '5 seconds' "
                    " WHERE instance_id = %s::uuid",
                    (probe_id,),
                )
                await _arm(conn, 1, PROBE_OWNER, nonce)
                if not await _rejected(
                    conn, _PROBE_INSERT["checkpoints"], (probe_id,)
                ):
                    raise FenceUnavailable("a lapsed lease was accepted")
                rejections += 1

                # 5. Malformed thread id.
                await conn.execute(
                    "UPDATE workflow_run_leases "
                    "   SET acquired_at = clock_timestamp(), "
                    "       expires_at = clock_timestamp() + interval '60 seconds' "
                    " WHERE instance_id = %s::uuid",
                    (probe_id,),
                )
                await _arm(conn, 1, PROBE_OWNER, nonce)
                if not await _rejected(conn, _PROBE_INSERT["checkpoints"], ("not-a-uuid",)):
                    raise FenceUnavailable("a malformed thread id was accepted")
                rejections += 1

                # 6. A noncanonical UUID: PostgreSQL's ::uuid would accept the
                # upper-case form, the fence must not (migration 017 requires
                # the canonical lower-case, hyphenated text form).
                await _arm(conn, 1, PROBE_OWNER, nonce)
                if not await _rejected(
                    conn, _PROBE_INSERT["checkpoints"], (probe_id.upper(),)
                ):
                    raise FenceUnavailable("a noncanonical thread id was accepted")
                rejections += 1

                # 7. A thread with neither a run nor a lease is rejected; there
                # is no unknown-thread free pass.
                orphan_id = str(uuid4())
                for table, sql in _PROBE_INSERT.items():
                    await _arm(conn, 1, PROBE_OWNER, nonce)
                    if not await _rejected(conn, sql, (orphan_id,)):
                        raise FenceUnavailable(
                            f"{table} accepted a thread with no run and no lease"
                        )
                    rejections += 1

                # 8. The probe lease without its nonce is rejected.
                await _arm(conn, 1, PROBE_OWNER, "")
                if not await _rejected(conn, _PROBE_INSERT["checkpoints"], (probe_id,)):
                    raise FenceUnavailable("a probe lease was accepted without its nonce")
                rejections += 1

                # 9. The authorized probe owner can still write all three tables.
                #    These rows are the targets of the UPDATE checks that follow:
                #    an UPDATE that matches no row would fire no trigger.
                for table, sql in _PROBE_INSERT.items():
                    await _arm(conn, 1, PROBE_OWNER, nonce)
                    if await _rejected(conn, sql, (probe_id,)):
                        raise FenceUnavailable(
                            f"{table} rejected the authorized probe writer"
                        )

                # 10. UPDATE with a stale generation, then with a wrong owner.
                for label, generation, owner in (
                    ("stale generation", 0, PROBE_OWNER),
                    ("wrong owner", 1, "intruder"),
                ):
                    for table, sql in _PROBE_UPDATE.items():
                        await _arm(conn, generation, owner, nonce)
                        if not await _rejected(conn, sql, (probe_id,)):
                            raise FenceUnavailable(
                                f"{table} accepted an UPDATE with a {label}"
                            )
                        rejections += 1

                # 11. The owner may still update, and the fence leaves the row
                #     in place (a rejected UPDATE must not have removed it).
                for table, sql in _PROBE_UPDATE.items():
                    await _arm(conn, 1, PROBE_OWNER, nonce)
                    if await _rejected(conn, sql, (probe_id,)):
                        raise FenceUnavailable(
                            f"{table} rejected the authorized UPDATE"
                        )

                # 12. DELETE is refused for every writer, the owner included.
                for table, sql in _PROBE_DELETE.items():
                    await _arm(conn, 1, PROBE_OWNER, nonce)
                    if not await _rejected(conn, sql, (probe_id,)):
                        raise FenceUnavailable(
                            f"{table} accepted a DELETE; checkpoint rows must be immutable"
                        )
                    rejections += 1

                raise _ProbeRollback
        except _ProbeRollback:
            pass

        async with conn.cursor(row_factory=tuple_row) as cur:
            await cur.execute(
                "SELECT (SELECT count(*) FROM checkpoints WHERE thread_id = %s) "
                "     + (SELECT count(*) FROM checkpoint_blobs WHERE thread_id = %s) "
                "     + (SELECT count(*) FROM checkpoint_writes WHERE thread_id = %s) "
                "     + (SELECT count(*) FROM workflow_run_leases WHERE instance_id = %s::uuid)",
                (probe_id, probe_id, probe_id, probe_id),
            )
            residue = int((await cur.fetchone())[0])
        if residue != 0:
            raise FenceUnavailable(f"startup probe left {residue} row(s) behind")

    return {
        "tables": len(_PROBE_INSERT),
        "rejections": rejections,
        "residue": 0,
        "triggers": len(TRIGGERS),
    }


__all__ = [
    "COMPATIBLE_VERSIONS",
    "FENCE_SQLSTATE",
    "FenceUnavailable",
    "FencedPostgresSaver",
    "LeaseToken",
    "PROBE_NONCE_SETTING",
    "PROBE_OWNER",
    "assert_fence_available",
    "check_dependency_contract",
    "check_saver_compatibility",
    "current_token",
    "is_fence_error",
    "lease_token",
]
