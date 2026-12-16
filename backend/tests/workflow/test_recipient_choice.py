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


def test_manual_gmail_accepts_a_list_and_drops_duplicates() -> None:
    plan = resolve_plan(
        gmail_step(
            recipientMode="manual",
            emailRecipient=[
                "finance@example.com",
                "Finance@Example.com",
                "ops@example.com",
            ],
        ),
        case_input={},
        ai_text="",
    )

    assert plan.recipient == "finance@example.com"
    assert plan.recipients == ("finance@example.com", "ops@example.com")
    assert plan.destination_mode == "MANUAL"


def test_manual_gmail_rejects_an_invalid_address_in_the_list() -> None:
    with pytest.raises(DeliveryError) as raised:
        resolve_plan(
            gmail_step(
                recipientMode="manual",
                emailRecipient=["finance@example.com", "not-an-email"],
            ),
            case_input={},
            ai_text="",
        )

    assert raised.value.code == "RECIPIENT_INVALID"
    assert "not-an-email" not in raised.value.message


def test_ai_structured_recipients_keep_labels_and_rationale() -> None:
    payload = {
        "to": ["ignored@example.com"],
        "recipients": [
            {"address": "a@example.com", "label": "Alice", "rationale": "owns the case"},
            {"address": "b@example.com", "label": "Bob"},
            {"address": "A@Example.com"},
        ],
        "subject": "Decision",
        "body": "Done",
        "rationale": "Both parties must be told.",
    }
    plan = resolve_plan(
        gmail_step(), case_input={}, ai_text=json.dumps(payload)
    )

    assert plan.recipients == ("a@example.com", "b@example.com")
    assert plan.rationale == "Both parties must be told."
    assert plan.targets[0].label == "Alice"
    assert plan.targets[0].rationale == "owns the case"
    assert plan.destination_mode == "AI_DECIDED"


def test_telegram_ai_detects_multiple_ids_and_handles() -> None:
    payload = {
        "chat_id": ["tg:1103193915", "@ops_team", "-100123"],
        "text": "Ready",
    }
    plan = resolve_plan(
        telegram_step(), case_input={}, ai_text=json.dumps(payload)
    )

    assert plan.recipients == ("1103193915", "ops_team", "-100123")
    assert len(plan.targets) == 3


def test_reviewer_can_approve_a_different_recipient_list() -> None:
    plan = resolve_plan(
        gmail_step(),
        case_input={},
        ai_text=AI_GMAIL,
        recipient_choice=["finance@example.com", "ops@example.com"],
    )

    assert plan.recipients == ("finance@example.com", "ops@example.com")
    assert plan.destination_mode == "MANUAL"
    assert plan.recipient_changed_by_human is True


def test_preview_lists_every_detected_recipient_with_count() -> None:
    ai = json.dumps(
        {
            "recipients": [
                {"address": "a@example.com", "label": "Alice"},
                {"address": "b@example.com", "label": "Bob"},
            ],
            "subject": "Decision",
            "body": "Done",
            "rationale": "Two recipients.",
        }
    )
    instance = {
        "instanceId": "i-1",
        "input": {},
        "steps": [
            {"id": "ai-1", "type": "llm_agent", "config": {}},
            gmail_step(),
        ],
    }
    runs = [
        {"stepType": "llm_agent", "status": "COMPLETED", "result": {"text": ai}},
    ]

    preview = InstanceService._delivery_preview(instance, runs)

    assert preview[0]["recipientCount"] == 2
    assert [item["recipient"] for item in preview[0]["recipients"]] == [
        "a@example.com",
        "b@example.com",
    ]
    assert preview[0]["recipients"][0]["label"] == "Alice"
    assert preview[0]["rationale"] == "Two recipients."


def test_manual_telegram_validation_accepts_lists_and_flags_bad_entries() -> None:
    from src.workflow.rules import validate_business_rules

    good = validate_business_rules(
        "Notify team",
        [
            {
                "id": "send-1",
                "name": "Notify",
                "type": "telegram",
                "config": {
                    "recipientMode": "manual",
                    "telegramChatId": ["-100123", "@ops_team", "tg:1103193915"],
                    "telegramMessage": "Done",
                },
            }
        ],
    )
    assert not [i for i in good if i["rule"].startswith("telegram-recipient")]

    bad = validate_business_rules(
        "Notify team",
        [
            {
                "id": "send-1",
                "name": "Notify",
                "type": "telegram",
                "config": {
                    "recipientMode": "manual",
                    "telegramChatId": ["-100123", "not a chat"],
                    "telegramMessage": "Done",
                },
            }
        ],
    )
    assert any(i["rule"] == "telegram-recipient-invalid" for i in bad)


def test_multi_target_delivery_sends_once_per_target_and_partial_failure_has_safe_details() -> None:
    import asyncio

    from src.integrations import DeliveryError
    from src.workflow.outbound import deliver_terminal

    class FakeDelivery:
        configured = True

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def deliver(self, **kwargs: object) -> None:
            recipient = str(kwargs["recipient"])
            self.calls.append(recipient)
            if recipient == "fail@example.com":
                raise DeliveryError("GMAIL_DELIVERY_FAILED", "Provider failed.")

    step = gmail_step(
        recipientMode="manual",
        emailRecipient=["ok@example.com", "fail@example.com"],
        subject="Hi",
        body="Body",
    )
    service = FakeDelivery()
    with pytest.raises(DeliveryError) as raised:
        asyncio.run(
            deliver_terminal(
                step,
                state={"instanceId": "i-1", "operatorId": "op", "events": []},
                delivery=service,  # type: ignore[arg-type]
            )
        )

    assert service.calls == ["ok@example.com", "fail@example.com"]
    assert raised.value.code == "DELIVERY_PARTIAL_FAILED"
    details = raised.value.details or {}
    assert details["recipientCount"] == 2
    assert details["deliveredCount"] == 1
    assert details["failedCount"] == 1
    assert [item["status"] for item in details["targets"]] == ["DELIVERED", "FAILED"]
    assert "ok@example.com" not in str(details)
    assert "fail@example.com" not in str(details)
