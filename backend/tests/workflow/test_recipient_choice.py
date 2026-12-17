"""Gate 2 recipient choice: the AI suggestion, the reviewer's pick, and the
audit-facing destination mode. Pure planning tests, no database."""

from __future__ import annotations

import json

import pytest

from src.workflow.instance_service import InstanceService
from src.workflow.outbound import (
    DeliveryError,
    resolve_plan,
    telegram_whitelist_recipient,
)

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


def test_telegram_ai_text_without_chat_id_uses_one_whitelisted_recipient() -> None:
    plan = resolve_plan(
        telegram_step(),
        case_input={},
        ai_text=json.dumps({"text": "Report attached."}),
        authorised_telegram=("-100123456",),
    )

    assert plan.channel == "TELEGRAM"
    assert plan.recipient == "-100123456"
    assert plan.body == "Report attached."
    assert plan.destination_mode == "WHITELIST"
    assert plan.recipient_source == "WHITELIST"


def test_telegram_whitelisted_username_is_kept_as_a_username() -> None:
    plan = resolve_plan(
        telegram_step(),
        case_input={},
        ai_text=json.dumps({"text": "Ready"}),
        authorised_telegram=("approved_contact",),
    )

    assert plan.recipient == "@approved_contact"
    assert plan.recipient_source == "WHITELIST"
    assert plan.destination_type == "USERNAME"


def test_telegram_username_whitelist_does_not_fall_back_to_ai_chat_id() -> None:
    plan = resolve_plan(
        telegram_step(),
        case_input={},
        ai_text=json.dumps({"chat_id": "-100123456", "text": "Ready"}),
        authorised_telegram=("approved_contact",),
    )

    assert plan.recipient == "@approved_contact"
    assert plan.recipient_source == "WHITELIST"
    assert plan.destination_type == "USERNAME"


def test_telegram_single_numeric_entry_wins_over_a_username_entry() -> None:
    plan = resolve_plan(
        telegram_step(),
        case_input={},
        ai_text=json.dumps({"text": "Ready"}),
        authorised_telegram=("approved_contact", "-100123456"),
    )

    assert plan.recipient == "-100123456"
    assert plan.recipient_source == "WHITELIST"
    assert plan.destination_type == "NUMERIC"


def test_telegram_reviewer_can_explicitly_select_a_whitelisted_username() -> None:
    plan = resolve_plan(
        telegram_step(),
        case_input={},
        ai_text=json.dumps({"text": "Ready"}),
        authorised_telegram=("approved_contact", "-100123456"),
        recipient_choice="approved_contact",
    )

    assert plan.recipient == "@approved_contact"
    assert plan.recipient_source == "REVIEWER"
    assert plan.destination_type == "USERNAME"
    assert plan.destination_mode == "MANUAL"


def test_telegram_mixed_whitelist_entries_do_not_blame_the_username() -> None:
    with pytest.raises(DeliveryError) as raised:
        resolve_plan(
            telegram_step(),
            case_input={},
            ai_text=json.dumps({"text": "Ready"}),
            authorised_telegram=(
                "approved_contact",
                "-100123456",
                "-100999999",
            ),
        )

    assert raised.value.code == "TELEGRAM_RECIPIENT_MISSING"


def test_telegram_configured_username_is_a_username_destination() -> None:
    plan = resolve_plan(
        telegram_step(telegramChatId="@approved_contact"),
        case_input={},
        ai_text=json.dumps({"text": "Ready"}),
    )

    assert plan.recipient == "@approved_contact"
    assert plan.destination_type == "USERNAME"


def test_telegram_reviewer_username_pick_preserves_username() -> None:
    plan = resolve_plan(
        telegram_step(),
        case_input={},
        ai_text=json.dumps({"text": "Ready"}),
        recipient_choice="approved_contact",
    )

    assert plan.recipient == "@approved_contact"
    assert plan.recipient_source == "REVIEWER"
    assert plan.destination_type == "USERNAME"


def test_telegram_invalid_destination_is_rejected() -> None:
    with pytest.raises(DeliveryError) as raised:
        resolve_plan(
            telegram_step(telegramChatId="not a valid destination"),
            case_input={},
            ai_text=json.dumps({"text": "Ready"}),
        )

    assert raised.value.code == "TELEGRAM_DESTINATION_INVALID"


