"""Telegram ingress identity through the real whitelist, on PostgreSQL.

The whole production path runs here: `_telegram_operator` -> claim -> the real
`IngressDispatcher` -> the real `IngressGate` -> `WhitelistStore` against the
migrated database. Only the Telegram `getUpdates` page is supplied, so a stored
rule is proved against the update shape Telegram really sends.

A Telegram update carries the numeric `from.id` and, when the person has set
one, `from.username`. The dashboard can save either as an EXACT PERSONAL or
WORKSPACE rule, so an update must be authorised by a rule that names either.

Each test uses its own workspace, so rules never leak between tests. The bot
token differs from the idempotency suite, so the shared bot cursor is separate.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from src.ingress.config import IngressSettings
from src.ingress.dispatcher import IngressDispatcher
from src.ingress.identity import account_key
from src.ingress.state import ClaimStore, CursorStore, LeaseStore
from src.ingress.worker import IngressRuntime, _telegram_operator
from src.security.tokens import sha256_hex
from src.security.whitelist import IngressGate, WhitelistStore

pytestmark = pytest.mark.anyio

TOKEN = "654321:identity-secret"
ACCOUNT = account_key("TELEGRAM", TOKEN)
OPERATOR = {
    "operator_id": "u-operator",
    "role": "operator",
    "email": "operator@example.com",
}


def _update(
    *,
    update_id: int = 100,
    user_id: int = 777001,
    username: str | None = "samorynn",
) -> dict[str, Any]:
    """A real-shaped Telegram Update for one text message."""
    sender: dict[str, Any] = {"id": user_id, "first_name": "Sam"}
    if username is not None:
        sender["username"] = username
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 1765000000,
            "chat": {"id": user_id, "type": "private"},
            "from": sender,
            "text": "Please handle the maintenance request",
        },
    }


class _Vault:
    async def decrypt_secret(self, operator_id: str, provider: str) -> str:
        return TOKEN if provider == "telegram" else ""


class _Starter:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        run_id = kwargs.get("instance_id") or f"run-{len(self.calls)}"
        return {"instance": {"instanceId": run_id}}


def _templates() -> list[dict[str, Any]]:
    return [
        {
            "templateId": "tpl-telegram",
            "name": "Maintenance request",
            "version": 1,
            "isActive": True,
            "reviewStatus": "APPROVED",
            "steps": [
                {
                    "id": "step-1",
                    "name": "Start",
                    "type": "trigger_telegram",
                    "description": "",
                    "config": {"senderScope": "ANY_WHITELISTED"},
                },
                {
                    "id": "step-2",
                    "name": "Review",
                    "type": "review",
                    "description": "",
                    "config": {},
                },
            ],
        }
    ]


def _runtime(db, *, workspace: str, dispatcher: IngressDispatcher) -> IngressRuntime:
    return IngressRuntime(
        workspace_id=workspace,
        settings=IngressSettings(
            enabled=True,
            telegram_interval_seconds=3,
            gmail_interval_seconds=30,
            batch_size=20,
            imap_host="imap.gmail.com",
            imap_port=993,
        ),
        vault=_Vault(),  # type: ignore[arg-type]
        dispatcher=dispatcher,
        templates=lambda _operator: _templates(),
        cursors=CursorStore(db),
        operators=None,  # type: ignore[arg-type]
        audit=None,
        claims=ClaimStore(db, max_attempts=3),
        leases=LeaseStore(db, ttl_seconds=60),
        owner="telegram-identity-test",
    )


def _dispatcher(db, *, workspace: str, starter: _Starter) -> IngressDispatcher:
    return IngressDispatcher(
        workspace_id=workspace,
        gate=IngressGate(WhitelistStore(db), workspace_id=workspace),
        templates=lambda _operator: _templates(),
        start_workflow=starter,
    )


async def _add_rule(
    db,
    *,
    workspace: str,
    value: str,
    scope: str = "PERSONAL",
    operator_id: str = "u-operator",
) -> None:
    """Store a rule the way the dashboard does: normalised value and hash."""
    await WhitelistStore(db).create(
        workspace_id=workspace,
        scope=scope,
        operator_id=operator_id if scope == "PERSONAL" else None,
        channel="TELEGRAM",
        match_type="EXACT",
        identifier_value=value,
        identifier_hash_value=sha256_hex(value),
        label=None,
        created_by="u-operator",
    )


def _patch_page(monkeypatch, updates: list[dict[str, Any]]) -> None:
    import src.ingress.worker as worker

    async def _fetch(token: str, *, offset: int, limit: int, timeout_seconds: int = 5):
        return list(updates)

    monkeypatch.setattr(worker, "fetch_telegram_updates", _fetch)


@pytest.fixture(autouse=True)
async def _fresh_cursor(db):
    """Start and leave this bot's cursor empty; the claim rows are workspace-scoped."""
    async with db.connection() as conn:
        await conn.execute(
            "DELETE FROM ingress_listener_cursors "
            " WHERE operator_id = 'u-operator' AND channel = 'TELEGRAM' AND account_key = %s",
            (ACCOUNT,),
        )
    yield
    async with db.connection() as conn:
        await conn.execute(
            "DELETE FROM ingress_listener_cursors "
            " WHERE operator_id = 'u-operator' AND channel = 'TELEGRAM' AND account_key = %s",
            (ACCOUNT,),
        )


