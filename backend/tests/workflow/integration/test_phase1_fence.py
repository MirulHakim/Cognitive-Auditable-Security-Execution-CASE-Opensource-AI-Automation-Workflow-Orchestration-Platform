"""Phase 1 — production checkpoint fencing, against real PostgreSQL.

Every test here uses a real FencedPostgresSaver, the real triggers installed by
`src.storage.fence_setup`, and real lease rows. No in-memory checkpointer and no
mock for the fence.

Scope: lease lifecycle, all three checkpoint triggers, the startup probe, gate
decision persistence, ownership-checked reconciliation, cancellation
revocation, flag-off behaviour and the migration backfill.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import psycopg
import pytest

from src.audit.catalogue import AuditAction
from src.workflow.errors import OwnershipLost, WorkflowError
from src.workflow.fenced_saver import FenceUnavailable, assert_fence_available
from src.workflow.fenced_saver import PROBE_OWNER, lease_token
from src.workflow.lease_repo import LeaseToken

pytestmark = pytest.mark.integration

INSERT_CHECKPOINT = (
    "INSERT INTO checkpoints "
    "(thread_id, checkpoint_ns, checkpoint_id, checkpoint, metadata) "
    "VALUES (%s, '', 'cp-test', '{}'::jsonb, '{}'::jsonb)"
)
INSERT_BLOB = (
    "INSERT INTO checkpoint_blobs (thread_id, checkpoint_ns, channel, version, type, blob) "
    "VALUES (%s, '', 'chan', '1', 'json', NULL)"
)
INSERT_WRITE = (
    "INSERT INTO checkpoint_writes "
    "(thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, blob) "
    "VALUES (%s, '', 'cp-test', 'task', 0, 'chan', 'json', '\\x00'::bytea)"
)
ALL_INSERTS = (INSERT_CHECKPOINT, INSERT_BLOB, INSERT_WRITE)

UPDATE_CHECKPOINT = "UPDATE checkpoints SET metadata = '{}'::jsonb WHERE thread_id = %s"
UPDATE_BLOB = "UPDATE checkpoint_blobs SET blob = NULL WHERE thread_id = %s"
UPDATE_WRITE = "UPDATE checkpoint_writes SET blob = '\\x00'::bytea WHERE thread_id = %s"
ALL_UPDATES = (UPDATE_CHECKPOINT, UPDATE_BLOB, UPDATE_WRITE)

DELETE_CHECKPOINT = "DELETE FROM checkpoints WHERE thread_id = %s"
DELETE_BLOB = "DELETE FROM checkpoint_blobs WHERE thread_id = %s"
DELETE_WRITE = "DELETE FROM checkpoint_writes WHERE thread_id = %s"
ALL_DELETES = (DELETE_CHECKPOINT, DELETE_BLOB, DELETE_WRITE)


async def _start_run(fenced, user, template) -> str:
    detail = await fenced.instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    assert detail["instance"]["status"] == "PAUSED"
    return detail["instance"]["instanceId"]


async def _lease(fenced, instance_id: str) -> dict | None:
    return await fenced.leases.current(instance_id)


async def _attempt(
    fenced, sql: str, params, *, generation: int, owner: str, nonce: str = ""
) -> None:
    """One fenced insert; raises whatever the trigger raises."""
    async with fenced.db.transaction() as tx:
        await tx.execute(
            "SELECT set_config('case.lease_generation', %s, true), "
            "       set_config('case.lease_owner', %s, true), "
            "       set_config('case.lease_probe_nonce', %s, true)",
            (str(generation), owner, nonce),
        )
        await tx.execute(sql, params)


async def _attempt_all(
    fenced, thread_id: str, *, generation: int, owner: str, nonce: str = ""
) -> None:
    for sql in ALL_INSERTS:
        await _attempt(
            fenced, sql, (thread_id,), generation=generation, owner=owner, nonce=nonce
        )


def _is_fence_error(exc: BaseException) -> bool:
    return getattr(exc, "sqlstate", None) == "45001"


async def _count(fenced, table: str, thread_id: str, marker: str) -> int:
    """Count only the rows this test tried to insert.

    A real run already has checkpoints from its own gate interrupt, so an
    absolute count would prove nothing.
    """
    column = {
        "checkpoints": "checkpoint_id",
        "checkpoint_blobs": "channel",
        "checkpoint_writes": "task_id",
    }[table]
    async with fenced.db.connection() as conn:
        row = await (
            await conn.execute(
                f"SELECT count(*) FROM {table} WHERE thread_id = %s AND {column} = %s",
                (thread_id, marker),
            )
        ).fetchone()
    return int(row[0])


# ---------------------------------------------------------------------------
# Lease lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_start_creates_generation_one_and_releases_on_pause(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    lease = await _lease(fenced, instance_id)
    assert lease is not None
    assert lease["generation"] == 1
    assert lease["owner"] == "test-owner"
    assert lease["releasedAt"] is not None
    assert lease["releaseReason"] == "PAUSED"


@pytest.mark.anyio
async def test_takeover_bumps_the_generation_and_a_live_lease_is_refused(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)

    first = await fenced.leases.takeover(instance_id)
    assert first == LeaseToken(generation=2, owner="test-owner")

    # The lease is live now, so a second takeover must not succeed.
    assert await fenced.leases.takeover(instance_id) is None

    assert await fenced.leases.heartbeat(instance_id, first) is True
    assert await fenced.leases.release(instance_id, first, "TEST") is True

    # A released lease is never revived by a heartbeat...
    assert await fenced.leases.heartbeat(instance_id, first) is False
    # ...only a takeover, which bumps again.
    third = await fenced.leases.takeover(instance_id)
    assert third == LeaseToken(generation=3, owner="test-owner")


@pytest.mark.anyio
async def test_heartbeat_refuses_a_lapsed_lease(fenced, user, approved_template) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    token = await fenced.leases.takeover(instance_id)
    assert token is not None

    async with fenced.db.connection() as conn:
        await conn.execute(
            "UPDATE workflow_run_leases "
            "   SET acquired_at = clock_timestamp() - interval '10 seconds', "
            "       expires_at = clock_timestamp() - interval '5 seconds' "
            " WHERE instance_id = %s",
            (instance_id,),
        )
    assert await fenced.leases.heartbeat(instance_id, token) is False


@pytest.mark.anyio
async def test_two_workers_racing_for_one_lease_only_one_wins(
    fenced, user, approved_template
) -> None:
    """Two real connections contend for the same row; the lock picks one."""
    import asyncio

    from src.workflow.lease_repo import LeaseRepo

    instance_id = await _start_run(fenced, user, approved_template)
    workers = [
        LeaseRepo(fenced.db, ttl_seconds=60, owner=f"worker-{index}")
        for index in range(2)
    ]
    winners = await asyncio.gather(*(worker.takeover(instance_id) for worker in workers))

    granted = [token for token in winners if token is not None]
    assert len(granted) == 1
    assert granted[0].generation == 2
    # Exactly one generation was spent, not one per contender.
    lease = await _lease(fenced, instance_id)
    assert lease["generation"] == 2
    assert lease["owner"] == granted[0].owner


# ---------------------------------------------------------------------------
# Checkpoint triggers
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_stale_generation_is_rejected_on_all_three_tables(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    token = await fenced.leases.takeover(instance_id)
    assert token is not None

    for sql in ALL_INSERTS:
        with pytest.raises(psycopg.errors.DatabaseError) as caught:
            await _attempt(fenced, sql, (instance_id,), generation=1, owner="test-owner")
        assert caught.value.sqlstate == "45001"
    assert await _count(fenced, "checkpoints", instance_id, "cp-test") == 0


@pytest.mark.anyio
async def test_wrong_owner_is_rejected_and_the_owner_is_accepted(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    token = await fenced.leases.takeover(instance_id)
    assert token is not None

    with pytest.raises(psycopg.errors.DatabaseError) as caught:
        await _attempt(
            fenced, INSERT_CHECKPOINT, (instance_id,), generation=2, owner="intruder"
        )
    assert caught.value.sqlstate == "45001"

    await _attempt(fenced, INSERT_CHECKPOINT, (instance_id,), generation=2, owner="test-owner")
    assert await _count(fenced, "checkpoints", instance_id, "cp-test") == 1


@pytest.mark.anyio
async def test_released_and_expired_leases_are_rejected(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    token = await fenced.leases.takeover(instance_id)
    assert token is not None

    # Released by cancellation-style revocation.
    await fenced.leases.revoke(instance_id, "TEST")
    with pytest.raises(psycopg.errors.DatabaseError) as caught:
        await _attempt(
            fenced, INSERT_CHECKPOINT, (instance_id,), generation=2, owner="test-owner"
        )
    assert caught.value.sqlstate == "45001"

    # A fresh takeover, then the lease lapses.
    token = await fenced.leases.takeover(instance_id)
    assert token is not None and token.generation == 3
    async with fenced.db.connection() as conn:
        await conn.execute(
            "UPDATE workflow_run_leases "
            "   SET acquired_at = clock_timestamp() - interval '10 seconds', "
            "       expires_at = clock_timestamp() - interval '5 seconds' "
            " WHERE instance_id = %s",
            (instance_id,),
        )
    with pytest.raises(psycopg.errors.DatabaseError) as caught:
        await _attempt(
            fenced, INSERT_CHECKPOINT, (instance_id,), generation=3, owner="test-owner"
        )
    assert caught.value.sqlstate == "45001"


@pytest.mark.anyio
async def test_malformed_thread_id_is_rejected_with_45001(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    token = await fenced.leases.takeover(instance_id)
    assert token is not None

    with pytest.raises(psycopg.errors.DatabaseError) as caught:
        await _attempt(
            fenced, INSERT_CHECKPOINT, ("not-a-uuid",), generation=token.generation,
            owner="test-owner",
        )
    # Not 22P02: a malformed id is a fence reject like any other.
    assert caught.value.sqlstate == "45001"


# ---------------------------------------------------------------------------
# Probe-only authorization for a thread with no run
# ---------------------------------------------------------------------------


class _Rollback(Exception):
    """Abort the test transaction on purpose; nothing may survive it."""


INSERT_PROBE_LEASE = (
    "INSERT INTO workflow_run_leases "
    "(instance_id, generation, owner, acquired_at, heartbeat_at, expires_at, "
    " probe, probe_nonce) "
    "VALUES (%s::uuid, 1, %s, clock_timestamp(), clock_timestamp(), "
    "        clock_timestamp() + interval '60 seconds', %s, %s)"
)


@pytest.mark.anyio
async def test_unknown_thread_without_authorization_is_rejected(
    fenced, user, approved_template
) -> None:
    thread_id = str(uuid4())
    for sql in ALL_INSERTS:
        with pytest.raises(psycopg.errors.DatabaseError) as caught:
            await _attempt(
                fenced, sql, (thread_id,), generation=1, owner=PROBE_OWNER
            )
        assert caught.value.sqlstate == "45001"
    for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
        assert await _count(fenced, table, thread_id, "cp-test") == 0


@pytest.mark.anyio
async def test_unknown_thread_with_probe_authorization_is_accepted(
    fenced,
) -> None:
    thread_id = str(uuid4())
    nonce = uuid4().hex
    accepted = 0
    try:
        async with fenced.db.transaction() as tx:
            await tx.execute(
                "SELECT set_config('case.lease_generation', '1', true), "
                "       set_config('case.lease_owner', %s, true), "
                "       set_config('case.lease_probe_nonce', %s, true)",
                (PROBE_OWNER, nonce),
            )
            await tx.execute(INSERT_PROBE_LEASE, (thread_id, PROBE_OWNER, True, nonce))
            for sql in ALL_INSERTS:
                await tx.execute(sql, (thread_id,))
                accepted += 1
            raise _Rollback
    except _Rollback:
        pass
    assert accepted == 3
    for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
        assert await _count(fenced, table, thread_id, "cp-test") == 0


@pytest.mark.anyio
async def test_forged_probe_authorization_is_rejected(fenced, pg_urls) -> None:
    thread_id = str(uuid4())
    real_nonce = uuid4().hex
    forged_nonce = uuid4().hex

    async with fenced.db.transaction() as tx:
        await tx.execute(
            "SELECT set_config('case.lease_probe_nonce', %s, true)", (real_nonce,)
        )
        await tx.execute(INSERT_PROBE_LEASE, (thread_id, PROBE_OWNER, True, real_nonce))
    try:
        for sql in ALL_INSERTS:
            with pytest.raises(psycopg.errors.DatabaseError) as caught:
                await _attempt(
                    fenced, sql, (thread_id,), generation=1, owner=PROBE_OWNER,
                    nonce=forged_nonce,
                )
            assert caught.value.sqlstate == "45001"
    finally:
        # The app role may not DELETE a lease; clean up as the owner.
        with psycopg.connect(pg_urls.owner, autocommit=True) as owner:
            owner.execute(
                "DELETE FROM workflow_run_leases WHERE instance_id = %s::uuid",
                (thread_id,),
            )
    for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
        assert await _count(fenced, table, thread_id, "cp-test") == 0


@pytest.mark.anyio
async def test_a_probe_lease_cannot_write_a_real_run(
    fenced, pg_urls, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    nonce = uuid4().hex

    # Remove the run's real lease as the owner, then try a probe lease on the
    # same (real) thread. The run row still exists, so the probe path must
    # refuse it. The original lease is restored afterwards.
    with psycopg.connect(pg_urls.owner, autocommit=True) as owner:
        saved = owner.execute(
            "DELETE FROM workflow_run_leases WHERE instance_id = %s::uuid "
            "RETURNING generation, owner, acquired_at, heartbeat_at, expires_at, "
            "          released_at, release_reason",
            (instance_id,),
        ).fetchone()
        assert saved is not None
        try:
            with pytest.raises(psycopg.errors.DatabaseError) as caught:
                async with fenced.db.transaction() as tx:
                    await tx.execute(
                        "SELECT set_config('case.lease_generation', %s, true), "
                        "       set_config('case.lease_owner', %s, true), "
                        "       set_config('case.lease_probe_nonce', %s, true)",
                        (str(saved[0]), PROBE_OWNER, nonce),
                    )
                    await tx.execute(
                        INSERT_PROBE_LEASE, (instance_id, PROBE_OWNER, True, nonce)
                    )
                    await tx.execute(INSERT_CHECKPOINT, (instance_id,))
            assert caught.value.sqlstate == "45001"
        finally:
            owner.execute(
                "INSERT INTO workflow_run_leases "
                "(instance_id, generation, owner, acquired_at, heartbeat_at, "
                " expires_at, released_at, release_reason) "
                "VALUES (%s::uuid, %s, %s, %s, %s, %s, %s, %s)",
                (instance_id, *saved),
            )


@pytest.mark.anyio
async def test_a_normal_lease_without_a_run_is_rejected(fenced) -> None:
    thread_id = str(uuid4())
    # A matching token and a live lease, but no workflow run behind the thread.
    with pytest.raises(psycopg.errors.DatabaseError) as caught:
        async with fenced.db.transaction() as tx:
            await tx.execute(
                "INSERT INTO workflow_run_leases "
                "(instance_id, generation, owner, expires_at) "
                "VALUES (%s::uuid, 1, 'test-owner', clock_timestamp() + interval '60 seconds')",
                (thread_id,),
            )
            await tx.execute(
                "SELECT set_config('case.lease_generation', '1', true), "
                "       set_config('case.lease_owner', 'test-owner', true)"
            )
            await tx.execute(INSERT_CHECKPOINT, (thread_id,))
    assert caught.value.sqlstate == "45001"


# ---------------------------------------------------------------------------
# Startup probe
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_probe_leaves_no_rows_behind(fenced) -> None:
    async with fenced.db.connection() as conn:
        before = {}
        for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
            row = await (await conn.execute(f"SELECT count(*) FROM {table}")).fetchone()
            before[table] = int(row[0])
        row = await (await conn.execute("SELECT count(*) FROM workflow_run_leases")).fetchone()
        before["workflow_run_leases"] = int(row[0])

    result = await assert_fence_available(fenced.saver, ttl_seconds=60)
    assert result["residue"] == 0
    assert result["rejections"] >= 5

    async with fenced.db.connection() as conn:
        for table, expected in before.items():
            row = await (await conn.execute(f"SELECT count(*) FROM {table}")).fetchone()
            assert int(row[0]) == expected


@pytest.mark.anyio
async def test_probe_fails_when_a_trigger_is_missing(pg_urls, fenced) -> None:
    with psycopg.connect(pg_urls.owner, autocommit=True) as owner:
        owner.execute("DROP TRIGGER case_checkpoint_writes_fence ON checkpoint_writes")
    with pytest.raises(FenceUnavailable):
        await assert_fence_available(fenced.saver, ttl_seconds=60)


# ---------------------------------------------------------------------------
# Gate decisions
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_gate_decision_is_persisted_with_the_approval(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    await fenced.instance_service.respond(
        instance_id, approved=True, comments="Looks right.", user=user
    )

    decision = await fenced.instances.gate_decision(instance_id, 1)
    assert decision is not None
    assert decision["decision"] == "APPROVED"
    assert decision["decidedBy"] == "u-operator"
    assert decision["decidedByRole"] == "operator"
    assert decision["comments"] == "Looks right."
    assert decision["generation"] == 2  # the takeover that resumed it


@pytest.mark.anyio
async def test_a_second_decision_for_the_same_gate_keeps_the_first(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    first = await fenced.instances.record_gate_decision(
        instance_id=instance_id,
        gate=1,
        decision="APPROVED",
        decided_by="u-operator",
        decided_by_role="operator",
        comments="first",
        comment_hash=None,
        generation=2,
    )
    second = await fenced.instances.record_gate_decision(
        instance_id=instance_id,
        gate=1,
        decision="REJECTED",
        decided_by="u-operator",
        decided_by_role="operator",
        comments="second",
        comment_hash=None,
        generation=3,
    )
    assert first is True and second is False
    stored = await fenced.instances.gate_decision(instance_id, 1)
    assert stored["decision"] == "APPROVED"
    assert stored["comments"] == "first"


# ---------------------------------------------------------------------------
# Ownership-checked reconciliation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_stale_reconcile_writes_nothing(
    fenced, user, approved_template, db
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    stale = await fenced.leases.takeover(instance_id)
    assert stale is not None
    await fenced.leases.release(instance_id, stale, "TEST")
    current = await fenced.leases.takeover(instance_id)
    assert current is not None and current.generation == stale.generation + 1

    before = {
        "runs": len((await fenced.instance_service.detail(instance_id))["stepRuns"]),
        "audit": await _audit_count(db, instance_id),
    }

    with pytest.raises(OwnershipLost):
        await fenced.instance_service._reconcile(
            instance_id, None, user, set(), stale
        )

    after = await fenced.instance_service.detail(instance_id)
    assert after["instance"]["status"] == "PAUSED"
    assert len(after["stepRuns"]) == before["runs"]
    assert await _audit_count(db, instance_id) == before["audit"]


@pytest.mark.anyio
async def test_a_stale_worker_cannot_fail_a_live_run(
    fenced, user, approved_template, db
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    stale = await fenced.leases.takeover(instance_id)
    assert stale is not None
    await fenced.leases.release(instance_id, stale, "TEST")
    current = await fenced.leases.takeover(instance_id)
    assert current is not None

    before = await _audit_count(db, instance_id)
    await fenced.instance_service._fail_instance(
        instance_id, user, "ENGINE_START_FAILED", token=stale
    )

    detail = await fenced.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "PAUSED"
    assert detail["instance"]["finalStatus"] is None
    assert await _audit_count(db, instance_id) == before


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_cancel_revokes_the_lease_and_blocks_the_old_writer(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    token = await fenced.leases.takeover(instance_id)
    assert token is not None

    detail = await fenced.instance_service.cancel(instance_id, user)
    assert detail["instance"]["status"] == "CANCELLED"

    lease = await _lease(fenced, instance_id)
    assert lease["releasedAt"] is not None
    assert lease["releaseReason"] == "CANCELLED"

    with pytest.raises(psycopg.errors.DatabaseError) as caught:
        await _attempt(
            fenced, INSERT_CHECKPOINT, (instance_id,), generation=token.generation,
            owner="test-owner",
        )
    assert caught.value.sqlstate == "45001"


# ---------------------------------------------------------------------------
# Cancellation against a live reconcile, on two real connections
# ---------------------------------------------------------------------------

RECONCILE_RESULT = {
    "events": [
        {
            "stepId": "gate_1",
            "stepType": "gate_1",
            "status": "COMPLETED",
            "performedBy": None,
            "result": {"approved": True},
        }
    ],
    "cursor": 1,
    "finalStatus": "DELIVERED",
    "outcome": "COMPLETED",
}


async def _audit_actions(db, instance_id: str) -> list[str]:
    async with db.connection() as conn:
        rows = await (
            await conn.execute(
                "SELECT action FROM audit_events WHERE execution_id = %s ORDER BY seq",
                (instance_id,),
            )
        ).fetchall()
    return [str(row[0]) for row in rows]


@pytest.mark.anyio
async def test_cancel_committed_before_reconcile_keeps_the_cancelled_state(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    token = await fenced.leases.takeover(instance_id)
    assert token is not None

    await fenced.instance_service.cancel(instance_id, user)
    baseline_runs = len((await fenced.instance_service.detail(instance_id))["stepRuns"])
    baseline_audit = await _audit_actions(fenced.db, instance_id)

    with pytest.raises(OwnershipLost):
        await fenced.instance_service._reconcile(
            instance_id, RECONCILE_RESULT, user, set(), token
        )

    detail = await fenced.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "CANCELLED"
    assert len(detail["stepRuns"]) == baseline_runs
    assert await _audit_actions(fenced.db, instance_id) == baseline_audit

    lease = await _lease(fenced, instance_id)
    assert lease["releasedAt"] is not None
    assert lease["releaseReason"] == "CANCELLED"
    assert lease["generation"] == token.generation


@pytest.mark.anyio
async def test_cancel_and_reconcile_racing_leave_one_consistent_terminal_state(
    fenced, user, approved_template
) -> None:
    """Two connections contend on the instance row; only one transition wins."""
    import asyncio

    instance_id = await _start_run(fenced, user, approved_template)
    token = await fenced.leases.takeover(instance_id)
    assert token is not None
    baseline_runs = len((await fenced.instance_service.detail(instance_id))["stepRuns"])

    worker, canceller = await asyncio.gather(
        fenced.instance_service._reconcile(
            instance_id, RECONCILE_RESULT, user, set(), token
        ),
        fenced.instance_service.cancel(instance_id, user),
        return_exceptions=True,
    )

    detail = await fenced.instance_service.detail(instance_id)
    status = detail["instance"]["status"]
    lease = await _lease(fenced, instance_id)
    actions = await _audit_actions(fenced.db, instance_id)

    assert lease["releasedAt"] is not None
    assert actions.count("EXECUTION_CLOSED") <= 1
    assert actions.count("EXECUTION_CANCELLED") <= 1

    if status == "CANCELLED":
        assert isinstance(worker, OwnershipLost)
        assert not isinstance(canceller, BaseException)
        assert len(detail["stepRuns"]) == baseline_runs
        assert lease["releaseReason"] == "CANCELLED"
        # cancel() writes the one EXECUTION_CLOSED for the cancellation; the
        # stale worker must not have added a second one.
        assert actions.count("EXECUTION_CLOSED") == 1
        assert actions.count("EXECUTION_CANCELLED") == 1
    else:
        assert status == "COMPLETED"
        assert not isinstance(worker, BaseException)
        assert isinstance(canceller, Exception)
        assert lease["releaseReason"] == "DELIVERED"
        assert "EXECUTION_CANCELLED" not in actions
        assert actions.count("EXECUTION_CLOSED") == 1

    async with fenced.db.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT count(*) FROM provenance_records WHERE execution_id = %s",
                (instance_id,),
            )
        ).fetchone()
    assert int(row[0]) <= 1


# ---------------------------------------------------------------------------
# Flag off, backfill, resume replay
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_flag_off_creates_no_lease(stack, user, approved_template) -> None:
    detail = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = detail["instance"]["instanceId"]
    async with stack.db.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT count(*) FROM workflow_run_leases WHERE instance_id = %s",
                (instance_id,),
            )
        ).fetchone()
    assert int(row[0]) == 0


@pytest.mark.anyio
async def test_backfill_is_repeatable_and_never_overwrites(
    pg_urls, stack, user, approved_template, fence
) -> None:
    from src.storage.fence_setup import ensure_fence

    detail = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = detail["instance"]["instanceId"]

    first = ensure_fence(pg_urls.owner)
    assert first["triggersInstalled"] == 4
    assert first["leasesBackfilled"] >= 1

    async with stack.db.connection() as conn:
        before = await (
            await conn.execute(
                "SELECT generation, owner FROM workflow_run_leases WHERE instance_id = %s",
                (instance_id,),
            )
        ).fetchone()
    assert before is not None

    second = ensure_fence(pg_urls.owner)
    assert second["leasesBackfilled"] == 0

    async with stack.db.connection() as conn:
        after = await (
            await conn.execute(
                "SELECT generation, owner FROM workflow_run_leases WHERE instance_id = %s",
                (instance_id,),
            )
        ).fetchone()
    assert tuple(after) == tuple(before)


@pytest.mark.anyio
async def test_a_fenced_run_completes_gate1_gate2_and_releases(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    await fenced.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )
    detail = await fenced.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )
    assert detail["instance"]["status"] == "COMPLETED"
    assert detail["instance"]["finalStatus"] == "DELIVERED"

    lease = await _lease(fenced, instance_id)
    assert lease["releasedAt"] is not None
    assert lease["releaseReason"] == "DELIVERED"


@pytest.mark.anyio
async def test_a_repeated_resume_is_applied_to_the_next_interrupt(
    fenced, user, approved_template
) -> None:
    """Document what a blind replay does, for the Phase 2 recovery worker.

    LangGraph applies `Command(resume=…)` to the *pending* interrupt. A
    repeated resume therefore answers the next gate, not the gate that was
    already decided. Recovery must read the pending interrupt first and only
    replay a decision whose gate matches it; re-sending a consumed decision
    would approve the wrong gate.
    """
    instance_id = await _start_run(fenced, user, approved_template)
    await fenced.instance_service.respond(
        instance_id, approved=True, comments="gate 1", user=user
    )

    token = await fenced.leases.takeover(instance_id)
    assert token is not None
    with lease_token(token):
        await fenced.engine.resume(
            instance_id,
            {"approved": True, "by": "u-operator", "comments": "gate 1 again"},
        )

    # The second, identical decision answered gate 2, not gate 1.
    detail = await fenced.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "PAUSED"
    assert detail["pendingApproval"]["step"]["id"] == "gate_2"


async def _audit_count(db, instance_id: str) -> int:
    async with db.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT count(*) FROM audit_events WHERE execution_id = %s",
                (instance_id,),
            )
        ).fetchone()
    return int(row[0])


# ---------------------------------------------------------------------------
# Canonical thread ids (migration 017)
# ---------------------------------------------------------------------------

NONCANONICAL_IDS = (
    "6F1C2A3B-4D5E-4F60-8A7B-9C0D1E2F3A4B",  # upper case
    "{6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b}",  # braces
    "6f1c2a3b4d5e4f608a7b9c0d1e2f3a4b",  # no hyphens
    " 6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b",  # leading space
    "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4",  # one hex digit short
)


@pytest.mark.anyio
@pytest.mark.parametrize("bad_id", NONCANONICAL_IDS)
async def test_noncanonical_thread_ids_are_rejected_with_45001(
    fenced, user, approved_template, bad_id
) -> None:
    """PostgreSQL's ::uuid accepts these; the fence must not."""
    instance_id = await _start_run(fenced, user, approved_template)
    token = await fenced.leases.takeover(instance_id)
    assert token is not None
    for sql in ALL_INSERTS:
        with pytest.raises(psycopg.errors.DatabaseError) as caught:
            await _attempt(
                fenced, sql, (bad_id,), generation=token.generation, owner="test-owner"
            )
        assert caught.value.sqlstate == "45001"


