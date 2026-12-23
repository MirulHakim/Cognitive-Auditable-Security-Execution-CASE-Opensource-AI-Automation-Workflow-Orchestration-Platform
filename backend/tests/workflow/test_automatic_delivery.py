"""Automatic-send handoff helpers (AI prompt contract and document analysis)."""

from __future__ import annotations

from typing import Any

from src.workflow.steps import _analysis_text, _automatic_delivery_contract


def _state(*, ai_mode: bool = True, terminal: str = "gmail", after: list[dict[str, Any]] | None = None):
    return {
        "cursor": 0,
        "steps": [
            {"id": "ai-1", "type": "llm_agent", "config": {}},
            {"id": "send-1", "type": terminal, "config": {"recipientMode": "ai" if ai_mode else "manual"}},
            *(after or []),
        ],
    }


def test_last_ai_step_is_asked_for_the_delivery_json():
    contract = _automatic_delivery_contract(_state(), {"id": "ai-1", "type": "llm_agent"})
    assert '"to"' in contract
    assert '"chat_id"' not in contract
    assert "never guess" in contract


def test_contract_covers_both_channels_when_both_are_automatic():
    state = _state()
    state["steps"].append(
        {"id": "send-2", "type": "telegram", "config": {"recipientMode": "ai"}}
    )
    contract = _automatic_delivery_contract(state, {"id": "ai-1", "type": "llm_agent"})
    assert '"to"' in contract
    assert '"text"' in contract
    assert '"chat_id"' not in contract


def test_telegram_contract_does_not_ask_the_ai_for_a_chat_id():
    contract = _automatic_delivery_contract(
        _state(terminal="telegram"), {"id": "ai-1", "type": "llm_agent"}
    )
    assert '"text"' in contract
    assert '"chat_id"' not in contract
    assert "whitelist" in contract


def test_manual_sends_do_not_change_the_ai_answer():
    assert _automatic_delivery_contract(_state(ai_mode=False), {"id": "ai-1", "type": "llm_agent"}) == ""


def test_an_ai_step_that_is_not_the_last_before_the_send_is_not_asked():
    state = {
        "cursor": 0,
        "steps": [
            {"id": "ai-1", "type": "llm_agent", "config": {}},
            {"id": "notice-1", "type": "notification", "config": {}},
            {"id": "ai-2", "type": "llm_agent", "config": {}},
            {"id": "send-1", "type": "gmail", "config": {"recipientMode": "ai"}},
        ],
    }
    assert _automatic_delivery_contract(state, {"id": "ai-1", "type": "llm_agent"}) == ""
    state["cursor"] = 2
    assert _automatic_delivery_contract(state, {"id": "ai-2", "type": "llm_agent"}) != ""


def test_document_analysis_unwraps_the_delivery_json():
    text = '{"to": "a@example.com", "subject": "S", "body": "The approved report text."}'
    assert _analysis_text(text) == "The approved report text."


def test_document_analysis_keeps_plain_prose():
    assert _analysis_text("A normal analysis, no JSON.") == "A normal analysis, no JSON."
