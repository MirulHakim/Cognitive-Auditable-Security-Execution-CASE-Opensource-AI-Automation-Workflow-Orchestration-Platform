"""Prompt 1B — semantic paraphrase grounding and ambiguous reason ordering.

Positive paraphrase cases must match the correct workflow when the model chooses
it and the concept lexicon gives independent content evidence. Negative cases
must stay NO_MATCH, and identical-content travel rows must report the specific
AMBIGUOUS_MATCH reason even when the model returns null.
"""

from __future__ import annotations

import pytest

from src.ai_intent.matcher import (
    AMBIGUOUS_MATCH,
    NO_MATCH,
    match_template,
    match_tokens,
)

from . import c43_dataset as dataset


class _StubLlm:
    model_name = "stub"

    def __init__(self, value: dict) -> None:
        self.value = value

    async def generate_json(self, *args, **kwargs):
        return self.value


@pytest.mark.anyio
@pytest.mark.parametrize(
    "request_text, expected_template",
    [
        (
            "Please register me for the leadership workshop scheduled next Tuesday",
            "training",
        ),
        (
            "The bathroom tap in the second floor washroom is leaking badly",
            "maintenance",
        ),
        (
            "A water pipe under the kitchen sink burst and flooded the floor",
            "maintenance",
        ),
        (
            "The ceiling light in the reception area keeps flickering on and off",
            "maintenance",
        ),
    ],
)
async def test_paraphrase_matches_the_correct_workflow(
    request_text: str, expected_template: str
) -> None:
    llm = _StubLlm({"templateId": expected_template, "confidence": 0.95})

    result = await match_template(request_text, dataset.TEMPLATES, llm)

    assert result.matched is True
    assert result.template_id == expected_template
    assert result.matched_terms is not None and result.matched_terms >= 2


@pytest.mark.anyio
@pytest.mark.parametrize(
    "request_text, forced_id",
    [
        ("The printer prints blank pages.", "maintenance"),
        ("Order lunch for the team tomorrow.", "leave"),
        ("The weather is nice today.", "maintenance"),
        ("Register me for the charity marathon this weekend", "training"),
        ("Book a hotel for my personal holiday", "leave"),
        ("The kitchen tap is leaking and water is pooling on the floor", "pothole"),
    ],
)
async def test_unrelated_or_wrong_vocabulary_stays_no_match(
    request_text: str, forced_id: str
) -> None:
    llm = _StubLlm({"templateId": forced_id, "confidence": 0.99})

    result = await match_template(request_text, dataset.TEMPLATES, llm)

    assert result.status == NO_MATCH
    assert result.template_id is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "request_text",
    [
        "I need to book transport for a business trip to Penang",
        "Saya perlu mengatur perjalanan kerja ke Johor Bahru minggu depan",
        "Tolong tempah perjalanan untuk lawatan kerja pasukan saya",
        "Book a flight for my work trip to Sabah",
        "Please arrange travel for the client meeting in Kuching",
    ],
)
async def test_model_null_on_duplicate_travel_rows_reports_ambiguity(
    request_text: str,
) -> None:
    travel = [
        item for item in dataset.TEMPLATES if item["templateId"].startswith("travel_")
    ]
    baseline = match_tokens(request_text, travel)
    assert baseline.reason_code == AMBIGUOUS_MATCH

    result = await match_template(
        request_text, travel, _StubLlm({"templateId": None, "confidence": 0.95})
    )

    assert result.status == NO_MATCH
    assert result.template_id is None
    assert result.reason_code == AMBIGUOUS_MATCH
    assert result.ambiguous is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    "request_text",
    [
        "I need to book transport for a business trip to Penang",
        "Book a flight for my work trip to Sabah",
        "Please arrange travel for the client meeting in Kuching",
    ],
)
async def test_model_choice_of_one_duplicate_row_is_ambiguous_before_grounding(
    request_text: str,
) -> None:
    llm = _StubLlm({"templateId": "travel_a", "confidence": 0.99})

    result = await match_template(request_text, dataset.TEMPLATES, llm)

    assert result.status == NO_MATCH
    assert result.template_id is None
    assert result.reason_code == AMBIGUOUS_MATCH
    assert result.ambiguous is True
