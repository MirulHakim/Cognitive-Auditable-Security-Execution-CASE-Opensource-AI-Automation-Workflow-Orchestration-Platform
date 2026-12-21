"""Ingress crash-safe idempotency: one provider message, one run per template.

The claim row is durable, but instance creation and claim completion are two
transactions. A crash between them used to replay the message into a second
run. These tests exercise the real `InstanceService.start` boundary (real
PostgreSQL, real audit rows), not a dispatcher double, and prove that:

* the same claim and template resolve to the same execution id (UUID5),
* a stale takeover of the claim adopts the run the first attempt created,
* Gate 1 is submitted once per message and template,
* a genuine start failure reaches the worker and is retried,
* a fenced-out worker cannot complete a claim a newer worker owns.

Delivery is at-least-once; execution is idempotent.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import pytest

from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.ingress.config import IngressSettings
from src.ingress.dispatcher import IngressDispatcher
from src.ingress.identity import instance_id_for, message_identity
from src.ingress.state import CLAIM_COMPLETED, CLAIM_FAILED, ClaimStore, CursorStore
from src.ingress.worker import IngressRuntime, _dispatch_claimed
from src.security.whitelist import IngressGate
from src.standardization.utils import sha256_hex
from src.workflow.schemas import WorkflowStep

ACCOUNT = "telegram:bot555"
OPERATOR = {"operator_id": "u-operator", "role": "operator", "email": "operator@example.com"}
SENDER = "555"


def _raw(update_id: int, *, text: str = "please run the workflow") -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id * 10,
            "date": int(datetime.now(timezone.utc).timestamp()),
            "chat": {"id": int(SENDER)},
            "from": {"id": int(SENDER), "username": "tester", "first_name": "Tester"},
            "text": text,
        },
    }


class _Whitelist:
    """The gate's store, answered from memory; the gate itself is not under test."""

    def __init__(self, workspace_id: str) -> None:
        self.workspace_id = workspace_id

    async def matching_rules(self, workspace_id: str, operator_id: str, channel: str):
        if workspace_id != self.workspace_id or channel != "TELEGRAM":
            return []
        return [
            {
                "id": uuid4(),
                "workspace_id": workspace_id,
                "scope": "WORKSPACE",
                "operator_id": None,
                "channel": channel,
                "match_type": "EXACT",
                "identifier_value": SENDER,
                "identifier_hash": sha256_hex(SENDER),
                "label": None,
                "created_by": "u-operator",
                "created_at": datetime.now(timezone.utc),
            }
        ]

    async def get(self, entry_id: str, workspace_id: str):
        return None


def _trigger_steps(
    kind: str = "trigger_telegram", *, trigger_mode: str | None = None
) -> list[WorkflowStep]:
    config: dict[str, Any] = {"senderScope": "ANY_WHITELISTED"}
    if trigger_mode:
        config["triggerMode"] = trigger_mode
    return [
        WorkflowStep(id="trigger-1", name="Start", type=kind, config=config),
        WorkflowStep(id="review-1", name="Review the case", type="review"),
        WorkflowStep(
            id="send-1",
            name="Send the outcome",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


def _content_steps(topic: str) -> list[WorkflowStep]:
    return [
        WorkflowStep(
            id="trigger-1",
            name="Start",
            type="trigger_telegram",
            config={"senderScope": "ANY_WHITELISTED"},
        ),
        WorkflowStep(
            id="review-1",
            name=f"Check {topic} request",
            type="review",
            description=f"Review the {topic} details",
        ),
        WorkflowStep(
            id="send-1",
            name="Send the outcome",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


async def _approved_template(
    stack,
    user,
    name: str,
    *,
    trigger_mode: str | None = None,
    steps: list[WorkflowStep] | None = None,
) -> dict[str, Any]:
    created = await stack.template_service.create(
        name, steps or _trigger_steps(trigger_mode=trigger_mode), user
    )
    return await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )


def _dispatcher(
    db, stack, workspace_id: str, start=None, template_selector=None
) -> IngressDispatcher:
    audit = AuditService(PostgresAuditRepository(db))
    return IngressDispatcher(
        workspace_id=workspace_id,
        gate=IngressGate(_Whitelist(workspace_id), audit=audit, workspace_id=workspace_id),
        templates=lambda _operator: [],
        start_workflow=start or stack.instance_service.start,
        existing_workflow=stack.instance_service.detail,
        audit=audit,
        template_selector=template_selector,
    )


async def _claim(claims: ClaimStore, workspace_id: str, raw: dict[str, Any]):
    identity = message_identity("TELEGRAM", raw)
    return await claims.acquire(
        workspace_id=workspace_id,
        operator_id="u-operator",
        channel="TELEGRAM",
        account_key=ACCOUNT,
        message_key=identity.key,
        message_kind=identity.kind,
        request_ref=sha256_hex(f"TELEGRAM:u-operator:{identity.key}"),
    )


async def _expire_claim(db, claim_id: str) -> None:
    """What a crashed process leaves behind: a row nobody refreshes."""
    async with db.connection() as conn:
        await conn.execute(
            "UPDATE ingress_message_claims "
            "   SET updated_at = now() - interval '10 seconds' "
            " WHERE claim_id = %s",
            (claim_id,),
        )


async def _count_instances(db, template_id: str) -> int:
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT count(*) FROM workflow_instances WHERE template_id = %s",
                (template_id,),
            )
            return int((await cur.fetchone())[0])


async def _gate1_count(db, instance_id: str) -> int:
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT count(*) FROM audit_events "
                " WHERE action = 'GATE1_SUBMITTED' AND execution_id = %s",
                (instance_id,),
            )
            return int((await cur.fetchone())[0])


async def _claim_row(db, claim_id: str) -> dict[str, Any]:
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT status, attempts, execution_ids FROM ingress_message_claims "
                " WHERE claim_id = %s",
                (claim_id,),
            )
            row = await cur.fetchone()
    return {"status": row[0], "attempts": row[1], "execution_ids": row[2]}


