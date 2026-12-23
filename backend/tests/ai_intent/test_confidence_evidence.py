"""C5 — evidence-based confidence for an LLM-chosen match.

The model's own estimate is kept as `model_confidence`, but the reported
confidence is now built from matching evidence: template fit, matched terms and
the lead over the next best template. These tests pin that the score varies,
that it is only reported, and that every safety rule still decides the match.
"""

from __future__ import annotations

import re

import pytest

from src.ai_intent.matcher import (
    AMBIGUOUS_MATCH,
    EVIDENCE_MARGIN_FULL,
    EVIDENCE_MATCH_BASIS,
    EVIDENCE_MARGIN_WEIGHT,
    EVIDENCE_TERMS_WEIGHT,
    EVIDENCE_FIT_WEIGHT,
    MATCH_THRESHOLD,
    MODEL_CONFIDENCE_THRESHOLD,
    NO_MATCH,
    TOKEN_METHOD,
    match_template,
    match_tokens,
    matching_evidence_confidence,
)
from src.workflow.template_service import _score_fields


HASH = "b" * 64
DECIMAL = re.compile(r"^\d\.\d\d$")


class _StubLlm:
    model_name = "stub-model"

    def __init__(self, json_value) -> None:
        self._json = json_value

    async def generate_json(self, *args, **kwargs):
        return self._json

    async def generate_text(self, *args, **kwargs):
        return "stub text"


def _template(template_id: str, name: str, step_name: str = "Review the case") -> dict:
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


def _invoice() -> dict:
    return _template("t-1", "Invoice payment approval", "Review the invoice")


@pytest.mark.anyio
async def test_the_evidence_score_varies_with_template_fit() -> None:
    templates = [_invoice()]
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.95})

    short = await match_template("invoice payment approval", templates, llm)
    long = await match_template(
        "the invoice payment approval process for the supplier and other attached documents",
        templates,
        llm,
    )

    assert short.matched and long.matched
    # The model gave the same estimate both times; the evidence score differs.
    assert short.model_confidence == long.model_confidence == "0.95"
    assert DECIMAL.fullmatch(short.confidence)
    assert DECIMAL.fullmatch(long.confidence)
    assert float(short.confidence) > float(long.confidence)
    assert float(short.similarity) > float(long.similarity)


@pytest.mark.anyio
async def test_the_evidence_score_drops_when_another_template_is_close() -> None:
    close = _template("t-2", "Invoice payment approval request", "Review the invoice")
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.95})

    alone = await match_template("invoice payment approval", [_invoice()], llm)
    contested = await match_template(
        "invoice payment approval", [_invoice(), close], llm
    )

    assert alone.matched and contested.matched
    assert contested.template_id == "t-1"
    assert alone.model_confidence == contested.model_confidence == "0.95"
    # No other candidate: there is no tie to lose. A close one: the lead is 0.
    assert float(alone.score_margin) > 0
    assert contested.score_margin == "0.00"
    assert float(alone.confidence) > float(contested.confidence)
    assert alone.margin_competitor_id is None
    assert alone.margin_competitor_name is None
    assert alone.margin_competitor_score is None
    assert alone.margin_tied_others == 0
    assert contested.margin_competitor_id == "t-2"
    assert contested.margin_competitor_name == "Invoice payment approval request"
    assert contested.margin_competitor_score == contested.similarity
    assert contested.margin_tied_others == 0


@pytest.mark.anyio
async def test_a_chosen_template_with_lower_overlap_gets_a_negative_margin() -> None:
    filler = " ".join(f"unrelated{i}" for i in range(12))
    chosen = _template(
        "t-1", "Invoice payment approval", f"Review the invoice {filler}"
    )
    higher = _template(
        "t-2", "Invoice payment approval supplier", "Review the invoice payment"
    )
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.95})

    match = await match_template(
        "invoice payment approval supplier", [chosen, higher], llm
    )

    assert match.matched is True
    assert match.template_id == "t-1"
    assert float(match.score_margin) < 0
    assert float(match.margin_competitor_score) > float(match.similarity)
    assert match.margin_competitor_id == "t-2"
    assert match.margin_competitor_name == "Invoice payment approval supplier"
    assert match.margin_tied_others == 0

    fields = _score_fields(match)
    assert fields["scoreMargin"] == match.score_margin
    assert fields["marginCompetitorId"] == "t-2"
    assert float(fields["marginCompetitorScore"]) > float(fields["lexicalSimilarity"])


@pytest.mark.anyio
async def test_gate_1_detail_names_the_nearest_competitor_and_other_ties() -> None:
    templates = [
        _invoice(),
        _template("t-2", "Invoice payment approval!"),
        _template("t-3", "Invoice payment approval?"),
    ]
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.95})

    match = await match_template("invoice payment approval", templates, llm)

    assert match.matched is True
    assert match.template_id == "t-1"
    assert match.score_margin == "0.00"
    assert match.margin_competitor_id == "t-2"
    assert match.margin_competitor_name == "Invoice payment approval!"
    assert match.margin_competitor_score == match.similarity
    assert match.margin_tied_others == 1

    fields = _score_fields(match)
    assert fields["marginCompetitorId"] == "t-2"
    assert fields["marginCompetitorName"] == "Invoice payment approval!"
    assert fields["marginCompetitorScore"] == match.similarity
    assert fields["marginTiedOthers"] == 1


