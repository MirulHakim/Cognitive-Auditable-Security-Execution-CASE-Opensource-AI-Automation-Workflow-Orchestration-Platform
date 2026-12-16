"""Gate 2 recipient choice: the AI suggestion, the reviewer's pick, and the
audit-facing destination mode. Pure planning tests, no database."""

from __future__ import annotations

import json

import pytest

from src.workflow.instance_service import InstanceService
from src.workflow.outbound import DeliveryError, resolve_plan

AI_GMAIL = json.dumps(
    {"to": "ai.pick@example.com", "subject": "Refund", "body": "Your refund is done."}
)


def gmail_step(**config: object) -> dict:
    return {
        "id": "send-1",
        "type": "gmail",
        "config": {
            "recipientMode": "ai",
            "emailRecipient": "",
            "subject": "",
            "body": "",
            "attachments": [],
            "attachGenerated": False,
            **config,
        },
    }


def telegram_step(**config: object) -> dict:
    return {
        "id": "send-2",
        "type": "telegram",
        "config": {
            "recipientMode": "ai",
            "telegramChatId": "",
            "telegramMessage": "",
            "attachments": [],
            "attachGenerated": False,
            **config,
        },
    }


def test_ai_suggestion_is_recorded_as_ai_decided() -> None:
    plan = resolve_plan(gmail_step(), case_input={}, ai_text=AI_GMAIL)

    assert plan.channel == "GMAIL"
    assert plan.recipient == "ai.pick@example.com"
    assert plan.destination_mode == "AI_DECIDED"
    assert plan.recipient_changed_by_human is False


def test_reviewer_choice_overrides_the_ai_and_is_manual() -> None:
    plan = resolve_plan(
        gmail_step(),
        case_input={},
        ai_text=AI_GMAIL,
        recipient_choice="finance@example.com",
    )

    assert plan.recipient == "finance@example.com"
    assert plan.destination_mode == "MANUAL"
    assert plan.recipient_changed_by_human is True


def test_confirming_the_ai_address_is_manual_but_not_a_change() -> None:
    plan = resolve_plan(
        gmail_step(),
        case_input={},
        ai_text=AI_GMAIL,
        recipient_choice="AI.PICK@Example.com",
    )

    assert plan.recipient == "AI.PICK@Example.com"
    assert plan.destination_mode == "MANUAL"
    assert plan.recipient_changed_by_human is False


def test_reviewer_fills_in_when_the_ai_named_nobody() -> None:
    plan = resolve_plan(
        gmail_step(),
        case_input={},
        ai_text="No JSON in this answer.",
        recipient_choice="ops@example.com",
    )

    assert plan.recipient == "ops@example.com"
    assert plan.destination_mode == "MANUAL"
    assert plan.recipient_changed_by_human is True


def test_ai_without_a_recipient_still_fails_without_a_choice() -> None:
    with pytest.raises(DeliveryError) as raised:
        resolve_plan(gmail_step(), case_input={}, ai_text="No JSON in this answer.")

    assert raised.value.code == "AI_RECIPIENT_MISSING"


def test_telegram_choice_keeps_the_configured_channel() -> None:
    plan = resolve_plan(
        telegram_step(),
        case_input={},
        ai_text=json.dumps({"chat_id": "-100999", "text": "Ready"}),
        recipient_choice="-100123",
    )

    assert plan.channel == "TELEGRAM"
    assert plan.provider == "telegram"
    assert plan.recipient == "-100123"
    assert plan.destination_mode == "MANUAL"
    assert plan.recipient_changed_by_human is True


def test_telegram_chat_id_with_the_tg_prefix_is_cleaned() -> None:
    """The AI can copy the standardisation form "tg:<id>"; the send needs the id."""
    plan = resolve_plan(
        telegram_step(),
        case_input={},
        ai_text=json.dumps({"chat_id": "tg:1103193915", "text": "Ready"}),
    )

    assert plan.recipient == "1103193915"


def test_telegram_reviewer_pick_with_the_tg_prefix_is_cleaned() -> None:
    plan = resolve_plan(
        telegram_step(),
        case_input={},
        ai_text=json.dumps({"chat_id": "tg:1103193915", "text": "Ready"}),
        recipient_choice="tg:1103193915",
    )

    assert plan.recipient == "1103193915"
    assert plan.recipient_changed_by_human is False


def test_preview_names_each_step_and_its_suggestion() -> None:
    instance = {
        "instanceId": "i-1",
        "input": {},
        "steps": [
            {"id": "ai-1", "type": "llm_agent", "config": {}},
            gmail_step(),
        ],
    }
    runs = [
        {"stepType": "llm_agent", "status": "COMPLETED", "result": {"text": AI_GMAIL}},
    ]

    preview = InstanceService._delivery_preview(instance, runs)

    assert preview[0]["stepId"] == "send-1"
    assert preview[0]["channel"] == "GMAIL"
    assert preview[0]["suggestedRecipient"] == "ai.pick@example.com"
    assert preview[0]["recipient"] == "ai.pick@example.com"


def test_preview_still_names_an_unresolved_step() -> None:
    instance = {
        "instanceId": "i-1",
        "input": {},
        "steps": [gmail_step()],
    }

    preview = InstanceService._delivery_preview(instance, [])

    assert preview[0]["stepId"] == "send-1"
    assert preview[0]["resolved"] is False
    assert preview[0]["error"]
