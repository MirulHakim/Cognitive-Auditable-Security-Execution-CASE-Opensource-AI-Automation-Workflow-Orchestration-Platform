"""Telegram private-account linking against real PostgreSQL tables and store."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest

from src.ingress.config import IngressSettings
from src.ingress.dispatcher import IngressDispatcher
from src.ingress.state import ClaimStore, CursorStore, LeaseStore
from src.ingress.worker import IngressRuntime, _telegram_operator
from src.security.models import CurrentUser, Role
from src.security.store import SecurityStore
from src.security.telegram_links import TelegramLinkError, TelegramLinkService
from src.security.tokens import sha256_hex
from src.security.whitelist import IngressGate, WhitelistStore

pytestmark = pytest.mark.anyio
TOKEN = "123456:abcdefghijklmnopqrstuvwxyz"


class _Vault:
    configured = True

    async def credential_label(self, operator_id: str, provider: str) -> str | None:
        return "@CaseTestBot" if provider == "telegram" else None

    async def decrypt_secret(self, operator_id: str, provider: str) -> str:
        return TOKEN if provider == "telegram" else ""


class _Starter:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"instance": {"instanceId": kwargs.get("instance_id") or "run-1"}}


async def _operator(db, operator_id: str) -> dict[str, Any]:
    email = f"{operator_id}@example.com"
    async with db.connection() as conn:
        await conn.execute(
            "INSERT INTO operators (operator_id, display_name, role, email) "
            "VALUES (%s, %s, 'operator', %s) ON CONFLICT (operator_id) DO NOTHING",
            (operator_id, operator_id, email),
        )
    return {"operator_id": operator_id, "role": "operator", "email": email}


def _start_update(token: str, *, update_id: int = 900, user_id: int = 777001, username: str = "Samorynn"):
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 1765000000,
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id, "first_name": "Sam", "username": username},
            "text": f"/start {token}",
        },
    }


async def _runtime(db, starter: _Starter) -> IngressRuntime:
    workspace = str(uuid4())
    dispatcher = IngressDispatcher(
        workspace_id=workspace,
        gate=IngressGate(WhitelistStore(db), workspace_id=workspace),
        templates=lambda _operator: [],
        start_workflow=starter,
    )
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
        templates=lambda _operator: [],
        cursors=CursorStore(db),
        operators=None,  # type: ignore[arg-type]
        audit=None,
        claims=ClaimStore(db, max_attempts=3),
        leases=LeaseStore(db, ttl_seconds=60),
        owner=f"linking-test-{uuid4()}",
        links=SecurityStore(db),
    )


def _patch(monkeypatch, updates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    import src.ingress.worker as worker

    replies: list[dict[str, Any]] = []

    async def _fetch(token: str, *, offset: int, limit: int, timeout_seconds: int = 5):
        return list(updates)

    async def _send(*, secret: str, chat_id: str, text: str, attachments=()):
        replies.append({"chat_id": chat_id, "text": text})

    monkeypatch.setattr(worker, "fetch_telegram_updates", _fetch)
    monkeypatch.setattr("src.integrations.telegram.send_telegram", _send)
    return replies


async def _service(db, operator_id: str) -> TelegramLinkService:
    store = SecurityStore(db)
    user = CurrentUser(
        user_id=operator_id,
        role=Role.OPERATOR,
        workspace_id=str(uuid4()),
        email=f"{operator_id}@example.com",
        display_name=operator_id,
    )
    return TelegramLinkService(_Vault(), store), user


async def test_deep_link_is_single_use_and_links_verified_identity(db, monkeypatch):
    operator_id = f"op-link-{uuid4().hex[:8]}"
    operator = await _operator(db, operator_id)
    service, user = await _service(db, operator_id)

    with pytest.raises(TelegramLinkError) as no_bot:
        await TelegramLinkService(object(), SecurityStore(db)).create_deep_link(user)
    assert no_bot.value.code == "TELEGRAM_BOT_REQUIRED"

    created = await service.create_deep_link(user)
    token = parse_qs(urlparse(created["deepLink"]).query)["start"][0]
    assert created["botUsername"] == "@casetestbot"
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT token_hash FROM telegram_link_tokens WHERE operator_id = %s", (operator_id,))
            row = await cur.fetchone()
    assert row is not None and row[0] == sha256_hex(token)
    assert token not in row[0]

    replies = _patch(monkeypatch, [_start_update(token)])
    runtime = await _runtime(db, _Starter())
    await _telegram_operator(runtime, operator, [])

    link = await SecurityStore(db).get_telegram_link(operator_id)
    assert link is not None
    assert int(link["telegram_user_id"]) == 777001
    assert link["telegram_username"] == "samorynn"
    assert replies and "Linked @samorynn" in replies[0]["text"]

    # Replaying the same update/token cannot re-link or create a second reply.
    _patch(monkeypatch, [_start_update(token, update_id=901)])
    await _telegram_operator(runtime, operator, [])
    link = await SecurityStore(db).get_telegram_link(operator_id)
    assert int(link["telegram_user_id"]) == 777001

    status = await service.status(operator_id)
    assert status["linked"] is True
    assert status["username"] == "@samorynn"
    assert "telegramUserId" not in status


async def test_expiry_cross_operator_replay_duplicate_and_unlink(db, owner, monkeypatch):
    first_id = f"op-first-{uuid4().hex[:8]}"
    second_id = f"op-second-{uuid4().hex[:8]}"
    await _operator(db, first_id)
    await _operator(db, second_id)
    service, user = await _service(db, first_id)
    created = await service.create_deep_link(user)
    token = parse_qs(urlparse(created["deepLink"]).query)["start"][0]

    user_id = 777002
    username = "seconduser"
    # Wrong operator or wrong bot cannot consume the token.
    assert await service.redeem_start(
        operator_id=second_id,
        bot_username="@casetestbot",
        token=token,
        telegram_user_id=user_id,
        telegram_username=username,
    ) == "INVALID"
    assert await service.redeem_start(
        operator_id=first_id,
        bot_username="@OtherBot",
        token=token,
        telegram_user_id=user_id,
        telegram_username=username,
    ) == "INVALID"
    assert await service.redeem_start(
        operator_id=first_id,
        bot_username=None,
        token=token,
        telegram_user_id=user_id,
        telegram_username=username,
    ) == "INVALID"

    await owner.execute(
        "UPDATE telegram_link_tokens SET expires_at = now() - interval '1 minute' "
        "WHERE operator_id = %s",
        (first_id,),
    )
    assert await service.redeem_start(
        operator_id=first_id,
        bot_username="@casetestbot",
        token=token,
        telegram_user_id=user_id,
        telegram_username=username,
    ) == "EXPIRED"

    fresh = await service.create_deep_link(user)
    token = parse_qs(urlparse(fresh["deepLink"]).query)["start"][0]
    assert await service.redeem_start(
        operator_id=first_id,
        bot_username="@casetestbot",
        token=token,
        telegram_user_id=user_id,
        telegram_username=username,
    ) == "OK"
    assert await service.redeem_start(
        operator_id=first_id,
        bot_username="@casetestbot",
        token=token,
        telegram_user_id=user_id,
        telegram_username=username,
    ) == "USED"

    # The same Telegram numeric id cannot link to a second CASE operator.
    second_service, second_user = await _service(db, second_id)
    other = await second_service.create_deep_link(second_user)
    other_token = parse_qs(urlparse(other["deepLink"]).query)["start"][0]
    assert await second_service.redeem_start(
        operator_id=second_id,
        bot_username="@casetestbot",
        token=other_token,
        telegram_user_id=user_id,
        telegram_username=username,
    ) == "ALREADY_LINKED"

    # Username change is captured by the worker's update refresh.
    replies = _patch(
        monkeypatch,
        [_start_update("not-a-token", update_id=902, user_id=user_id, username="SecondNew")],
    )
    runtime = await _runtime(db, _Starter())
    await _telegram_operator(runtime, {"operator_id": first_id, "role": "operator", "email": "x@example.com"}, [])
    links = SecurityStore(db)
    link = await links.get_telegram_link(first_id)
    assert link is not None and link["telegram_username"] == "secondnew"
    assert replies and "invalid, expired or already used" in replies[0]["text"]

    # A refresh from another bot, or with no bot label, cannot change the link.
    assert await links.refresh_telegram_link_username(
        operator_id=first_id,
        bot_username="@OtherBot",
        telegram_user_id=user_id,
        telegram_username="wrongname",
    ) is False
    assert await links.refresh_telegram_link_username(
        operator_id=first_id,
        bot_username=None,
        telegram_user_id=user_id,
        telegram_username="wrongname",
    ) is False
    unchanged = await links.get_telegram_link(first_id)
    assert unchanged is not None and unchanged["telegram_username"] == "secondnew"

    # Unlink removes the association and revokes pending tokens.
    pending = await service.create_deep_link(user)
    pending_token = parse_qs(urlparse(pending["deepLink"]).query)["start"][0]
    unlinked = await service.unlink(user)
    assert unlinked == {"linked": False, "deleted": True}
    assert await SecurityStore(db).get_telegram_link(first_id) is None
    assert await service.redeem_start(
        operator_id=first_id,
        bot_username="@casetestbot",
        token=pending_token,
        telegram_user_id=user_id,
        telegram_username=username,
    ) == "INVALID"