@pytest.mark.anyio
async def test_a_canonical_thread_id_is_accepted(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    token = await fenced.leases.takeover(instance_id)
    assert token is not None
    await _attempt_all(
        fenced, str(instance_id).lower(), generation=token.generation, owner="test-owner"
    )
    assert await _count(fenced, "checkpoints", instance_id, "cp-test") == 1


# ---------------------------------------------------------------------------
# Checkpoint rows are immutable
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_checkpoint_delete_is_rejected_for_the_owner(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    token = await fenced.leases.takeover(instance_id)
    assert token is not None

    for sql in ALL_DELETES:
        with pytest.raises(psycopg.errors.DatabaseError) as caught:
            await _attempt(
                fenced, sql, (instance_id,), generation=token.generation,
                owner="test-owner",
            )
        assert caught.value.sqlstate == "45001"

    # The run's own checkpoint rows are still there.
    async with fenced.db.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT count(*) FROM checkpoints WHERE thread_id = %s", (instance_id,)
            )
        ).fetchone()
    assert int(row[0]) > 0


@pytest.mark.anyio
async def test_the_fenced_saver_refuses_to_delete_or_prune(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    with pytest.raises(FenceUnavailable):
        await fenced.saver.adelete_thread(instance_id)
    with pytest.raises(FenceUnavailable):
        await fenced.saver.aprune([instance_id], strategy="delete")
    with pytest.raises(FenceUnavailable):
        await fenced.saver.aprune([instance_id], strategy="keep_latest")


# ---------------------------------------------------------------------------
# Lease probe guard (migration 017)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_probe_lease_needs_its_nonce_on_insert(fenced, pg_urls) -> None:
    """A stray INSERT must not create a probe lease."""
    thread_id = str(uuid4())
    with pytest.raises(psycopg.errors.DatabaseError) as caught:
        async with fenced.db.transaction() as tx:
            await tx.execute(
                INSERT_PROBE_LEASE, (thread_id, PROBE_OWNER, True, uuid4().hex)
            )
    assert caught.value.sqlstate == "45001"
    with psycopg.connect(pg_urls.owner, autocommit=True) as owner:
        owner.execute(
            "DELETE FROM workflow_run_leases WHERE instance_id = %s::uuid", (thread_id,)
        )


@pytest.mark.anyio
async def test_the_probe_flag_cannot_be_flipped_on_an_existing_lease(
    fenced, pg_urls
) -> None:
    thread_id = str(uuid4())
    nonce = uuid4().hex
    async with fenced.db.transaction() as tx:
        await tx.execute(
            "INSERT INTO workflow_run_leases "
            "(instance_id, generation, owner, expires_at) "
            "VALUES (%s::uuid, 1, 'test-owner', clock_timestamp() + interval '60 seconds')",
            (thread_id,),
        )
    try:
        with pytest.raises(psycopg.errors.DatabaseError) as caught:
            async with fenced.db.transaction() as tx:
                await tx.execute(
                    "SELECT set_config('case.lease_probe_nonce', %s, true)", (nonce,)
                )
                await tx.execute(
                    "UPDATE workflow_run_leases SET probe = true, probe_nonce = %s "
                    "WHERE instance_id = %s::uuid",
                    (nonce, thread_id),
                )
        assert caught.value.sqlstate == "45001"
    finally:
        with psycopg.connect(pg_urls.owner, autocommit=True) as owner:
            owner.execute(
                "DELETE FROM workflow_run_leases WHERE instance_id = %s::uuid",
                (thread_id,),
            )


# ---------------------------------------------------------------------------
# Startup probe reads the trigger definition
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_probe_fails_when_a_trigger_is_disabled(pg_urls, fenced) -> None:
    with psycopg.connect(pg_urls.owner, autocommit=True) as owner:
        owner.execute("ALTER TABLE checkpoints DISABLE TRIGGER case_checkpoints_fence")
    with pytest.raises(FenceUnavailable):
        await assert_fence_available(fenced.saver, ttl_seconds=60)


@pytest.mark.anyio
async def test_probe_fails_when_a_trigger_lost_its_update_event(
    pg_urls, fenced
) -> None:
    with psycopg.connect(pg_urls.owner, autocommit=True) as owner:
        owner.execute("DROP TRIGGER case_checkpoints_fence ON checkpoints")
        owner.execute(
            "CREATE TRIGGER case_checkpoints_fence BEFORE INSERT ON checkpoints "
            "FOR EACH ROW EXECUTE FUNCTION case_checkpoint_fence()"
        )
    with pytest.raises(FenceUnavailable):
        await assert_fence_available(fenced.saver, ttl_seconds=60)


@pytest.mark.anyio
async def test_probe_fails_when_a_trigger_lost_its_delete_event(
    pg_urls, fenced
) -> None:
    with psycopg.connect(pg_urls.owner, autocommit=True) as owner:
        owner.execute("DROP TRIGGER case_checkpoint_writes_fence ON checkpoint_writes")
        owner.execute(
            "CREATE TRIGGER case_checkpoint_writes_fence BEFORE INSERT OR UPDATE "
            "ON checkpoint_writes FOR EACH ROW EXECUTE FUNCTION case_checkpoint_fence()"
        )
    with pytest.raises(FenceUnavailable):
        await assert_fence_available(fenced.saver, ttl_seconds=60)


@pytest.mark.anyio
async def test_probe_checks_all_events_and_reports_its_counts(fenced) -> None:
    result = await assert_fence_available(fenced.saver, ttl_seconds=60)
    assert result["triggers"] == 4
    assert result["tables"] == 3
    # 14 INSERT + 6 UPDATE + 3 DELETE refusals.
    assert result["rejections"] == 23
    assert result["residue"] == 0


# ---------------------------------------------------------------------------
# Deterministic concurrency: real locks, two independent connections
#
# Each test below holds a row lock from a second connection or from an explicit
# transaction, so the interleaving is controlled instead of hoped for. No test
# relies on asyncio.gather() alone to create the race.
# ---------------------------------------------------------------------------


@pytest.fixture
async def second_connection(pg_urls):
    """An independent connection used to hold locks on purpose."""
    conn = await psycopg.AsyncConnection.connect(pg_urls.app, autocommit=False)
    try:
        yield conn
    finally:
        await conn.close()


@pytest.mark.anyio
async def test_cancel_waits_for_an_in_flight_reconcile(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    token = await fenced.leases.takeover(instance_id)
    assert token is not None

    async with fenced.db.transaction() as tx:
        # The reconciling worker's order: lock the run, then verify the lease.
        await fenced.instances.get(instance_id, session=tx, for_update=True)
        await fenced.leases.verify(instance_id, token, session=tx)

        canceller = asyncio.create_task(
            fenced.instance_service.cancel(instance_id, user)
        )
        await asyncio.sleep(0.3)
        assert not canceller.done(), "cancel must wait for the run row lock"

        # The reconciliation commits a terminal state and releases the lease.
        await fenced.instances.update(
            instance_id,
            status="COMPLETED",
            current_step=None,
            cursor=2,
            final_status="DELIVERED",
            closed=True,
            if_open=True,
            owned_by=(token.generation, token.owner),
            session=tx,
        )
        await fenced.leases.release_owned(instance_id, token, "DELIVERED", session=tx)
        await fenced.instance_service._log(
            user=user,
            action=AuditAction.EXECUTION_CLOSED,
            instance_id=instance_id,
            details={"final_status": "DELIVERED"},
            session=tx,
        )

    # Cancel now sees a finished run: it wins nothing and writes nothing.
    with pytest.raises(WorkflowError) as caught:
        await canceller
    assert caught.value.status_code == 409

    detail = await fenced.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "COMPLETED"
    lease = await _lease(fenced, instance_id)
    assert lease["releasedAt"] is not None
    assert lease["releaseReason"] == "DELIVERED"
    actions = await _audit_actions(fenced.db, instance_id)
    assert actions.count("EXECUTION_CLOSED") == 1
    assert "EXECUTION_CANCELLED" not in actions


@pytest.mark.anyio
async def test_two_reconciles_of_one_run_close_it_once(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    token = await fenced.leases.takeover(instance_id)
    assert token is not None
    existing = await fenced.instances.step_run_keys(instance_id)
    baseline = await _audit_actions(fenced.db, instance_id)
    runs_before = len((await fenced.instance_service.detail(instance_id))["stepRuns"])

    async with fenced.db.transaction() as tx:
        # Hold both workers at the run row, then let them queue on it.
        await fenced.instances.get(instance_id, session=tx, for_update=True)
        first = asyncio.create_task(
            fenced.instance_service._reconcile(
                instance_id, RECONCILE_RESULT, user, existing, token
            )
        )
        second = asyncio.create_task(
            fenced.instance_service._reconcile(
                instance_id, RECONCILE_RESULT, user, existing, token
            )
        )
        await asyncio.sleep(0.3)
        assert not first.done() and not second.done()

    results = await asyncio.gather(first, second, return_exceptions=True)
    failures = [item for item in results if isinstance(item, BaseException)]
    assert len(failures) == 1
    assert isinstance(failures[0], OwnershipLost)

    detail = await fenced.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "COMPLETED"
    # Only the winning reconcile records the gate step; record_step_run upserts
    # on (instance, step), so the loser cannot add a second row.
    assert len(detail["stepRuns"]) == runs_before + 1
    assert [run["stepId"] for run in detail["stepRuns"]].count("gate_1") == 1
    actions = await _audit_actions(fenced.db, instance_id)
    assert actions.count("EXECUTION_CLOSED") == 1
    # One close, one seal: the losing reconcile adds no audit event at all.
    assert actions.count("PROVENANCE_RECORDED") == 1
    assert len(actions) == len(baseline) + 2


@pytest.mark.anyio
async def test_heartbeat_cannot_update_the_lease_during_reconcile(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    token = await fenced.leases.takeover(instance_id)
    assert token is not None

    async with fenced.db.transaction() as tx:
        await fenced.instances.get(instance_id, session=tx, for_update=True)
        await fenced.leases.verify(instance_id, token, session=tx)

        beat = asyncio.create_task(fenced.leases.heartbeat(instance_id, token))
        await asyncio.sleep(0.3)
        assert not beat.done(), "a beat must not run inside the reconcile window"

        # The renewal happens inside the same transaction, after the check.
        await fenced.leases.renew(instance_id, token, seconds=30, session=tx)
        row = await (
            await tx.execute(
                "SELECT expires_at > clock_timestamp() + interval '20 seconds' "
                "  FROM workflow_run_leases WHERE instance_id = %s",
                (instance_id,),
            )
        ).fetchone()
        assert row[0] is True

    assert await beat is True


@pytest.mark.anyio
async def test_a_takeover_during_a_blocked_reconcile_makes_it_stale(
    fenced, user, approved_template, second_connection
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    stale = await fenced.leases.takeover(instance_id)
    assert stale is not None
    baseline = await _audit_actions(fenced.db, instance_id)
    runs_before = len((await fenced.instance_service.detail(instance_id))["stepRuns"])

    async with second_connection.transaction():
        # Second connection holds the run row, so the stale worker waits.
        await second_connection.execute(
            "SELECT instance_id FROM workflow_instances "
            " WHERE instance_id = %s FOR UPDATE",
            (instance_id,),
        )
        worker = asyncio.create_task(
            fenced.instance_service._reconcile(
                instance_id, RECONCILE_RESULT, user, set(), stale
            )
        )
        await asyncio.sleep(0.3)
        assert not worker.done()

        # The lease lapses while the worker waits, and a new owner takes over.
        await fenced.leases.revoke(instance_id, "TEST")
        current = await fenced.leases.takeover(instance_id)
        assert current is not None
        assert current.generation == stale.generation + 1

    with pytest.raises(OwnershipLost):
        await worker

    detail = await fenced.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "PAUSED"
    assert len(detail["stepRuns"]) == runs_before
    assert await _audit_actions(fenced.db, instance_id) == baseline
    lease = await _lease(fenced, instance_id)
    assert lease["generation"] == current.generation
    assert lease["releasedAt"] is None


@pytest.mark.anyio
async def test_a_stale_worker_cannot_insert_or_update_checkpoints(
    fenced, user, approved_template
) -> None:
    instance_id = await _start_run(fenced, user, approved_template)
    stale = await fenced.leases.takeover(instance_id)
    assert stale is not None

    # The current owner writes one row of each kind, so the UPDATEs match rows.
    await _attempt_all(
        fenced, instance_id, generation=stale.generation, owner="test-owner"
    )
    await fenced.leases.revoke(instance_id, "TEST")
    current = await fenced.leases.takeover(instance_id)
    assert current is not None and current.generation == stale.generation + 1

    for sql in ALL_INSERTS:
        with pytest.raises(psycopg.errors.DatabaseError) as caught:
            await _attempt(
                fenced, sql, (instance_id,), generation=stale.generation,
                owner="test-owner",
            )
        assert caught.value.sqlstate == "45001"
    for sql in ALL_UPDATES:
        with pytest.raises(psycopg.errors.DatabaseError) as caught:
            await _attempt(
                fenced, sql, (instance_id,), generation=stale.generation,
                owner="test-owner",
            )
        assert caught.value.sqlstate == "45001"

    # The current generation may still write.
    for sql in ALL_UPDATES:
        await _attempt(
            fenced, sql, (instance_id,), generation=current.generation,
            owner="test-owner",
        )
    assert await _count(fenced, "checkpoints", instance_id, "cp-test") == 1
