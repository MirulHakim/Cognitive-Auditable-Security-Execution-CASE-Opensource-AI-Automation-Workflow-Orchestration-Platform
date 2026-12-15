"""Remediation — provenance sealing and the cancel / failure race.

Real PostgreSQL, real checkpointer and real `AuditService` over the real
`PostgresAuditRepository`: Audit still owns the provenance record, so these
tests only cover what the Workflow Engine does with the seal result and with the
ordering between a cancellation and an engine failure.

Covered:

* a failed seal leaves the outcome untouched, is visible to the caller and
  writes no provenance event,
* a transient seal failure recovers on retry, still with one record,
* sealing again never writes a second PROVENANCE_RECORDED,
* a late engine failure cannot log or close over a cancellation,
* a failure that lands first cannot be overwritten by a late cancel,
* both orderings racing: one terminal EXECUTION_CLOSED and one seal.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from psycopg.rows import dict_row

from src.audit.catalogue import AuditAction
from src.workflow.errors import WorkflowError

pytestmark = pytest.mark.integration

A = AuditAction


async def _audit_rows(db, execution_id: str) -> list[dict[str, Any]]:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT seq, action, details FROM audit_events WHERE execution_id = %s ORDER BY seq",
                (execution_id,),
            )
            return await cur.fetchall()


def _count(rows: list[dict[str, Any]], action: AuditAction) -> int:
    return [row["action"] for row in rows].count(action.value)


async def _delivered(stack, user, template_id: str) -> tuple[str, dict[str, Any]]:
    """Start, approve Gate 1 and Gate 2 -> a closed, delivered run."""
    started = await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=user
    )
    instance_id = started["instance"]["instanceId"]
    await stack.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )
    detail = await stack.instance_service.respond(
        instance_id, approved=True, comments="Send it.", user=user
    )
    return instance_id, detail


async def _paused_at_gate_one(stack, user, template_id: str) -> str:
    started = await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=user
    )
    assert started["pendingApproval"]["step"]["id"] == "gate_1"
    return started["instance"]["instanceId"]


# ---------------------------------------------------------------------------
# 1 — provenance sealing failure
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_failed_seal_keeps_the_outcome_and_is_visible(
    stack, user, approved_template, db, monkeypatch
) -> None:
    async def refuse(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("audit sealing is unavailable")

    monkeypatch.setattr(stack.instance_service._audit, "seal_provenance", refuse)
    instance_id, detail = await _delivered(stack, user, approved_template["templateId"])

    # The delivered outcome is unchanged by the failed seal.
    assert detail["instance"]["status"] == "COMPLETED"
    assert detail["instance"]["finalStatus"] == "DELIVERED"
    assert detail["instance"]["closedAt"] is not None

    # The caller can see the run closed without a provenance record.
    assert detail["provenance"]["status"] == "FAILED"
    assert detail["provenance"]["attempts"] == 3
    assert detail["provenance"]["error"] == "RuntimeError"

    rows = await _audit_rows(db, instance_id)
    assert _count(rows, A.EXECUTION_CLOSED) == 1
    assert _count(rows, A.PROVENANCE_RECORDED) == 0


@pytest.mark.anyio
async def test_a_transient_seal_failure_recovers_on_retry(
    stack, user, approved_template, db, monkeypatch
) -> None:
    original = stack.instance_service._audit.seal_provenance
    attempts = {"n": 0}

    async def flaky(workspace_id: str, execution_id: str):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("audit is briefly unavailable")
        return await original(workspace_id, execution_id)

    monkeypatch.setattr(stack.instance_service._audit, "seal_provenance", flaky)
    instance_id, detail = await _delivered(stack, user, approved_template["templateId"])

    assert attempts["n"] == 2
    assert detail["instance"]["finalStatus"] == "DELIVERED"
    assert detail["provenance"]["status"] == "SEALED"
    assert detail["provenance"]["attempts"] == 2
    assert detail["provenance"]["provenanceId"]

    # Exactly one record: the retry did not write a second one.
    rows = await _audit_rows(db, instance_id)
    assert _count(rows, A.PROVENANCE_RECORDED) == 1


@pytest.mark.anyio
async def test_sealing_again_never_writes_a_second_record(
    stack, user, approved_template, db
) -> None:
    instance_id, detail = await _delivered(stack, user, approved_template["templateId"])
    assert detail["provenance"]["status"] == "SEALED"

    again = await stack.instance_service._seal(instance_id)
    assert again["status"] == "SEALED"
    assert again["provenanceId"] == detail["provenance"]["provenanceId"]

    rows = await _audit_rows(db, instance_id)
    assert _count(rows, A.PROVENANCE_RECORDED) == 1


# ---------------------------------------------------------------------------
# 2 — cancellation and failure race
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_late_engine_failure_cannot_close_over_a_cancellation(
    stack, user, approved_template, db
) -> None:
    instance_id = await _paused_at_gate_one(stack, user, approved_template["templateId"])
    await stack.instance_service.cancel(instance_id, user)

    # The resume that was already in flight now fails: it must be a no-op for
    # the status and the audit trail.
    await stack.instance_service._fail_instance(instance_id, user, "ENGINE_RESUME_FAILED")

    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "CANCELLED"
    assert detail["instance"]["finalStatus"] == "CANCELLED"

    rows = await _audit_rows(db, instance_id)
    assert _count(rows, A.EXECUTION_CLOSED) == 1
    assert _count(rows, A.EXECUTION_FAILED) == 0
    assert _count(rows, A.PROVENANCE_RECORDED) == 1


@pytest.mark.anyio
async def test_a_failure_that_lands_first_cannot_be_overwritten_by_a_cancel(
    stack, user, approved_template, db
) -> None:
    instance_id = await _paused_at_gate_one(stack, user, approved_template["templateId"])
    await stack.instance_service._fail_instance(instance_id, user, "ENGINE_RESUME_FAILED")

    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.cancel(instance_id, user)
    assert refused.value.status_code == 409

    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "FAILED"
    assert detail["instance"]["finalStatus"] == "FAILED"
    assert detail["instance"]["failureCode"] == "ENGINE_RESUME_FAILED"

    rows = await _audit_rows(db, instance_id)
    assert _count(rows, A.EXECUTION_CLOSED) == 1
    assert _count(rows, A.EXECUTION_FAILED) == 1
    assert _count(rows, A.PROVENANCE_RECORDED) == 1


@pytest.mark.anyio
async def test_a_cancel_racing_an_engine_failure_has_one_terminal_close(
    stack, user, approved_template, db, monkeypatch
) -> None:
    started = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    await stack.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )

    async def unavailable(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the graph cannot resume this run")

    monkeypatch.setattr(stack.engine, "resume", unavailable)

    async def decide():
        try:
            return await stack.instance_service.respond(
                instance_id, approved=True, comments="Go.", user=user
            )
        except WorkflowError:
            return None

    async def cancel():
        try:
            return await stack.instance_service.cancel(instance_id, user)
        except WorkflowError:
            return None

    await asyncio.gather(decide(), cancel())

    detail = await stack.instance_service.detail(instance_id)
    rows = await _audit_rows(db, instance_id)

    # Whichever won, exactly one terminal close and exactly one seal.
    assert _count(rows, A.EXECUTION_CLOSED) == 1
    assert _count(rows, A.PROVENANCE_RECORDED) == 1
    assert detail["instance"]["closedAt"] is not None

    if detail["instance"]["status"] == "FAILED":
        # The failure won: it is logged once, never twice.
        assert _count(rows, A.EXECUTION_FAILED) == 1
        assert detail["instance"]["failureCode"] == "ENGINE_RESUME_FAILED"
    else:
        # The cancellation won and the late failure left no trace.
        assert detail["instance"]["status"] == "CANCELLED"
        assert detail["instance"]["finalStatus"] == "CANCELLED"
        assert _count(rows, A.EXECUTION_FAILED) == 0