async def test_a_username_rule_authorises_the_real_update(db, monkeypatch):
    """The acceptance case, end to end, against the real whitelist store."""
    workspace = str(uuid4())
    await _add_rule(db, workspace=workspace, value="samorynn")
    starter = _Starter()
    _patch_page(monkeypatch, [_update(username="samorynn")])
    runtime = _runtime(db, workspace=workspace, dispatcher=_dispatcher(db, workspace=workspace, starter=starter))

    await _telegram_operator(runtime, OPERATOR, _templates())

    assert len(starter.calls) == 1
    # The run keeps the numeric id as the sender; the username is display only.
    assert starter.calls[0]["case_input"]["sender"] == "tg:777001"
    assert starter.calls[0]["case_input"]["sender_username"] == "@samorynn"
    claims = await runtime.claims.summary(workspace_id=workspace)  # type: ignore[union-attr]
    assert claims["TELEGRAM"]["COMPLETED"] == 1


async def test_the_numeric_id_rule_still_authorises_the_same_update(db, monkeypatch):
    workspace = str(uuid4())
    await _add_rule(db, workspace=workspace, value="777001")
    starter = _Starter()
    _patch_page(monkeypatch, [_update(username="samorynn")])
    runtime = _runtime(db, workspace=workspace, dispatcher=_dispatcher(db, workspace=workspace, starter=starter))

    await _telegram_operator(runtime, OPERATOR, _templates())

    assert len(starter.calls) == 1
    assert starter.calls[0]["case_input"]["sender"] == "tg:777001"


async def test_a_numeric_rule_authorises_a_sender_without_a_username(db, monkeypatch):
    workspace = str(uuid4())
    await _add_rule(db, workspace=workspace, value="777001")
    starter = _Starter()
    _patch_page(monkeypatch, [_update(username=None)])
    runtime = _runtime(db, workspace=workspace, dispatcher=_dispatcher(db, workspace=workspace, starter=starter))

    await _telegram_operator(runtime, OPERATOR, _templates())

    assert len(starter.calls) == 1
    assert "sender_username" not in starter.calls[0]["case_input"]


async def test_an_unlisted_username_and_id_start_nothing(db, monkeypatch):
    workspace = str(uuid4())
    await _add_rule(db, workspace=workspace, value="someone_else")
    starter = _Starter()
    _patch_page(monkeypatch, [_update(username="samorynn")])
    runtime = _runtime(db, workspace=workspace, dispatcher=_dispatcher(db, workspace=workspace, starter=starter))

    await _telegram_operator(runtime, OPERATOR, _templates())

    assert starter.calls == []


async def test_another_operators_personal_rule_does_not_authorise(db, monkeypatch):
    workspace = str(uuid4())
    await _add_rule(db, workspace=workspace, value="samorynn", operator_id="u-other")
    starter = _Starter()
    _patch_page(monkeypatch, [_update(username="samorynn")])
    runtime = _runtime(db, workspace=workspace, dispatcher=_dispatcher(db, workspace=workspace, starter=starter))

    await _telegram_operator(runtime, OPERATOR, _templates())

    assert starter.calls == []


async def test_a_replayed_update_is_dispatched_once(db, monkeypatch):
    """Both identities match two rules; the claim still yields one run."""
    workspace = str(uuid4())
    await _add_rule(db, workspace=workspace, value="samorynn")
    await _add_rule(db, workspace=workspace, value="777001")
    starter = _Starter()
    _patch_page(monkeypatch, [_update(username="samorynn")])
    runtime = _runtime(db, workspace=workspace, dispatcher=_dispatcher(db, workspace=workspace, starter=starter))

    await _telegram_operator(runtime, OPERATOR, _templates())
    await _telegram_operator(runtime, OPERATOR, _templates())

    assert len(starter.calls) == 1
    claims = await runtime.claims.summary(workspace_id=workspace)  # type: ignore[union-attr]
    assert claims["TELEGRAM"]["COMPLETED"] == 1