def test_the_evidence_function_returns_score_fit_and_margin() -> None:
    templates = [_invoice()]

    score, fit, margin = matching_evidence_confidence(
        "invoice payment approval", templates, templates[0], 3
    )

    assert DECIMAL.fullmatch(score) and DECIMAL.fullmatch(fit) and DECIMAL.fullmatch(margin)
    assert 0.0 <= float(score) <= 1.0
    # The weights are fixed constants that sum to 1.
    assert EVIDENCE_FIT_WEIGHT + EVIDENCE_TERMS_WEIGHT + EVIDENCE_MARGIN_WEIGHT == 1.0
    assert EVIDENCE_MARGIN_FULL == 0.20


def test_the_evidence_score_stays_between_zero_and_one() -> None:
    templates = [_invoice()]

    empty = matching_evidence_confidence("", templates, templates[0], 0)
    full = matching_evidence_confidence(
        "invoice payment approval review invoice", templates, templates[0], 100
    )

    for value in empty + full:
        assert DECIMAL.fullmatch(value)
    assert 0.0 <= float(empty[0]) <= 1.0
    assert 0.0 <= float(full[0]) <= 1.0


@pytest.mark.anyio
async def test_a_low_evidence_score_does_not_refuse_a_grounded_model_match() -> None:
    # Two templates share the request words equally, so the lead is 0, and the
    # long filler keeps the fit low: the evidence score falls below the model
    # floor. The gate uses the model's own estimate, not the evidence score.
    first = _template("t-1", "Invoice payment process", "Review the invoice")
    second = _template("t-2", "Invoice payment request", "Review the request")
    filler = " ".join(f"note{i}" for i in range(60))
    request = f"invoice {filler} payment"
    llm = _StubLlm({"templateId": "t-1", "confidence": MODEL_CONFIDENCE_THRESHOLD})

    match = await match_template(request, [first, second], llm)

    assert match.matched is True
    assert match.template_id == "t-1"
    assert match.model_confidence == "0.20"
    assert match.score_margin == "0.00"
    assert float(match.confidence) < MODEL_CONFIDENCE_THRESHOLD
    # The thresholds themselves are untouched.
    assert MATCH_THRESHOLD == 0.15
    assert MODEL_CONFIDENCE_THRESHOLD == 0.20


@pytest.mark.anyio
async def test_a_duplicate_content_refusal_keeps_the_model_estimate() -> None:
    templates = [
        _template("t-1", "Invoice payment approval", "Review the invoice"),
        _template("t-2", "Invoice payment approval", "Review the invoice"),
    ]
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.95})

    match = await match_template("invoice payment approval", templates, llm)

    assert match.status == NO_MATCH
    assert match.reason_code == AMBIGUOUS_MATCH
    assert match.confidence == "0.95"
    assert match.model_confidence == "0.95"
    assert match.score_margin is None


@pytest.mark.anyio
async def test_score_fields_label_where_the_reported_score_came_from() -> None:
    template = _invoice()

    matched = await match_template(
        "invoice payment approval", [template], _StubLlm({"templateId": "t-1", "confidence": 0.95})
    )
    refused = await match_template(
        "please look into this", [template], _StubLlm({"templateId": None, "confidence": 0.10})
    )
    keywords = match_tokens("please look into this", [template])

    matched_fields = _score_fields(matched)
    assert matched_fields["confidenceBasis"] == "MATCHING_EVIDENCE"
    assert matched_fields["confidenceBasis"] == EVIDENCE_MATCH_BASIS
    assert matched_fields["modelConfidence"] == "0.95"
    assert matched_fields["scoreMargin"] == matched.score_margin
    assert matched_fields["scoreMargin"] is not None
    assert matched_fields["marginCompetitorId"] is None
    assert matched_fields["marginCompetitorName"] is None
    assert matched_fields["marginCompetitorScore"] is None
    assert matched_fields["marginTiedOthers"] == 0

    refused_fields = _score_fields(refused)
    assert refused_fields["confidenceBasis"] == "MODEL_ESTIMATE"
    assert refused_fields["scoreMargin"] is None
    assert refused_fields["marginCompetitorId"] is None
    assert refused_fields["marginCompetitorName"] is None
    assert refused_fields["marginCompetitorScore"] is None
    assert refused_fields["marginTiedOthers"] is None

    keyword_fields = _score_fields(keywords)
    assert keyword_fields["confidenceBasis"] == "LEXICAL_SIMILARITY"
    assert keyword_fields["scoreMargin"] is None
    assert keyword_fields["marginCompetitorId"] is None
    assert keyword_fields["marginCompetitorName"] is None
    assert keyword_fields["marginCompetitorScore"] is None
    assert keyword_fields["marginTiedOthers"] is None
    assert keywords.method == TOKEN_METHOD
    assert keywords.confidence == keywords.similarity
