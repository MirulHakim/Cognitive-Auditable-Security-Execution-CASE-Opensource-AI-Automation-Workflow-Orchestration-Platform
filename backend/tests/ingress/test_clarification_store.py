"""Persistent Telegram clarification context: restart, expiry and replay tests.

These tests use the real PostgreSQL ingress fixture and the real migration set.
No audit rows are written by the clarification store; the sender is stored only
as a SHA-256 digest.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import pytest

from src.ai_intent.document_request import (
    AMBIGUOUS_FORMAT_MESSAGE,
    UNSUPPORTED_FORMAT_MESSAGE,
    parse_document_request,
)
from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.ingress.clarifications import (
    MAX_QUESTION_CHARS,
    MAX_REQUEST_TEXT_CHARS,
    DatabaseClarifications,
    PendingClarifications,
)
from src.ingress.config import IngressSettings, get_ingress_settings
from src.ingress.dispatcher import IngressDispatcher
from src.ingress.identity import AI_REQUEST_KEY, instance_id_for
from src.ingress.worker import build_ingress_runtime
from src.security.whitelist import IngressGate
from src.workflow.config import get_workflow_settings

pytestmark = pytest.mark.anyio

WS = str(get_workflow_settings().workspace_id)
OPERATOR_ID = "u-operator"


def _operator() -> dict[str, Any]:
    return {
        "operator_id": OPERATOR_ID,
        "display_name": "Operator",
        "email": "operator@example.com",
        "role": "operator",
    }


def _update(text: str, *, update_id: int, user_id: int = 777001) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": int(datetime.now(timezone.utc).timestamp()),
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id, "username": "samorynn", "first_name": "Sam"},
            "text": text,
        },
    }


class _WhitelistStore:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def matching_rules(self, workspace_id: str, operator_id: str, channel: str):
        return [
            row
            for row in self.rows
            if row["workspace_id"] == workspace_id and row["channel"] == channel
        ]

    async def get(self, entry_id: str, workspace_id: str):
        return None


def _whitelist_row(user_id: int = 777001) -> dict[str, Any]:
    value = str(user_id)
    return {
        "id": uuid4(),
        "workspace_id": WS,
        "scope": "PERSONAL",
        "operator_id": OPERATOR_ID,
        "channel": "TELEGRAM",
        "match_type": "EXACT",
        "identifier_value": value,
        "identifier_hash": hashlib.sha256(value.encode()).hexdigest(),
        "label": None,
        "created_by": OPERATOR_ID,
        "created_at": datetime.now(timezone.utc),
    }


async def _clear(db) -> None:
    async with db.transaction() as tx:
        await tx.execute("DELETE FROM ingress_clarifications")


async def _dispatch(
    db,
    *,
    flow,
    existing: dict[str, dict[str, Any]] | None = None,
    user_id: int = 777001,
):
    audit = AuditService(InMemoryAuditRepository())

    async def existing_workflow(instance_id: str):
        return (existing or {}).get(instance_id)

    async def provider(_operator: dict[str, Any]):
        return []

    return IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(
            _WhitelistStore([_whitelist_row(user_id)]), audit=audit, workspace_id=WS
        ),
        templates=provider,
        start_workflow=lambda **kwargs: None,
        start_request=flow,
        existing_workflow=existing_workflow,
        audit=audit,
        pending_clarifications=DatabaseClarifications(db, ttl_seconds=60, max_entries=10),
    )


async def test_ingress_settings_reads_clarification_limits(monkeypatch) -> None:
    monkeypatch.setenv("INGRESS_CLARIFICATION_TTL_SECONDS", "120")
    monkeypatch.setenv("INGRESS_CLARIFICATION_MAX_ENTRIES", "7")
    get_ingress_settings.cache_clear()
    try:
        settings = get_ingress_settings()
        assert settings.clarification_ttl_seconds == 120
        assert settings.clarification_max_entries == 7
    finally:
        monkeypatch.delenv("INGRESS_CLARIFICATION_TTL_SECONDS", raising=False)
        monkeypatch.delenv("INGRESS_CLARIFICATION_MAX_ENTRIES", raising=False)
        get_ingress_settings.cache_clear()


async def test_runtime_passes_configured_clarification_limits() -> None:
    settings = IngressSettings(
        enabled=False,
        telegram_interval_seconds=3,
        gmail_interval_seconds=30,
        batch_size=20,
        imap_host="imap.gmail.com",
        imap_port=993,
        clarification_ttl_seconds=120,
        clarification_max_entries=7,
    )
    runtime = build_ingress_runtime(
        database=object(),
        vault=object(),
        audit=AuditService(InMemoryAuditRepository()),
        templates=lambda operator: None,
        start_workflow=lambda **kwargs: None,
        workspace_id=WS,
        settings=settings,
    )
    pending = runtime.dispatcher._pending
    assert pending.ttl_seconds == 120
    assert pending.max_entries == 7


async def test_database_store_bounds_sensitive_text_and_attachment_metadata(db) -> None:
    await _clear(db)
    key = (WS, OPERATOR_ID, "TELEGRAM", "777004")
    store = DatabaseClarifications(db, ttl_seconds=60)
    long_text = "secret " * 1000
    long_question = "question " * 300
    attachments = [
        {
            "id": "att-1",
            "stagingId": "a" * 32,
            "fileName": "private-name.csv",
            "mimeType": "text/csv",
            "bytes": 12,
            "fileHash": "b" * 64,
            "text": "sensitive body",
            "content": "more secret",
            "url": "https://secret.example",
        }
    ]
    pending = await store.put(
        key,
        text=long_text,
        origin_ref="f" * 64,
        question=long_question,
        attachments=attachments,
    )
    assert len(pending.text) == MAX_REQUEST_TEXT_CHARS
    assert len(pending.question) == MAX_QUESTION_CHARS
    assert pending.attachments == [
        {
            "id": "att-1",
            "stagingId": "a" * 32,
            "fileName": "private-name.csv",
            "mimeType": "text/csv",
            "bytes": 12,
            "fileHash": "b" * 64,
        }
    ]
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT request_text, question, attachments "
                "FROM ingress_clarifications WHERE workspace_id = %s",
                (WS,),
            )
            row = await cur.fetchone()
    assert row is not None
    assert len(row[0]) == MAX_REQUEST_TEXT_CHARS
    assert len(row[1]) == MAX_QUESTION_CHARS
    assert row[2] == pending.attachments
    stored_json = json.dumps(row[2])
    assert "sensitive body" not in stored_json
    assert "more secret" not in stored_json
    loaded = await store.get(key)
    assert loaded is not None
    assert loaded.text == pending.text
    assert loaded.question == pending.question
    assert loaded.attachments == pending.attachments
    await _clear(db)


async def test_in_memory_store_also_bounds_text_and_attachments() -> None:
    store = PendingClarifications(ttl_seconds=60)
    entry = store.put(
        (WS, OPERATOR_ID, "TELEGRAM", "777005"),
        text="x" * 5000,
        origin_ref="r" * 200,
        question="q" * 1000,
        attachments=[{"id": "att-1", "text": "secret"}],
    )
    assert len(entry.text) == MAX_REQUEST_TEXT_CHARS
    assert len(entry.origin_ref) == 128
    assert len(entry.question) == MAX_QUESTION_CHARS
    assert entry.attachments == [{"id": "att-1"}]


async def test_database_store_roundtrip_hashes_sender_and_replays_same_key(db, owner) -> None:
    await _clear(db)
    sender = "777001"
    key = (WS, OPERATOR_ID, "TELEGRAM", sender)
    store = DatabaseClarifications(db, ttl_seconds=60)
    first = await store.put(
        key,
        text="Create an Excel sheet",
        origin_ref="a" * 64,
        question="What columns and data should the spreadsheet include?",
        attachments=[{"id": "att-1"}],
    )
    assert first.question.startswith("What columns")

    # A fresh store instance (as after a backend restart) reads the same row.
    restarted = DatabaseClarifications(db, ttl_seconds=60)
    loaded = await restarted.get(key)
    assert loaded is not None
    assert loaded.text == "Create an Excel sheet"
    assert loaded.origin_ref == "a" * 64
    assert loaded.question == first.question
    assert loaded.attachments == [{"id": "att-1"}]

    # Updating the same key is a replay-safe upsert: one row, latest question.
    await store.put(
        key,
        text="Create an Excel sheet",
        origin_ref="b" * 64,
        question="What columns and data should the Excel sheet include?",
    )
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT count(*) FROM ingress_clarifications")
            count = (await cur.fetchone())[0]
            await cur.execute(
                "SELECT sender_hash FROM ingress_clarifications WHERE workspace_id = %s",
                (WS,),
            )
            stored_hash = (await cur.fetchone())[0]
    assert count == 1
    assert stored_hash == hashlib.sha256(sender.encode()).hexdigest()
    assert stored_hash != sender
    loaded = await restarted.get(key)
    assert loaded is not None and loaded.origin_ref == "b" * 64

    popped = await restarted.pop(key)
    assert popped is not None and popped.origin_ref == "b" * 64
    assert await store.get(key) is None
    await _clear(db)


async def test_database_store_expires_and_purges_old_rows(db, owner) -> None:
    await _clear(db)
    key = (WS, OPERATOR_ID, "TELEGRAM", "777002")
    store = DatabaseClarifications(db, ttl_seconds=60)
    await store.put(
        key,
        text="Create an Excel sheet",
        origin_ref="c" * 64,
        question="What columns should the Excel sheet include?",
    )
    async with owner.cursor() as cur:
        await cur.execute(
            "UPDATE ingress_clarifications "
            "SET expires_at = now() - interval '1 second' "
            "WHERE workspace_id = %s AND operator_id = %s",
            (WS, OPERATOR_ID),
        )
    restarted = DatabaseClarifications(db, ttl_seconds=60)
    assert await restarted.get(key) is None
    # Pop removes an expired row too and returns no active context.
    assert await restarted.pop(key) is None

    # A zero-TTL write is immediately expired and cannot be read.
    await restarted.put(
        key,
        text="Create an Excel sheet",
        origin_ref="d" * 64,
        question="What columns?",
    )
    async with owner.cursor() as cur:
        await cur.execute(
            "UPDATE ingress_clarifications SET expires_at = now() - interval '1 second'"
        )
    await restarted.put(
        (WS, OPERATOR_ID, "TELEGRAM", "777003"),
        text="Create an Excel sheet",
        origin_ref="e" * 64,
        question="What columns?",
    )
    assert await restarted.get(key) is None
    assert await restarted.get((WS, OPERATOR_ID, "TELEGRAM", "777003")) is not None
    # The next write purged the expired row.
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT count(*) FROM ingress_clarifications "
                "WHERE workspace_id = %s AND request_text = 'Create an Excel sheet'",
                (WS,),
            )
            assert (await cur.fetchone())[0] == 1
    await _clear(db)


async def test_database_store_bounds_entries_per_workspace(db) -> None:
    await _clear(db)
    store = DatabaseClarifications(db, ttl_seconds=60, max_entries=2)
    for index in range(3):
        await store.put(
            (WS, OPERATOR_ID, "TELEGRAM", f"77710{index}"),
            text=f"Create an Excel sheet {index}",
            origin_ref=f"{index}" * 64,
            question="What columns?",
        )
        await asyncio.sleep(0.01)
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT count(*) FROM ingress_clarifications WHERE workspace_id = %s", (WS,))
            assert (await cur.fetchone())[0] == 2
    assert await store.get((WS, OPERATOR_ID, "TELEGRAM", "777100")) is None
    assert await store.get((WS, OPERATOR_ID, "TELEGRAM", "777101")) is not None
    assert await store.get((WS, OPERATOR_ID, "TELEGRAM", "777102")) is not None
    await _clear(db)


async def test_clarification_survives_restart_and_continues(db) -> None:
    await _clear(db)
    calls: list[str] = []

    async def flow(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["message"].body_text)
        if "Columns:" in kwargs["message"].body_text:
            return {
                "status": "STARTED",
                "executionId": kwargs["execution_id"],
                "instanceId": kwargs["execution_id"],
                "templateId": "tpl-xlsx",
            }
        return {
            "status": "CLARIFICATION",
            "executionId": kwargs["execution_id"],
            "question": "What columns and data should the spreadsheet include?",
        }

    first = await _dispatch(db, flow=flow)
    outcome = await first.handle(
        channel="TELEGRAM",
        raw=_update("Create an Excel sheet", update_id=10),
        operator=_operator(),
        templates=[],
    )
    assert outcome.reason == "CLARIFICATION"
    assert calls == ["Create an Excel sheet"]

    # New dispatcher + new store instance = simulated backend restart.
    restarted = await _dispatch(db, flow=flow)
    continued = await restarted.handle(
        channel="TELEGRAM",
        raw=_update("Columns: Name, Age. Rows: Ali, 30; Siti, 25", update_id=11),
        operator=_operator(),
        templates=[],
    )
    assert continued.reason is None
    assert continued.triggered == ["tpl-xlsx"]
    assert calls[-1] == (
        "Create an Excel sheet\nColumns: Name, Age. Rows: Ali, 30; Siti, 25"
    )
    # The started request consumes the pending context.
    store = DatabaseClarifications(db)
    assert await store.get((WS, OPERATOR_ID, "TELEGRAM", "777001")) is None
    await _clear(db)


async def test_expired_clarification_does_not_continue_after_restart(db, owner) -> None:
    await _clear(db)
    calls: list[str] = []

    async def flow(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["message"].body_text)
        return {
            "status": "CLARIFICATION",
            "executionId": kwargs["execution_id"],
            "question": "What columns?",
        }

    first = await _dispatch(db, flow=flow)
    outcome = await first.handle(
        channel="TELEGRAM",
        raw=_update("Create an Excel sheet", update_id=20),
        operator=_operator(),
        templates=[],
    )
    assert outcome.reason == "CLARIFICATION"
    async with owner.cursor() as cur:
        await cur.execute(
            "UPDATE ingress_clarifications "
            "SET expires_at = now() - interval '1 second' "
            "WHERE workspace_id = %s",
            (WS,),
        )
    restarted = await _dispatch(db, flow=flow)
    expired = await restarted.handle(
        channel="TELEGRAM",
        raw=_update("Columns: Name, Age. Rows: Ali, 30", update_id=21),
        operator=_operator(),
        templates=[],
    )
    # The follow-up is handled as a new request, without the expired original.
    assert expired.reason == "CLARIFICATION"
    assert calls[-1] == "Columns: Name, Age. Rows: Ali, 30"
    await _clear(db)


async def test_cancel_command_clears_pending_and_replay_does_not_restart_flow(
    db, monkeypatch
) -> None:
    await _clear(db)
    calls: list[str] = []
    sent: list[dict[str, Any]] = []

    async def flow(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["message"].body_text)
        if "Columns:" in kwargs["message"].body_text:
            return {
                "status": "STARTED",
                "executionId": kwargs["execution_id"],
                "instanceId": kwargs["execution_id"],
                "templateId": "tpl-xlsx",
            }
        return {
            "status": "CLARIFICATION",
            "executionId": kwargs["execution_id"],
            "question": "What columns and data?",
        }

    async def fake_send_telegram(**kwargs: Any) -> None:
        sent.append(kwargs)

    monkeypatch.setattr("src.integrations.telegram.send_telegram", fake_send_telegram)

    first = await _dispatch(db, flow=flow)
    outcome = await first.handle(
        channel="TELEGRAM",
        raw=_update("Create an Excel sheet", update_id=40),
        operator=_operator(),
        templates=[],
    )
    assert outcome.reason == "CLARIFICATION"
    assert calls == ["Create an Excel sheet"]

    cancel_raw = _update("/cancel", update_id=41)
    cancelled = await first.handle(
        channel="TELEGRAM",
        raw=cancel_raw,
        operator=_operator(),
        templates=[],
        telegram_token="123:token",
    )
    assert cancelled.reason == "CLARIFICATION_CANCELLED"
    assert cancelled.triggered == []
    assert cancelled.clarification is not None
    assert "cancelled" in cancelled.clarification.lower()
    assert cancelled.replied is True
    assert len(sent) == 1 and sent[0]["chat_id"] == "777001"
    assert calls == ["Create an Excel sheet"]
    assert await DatabaseClarifications(db).get((WS, OPERATOR_ID, "TELEGRAM", "777001")) is None

    # Replaying the same cancel command after a restart does not run any flow
    # or restore the old context.
    restarted = await _dispatch(db, flow=flow)
    replayed = await restarted.handle(
        channel="TELEGRAM",
        raw=cancel_raw,
        operator=_operator(),
        templates=[],
    )
    assert replayed.reason == "CLARIFICATION_CANCELLED"
    assert replayed.triggered == []
    assert replayed.clarification is not None
    assert "no pending" in replayed.clarification.lower()
    assert calls == ["Create an Excel sheet"]

    # The next message starts a new request; it is not merged with the old one.
    follow = await restarted.handle(
        channel="TELEGRAM",
        raw=_update("Columns: Name, Age. Rows: Ali, 30", update_id=42),
        operator=_operator(),
        templates=[],
    )
    assert follow.triggered == ["tpl-xlsx"]
    assert calls[-1] == "Columns: Name, Age. Rows: Ali, 30"
    await _clear(db)


async def test_reset_command_clears_pending_and_cancel_after_expiry_is_safe(
    db, owner
) -> None:
    await _clear(db)
    calls: list[str] = []

    async def flow(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["message"].body_text)
        return {
            "status": "CLARIFICATION",
            "executionId": kwargs["execution_id"],
            "question": "What columns?",
        }

    first = await _dispatch(db, flow=flow)
    outcome = await first.handle(
        channel="TELEGRAM",
        raw=_update("Create an Excel sheet", update_id=50),
        operator=_operator(),
        templates=[],
    )
    assert outcome.reason == "CLARIFICATION"

    # /reset works after a simulated restart and clears the saved context.
    restarted = await _dispatch(db, flow=flow)
    reset = await restarted.handle(
        channel="TELEGRAM",
        raw=_update("/reset@case_bot", update_id=51),
        operator=_operator(),
        templates=[],
    )
    assert reset.reason == "CLARIFICATION_CANCELLED"
    assert reset.triggered == []
    assert calls == ["Create an Excel sheet"]
    assert await DatabaseClarifications(db).get((WS, OPERATOR_ID, "TELEGRAM", "777001")) is None

    # An expired pending request behaves as no pending request on cancel.
    await first.handle(
        channel="TELEGRAM",
        raw=_update("Create an Excel sheet", update_id=52),
        operator=_operator(),
        templates=[],
    )
    async with owner.cursor() as cur:
        await cur.execute(
            "UPDATE ingress_clarifications "
            "SET expires_at = now() - interval '1 second' "
            "WHERE workspace_id = %s",
            (WS,),
        )
    expired_cancel = await restarted.handle(
        channel="TELEGRAM",
        raw=_update("/cancel", update_id=53),
        operator=_operator(),
        templates=[],
    )
    assert expired_cancel.reason == "CLARIFICATION_CANCELLED"
    assert expired_cancel.triggered == []
    assert expired_cancel.clarification is not None
    assert "no pending" in expired_cancel.clarification.lower()
    assert calls == ["Create an Excel sheet", "Create an Excel sheet"]
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT count(*) FROM ingress_clarifications WHERE workspace_id = %s",
                (WS,),
            )
            assert (await cur.fetchone())[0] == 0
    await _clear(db)


async def test_replayed_update_returns_same_question_and_started_run_is_adopted(db) -> None:
    await _clear(db)
    calls: list[str] = []
    existing: dict[str, dict[str, Any]] = {}

    async def flow(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["message"].body_text)
        if "Columns:" not in kwargs["message"].body_text:
            return {
                "status": "CLARIFICATION",
                "executionId": kwargs["execution_id"],
                "question": "What columns and data?",
            }
        execution_id = kwargs["execution_id"]
        existing[execution_id] = {
            "instance": {
                "instanceId": execution_id,
                "templateId": "tpl-xlsx",
                "source": "TELEGRAM",
                "input": {"request_ref": kwargs.get("request_ref")},
            }
        }
        return {
            "status": "STARTED",
            "executionId": execution_id,
            "instanceId": execution_id,
            "templateId": "tpl-xlsx",
        }

    dispatcher = await _dispatch(db, flow=flow, existing=existing)
    raw = _update("Create an Excel sheet", update_id=30)
    first = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator(), templates=[]
    )
    assert first.reason == "CLARIFICATION"
    assert len(calls) == 1

    # Replaying the same update while pending returns the same question and
    # does not call the flow or merge the request with itself.
    replay = await _dispatch(db, flow=flow, existing=existing)
    repeated = await replay.handle(
        channel="TELEGRAM", raw=raw, operator=_operator(), templates=[]
    )
    assert repeated.reason == "CLARIFICATION"
    assert repeated.clarification == first.clarification
    assert len(calls) == 1

    follow = _update("Columns: Name, Age. Rows: Ali, 30", update_id=31)
    started = await replay.handle(
        channel="TELEGRAM",
        raw=follow,
        operator=_operator(),
        templates=[],
        claim_id="claim-clarify-1",
    )
    assert started.triggered == ["tpl-xlsx"]
    assert len(calls) == 2

    # Replaying the follow-up after a restart adopts the existing run instead
    # of starting a second one.
    replay_again = await _dispatch(db, flow=flow, existing=existing)
    adopted = await replay_again.handle(
        channel="TELEGRAM",
        raw=follow,
        operator=_operator(),
        templates=[],
        claim_id="claim-clarify-1",
    )
    expected_id = instance_id_for("claim-clarify-1", AI_REQUEST_KEY)
    assert adopted.triggered == ["tpl-xlsx"]
    assert adopted.executions == [expected_id]
    assert len(calls) == 2
    await _clear(db)


async def test_format_conflict_survives_restart_and_resolves_after_odf(db) -> None:
    await _clear(db)
    calls: list[str] = []

    async def flow(**kwargs: Any) -> dict[str, Any]:
        body = kwargs["message"].body_text
        calls.append(body)
        parsed = parse_document_request(body)
        if parsed.error_code == "DOCUMENT_FORMAT_AMBIGUOUS":
            return {
                "status": "CLARIFICATION",
                "executionId": kwargs["execution_id"],
                "question": AMBIGUOUS_FORMAT_MESSAGE,
            }
        if parsed.intent and parsed.format == "PDF" and "expenses" in body:
            return {
                "status": "STARTED",
                "executionId": kwargs["execution_id"],
                "instanceId": kwargs["execution_id"],
                "templateId": "tpl-pdf",
            }
        return {"status": "NO_MATCH", "reason": "NO_MATCH"}

    dispatcher = await _dispatch(db, flow=flow)
    first = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update(
            "Create a PDF and DOCX report about expenses", update_id=60
        ),
        operator=_operator(),
        templates=[],
    )
    assert first.reason == "CLARIFICATION"
    assert first.clarification == AMBIGUOUS_FORMAT_MESSAGE
    assert len(calls) == 1

    restarted = await _dispatch(db, flow=flow)
    odf = await restarted.handle(
        channel="TELEGRAM",
        raw=_update("odf", update_id=61),
        operator=_operator(),
        templates=[],
    )
    assert odf.reason == "CLARIFICATION"
    assert odf.clarification == UNSUPPORTED_FORMAT_MESSAGE
    assert odf.triggered == []
    assert len(calls) == 1
    store = DatabaseClarifications(db)
    key = (WS, OPERATOR_ID, "TELEGRAM", "777001")
    stored = await store.get(key)
    assert stored is not None and stored.question == AMBIGUOUS_FORMAT_MESSAGE

    pdf = await restarted.handle(
        channel="TELEGRAM",
        raw=_update("pdf", update_id=62),
        operator=_operator(),
        templates=[],
    )
    assert pdf.reason is None
    assert pdf.triggered == ["tpl-pdf"]
    assert pdf.clarification is None
    assert len(calls) == 2
    assert "expenses" in calls[-1]
    assert "Use PDF format." in calls[-1]
    assert parse_document_request(calls[-1]).format == "PDF"
    assert await store.get(key) is None
    await _clear(db)