def test_telegram_reviewer_numeric_pick_overrides_a_username_configuration() -> None:
    plan = resolve_plan(
        telegram_step(telegramChatId="@approved_contact"),
        case_input={},
        ai_text=json.dumps({"text": "Ready"}),
        recipient_choice="-100123456",
    )

    assert plan.recipient == "-100123456"
    assert plan.recipient_source == "REVIEWER"
    assert plan.destination_mode == "MANUAL"


def test_telegram_invalid_ai_chat_id_cannot_override_whitelisted_recipient() -> None:
    plan = resolve_plan(
        telegram_step(),
        case_input={},
        ai_text=json.dumps({"chat_id": "-999999", "text": "Caption"}),
        authorised_telegram=("-100123456",),
    )

    assert plan.recipient == "-100123456"
    assert plan.body == "Caption"
    assert plan.recipient_source == "WHITELIST"


def test_telegram_configured_chat_id_cannot_be_overridden_by_ai() -> None:
    plan = resolve_plan(
        telegram_step(telegramChatId="-100555"),
        case_input={},
        ai_text=json.dumps({"chat_id": "-999999", "text": "Caption"}),
        authorised_telegram=("-100123456",),
    )

    assert plan.recipient == "-100555"
    assert plan.recipient_source == "CONFIG"
    assert plan.destination_mode == "MANUAL"


def test_telegram_whitelist_identifier_formats_numeric_and_username() -> None:
    assert telegram_whitelist_recipient("tg:-100123456") == "-100123456"
    assert telegram_whitelist_recipient("-100123456") == "-100123456"
    assert telegram_whitelist_recipient("approved_contact") == "@approved_contact"
    assert telegram_whitelist_recipient("tg:@approved_contact") == "@approved_contact"
    assert telegram_whitelist_recipient("not a valid name") == ""
    assert telegram_whitelist_recipient("@") == ""


def test_telegram_missing_recipient_mapping_is_a_clear_error() -> None:
    with pytest.raises(DeliveryError) as raised:
        resolve_plan(
            telegram_step(),
            case_input={},
            ai_text=json.dumps({"text": "Report attached."}),
        )

    assert raised.value.code == "TELEGRAM_RECIPIENT_MISSING"
    assert "whitelist" in raised.value.message


def test_multiple_telegram_whitelist_entries_are_not_guessed() -> None:
    with pytest.raises(DeliveryError) as raised:
        resolve_plan(
            telegram_step(),
            case_input={},
            ai_text=json.dumps({"text": "Report attached."}),
            authorised_telegram=("-100123456", "-100999999"),
        )

    assert raised.value.code == "TELEGRAM_RECIPIENT_MISSING"


def test_multiple_telegram_whitelist_entries_do_not_use_ai_chat_id() -> None:
    with pytest.raises(DeliveryError) as raised:
        resolve_plan(
            telegram_step(),
            case_input={},
            ai_text=json.dumps({"chat_id": "-100123456", "text": "Report attached."}),
            authorised_telegram=("-100123456", "-100999999"),
        )

    assert raised.value.code == "TELEGRAM_RECIPIENT_MISSING"


def test_preview_keeps_a_whitelisted_username_as_a_username() -> None:
    instance = {
        "instanceId": "i-2",
        "input": {},
        "steps": [telegram_step()],
    }
    runs = [
        {
            "stepType": "llm_agent",
            "status": "COMPLETED",
            "result": {"text": json.dumps({"text": "Ready"})},
        }
    ]

    preview = InstanceService._delivery_preview(
        instance, runs, authorised_telegram=("approved_contact",)
    )

    assert preview[0]["resolved"] is True
    assert preview[0]["recipient"] == "@approved_contact"
    assert preview[0]["destinationType"] == "USERNAME"


def test_preview_uses_a_whitelisted_telegram_recipient() -> None:
    instance = {
        "instanceId": "i-2",
        "input": {},
        "steps": [telegram_step()],
    }
    runs = [
        {
            "stepType": "llm_agent",
            "status": "COMPLETED",
            "result": {"text": json.dumps({"text": "Ready"})},
        }
    ]

    preview = InstanceService._delivery_preview(
        instance, runs, authorised_telegram=("-100123456",)
    )

    assert preview[0]["resolved"] is True
    assert preview[0]["recipient"] == "-100123456"
    assert preview[0]["recipientSource"] == "WHITELIST"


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
