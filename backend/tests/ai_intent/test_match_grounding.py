"""P3.2 F7 — a model match must be grounded in the request text.

The confidence threshold is unchanged (0.2). These tests only prove that a
confident model answer for a template that shares no word with the request is
refused, while a real English or Malay match still passes.
"""

from __future__ import annotations

import pytest

from src.ai_intent.matcher import (
    LLM_METHOD,
    MATCH_THRESHOLD,
    NO_MATCH,
    TOKEN_METHOD,
    match_template,
)

HASH = "a" * 64


class _StubLlm:
    model_name = "stub-model"

    def __init__(self, json_value) -> None:
        self._json = json_value

    async def generate_json(self, *args, **kwargs):
        return self._json

    async def generate_text(self, *args, **kwargs):
        return "stub text"


def _template(template_id: str, name: str) -> dict:
    return {
        "templateId": template_id,
        "name": name,
        "version": 3,
        "steps": [
            {"id": "s1", "name": "Notify the case", "type": "notification", "description": ""}
        ],
        "isActive": True,
        "reviewStatus": "APPROVED",
        "templateHash": HASH,
    }


@pytest.mark.anyio
async def test_a_confident_but_ungrounded_choice_is_refused() -> None:
    templates = [_template("t-1", "Pothole complaint handling")]
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.99})

    match = await match_template("volunteer roster for the weekend", templates, llm)

    assert match.status == NO_MATCH
    assert match.template_id is None
    assert match.reason_code == "NO_TOKEN_GROUNDING"
    assert match.method == LLM_METHOD
    assert match.confidence == "0.99"


@pytest.mark.anyio
async def test_an_ungrounded_choice_falls_back_to_the_grounded_template() -> None:
    templates = [
        _template("t-1", "Pothole complaint handling"),
        _template("t-2", "Invoice payment approval"),
    ]
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.98})

    match = await match_template(
        "invoice payment approval for a supplier", templates, llm
    )

    assert match.matched is True
    assert match.template_id == "t-2"
    assert match.method == TOKEN_METHOD


@pytest.mark.anyio
async def test_a_grounded_model_choice_still_matches_with_its_confidence() -> None:
    templates = [_template("t-2", "Invoice payment approval")]
    llm = _StubLlm(
        {"templateId": "t-2", "confidence": 0.87, "intentLabel": "invoice approval"}
    )

    match = await match_template("invoice payment approval for a supplier", templates, llm)

    assert match.matched is True
    assert match.template_id == "t-2"
    assert match.method == LLM_METHOD
    # The model's own estimate is kept; the reported confidence is evidence.
    assert match.model_confidence == "0.87"
    assert 0.0 <= float(match.confidence) <= 1.0
    assert match.confidence != match.model_confidence
    assert match.intent_label == "invoice approval"


@pytest.mark.anyio
async def test_a_malay_request_is_grounded_against_an_english_template() -> None:
    templates = [_template("t-leave", "Leave application approval")]
    llm = _StubLlm({"templateId": "t-leave", "confidence": 0.91})

    match = await match_template("Saya ingin memohon cuti minggu depan", templates, llm)

    assert match.matched is True
    assert match.template_id == "t-leave"
    assert match.method == LLM_METHOD


def test_the_confidence_threshold_is_the_evaluated_value() -> None:
    # C4.3: the evaluation set scored best at 0.15 with no false positive on
    # either split. See docs/workflow/C4_3_MATCHING_EVALUATION.md.
    assert MATCH_THRESHOLD == 0.15
