"""Focused tests for the immutable Telegram approval snapshot boundary."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from src.integrations import DeliveryError
from src.workflow.outbound import (
    build_delivery_snapshot,
    deliver_terminal,
    resolve_plan,
)

pytestmark = pytest.mark.anyio


class _Delivery:
    configured = True

    def __init__(
        self,
        error: DeliveryError | None = None,
        *,
        resolved: dict[str, Any] | None = None,
        resolve_error: DeliveryError | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error = error
        self.resolved = resolved
        self.resolve_error = resolve_error
        self.inspect_calls: list[dict[str, Any]] = []

    async def validate_telegram_destination(
        self, *, operator_id: str, destination: str, destination_type: str
    ) -> dict[str, Any]:
        self.inspect_calls.append(
            {
                "operator_id": operator_id,
                "destination": destination,
                "destination_type": destination_type,
            }
        )
        if self.resolve_error is not None:
            raise self.resolve_error
        return self.resolved or {
            "id": "-100999000111",
            "type": "channel",
            "username": destination,
        }

    async def deliver(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error


class _Authorizer:
    def __init__(self, allowed: bool = True) -> None:
        self.allowed = allowed
        self.calls: list[tuple[str, str, str]] = []

    async def __call__(self, operator_id: str, channel: str, recipient: str) -> bool:
        self.calls.append((operator_id, channel, recipient))
        return self.allowed


@pytest.fixture
def telegram_case(monkeypatch, tmp_path):
    report = tmp_path / "case-report.pdf"
    report.write_bytes(b"%PDF-1.4 approved report")
    monkeypatch.setattr("src.workflow.outbound.resolve_document", lambda recorded: report)

    step = {
        "id": "send-1",
        "type": "telegram",
        "config": {
            "recipientMode": "manual",
            "telegramChatId": "{{chat}}",
            "telegramMessage": "Hello {{name}}",
            "attachments": [],
            "attachGenerated": True,
        },
    }
    state = {
        "instanceId": "exec-approval-1",
        "operatorId": "u-operator",
        "input": {"chat": "-100777123456", "name": "A. Rahman"},
        "events": [
            {
                "stepId": "doc-1",
                "stepType": "document",
                "status": "COMPLETED",
                "result": {"file": "opaque-document-path"},
            }
        ],
    }

    def plan():
        return resolve_plan(
            step,
            case_input=state["input"],
            ai_text="",
            prior_events=state["events"],
        )

    snapshot = build_delivery_snapshot(
        plan(), instance_id=state["instanceId"], step_id=step["id"]
    )
    return {
        "step": step,
        "state": state,
        "plan": plan,
        "snapshot": snapshot,
        "report": report,
    }


async def _send(case: dict[str, Any], *, snapshot=None, authorizer=None, delivery=None):
    return await deliver_terminal(
        case["step"],
        state=case["state"],
        delivery=delivery or _Delivery(),
        approved_snapshot=case["snapshot"] if snapshot is None else snapshot,
        approved_by="u-reviewer",
        authorise_recipient=authorizer or _Authorizer(),
    )


async def test_awaiting_approval_sends_nothing_and_missing_approval_blocks(
    telegram_case,
) -> None:
    delivery = _Delivery()
    with pytest.raises(DeliveryError) as missing:
        await deliver_terminal(
            telegram_case["step"],
            state=telegram_case["state"],
            delivery=delivery,
        )
    assert missing.value.code == "DELIVERY_APPROVAL_MISSING"
    assert delivery.calls == []

    rejected_snapshot = {**telegram_case["snapshot"], "approved": False}
    with pytest.raises(DeliveryError) as not_approved:
        await _send(telegram_case, snapshot=rejected_snapshot, delivery=delivery)
    assert not_approved.value.code == "DELIVERY_APPROVAL_MISSING"
    assert delivery.calls == []

    unresolved = {**telegram_case["snapshot"], "resolved": False}
    with pytest.raises(DeliveryError) as unresolved_error:
        await _send(telegram_case, snapshot=unresolved, delivery=delivery)
    assert unresolved_error.value.code == "DELIVERY_APPROVAL_MISSING"
    assert delivery.calls == []


async def test_approved_unchanged_delivery_runs_integrity_then_sends(telegram_case) -> None:
    delivery = _Delivery()
    authorizer = _Authorizer(True)
    result = await _send(
        telegram_case, authorizer=authorizer, delivery=delivery
    )

    assert authorizer.calls == [("u-reviewer", "TELEGRAM", "-100777123456")]
    assert len(delivery.calls) == 1
    call = delivery.calls[0]
    assert call["provider"] == "telegram"
    assert call["recipient"] == "-100777123456"
    assert call["body"] == "Hello A. Rahman"
    assert call["attachments"][0][0] == "case-report.pdf"
    assert call["attachments"][0][2] == b"%PDF-1.4 approved report"
    assert result["delivered"] is True
    assert result["integrityVerified"] is True
    assert result["snapshotHash"] == telegram_case["snapshot"]["snapshotHash"]


async def test_recipient_modified_after_approval_blocks(telegram_case) -> None:
    telegram_case["state"]["input"]["chat"] = "-100999999999"
    delivery = _Delivery()
    with pytest.raises(DeliveryError) as error:
        await _send(telegram_case, delivery=delivery)
    assert error.value.code == "DELIVERY_RECIPIENT_CHANGED"
    assert getattr(error.value, "integrity_verified", None) is False
    assert delivery.calls == []


async def test_tampered_snapshot_field_blocks_even_with_old_snapshot_hash(
    telegram_case,
) -> None:
    tampered = {**telegram_case["snapshot"], "recipientHash": "0" * 64}
    delivery = _Delivery()
    with pytest.raises(DeliveryError) as error:
        await _send(telegram_case, snapshot=tampered, delivery=delivery)
    assert error.value.code == "DELIVERY_RECIPIENT_CHANGED"
    assert delivery.calls == []


async def test_missing_snapshot_hash_blocks(telegram_case) -> None:
    tampered = {**telegram_case["snapshot"], "snapshotHash": ""}
    delivery = _Delivery()
    with pytest.raises(DeliveryError) as error:
        await _send(telegram_case, snapshot=tampered, delivery=delivery)
    assert error.value.code == "DELIVERY_APPROVAL_MISSING"
    assert delivery.calls == []


async def test_snapshot_for_another_run_blocks(telegram_case) -> None:
    tampered = {**telegram_case["snapshot"], "instanceId": "other-run"}
    delivery = _Delivery()
    with pytest.raises(DeliveryError) as error:
        await _send(telegram_case, snapshot=tampered, delivery=delivery)
    assert error.value.code == "DELIVERY_PAYLOAD_CHANGED"
    assert delivery.calls == []


async def test_message_modified_after_approval_blocks(telegram_case) -> None:
    telegram_case["state"]["input"]["name"] = "Someone Else"
    delivery = _Delivery()
    with pytest.raises(DeliveryError) as error:
        await _send(telegram_case, delivery=delivery)
    assert error.value.code == "DELIVERY_MESSAGE_CHANGED"
    assert delivery.calls == []


async def test_document_modified_after_approval_blocks(telegram_case) -> None:
    telegram_case["report"].write_bytes(b"%PDF-1.4 tampered report")
    delivery = _Delivery()
    with pytest.raises(DeliveryError) as error:
        await _send(telegram_case, delivery=delivery)
    assert error.value.code == "DELIVERY_DOCUMENT_CHANGED"
    assert delivery.calls == []


async def test_recipient_removed_from_whitelist_after_approval_blocks(
    telegram_case,
) -> None:
    delivery = _Delivery()
    authorizer = _Authorizer(False)
    with pytest.raises(DeliveryError) as error:
        await _send(telegram_case, authorizer=authorizer, delivery=delivery)
    assert error.value.code == "DELIVERY_RECIPIENT_NOT_AUTHORISED"
    assert authorizer.calls == [("u-reviewer", "TELEGRAM", "-100777123456")]
    assert delivery.calls == []


async def test_telegram_api_failure_is_reported_after_integrity_check(
    telegram_case,
) -> None:
    delivery = _Delivery(
        DeliveryError(
            "TELEGRAM_DELIVERY_FAILED",
            "Telegram did not accept the message.",
            retryable=False,
        )
    )
    with pytest.raises(DeliveryError) as error:
        await _send(telegram_case, delivery=delivery)
    assert error.value.code == "TELEGRAM_DELIVERY_FAILED"
    assert getattr(error.value, "integrity_verified", None) is True
    assert len(delivery.calls) == 1


def _username_case(
    username: str = "public_channel",
    resolved: dict[str, Any] | None = None,
):
    step = {
        "id": "send-1",
        "type": "telegram",
        "config": {
            "recipientMode": "manual",
            "telegramChatId": "{{chat}}",
            "telegramMessage": "Caption",
            "attachments": [],
            "attachGenerated": False,
        },
    }
    state = {
        "instanceId": "exec-username-1",
        "operatorId": "u-operator",
        "input": {"chat": f"@{username}"},
        "events": [],
    }
    plan = resolve_plan(
        step,
        case_input=state["input"],
        ai_text="",
        prior_events=state["events"],
    )
    resolved = resolved or {
        "id": "-100987654321",
        "type": "channel",
        "username": f"@{username}",
    }
    snapshot = build_delivery_snapshot(
        plan,
        instance_id=state["instanceId"],
        step_id=step["id"],
        resolved_destination=resolved,
    )
    return {"step": step, "state": state, "snapshot": snapshot, "resolved": resolved}


async def test_username_destination_sends_with_at_username_and_resolved_identity() -> None:
    case = _username_case()
    delivery = _Delivery(resolved=case["resolved"])
    authorizer = _Authorizer(True)
    result = await deliver_terminal(
        case["step"],
        state=case["state"],
        delivery=delivery,
        approved_snapshot=case["snapshot"],
        approved_by="u-reviewer",
        authorise_recipient=authorizer,
    )

    assert authorizer.calls == [("u-reviewer", "TELEGRAM", "@public_channel")]
    assert delivery.inspect_calls == [
        {
            "operator_id": "u-operator",
            "destination": "@public_channel",
            "destination_type": "USERNAME",
        }
    ]
    assert len(delivery.calls) == 1
    assert delivery.calls[0]["recipient"] == "@public_channel"
    assert result["delivered"] is True
    assert result["integrityVerified"] is True


async def test_public_group_username_sends_as_at_username() -> None:
    resolved = {
        "id": "-100111222333",
        "type": "supergroup",
        "username": "@public_group",
    }
    case = _username_case("public_group", resolved)
    delivery = _Delivery(resolved=case["resolved"])
    authorizer = _Authorizer(True)
    result = await deliver_terminal(
        case["step"],
        state=case["state"],
        delivery=delivery,
        approved_snapshot=case["snapshot"],
        approved_by="u-reviewer",
        authorise_recipient=authorizer,
    )

    assert delivery.calls[0]["recipient"] == "@public_group"
    assert result["delivered"] is True
    assert result["destinationType"] == "USERNAME"


async def test_username_changed_after_approval_blocks() -> None:
    case = _username_case()
    case["state"]["input"]["chat"] = "@other_channel"
    delivery = _Delivery(resolved=case["resolved"])
    with pytest.raises(DeliveryError) as error:
        await deliver_terminal(
            case["step"],
            state=case["state"],
            delivery=delivery,
            approved_snapshot=case["snapshot"],
            approved_by="u-reviewer",
            authorise_recipient=_Authorizer(True),
        )
    assert error.value.code == "DELIVERY_RECIPIENT_CHANGED"
    assert delivery.calls == []
    assert delivery.inspect_calls == []


async def test_resolved_username_identity_changed_after_approval_blocks() -> None:
    case = _username_case()
    delivery = _Delivery(
        resolved={
            "id": "-100111111111",
            "type": "channel",
            "username": "@public_channel",
        }
    )
    with pytest.raises(DeliveryError) as error:
        await deliver_terminal(
            case["step"],
            state=case["state"],
            delivery=delivery,
            approved_snapshot=case["snapshot"],
            approved_by="u-reviewer",
            authorise_recipient=_Authorizer(True),
        )
    assert error.value.code == "DELIVERY_RECIPIENT_CHANGED"
    assert delivery.calls == []


async def test_removed_username_whitelist_entry_blocks() -> None:
    case = _username_case()
    delivery = _Delivery(resolved=case["resolved"])
    authorizer = _Authorizer(False)
    with pytest.raises(DeliveryError) as error:
        await deliver_terminal(
            case["step"],
            state=case["state"],
            delivery=delivery,
            approved_snapshot=case["snapshot"],
            approved_by="u-reviewer",
            authorise_recipient=authorizer,
        )
    assert error.value.code == "DELIVERY_RECIPIENT_NOT_AUTHORISED"
    assert delivery.calls == []
    assert delivery.inspect_calls == []


async def test_username_inaccessible_after_approval_blocks() -> None:
    case = _username_case()
    delivery = _Delivery(
        resolve_error=DeliveryError(
            "TELEGRAM_USERNAME_INACCESSIBLE",
            "The bot cannot access this Telegram username.",
        )
    )
    with pytest.raises(DeliveryError) as error:
        await deliver_terminal(
            case["step"],
            state=case["state"],
            delivery=delivery,
            approved_snapshot=case["snapshot"],
            approved_by="u-reviewer",
            authorise_recipient=_Authorizer(True),
        )
    assert error.value.code == "TELEGRAM_USERNAME_INACCESSIBLE"
    assert delivery.calls == []
