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


@pytest.mark.anyio
@pytest.mark.parametrize(
    "request_text, expected_template",
    [
        ("Can I reserve the large meeting room for a workshop", "room"),
        ("Tempah meeting room untuk workshop petang", "room"),
    ],
)
async def test_workshop_room_request_stays_room_not_training_or_ambiguous(
    request_text: str, expected_template: str
) -> None:
    baseline = match_tokens(request_text, dataset.TEMPLATES)
    assert baseline.template_id == expected_template
    assert baseline.reason_code != AMBIGUOUS_MATCH

    result = await match_template(
        request_text,
        dataset.TEMPLATES,
        _StubLlm({"templateId": expected_template, "confidence": 0.95}),
    )
    assert result.matched is True
    assert result.template_id == expected_template


@pytest.mark.anyio
async def test_workshop_location_is_not_a_training_match() -> None:
    request = "The back lane near the workshop has a large hole"
    baseline = match_tokens(request, dataset.TEMPLATES)

    assert baseline.template_id != "training"
    assert baseline.reason_code != AMBIGUOUS_MATCH

    result = await match_template(
        request,
        dataset.TEMPLATES,
        _StubLlm({"templateId": "training", "confidence": 0.99}),
    )
    assert result.template_id != "training"


@pytest.mark.anyio
async def test_annual_leave_balance_stays_leave_report_not_ambiguous() -> None:
    request = "How many annual leave days do I have left"
    baseline = match_tokens(request, dataset.TEMPLATES)

    assert baseline.matched is True
    assert baseline.template_id == "leave_report"
    assert baseline.reason_code != AMBIGUOUS_MATCH

    result = await match_template(
        request,
        dataset.TEMPLATES,
        _StubLlm({"templateId": "leave_report", "confidence": 0.95}),
    )
    assert result.matched is True
    assert result.template_id == "leave_report"


@pytest.mark.anyio
async def test_annual_leave_question_does_not_select_leave() -> None:
    request = "Tell me how much annual leave I still have"
    baseline = match_tokens(request, dataset.TEMPLATES)

    assert baseline.template_id != "leave"
    assert baseline.reason_code != AMBIGUOUS_MATCH

    result = await match_template(
        request,
        dataset.TEMPLATES,
        _StubLlm({"templateId": "leave", "confidence": 0.99}),
    )
    assert result.template_id != "leave"


@pytest.mark.anyio
async def test_annual_leave_request_still_matches_leave() -> None:
    request = "I would like to take two days of annual leave next month"

    result = await match_template(
        request,
        dataset.TEMPLATES,
        _StubLlm({"templateId": "leave", "confidence": 0.95}),
    )

    assert result.matched is True
    assert result.template_id == "leave"


@pytest.mark.anyio
async def test_arrange_repair_does_not_pull_in_room_or_ambiguity() -> None:
    request = "Aircond bilik meeting rosak, please arrange repair"
    baseline = match_tokens(request, dataset.TEMPLATES)

    assert baseline.matched is True
    assert baseline.template_id == "maintenance"
    assert baseline.reason_code != AMBIGUOUS_MATCH

    result = await match_template(
        request,
        dataset.TEMPLATES,
        _StubLlm({"templateId": "maintenance", "confidence": 0.95}),
    )
    assert result.matched is True
    assert result.template_id == "maintenance"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "request_text, expected_template",
    [
        ("Saya ingin bercuti selama seminggu pada bulan Mac", "leave"),
        ("Pintu bilik stor tidak boleh ditutup, tolong hantar tukang", "maintenance"),
        ("Jalan di hadapan surau retak dan berbahaya", "pothole"),
        ("Permohonan beli dua komputer riba untuk pasukan projek", "procurement"),
        ("Kami perlukan ruang mesyuarat untuk lapan orang esok pagi", "room"),
        ("Saya perlukan kebenaran masuk ke pangkalan data kewangan", "itaccess"),
        ("Saya perlukan pelepasan daripada tugas untuk menjaga ibu saya", "leave"),
        ("The back lane near the workshop has a large hole", "pothole"),
        ("I would like to order a standing desk for the office", "procurement"),
        ("I want to attend the first aid training in April", "training"),
        ("Tell me how much annual leave I still have", "leave_report"),
        ("I would like to take a vacation next month", "leave"),
    ],
)
async def test_validation_paraphrase_grounds_correct_model_choice(
    request_text: str, expected_template: str
) -> None:
    result = await match_template(
        request_text,
        dataset.TEMPLATES,
        _StubLlm({"templateId": expected_template, "confidence": 0.95}),
    )

    assert result.matched is True
    assert result.template_id == expected_template
    assert result.matched_terms is not None and result.matched_terms >= 2


@pytest.mark.anyio
async def test_model_null_uses_strong_unambiguous_baseline() -> None:
    request = "Daftar saya untuk safety training"
    baseline = match_tokens(request, dataset.TEMPLATES)
    assert baseline.matched is True
    assert baseline.template_id == "training"
    assert float(baseline.confidence) >= 0.30

    result = await match_template(
        request,
        dataset.TEMPLATES,
        _StubLlm({"templateId": None, "confidence": 0.95}),
    )

    assert result.matched is True
    assert result.template_id == "training"
    assert result.method == "TOKENS"
    assert result.fallback_reason == "MODEL_NULL_BASELINE"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "request_text, weak_template",
    [
        ("invoice payment please", "invoice"),
        ("Arrange a team photo for the newsletter", "pothole"),
    ],
)
async def test_model_null_does_not_use_weak_baseline(
    request_text: str, weak_template: str
) -> None:
    baseline = match_tokens(request_text, dataset.TEMPLATES)
    assert baseline.matched is True
    assert baseline.template_id == weak_template
    assert float(baseline.confidence) < 0.30

    result = await match_template(
        request_text,
        dataset.TEMPLATES,
        _StubLlm({"templateId": None, "confidence": 0.95}),
    )

    assert result.status == NO_MATCH
    assert result.template_id is None
    assert result.fallback_reason is None
