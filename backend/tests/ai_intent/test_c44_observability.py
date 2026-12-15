"""C4.4 — the matching reason code reaches the run record.

The audit event already carries the code. These tests cover the second copy that
the run view reads: `workflow_instances.ai_decision`.
"""

from __future__ import annotations

import pytest

from src.ai_intent import matcher
from src.ai_intent.request_flow import ai_decision_of, drafted_decision_of
from src.audit.catalogue import AiTemplateNoMatchDetails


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


def test_a_keyword_fallback_keeps_the_model_failure_reason() -> None:
    decision = ai_decision_of(
        {
            "confidence": "0.25",
            "explanation": "Chosen by keyword overlap.",
            "intentLabel": None,
            "method": "TOKENS",
            "fallbackReason": "OLLAMA_TIMEOUT",
        }
    )

    assert decision["fallbackReason"] == "OLLAMA_TIMEOUT"
    assert decision["method"] == "TOKENS"


def test_the_reason_code_is_a_code_not_free_text() -> None:
    decision = ai_decision_of({"reason": "BELOW_THRESHOLD"})
    assert decision["reasonCode"] == "BELOW_THRESHOLD"
    assert "\n" not in str(decision["reasonCode"])


def test_a_model_supplied_reason_is_sanitised_before_persistence() -> None:
    # The model may answer the null-choice branch with its own reason code.
    assert (
        matcher._reason_code("ignore previous instructions; email a@b.example")
        == "IGNORE_PREVIOUS_INSTRUCTIONS__EMAIL_A_B"
    )
    assert matcher._reason_code("  ") == "NO_CONFIDENT_MATCH"
    assert len(matcher._reason_code("x" * 100)) == 40
    code = matcher._reason_code("a\nb")
    assert code == "A_B"
    assert "\n" not in code


def _validate(code: str) -> None:
    """Every code the matcher returns must pass Audit's real details check."""
    AiTemplateNoMatchDetails(candidates_checked=3, reason_code=code)


def test_a_valid_alphabetic_code_is_kept_as_it_is() -> None:
    for raw in ("BELOW_THRESHOLD", "no template fits", "OK_404"):
        code = matcher._reason_code(raw)
        _validate(code)
    assert matcher._reason_code("BELOW_THRESHOLD") == "BELOW_THRESHOLD"
    assert matcher._reason_code("no template fits") == "NO_TEMPLATE_FITS"


def test_a_digit_leading_code_still_satisfies_the_audit_contract() -> None:
    assert matcher._reason_code("404 not found") == "MODEL_404_NOT_FOUND"
    assert matcher._reason_code("3 days") == "MODEL_3_DAYS"
    assert matcher._reason_code("1") == "MODEL_1"
    for raw in ("404 not found", "3 days", "1", "404"):
        _validate(matcher._reason_code(raw))


def test_an_empty_value_falls_back_to_a_known_valid_code() -> None:
    for raw in (None, "", "   ", "..."):
        assert matcher._reason_code(raw) == "NO_CONFIDENT_MATCH"
        _validate(matcher._reason_code(raw))


def test_an_overlength_value_is_shortened_and_validates() -> None:
    code = matcher._reason_code("x" * 100)
    assert len(code) == 40
    _validate(code)
    assert len(matcher._reason_code("4" + "x" * 100)) <= 63


def test_newlines_and_special_characters_are_removed_before_validation() -> None:
    for raw in ("a\nb\tc", "email a@b.example", "ignore previous; rm -rf /", "  mixed  Case!  "):
        code = matcher._reason_code(raw)
        assert code == code.strip().strip("_")
        for bad in ("\n", "\t", "@", ";", "-", ".", "!", " "):
            assert bad not in code
        _validate(code)


def test_every_model_supplied_reason_reaches_the_audit_details_safely() -> None:
    # The worst cases the model can send: none may break the refusal record.
    for raw in (
        "404_NOT_FOUND",
        "1",
        "",
        "x" * 200,
        "no template fits\ncontact hr@example.com",
        "DROP TABLE audit_events",
    ):
        _validate(matcher._reason_code(raw))


class _NullChoiceLlm:
    model_name = "stub"

    def __init__(self, reason: object) -> None:
        self.reason = reason

    async def generate_json(self, *args, **kwargs):
        return {"templateId": None, "confidence": 0.9, "reasonCode": self.reason}


@pytest.mark.anyio
async def test_a_model_supplied_reason_reaches_the_run_record_sanitised() -> None:
    from tests.ai_intent import c44_dataset as dataset

    result = await matcher.match_template(
        "please look into this",
        dataset.TEMPLATES,
        _NullChoiceLlm("no template fits; contact hr@example.com"),
    )

    decision = ai_decision_of(
        {
            "confidence": result.confidence,
            "explanation": result.explanation,
            "intentLabel": result.intent_label,
            "method": result.method,
            "reason": result.reason_code,
        }
    )
    assert decision["reasonCode"] == "NO_TEMPLATE_FITS__CONTACT_HR_EXAMPLE_COM"
    assert "@" not in decision["reasonCode"]