async def _only_claim_in(db, workspace_id: str, raw: dict[str, Any]) -> dict[str, Any]:
    """The claim of one message (read, never acquired)."""
    identity = message_identity("TELEGRAM", raw)
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT claim_id, status, attempts FROM ingress_message_claims "
                " WHERE workspace_id = %s AND channel = 'TELEGRAM' AND message_key = %s",
                (workspace_id, identity.key),
            )
            row = await cur.fetchone()
    return {"claim_id": str(row[0]), "status": row[1], "attempts": row[2]}


# ---------------------------------------------------------------------------
# The derivation itself
# ---------------------------------------------------------------------------


def test_the_execution_id_is_stable_and_scoped() -> None:
    claim_a = "11111111-1111-5111-8111-111111111111"
    claim_b = "22222222-2222-5222-8222-222222222222"
    first = instance_id_for(claim_a, "tpl-1")

    assert first == instance_id_for(claim_a, "tpl-1")
    assert first != instance_id_for(claim_a, "tpl-2")
    assert first != instance_id_for(claim_b, "tpl-1")


# ---------------------------------------------------------------------------
# A: crash after instance creation, before the claim is completed
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_crash_after_instance_creation_reuses_the_run_on_replay(
    db, stack, user
) -> None:
    workspace = str(user.workspace_id)
    template = await _approved_template(stack, user, f"Crash safe {uuid4()}")
    raw = _raw(9001)
    dispatcher = _dispatcher(db, stack, workspace)
    claims = ClaimStore(db, stale_seconds=1, max_attempts=3)

    first = await _claim(claims, workspace, raw)
    assert first.acquired is True
    outcome = await dispatcher.handle(
        channel="TELEGRAM",
        raw=raw,
        operator=OPERATOR,
        templates=[template],
        claim_id=first.claim_id,
    )
    assert outcome.executions == [instance_id_for(first.claim_id, template["templateId"])]
    instance_id = outcome.executions[0]
    assert await _gate1_count(db, instance_id) == 1

    # The process dies before `complete()`: the claim stops being refreshed and
    # is taken over after the stale window.
    await _expire_claim(db, first.claim_id)
    retry = await _claim(claims, workspace, raw)
    assert retry.acquired is True
    assert retry.claim_id == first.claim_id
    assert retry.attempts == 2

    replay = await dispatcher.handle(
        channel="TELEGRAM",
        raw=raw,
        operator=OPERATOR,
        templates=[template],
        claim_id=retry.claim_id,
    )
    assert replay.executions == [instance_id]
    assert await _count_instances(db, template["templateId"]) == 1
    assert await _gate1_count(db, instance_id) == 1

    assert (
        await claims.complete(
            retry.claim_id,
            execution_ids=replay.executions,
            std_message_output_hash=None,
            outcome_code="HANDLED",
            attempts=retry.attempts,
        )
        is True
    )
    row = await _claim_row(db, retry.claim_id)
    assert row["status"] == CLAIM_COMPLETED
    assert row["execution_ids"] == [instance_id]


