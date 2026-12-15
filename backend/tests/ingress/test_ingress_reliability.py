"""Phase 1B — idempotency, distributed locking, cursor identity and status.

These are the reliability claims that only a real PostgreSQL can settle:

* one message can be claimed by exactly one worker, and never re-run after it
  completed;
* a claim left behind by a crashed process is taken over after the stale window,
  with the attempt counter visible;
* the retry budget ends in a documented DEAD_LETTER instead of an infinite loop;
* only one process holds a mailbox lease, expiry recovers a crash, and the
  fencing token stops a superseded process from continuing;
* cursors are keyed by mailbox identity, and a changed mailbox does not inherit
  the previous one's position;
* the status model separates a healthy idle listener from a broken one and never
  exposes a credential or a message.

The network, the vault, the provider and the dispatcher are absent on purpose:
these tests exercise `src.ingress.state` / `src.ingress.status` directly, which
is where the durability guarantees live.
"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import pytest

from src.ingress.config import IngressSettings
from src.ingress.state import (
    CLAIM_DEAD_LETTER,
    REASON_COMPLETED,
    REASON_DEAD_LETTER,
    REASON_IN_PROGRESS,
    REASON_NEW,
    REASON_RETRY,
    STATUS_ACTIVE,
    STATUS_CONFLICT,
    STATUS_ERROR,
    ClaimStore,
    CursorStore,
    LeaseStore,
)
from src.ingress.status import build_status
from src.security.tokens import sha256_hex

pytestmark = pytest.mark.anyio

CHANNEL = "TELEGRAM"
ACCOUNT = "telegram:bot123"
MESSAGE_KEY = sha256_hex("telegram|update|100")
REQUEST_REF = sha256_hex("update-100")


def _settings(**overrides) -> IngressSettings:
    base = dict(
        enabled=True,
        telegram_interval_seconds=3,
        gmail_interval_seconds=30,
        batch_size=20,
        imap_host="imap.gmail.com",
        imap_port=993,
    )
    base.update(overrides)
    return IngressSettings(**base)  # type: ignore[arg-type]


async def _claim(
    claims: ClaimStore,
    *,
    workspace: str | None = None,
    message_key: str = MESSAGE_KEY,
    account_key: str = ACCOUNT,
    operator_id: str = "u-operator",
):
    return await claims.acquire(
        workspace_id=workspace or str(uuid4()),
        operator_id=operator_id,
        channel=CHANNEL,
        account_key=account_key,
        message_key=message_key,
        message_kind="TELEGRAM_UPDATE",
        request_ref=REQUEST_REF,
    )


# ---------------------------------------------------------------------------
# Message-level idempotency
# ---------------------------------------------------------------------------


async def test_the_same_message_cannot_be_claimed_twice(db):
    claims = ClaimStore(db)
    workspace = str(uuid4())

    first = await _claim(claims, workspace=workspace)
    assert first.acquired is True
    assert first.reason == REASON_NEW
    assert first.claim_id

    second = await _claim(claims, workspace=workspace)
    assert second.acquired is False
    assert second.reason == REASON_IN_PROGRESS
    assert second.busy is True
    assert second.claim_id == first.claim_id


async def test_two_workers_racing_for_one_message_claim_it_once(db):
    """The row lock, not application timing, decides the winner."""
    claims = ClaimStore(db)
    workspace = str(uuid4())

    results = await asyncio.gather(
        _claim(claims, workspace=workspace),
        _claim(claims, workspace=workspace),
        _claim(claims, workspace=workspace),
    )
    winners = [result for result in results if result.acquired]
    assert len(winners) == 1
    assert {result.reason for result in results if not result.acquired} == {REASON_IN_PROGRESS}
    assert {result.claim_id for result in results} == {winners[0].claim_id}


async def test_a_completed_message_is_never_processed_again(db):
    claims = ClaimStore(db)
    workspace = str(uuid4())
    first = await _claim(claims, workspace=workspace)
    await claims.complete(
        first.claim_id,
        execution_ids=[str(uuid4())],
        std_message_output_hash=sha256_hex("standardized"),
        outcome_code="OK",
    )

    replay = await _claim(claims, workspace=workspace)
    assert replay.acquired is False
    assert replay.reason == REASON_COMPLETED
    assert replay.duplicate is True


async def test_a_crashed_claim_is_taken_over_after_the_stale_window(db, owner):
    """A process that claimed the message and died leaves a stale CLAIMED row."""
    claims = ClaimStore(db, stale_seconds=1)
    workspace = str(uuid4())
    first = await _claim(claims, workspace=workspace)
    assert first.attempts == 1

    # Simulate the crash: the row stops being refreshed.
    await owner.execute(
        "UPDATE ingress_message_claims "
        "   SET updated_at = now() - interval '10 seconds' "
        " WHERE claim_id = %s",
        (first.claim_id,),
    )

    recovered = await _claim(claims, workspace=workspace)
    assert recovered.acquired is True
    assert recovered.reason == REASON_RETRY
    # Same claim row and therefore the same deterministic execution id.
    assert recovered.claim_id == first.claim_id
    assert recovered.attempts == 2


async def test_a_failed_message_is_retried_then_dead_lettered(db):
    """Bounded retries end in DEAD_LETTER, which is safe to move past."""
    claims = ClaimStore(db, max_attempts=2)
    workspace = str(uuid4())
    first = await _claim(claims, workspace=workspace)

    assert await claims.fail(first.claim_id, error_code="WORKFLOW_START_FAILED") == "FAILED"

    retry = await _claim(claims, workspace=workspace)
    assert retry.acquired is True
    assert retry.attempts == 2

    assert await claims.fail(first.claim_id, error_code="WORKFLOW_START_FAILED") == CLAIM_DEAD_LETTER

    parked = await _claim(claims, workspace=workspace)
    assert parked.acquired is False
    assert parked.reason == REASON_DEAD_LETTER
    assert parked.duplicate is True


async def test_the_claim_records_the_executions_it_started(db):
    claims = ClaimStore(db)
    workspace = str(uuid4())
    claim = await _claim(claims, workspace=workspace)
    run_id = str(uuid4())
    std_hash = sha256_hex("standardized")

    await claims.complete(
        claim.claim_id,
        execution_ids=[run_id],
        std_message_output_hash=std_hash,
        outcome_code="OK",
    )

    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT status, execution_ids, std_message_output_hash, attempts "
                "  FROM ingress_message_claims WHERE claim_id = %s",
                (claim.claim_id,),
            )
            row = await cur.fetchone()
    assert row is not None
    assert row[0] == "COMPLETED"
    assert row[1] == [run_id]
    assert row[2] == std_hash
    assert row[3] == 1

    summary = await claims.summary(workspace_id=workspace)
    assert summary[CHANNEL]["COMPLETED"] == 1


# ---------------------------------------------------------------------------
# Distributed worker lease
# ---------------------------------------------------------------------------


async def _lease(leases: LeaseStore, owner_name: str, *, workspace: str, account: str = ACCOUNT):
    return await leases.acquire(
        workspace_id=workspace,
        operator_id="u-operator",
        channel=CHANNEL,
        account_key=account,
        owner=owner_name,
    )


async def test_only_one_process_holds_a_mailbox_lease(db):
    leases = LeaseStore(db, ttl_seconds=60)
    workspace = str(uuid4())

    first = await _lease(leases, "process-a", workspace=workspace)
    assert first == 1
    second = await _lease(leases, "process-b", workspace=workspace)
    assert second is None

    # Unrelated mailboxes never contend with each other.
    other = await _lease(leases, "process-b", workspace=workspace, account="telegram:bot999")
    assert other == 1


async def test_an_expired_lease_is_recovered_and_fences_the_old_owner(db, owner):
    leases = LeaseStore(db, ttl_seconds=60)
    workspace = str(uuid4())
    token_a = await _lease(leases, "process-a", workspace=workspace)
    assert token_a == 1

    # Process A crashed: its lease stops being renewed and expires.
    await owner.execute(
        "UPDATE ingress_listener_leases SET expires_at = now() - interval '1 second' "
        " WHERE workspace_id = %s",
        (workspace,),
    )

    token_b = await _lease(leases, "process-b", workspace=workspace)
    assert token_b == token_a + 1

    # A must stop: its fencing token is superseded.
    stale_renew = await leases.renew(
        workspace_id=workspace,
        operator_id="u-operator",
        channel=CHANNEL,
        account_key=ACCOUNT,
        owner="process-a",
        token=token_a,
    )
    assert stale_renew is False
    alive = await leases.renew(
        workspace_id=workspace,
        operator_id="u-operator",
        channel=CHANNEL,
        account_key=ACCOUNT,
        owner="process-b",
        token=token_b,
    )
    assert alive is True


async def test_a_released_lease_lets_the_next_process_start_immediately(db):
    leases = LeaseStore(db, ttl_seconds=600)
    workspace = str(uuid4())
    token_a = await _lease(leases, "process-a", workspace=workspace)
    await leases.release(
        workspace_id=workspace,
        operator_id="u-operator",
        channel=CHANNEL,
        account_key=ACCOUNT,
        owner="process-a",
        token=token_a,
    )
    token_b = await _lease(leases, "process-b", workspace=workspace)
    assert token_b == token_a + 1

    # The old owner can no longer renew the lease it released.
    assert (
        await leases.renew(
            workspace_id=workspace,
            operator_id="u-operator",
            channel=CHANNEL,
            account_key=ACCOUNT,
            owner="process-a",
            token=token_a,
        )
        is False
    )


# ---------------------------------------------------------------------------
# Cursor identity
# ---------------------------------------------------------------------------

GMAIL_A = "gmail:" + sha256_hex("finance@company.com")[:32]
GMAIL_B = "gmail:" + sha256_hex("sales@company.com")[:32]


async def test_the_cursor_is_keyed_by_mailbox_not_by_operator(db):
    cursors = CursorStore(db)
    await cursors.set("u-operator", "GMAIL", 120, GMAIL_A)

    assert await cursors.get("u-operator", "GMAIL", GMAIL_A) == 120
    # A different mailbox starts at zero: it must not inherit a position into
    # another inbox.
    assert await cursors.get("u-operator", "GMAIL", GMAIL_B) == 0


async def test_a_changed_mailbox_replays_nothing_from_the_old_one(db):
    cursors = CursorStore(db)
    await cursors.set("u-operator", "GMAIL", 120, GMAIL_A)
    await cursors.set("u-operator", "GMAIL", 5, GMAIL_B)

    assert await cursors.get("u-operator", "GMAIL", GMAIL_A) == 120
    assert await cursors.get("u-operator", "GMAIL", GMAIL_B) == 5


async def test_a_legacy_cursor_is_adopted_once(db, owner):
    """Pre-015 rows (account_key = '') keep their position, exactly once."""
    await owner.execute(
        "INSERT INTO ingress_listener_cursors (operator_id, channel, account_key, cursor_value) "
        "VALUES ('u-other', 'GMAIL', '', 77) "
        "ON CONFLICT (operator_id, channel, account_key) DO UPDATE SET cursor_value = 77"
    )
    cursors = CursorStore(db)

    adopted = await cursors.adopt_legacy("u-other", "GMAIL", GMAIL_A)
    assert adopted == 77
    assert await cursors.get("u-other", "GMAIL", GMAIL_A) == 77

    # The legacy row is gone, so a second adoption is a no-op.
    assert await cursors.adopt_legacy("u-other", "GMAIL", GMAIL_A) == 0


async def test_a_cursor_never_moves_backwards(db):
    cursors = CursorStore(db)
    await cursors.set("u-other", "TELEGRAM", 50, ACCOUNT)
    await cursors.set("u-other", "TELEGRAM", 40, ACCOUNT)
    assert await cursors.get("u-other", "TELEGRAM", ACCOUNT) == 50


# ---------------------------------------------------------------------------
# Status model
# ---------------------------------------------------------------------------


async def test_status_distinguishes_an_idle_listener_from_a_broken_one(db):
    workspace = str(uuid4())
    cursors = CursorStore(db)
    # Gmail: polls fine, mailbox quiet.
    await cursors.set("u-operator", "GMAIL", 10, GMAIL_A)
    await cursors.record_health(
        "u-operator", "GMAIL", GMAIL_A, status=STATUS_ACTIVE, polled=True
    )
    # Telegram: another getUpdates consumer owns the bot.
    await cursors.record_health(
        "u-operator", "TELEGRAM", ACCOUNT,
        status=STATUS_CONFLICT, error_code="TELEGRAM_CONFLICT", polled=True,
    )

    payload = await build_status(
        db, workspace_id=workspace, operator_id="u-operator", settings=_settings()
    )
    by_channel = {item["channel"]: item for item in payload["listeners"]}
    assert by_channel["GMAIL"]["healthy"] is True
    assert by_channel["GMAIL"]["state"] == STATUS_ACTIVE
    assert by_channel["GMAIL"]["lastErrorCode"] is None
    assert by_channel["TELEGRAM"]["healthy"] is False
    assert by_channel["TELEGRAM"]["state"] == STATUS_CONFLICT
    assert by_channel["TELEGRAM"]["lastErrorCode"] == "TELEGRAM_CONFLICT"


async def test_status_reports_erroring_and_disabled_listeners(db):
    workspace = str(uuid4())
    cursors = CursorStore(db)
    await cursors.record_health(
        "u-operator", "GMAIL", GMAIL_A,
        status=STATUS_ERROR, error_code="POLL_FAILED", polled=True,
    )

    payload = await build_status(
        db, workspace_id=workspace, operator_id="u-operator", settings=_settings()
    )
    gmail = next(item for item in payload["listeners"] if item["channel"] == "GMAIL")
    assert gmail["healthy"] is False
    assert gmail["lastErrorCode"] == "POLL_FAILED"

    disabled = await build_status(
        db, workspace_id=workspace, operator_id="u-operator",
        settings=_settings(enabled=False),
    )
    assert disabled["enabled"] is False
    assert {item["state"] for item in disabled["listeners"]} == {"DISABLED"}
    assert {item["healthy"] for item in disabled["listeners"]} == {False}


async def test_the_status_endpoint_returns_a_sanitised_no_store_payload(db):
    """The route the dashboard indicator calls, with its real handler body."""
    from uuid import UUID

    from src.ingress.routes import ingress_status
    from src.security.models import CurrentUser, Role

    await CursorStore(db).record_health(
        "u-operator", "GMAIL", GMAIL_A, status=STATUS_ACTIVE, polled=True
    )
    user = CurrentUser(
        user_id="u-operator",
        role=Role.OPERATOR,
        workspace_id=UUID("6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"),
        email="operator@example.com",
        display_name="Operator",
    )
    response = await ingress_status(user=user, db=db)
    assert response.headers["cache-control"] == "no-store"
    payload = json.loads(response.body)
    assert {item["channel"] for item in payload["listeners"]} == {"GMAIL", "TELEGRAM"}
    gmail = next(item for item in payload["listeners"] if item["channel"] == "GMAIL")
    assert gmail["connected"] is True
    assert gmail["healthy"] is True


async def test_status_never_exposes_a_credential_or_message_content(db):
    workspace = str(uuid4())
    cursors = CursorStore(db)
    await cursors.record_health(
        "u-operator", "TELEGRAM", ACCOUNT,
        status=STATUS_ERROR, error_code="TELEGRAM_UNAUTHORIZED", polled=True,
    )
    claims = ClaimStore(db)
    claim = await _claim(claims, workspace=workspace)
    await claims.fail(claim.claim_id, error_code="HANDLER_FAILED")

    payload = await build_status(
        db, workspace_id=workspace, operator_id="u-operator", settings=_settings()
    )
    text = json.dumps(payload)
    # No token, no mailbox address, no message identity, no provider prose.
    assert "123:" not in text
    assert "updated" not in text.lower()
    assert MESSAGE_KEY not in text
    assert "u-operator" not in text
    assert set(payload) == {"enabled", "listeners", "reliability", "checkedAt"}
    telegram = next(item for item in payload["listeners"] if item["channel"] == "TELEGRAM")
    assert telegram["queue"] == {"claimed": 0, "failed": 1, "deadLetter": 0}
    # Only enum states, timestamps and bounded codes are present.
    assert set(telegram) == {
        "channel", "label", "state", "healthy", "stale", "connected",
        "pollIntervalSeconds", "lastPollAt", "lastSuccessAt",
        "lastErrorCode", "lastErrorAt", "queue",
    }
