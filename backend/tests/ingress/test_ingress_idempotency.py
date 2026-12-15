"""Phase C.3 — message-level idempotency through the real worker path.

These tests exercise `src.ingress.worker._telegram_operator` with the real
`ClaimStore`, `LeaseStore` and `CursorStore` on PostgreSQL, and a fake
dispatcher at the transport boundary. No network, no vault, no provider: the
telegram update page is supplied directly, so "the same message arrives twice"
is exact rather than simulated.

The Gmail path shares `_dispatch_claimed`; its provider identity (RFC 5322
Message-ID first, UID fallback) is covered separately below.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
from uuid import uuid4

import pytest

from src.ingress.config import IngressSettings
from src.ingress.dispatcher import IngressOutcome
from src.ingress.identity import IMAP_UID, RFC_MESSAGE_ID, account_key, message_identity
from src.ingress.state import ClaimStore, CursorStore, LeaseStore
from src.ingress.worker import IngressRuntime, _telegram_operator

pytestmark = pytest.mark.anyio

TOKEN = "123456:test-secret"
ACCOUNT = account_key("TELEGRAM", TOKEN)


def _settings(**overrides: Any) -> IngressSettings:
    base = IngressSettings(
        enabled=True,
        telegram_interval_seconds=3,
        gmail_interval_seconds=30,
        batch_size=20,
        imap_host="imap.gmail.com",
        imap_port=993,
    )
    return replace(base, **overrides)


def _update(update_id: int, text: str = "Please handle the maintenance request") -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id * 10,
            "chat": {"id": 555},
            "from": {"id": 555, "first_name": "Sender"},
            "text": text,
        },
    }


class _Vault:
    async def decrypt_secret(self, operator_id: str, provider: str) -> str:
        return TOKEN if provider == "telegram" else ""


class _Dispatcher:
    def __init__(self, *, fail_times: int = 0, executions: list[str] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_times = fail_times
        self.executions = executions or []

    async def handle(self, **kwargs: Any) -> IngressOutcome:
        self.calls.append(kwargs)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("workflow creation failed")
        return IngressOutcome(blocked=False, triggered=["tpl-1"], executions=list(self.executions))


def _runtime(
    db,
    dispatcher: _Dispatcher,
    *,
    workspace: str | None = None,
    max_attempts: int = 3,
    leases: bool = True,
    owner: str = "process-a",
) -> IngressRuntime:
    return IngressRuntime(
        workspace_id=workspace or str(uuid4()),
        settings=_settings(max_claim_attempts=max_attempts),
        vault=_Vault(),  # type: ignore[arg-type]
        dispatcher=dispatcher,  # type: ignore[arg-type]
        templates=lambda _operator: _templates(),
        cursors=CursorStore(db),
        operators=None,  # type: ignore[arg-type]
        audit=None,
        claims=ClaimStore(db, max_attempts=max_attempts),
        leases=LeaseStore(db, ttl_seconds=60) if leases else None,
        owner=owner,
    )


async def _templates() -> list[dict[str, Any]]:
    return []


_operator = {"operator_id": "u-operator", "role": "operator", "email": "operator@example.com"}


async def _reset_cursor(db) -> None:
    """Start this test's mailbox position from zero (shared session database)."""
    async with db.connection() as conn:
        await conn.execute(
            "DELETE FROM ingress_listener_cursors "
            " WHERE operator_id = 'u-operator' AND channel = 'TELEGRAM' AND account_key = %s",
            (ACCOUNT,),
        )


def _patch_page(monkeypatch, updates: list[dict[str, Any]], seen: list[int] | None = None) -> None:
    """Serve the same page whatever offset is asked for, like a provider replay."""
    import src.ingress.worker as worker

    async def _fetch(token: str, *, offset: int, limit: int, timeout_seconds: int = 5):
        if seen is not None:
            seen.append(offset)
        return list(updates)

    monkeypatch.setattr(worker, "fetch_telegram_updates", _fetch)


async def test_the_same_email_delivered_twice_starts_one_execution(db, monkeypatch):
    """A replay is recognised by its provider identity, not by the cursor."""
    dispatcher = _Dispatcher(executions=["run-1"])
    _patch_page(monkeypatch, [_update(100)])
    runtime = _runtime(db, dispatcher)

    await _telegram_operator(runtime, _operator, await _templates())
    await _telegram_operator(runtime, _operator, await _templates())

    assert len(dispatcher.calls) == 1
    claims = await runtime.claims.summary(workspace_id=runtime.workspace_id)  # type: ignore[union-attr]
    assert claims["TELEGRAM"]["COMPLETED"] == 1