# ---------------------------------------------------------------------------
# B: multiple templates, one message (explicit multi-trigger fan-out)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_single_best_telegram_starts_one_workflow_and_reuses_it_on_replay(
    db, stack, user
) -> None:
    workspace = str(user.workspace_id)
    invoice = await _approved_template(
        stack,
        user,
        f"Invoice payment approval {uuid4()}",
        steps=_content_steps("invoice payment"),
    )
    leave = await _approved_template(
        stack,
        user,
        f"Staff leave application {uuid4()}",
        steps=_content_steps("staff leave"),
    )
    raw = _raw(9006, text="Please approve invoice payment")
    dispatcher = _dispatcher(
        db, stack, workspace, template_selector=stack.template_service
    )
    claims = ClaimStore(db, stale_seconds=1, max_attempts=3)
    claim = await _claim(claims, workspace, raw)

    outcome = await dispatcher.handle(
        channel="TELEGRAM",
        raw=raw,
        operator=OPERATOR,
        templates=[invoice, leave],
        claim_id=claim.claim_id,
    )
    assert outcome.triggered == [invoice["templateId"]]
    assert len(outcome.executions) == 1
    instance_id = outcome.executions[0]
    assert await _count_instances(db, invoice["templateId"]) == 1
    assert await _count_instances(db, leave["templateId"]) == 0
    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "PAUSED"
    assert detail["pendingApproval"]["step"]["id"] == "gate_1"

    await _expire_claim(db, claim.claim_id)
    retry = await _claim(claims, workspace, raw)
    replay = await dispatcher.handle(
        channel="TELEGRAM",
        raw=raw,
        operator=OPERATOR,
        templates=[invoice, leave],
        claim_id=retry.claim_id,
    )
    assert replay.executions == outcome.executions
    assert await _count_instances(db, invoice["templateId"]) == 1
    assert await _count_instances(db, leave["templateId"]) == 0
    assert await _gate1_count(db, instance_id) == 1


# ---------------------------------------------------------------------------
# B2: explicit multi-trigger fan-out, one message
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_two_explicit_multi_templates_get_one_run_each_and_are_reused(db, stack, user) -> None:
    workspace = str(user.workspace_id)
    first = await _approved_template(stack, user, f"First {uuid4()}", trigger_mode="MULTI")
    second = await _approved_template(stack, user, f"Second {uuid4()}", trigger_mode="MULTI")
    raw = _raw(9002)
    dispatcher = _dispatcher(db, stack, workspace)
    claims = ClaimStore(db, stale_seconds=1, max_attempts=3)
    claim = await _claim(claims, workspace, raw)

    outcome = await dispatcher.handle(
        channel="TELEGRAM",
        raw=raw,
        operator=OPERATOR,
        templates=[first, second],
        claim_id=claim.claim_id,
    )
    assert len(outcome.executions) == 2
    assert len(set(outcome.executions)) == 2
    assert sorted(outcome.triggered) == sorted(
        [first["templateId"], second["templateId"]]
    )
    assert await _count_instances(db, first["templateId"]) == 1
    assert await _count_instances(db, second["templateId"]) == 1

    await _expire_claim(db, claim.claim_id)
    replay_claim = await _claim(claims, workspace, raw)
    assert replay_claim.attempts == 2
    replay = await dispatcher.handle(
        channel="TELEGRAM",
        raw=raw,
        operator=OPERATOR,
        templates=[first, second],
        claim_id=replay_claim.claim_id,
    )
    assert replay.executions == outcome.executions
    assert await _count_instances(db, first["templateId"]) == 1
    assert await _count_instances(db, second["templateId"]) == 1


# ---------------------------------------------------------------------------
# C: a genuine start failure reaches the worker and is retried
# ---------------------------------------------------------------------------


