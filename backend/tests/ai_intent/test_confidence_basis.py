"""C-SAM-P2 follow-up A — the two scores stay separate and are labelled.

A model's self-rated confidence is not a probability, and the keyword path
produces a similarity, not a probability. These tests pin which score exists on
each path, that a missing score stays missing, and that the safety rules
(threshold, grounding, ambiguity) still decide the match.
"""

from __future__ import annotations

import pytest

from src.ai_intent.matcher import (
    AMBIGUOUS_MATCH,
    LLM_METHOD,
    NO_MATCH,
    TOKEN_METHOD,
    match_template,
    match_tokens,
)

HASH = "b" * 64


class _StubLlm:
    model_name = "stub-model"

    def __init__(self, json_value) -> None:
        self._json = json_value

    async def generate_json(self, *args, **kwargs):
        return self._json

    async def generate_text(self, *args, **kwargs):
        return "stub text"


def _template(template_id: str, name: str, step_name: str = "Notify the case") -> dict:
    return {
        "templateId": template_id,
        "name": name,
        "version": 1,
        "steps": [
            {"id": "s1", "name": step_name, "type": "notification", "description": ""}
        ],
        "isActive": True,
        "reviewStatus": "APPROVED",
        "templateHash": HASH,
    }


def test_the_keyword_path_reports_similarity_and_no_model_estimate() -> None:
    match = match_tokens(
        "invoice payment approval for a supplier",
        [_template("t-1", "Invoice payment approval")],
    )

    assert match.matched is True
    assert match.method == TOKEN_METHOD
    # One score exists on this path, and it is the same number, not a second one.
    assert match.similarity == match.confidence
    assert match.model_confidence is None
    assert match.matched_terms and match.matched_terms >= 2


def test_the_keyword_no_match_keeps_its_similarity_and_no_model_score() -> None:
    match = match_tokens(
        "volunteer roster for the weekend",
        [_template("t-1", "Invoice payment approval")],
    )

    assert match.matched is False
    assert match.confidence == "0.00"
    assert match.similarity == "0.00"
    assert match.model_confidence is None


@pytest.mark.anyio
async def test_a_model_match_reports_evidence_beside_the_model_estimate() -> None:
    templates = [_template("t-1", "Invoice payment approval")]
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.95})

    match = await match_template(
        "invoice payment approval for a supplier", templates, llm
    )

    assert match.matched is True
    assert match.method == LLM_METHOD
    # The reported confidence is the evidence score, not the model's estimate.
    assert match.model_confidence == "0.95"
    assert 0.0 <= float(match.confidence) <= 1.0
    assert match.confidence != match.model_confidence
    # The keyword similarity is evidence beside the model's estimate.
    assert match.similarity is not None
    assert float(match.similarity) < float(match.model_confidence)
    assert match.matched_terms and match.matched_terms >= 2
    assert match.score_margin is not None


@pytest.mark.anyio
async def test_a_below_threshold_choice_keeps_both_scores_and_refuses() -> None:
    templates = [_template("t-1", "Invoice payment approval")]
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.10})

    match = await match_template(
        "invoice payment approval for a supplier", templates, llm
    )

    assert match.status == NO_MATCH
    assert match.reason_code == "BELOW_THRESHOLD"
    assert match.model_confidence == "0.10"
    assert match.similarity is not None


@pytest.mark.anyio
async def test_an_ungrounded_choice_keeps_the_evidence_that_refused_it() -> None:
    templates = [_template("t-1", "Pothole complaint handling")]
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.99})

    match = await match_template("volunteer roster for the weekend", templates, llm)

    assert match.status == NO_MATCH
    assert match.reason_code == "NO_TOKEN_GROUNDING"
    assert match.model_confidence == "0.99"
    assert match.matched_terms == 0


@pytest.mark.anyio
async def test_identical_workflows_are_refused_as_ambiguous() -> None:
    templates = [
        _template("t-1", "Invoice payment approval"),
        _template("t-2", "Invoice payment approval"),
    ]
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.95})

    match = await match_template(
        "invoice payment approval for a supplier", templates, llm
    )

    assert match.status == NO_MATCH
    assert match.reason_code == AMBIGUOUS_MATCH
    assert match.ambiguous is True