async def test_repeated_polling_does_not_repeat_the_run(db, monkeypatch):
    """Five cycles that all see the same page dispatch it exactly once."""
    dispatcher = _Dispatcher(executions=["run-1"])
    _patch_page(monkeypatch, [_update(100)])
    runtime = _runtime(db, dispatcher)
    for _ in range(5):
        await _telegram_operator(runtime, _operator, await _templates())
    assert len(dispatcher.calls) == 1


async def test_a_second_email_from_the_same_sender_is_processed(db, monkeypatch):
    dispatcher = _Dispatcher(executions=["run-1"])
    _patch_page(monkeypatch, [_update(100), _update(101, "A second, different request")])
    runtime = _runtime(db, dispatcher)
    await _telegram_operator(runtime, _operator, await _templates())
    assert len(dispatcher.calls) == 2
    claims = await runtime.claims.summary(workspace_id=runtime.workspace_id)  # type: ignore[union-attr]
    assert claims["TELEGRAM"]["COMPLETED"] == 2


async def test_two_workers_racing_for_one_message_dispatch_it_once(db, monkeypatch):
    """The claim row, not timing, decides the winner (no lease involved)."""
    dispatcher = _Dispatcher(executions=["run-1"])
    _patch_page(monkeypatch, [_update(100)])
    first = _runtime(db, dispatcher, owner="process-a", leases=False)
    second = _runtime(db, dispatcher, workspace=first.workspace_id, owner="process-b", leases=False)

    await asyncio.gather(
        _telegram_operator(first, _operator, await _templates()),
        _telegram_operator(second, _operator, await _templates()),
    )
    assert len(dispatcher.calls) == 1
    claims = await first.claims.summary(workspace_id=first.workspace_id)  # type: ignore[union-attr]
    assert claims["TELEGRAM"]["COMPLETED"] == 1
    assert claims["TELEGRAM"].get("CLAIMED", 0) == 0


async def test_a_restart_does_not_process_the_message_again(db, monkeypatch):
    """A new process (new owner, new runtime) reads the finished claim."""
    dispatcher = _Dispatcher(executions=["run-1"])
    _patch_page(monkeypatch, [_update(100)])
    first = _runtime(db, dispatcher)
    await _telegram_operator(first, _operator, await _templates())

    restarted = _runtime(db, dispatcher, workspace=first.workspace_id, owner="process-b")
    await _telegram_operator(restarted, _operator, await _templates())
    assert len(dispatcher.calls) == 1


async def test_a_transient_failure_is_retried_and_recorded_once(db, monkeypatch):
    """The cursor does not move past a message that failed to process."""
    dispatcher = _Dispatcher(fail_times=1, executions=["run-1"])
    offsets: list[int] = []
    _patch_page(monkeypatch, [_update(100)], offsets)
    await _reset_cursor(db)
    runtime = _runtime(db, dispatcher)
    operator = _operator
    operator_id = operator["operator_id"]
    before = await runtime.cursors.get(operator_id, "TELEGRAM", ACCOUNT)

    await _telegram_operator(runtime, operator, await _templates())
    failed_claims = await runtime.claims.summary(workspace_id=runtime.workspace_id)  # type: ignore[union-attr]
    assert failed_claims["TELEGRAM"]["FAILED"] == 1
    # Cursor stayed in front of the update: the next poll asks for it again.
    assert await runtime.cursors.get(operator_id, "TELEGRAM", ACCOUNT) == before

    await _telegram_operator(runtime, operator, await _templates())
    assert offsets[-1] == before
    completed = await runtime.claims.summary(workspace_id=runtime.workspace_id)  # type: ignore[union-attr]
    assert completed["TELEGRAM"]["COMPLETED"] == 1
    assert len(dispatcher.calls) == 2
    assert await runtime.cursors.get(operator_id, "TELEGRAM", ACCOUNT) > before