class _FailsOnce:
    """The real start service, failing the first call like a lost connection."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.failed = False

    async def __call__(self, **kwargs: Any) -> Any:
        if not self.failed:
            self.failed = True
            raise RuntimeError("instance store unavailable")
        return await self._inner(**kwargs)


def _runtime(db, dispatcher, workspace_id: str) -> IngressRuntime:
    return IngressRuntime(
        workspace_id=workspace_id,
        settings=IngressSettings(True, 3, 30, 20, "imap.gmail.com", 993),
        vault=None,  # type: ignore[arg-type]
        dispatcher=dispatcher,
        templates=lambda _operator: [],
        cursors=CursorStore(db),
        operators=None,  # type: ignore[arg-type]
        audit=None,
        claims=ClaimStore(db, max_attempts=3),
        leases=None,
        owner="test-process",
    )


@pytest.mark.anyio
async def test_a_start_failure_is_retried_and_never_reported_as_handled(db, stack, user) -> None:
    workspace = str(user.workspace_id)
    template = await _approved_template(stack, user, f"Failure {uuid4()}")
    raw = _raw(9003)
    start = _FailsOnce(stack.instance_service.start)
    dispatcher = _dispatcher(db, stack, workspace, start=start)
    runtime = _runtime(db, dispatcher, workspace)

    moved = await _dispatch_claimed(
        runtime,
        operator=OPERATOR,
        channel="TELEGRAM",
        account=ACCOUNT,
        raw=raw,
        templates=[template],
    )
    assert moved is False
    assert await _count_instances(db, template["templateId"]) == 0
    original = await _only_claim_in(db, workspace, raw)
    assert original["status"] == CLAIM_FAILED

    # The next cycle retries the same message and creates the one run.
    moved = await _dispatch_claimed(
        runtime,
        operator=OPERATOR,
        channel="TELEGRAM",
        account=ACCOUNT,
        raw=raw,
        templates=[template],
    )
    assert moved is True
    assert await _count_instances(db, template["templateId"]) == 1
    recovered = await _claim_row(db, original["claim_id"])
    assert recovered["status"] == CLAIM_COMPLETED


# ---------------------------------------------------------------------------
# D: an existing instance is adopted and never reset
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_an_existing_run_is_adopted_without_touching_it(db, stack, user) -> None:
    workspace = str(user.workspace_id)
    template = await _approved_template(stack, user, f"Adopt {uuid4()}")
    raw = _raw(9004)
    dispatcher = _dispatcher(db, stack, workspace)
    claims = ClaimStore(db, stale_seconds=600, max_attempts=3)
    claim = await _claim(claims, workspace, raw)

    first = await dispatcher.handle(
        channel="TELEGRAM",
        raw=raw,
        operator=OPERATOR,
        templates=[template],
        claim_id=claim.claim_id,
    )
    assert first.executions, first
    instance_id = first.executions[0]
    before = (await stack.instance_service.detail(instance_id))["instance"]

    again = await dispatcher.handle(
        channel="TELEGRAM",
        raw=raw,
        operator=OPERATOR,
        templates=[template],
        claim_id=claim.claim_id,
    )
    assert again.executions == [instance_id]
    assert await _count_instances(db, template["templateId"]) == 1
    assert await _gate1_count(db, instance_id) == 1

    after = (await stack.instance_service.detail(instance_id))["instance"]
    assert after["status"] == before["status"]
    assert after["cursorIndex"] == before["cursorIndex"]
    assert after["currentStep"] == before["currentStep"]
    assert after["updatedAt"] == before["updatedAt"]


# ---------------------------------------------------------------------------
# E: a fenced-out worker cannot complete a claim it no longer owns
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_stale_worker_cannot_complete_a_taken_over_claim(db) -> None:
    claims = ClaimStore(db, stale_seconds=1, max_attempts=3)
    workspace = str(uuid4())
    raw = _raw(9005)

    first = await _claim(claims, workspace, raw)
    assert first.acquired is True
    await _expire_claim(db, first.claim_id)
    second = await _claim(claims, workspace, raw)
    assert second.acquired is True
    assert second.attempts == 2

    stale = await claims.complete(
        first.claim_id,
        execution_ids=["stale-run"],
        std_message_output_hash=None,
        outcome_code="HANDLED",
        attempts=first.attempts,
    )
    assert stale is False
    assert (await _claim_row(db, first.claim_id))["status"] == "CLAIMED"

    fresh = await claims.complete(
        second.claim_id,
        execution_ids=["fresh-run"],
        std_message_output_hash=None,
        outcome_code="HANDLED",
        attempts=second.attempts,
    )
    assert fresh is True
    row = await _claim_row(db, second.claim_id)
    assert row["status"] == CLAIM_COMPLETED
    assert row["execution_ids"] == ["fresh-run"]

    # The stale worker cannot fail it either.
    assert (
        await claims.fail(first.claim_id, error_code="HANDLER_FAILED", attempts=first.attempts)
        is None
    )
    assert (await _claim_row(db, first.claim_id))["execution_ids"] == ["fresh-run"]
