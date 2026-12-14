"""C4.4 — the matching reason code reaches the run record.

The audit event already carries the code. These tests cover the second copy that
the run view reads: `workflow_instances.ai_decision`.
"""

from __future__ import annotations

from src.ai_intent.request_flow import ai_decision_of, drafted_decision_of


def test_a_refused_decision_keeps_its_reason_code() -> None:
    decision = ai_decision_of(
        {
            "confidence": "0.42",
            "explanation": "No workflow shared enough keywords.",
            "intentLabel": None,
            "method": "TOKENS",
            "reason": "NO_CONFIDENT_MATCH",
        }
    )

    assert decision["reasonCode"] == "NO_CONFIDENT_MATCH"
    assert decision["confidence"] == "0.42"


def test_an_accepted_decision_has_no_reason_code() -> None:
    decision = ai_decision_of(
        {
            "confidence": "0.90",
            "explanation": "The AI chose this template.",
            "intentLabel": "leave",
            "method": "LLM",
        }
    )

    assert decision["reasonCode"] is None


def test_a_drafted_decision_keeps_the_refusal_reason() -> None:
    decision = drafted_decision_of(
        {
            "confidence": "0.95",
            "explanation": "No template fits.",
            "intentLabel": "permit",
            "method": "LLM",
            "reason": "NO_TOKEN_GROUNDING",
        },
        {"name": "Permit review"},
        "The draft handles the permit.",
    )

    assert decision["reasonCode"] == "NO_TOKEN_GROUNDING"
    assert decision["drafted"] is True
    assert decision["noMatchExplanation"] == "No template fits."


def test_the_reason_code_is_a_code_not_free_text() -> None:
    decision = ai_decision_of({"reason": "BELOW_THRESHOLD"})
    assert decision["reasonCode"] == "BELOW_THRESHOLD"
    assert "\n" not in str(decision["reasonCode"])
