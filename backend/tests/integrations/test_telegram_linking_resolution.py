"""Linked private Telegram destinations resolve to verified numeric chat ids."""

from __future__ import annotations

import json

import pytest

from src.integrations import DeliveryError, DeliveryService
from src.workflow.outbound import build_delivery_snapshot, deliver_terminal, resolve_plan

pytestmark = pytest.mark.anyio


class _Vault:
    configured = True

    async def decrypt_secret(self, operator_id: str, provider: str) -> str:
        return "123456:abcdefghij"

    async def credential_label(self, operator_id: str, provider: str) -> str | None:
        return "@CaseTestBot"


class _Links:
    def __init__(self, row: dict | None) -> None:
        self.row = row

    async def find_telegram_link_by_username(self, bot_username: str, username: str):
        if self.row is None:
            return None
        if bot_username.lstrip("@").lower() != "casetestbot":
            return None
        if username.lstrip("@").lower() == self.row["telegram_username"]:
            return self.row
        return None


class _Response:
    def __init__(self, status: int, payload: dict) -> None:
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


class _Http:
    reply: dict = {}
    status = 200

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get(self, url: str, **kwargs):
        return _Response(self.status, self.reply)


async def test_linked_private_username_resolves_to_numeric_chat_id(monkeypatch):
    _Http.status = 200
    _Http.reply = {"ok": True, "result": {"id": 777001, "type": "private", "username": "Samorynn"}}
    monkeypatch.setattr("httpx.AsyncClient", _Http)
    service = DeliveryService(
        _Vault(),
        telegram_links=_Links(
            {
                "telegram_user_id": 777001,
                "telegram_username": "samorynn",
                "bot_username": "casetestbot",
            }
        ),
    )

    resolved = await service.validate_telegram_destination(
        operator_id="op-1", destination="@Samorynn", destination_type="USERNAME"
    )

    assert resolved == {"id": "777001", "type": "private", "username": "@samorynn"}


async def test_unlinked_private_username_asks_recipient_to_connect(monkeypatch):
    _Http.status = 200
    _Http.reply = {"ok": True, "result": {"id": 777001, "type": "private", "username": "Samorynn"}}
    monkeypatch.setattr("httpx.AsyncClient", _Http)
    service = DeliveryService(_Vault(), telegram_links=_Links(None))

    with pytest.raises(DeliveryError) as refused:
        await service.validate_telegram_destination(
            operator_id="op-1", destination="@Samorynn", destination_type="USERNAME"
        )

    assert refused.value.code == "TELEGRAM_USERNAME_PRIVATE"
    assert "connect to the CASE bot" in refused.value.message
    assert "numeric chat ID" in refused.value.message


async def test_missing_username_after_linking_blocks(monkeypatch):
    _Http.status = 200
    _Http.reply = {"ok": True, "result": {"id": 777001, "type": "private"}}
    monkeypatch.setattr("httpx.AsyncClient", _Http)
    service = DeliveryService(
        _Vault(),
        telegram_links=_Links(
            {
                "telegram_user_id": 777001,
                "telegram_username": "samorynn",
                "bot_username": "casetestbot",
            }
        ),
    )

    with pytest.raises(DeliveryError) as refused:
        await service.validate_telegram_destination(
            operator_id="op-1", destination="@Samorynn", destination_type="USERNAME"
        )

    assert refused.value.code == "TELEGRAM_USERNAME_CHANGED"


async def test_changed_username_after_linking_blocks(monkeypatch):
    _Http.status = 200
    _Http.reply = {"ok": True, "result": {"id": 777001, "type": "private", "username": "NewName"}}
    monkeypatch.setattr("httpx.AsyncClient", _Http)
    service = DeliveryService(
        _Vault(),
        telegram_links=_Links(
            {
                "telegram_user_id": 777001,
                "telegram_username": "samorynn",
                "bot_username": "casetestbot",
            }
        ),
    )

    with pytest.raises(DeliveryError) as refused:
        await service.validate_telegram_destination(
            operator_id="op-1", destination="@Samorynn", destination_type="USERNAME"
        )

    assert refused.value.code == "TELEGRAM_USERNAME_CHANGED"


class _Delivery:
    configured = True

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.validations: list[str] = []

    async def validate_telegram_destination(self, *, operator_id, destination, destination_type):
        self.validations.append(destination)
        return {"id": "777001", "type": "private", "username": "@samorynn"}

    async def deliver(self, **kwargs):
        self.calls.append(kwargs)


async def test_linked_private_approval_binds_numeric_identity_and_sends_to_it():
    step = {
        "id": "send-1",
        "type": "telegram",
        "config": {
            "recipientMode": "manual",
            "telegramChatId": "@Samorynn",
            "telegramMessage": "Approved report",
            "attachments": [],
            "attachGenerated": False,
        },
    }
    plan = resolve_plan(step, case_input={}, ai_text="", prior_events=[])
    snapshot = build_delivery_snapshot(
        plan,
        instance_id="exec-linked",
        step_id="send-1",
        resolved_destination={"id": "777001", "type": "private", "username": "@samorynn"},
    )
    delivery = _Delivery()

    async def authorise(operator_id, channel, recipient):
        return operator_id == "u-reviewer" and recipient == "@Samorynn"

    result = await deliver_terminal(
        step,
        state={"instanceId": "exec-linked", "operatorId": "op-1", "input": {}, "events": []},
        delivery=delivery,
        approved_snapshot=snapshot,
        approved_by="u-reviewer",
        authorise_recipient=authorise,
    )

    assert delivery.validations == ["@Samorynn"]
    assert delivery.calls[0]["recipient"] == "777001"
    assert result["delivered"] is True
    assert result["integrityVerified"] is True

    # A different linked numeric id after approval fails integrity.
    class _ChangedDelivery(_Delivery):
        async def validate_telegram_destination(self, *, operator_id, destination, destination_type):
            return {"id": "888002", "type": "private", "username": "@samorynn"}

    delivery2 = _ChangedDelivery()
    with pytest.raises(DeliveryError) as refused:
        await deliver_terminal(
            step,
            state={"instanceId": "exec-linked", "operatorId": "op-1", "input": {}, "events": []},
            delivery=delivery2,
            approved_snapshot=snapshot,
            approved_by="u-reviewer",
            authorise_recipient=authorise,
        )
    assert refused.value.code == "DELIVERY_RECIPIENT_CHANGED"
    assert delivery2.calls == []