async def test_the_retry_budget_ends_in_a_dead_letter_and_moves_the_cursor(db, monkeypatch):
    """A permanently bad message must not wedge the mailbox."""
    dispatcher = _Dispatcher(fail_times=99)
    _patch_page(monkeypatch, [_update(100)])
    await _reset_cursor(db)
    runtime = _runtime(db, dispatcher, max_attempts=2)
    operator = _operator
    operator_id = operator["operator_id"]
    before = await runtime.cursors.get(operator_id, "TELEGRAM", ACCOUNT)

    await _telegram_operator(runtime, operator, await _templates())
    await _telegram_operator(runtime, operator, await _templates())
    parked = await runtime.claims.summary(workspace_id=runtime.workspace_id)  # type: ignore[union-attr]
    assert parked["TELEGRAM"]["DEAD_LETTER"] == 1
    assert await runtime.cursors.get(operator_id, "TELEGRAM", ACCOUNT) > before

    await _telegram_operator(runtime, operator, await _templates())
    assert len(dispatcher.calls) == 2


async def test_only_one_process_polls_a_mailbox(db, monkeypatch):
    """The lease stops the second process before it reads the page."""
    dispatcher = _Dispatcher(executions=["run-1"])
    offsets: list[int] = []
    _patch_page(monkeypatch, [_update(100)], offsets)
    first = _runtime(db, dispatcher, owner="process-a")
    second = _runtime(db, dispatcher, workspace=first.workspace_id, owner="process-b")

    await _telegram_operator(first, _operator, await _templates())
    await _telegram_operator(second, _operator, await _templates())
    assert len(dispatcher.calls) == 1
    # The second process never polled: one fetch, by the lease holder.
    assert len(offsets) == 1


async def test_the_claim_records_the_run_it_started(db, monkeypatch):
    dispatcher = _Dispatcher(executions=["run-1"])
    _patch_page(monkeypatch, [_update(100)])
    runtime = _runtime(db, dispatcher, leases=False)
    await _telegram_operator(runtime, _operator, await _templates())

    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT execution_ids, outcome_code FROM ingress_message_claims "
                " WHERE workspace_id = %s",
                (runtime.workspace_id,),
            )
            row = await cur.fetchone()
    assert row == (["run-1"], "HANDLED")


async def test_a_blind_rediscovery_does_not_report_the_old_busy_state(db, monkeypatch):
    """After completion the same message reads as a duplicate, never busy."""
    dispatcher = _Dispatcher(executions=["run-1"])
    _patch_page(monkeypatch, [_update(100)])
    runtime = _runtime(db, dispatcher, leases=False)
    await _telegram_operator(runtime, _operator, await _templates())

    identity = message_identity("TELEGRAM", _update(100))
    result = await runtime.claims.acquire(  # type: ignore[union-attr]
        workspace_id=runtime.workspace_id,
        operator_id="u-operator",
        channel="TELEGRAM",
        account_key=ACCOUNT,
        message_key=identity.key,
        message_kind=identity.kind,
        request_ref="0" * 64,
    )
    assert result.acquired is False
    assert result.duplicate is True
    assert result.busy is False


# ---------------------------------------------------------------------------
# Gmail identity: the stable provider key is not the IMAP UID when a
# Message-ID exists, so a re-index cannot create a second run.
# ---------------------------------------------------------------------------


def test_gmail_identity_prefers_the_rfc_message_id():
    first = message_identity(
        "GMAIL",
        {"id": "imap:10", "uidValidity": "99", "rfcMessageId": "<ABC@example.com>"},
    )
    reindexed = message_identity(
        "GMAIL",
        {"id": "imap:250", "uidValidity": "100", "rfcMessageId": "<abc@example.com>"},
    )
    assert first.kind == RFC_MESSAGE_ID
    assert first.key == reindexed.key


def test_gmail_identity_falls_back_to_uid_and_uidvalidity():
    identity = message_identity(
        "GMAIL", {"id": "imap:10", "uidValidity": "99", "rfcMessageId": None}
    )
    assert identity.kind == IMAP_UID
    other_mailbox = message_identity(
        "GMAIL", {"id": "imap:10", "uidValidity": "100", "rfcMessageId": None}
    )
    assert identity.key != other_mailbox.key


def test_a_rotated_telegram_secret_keeps_the_bot_identity():
    assert account_key("TELEGRAM", "123456:old") == account_key("TELEGRAM", "123456:new")
    assert account_key("TELEGRAM", "123456:x") != account_key("TELEGRAM", "999:x")
