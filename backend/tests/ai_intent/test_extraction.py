"""CASE — bilingual structured extraction, facts vs assumptions, no invention.

Ollama is always stubbed: these tests prove the deterministic contract around
the model (schema validation, grounding, clarification), not the model itself.
"""

from __future__ import annotations

import pytest

from src.ai_intent.drafter import CLARIFY_QUESTION_MS
from src.ai_intent.extraction import (
    ExtractionError,
    RequestExtraction,
    extract_request,
)
from src.ai_intent.matcher import (
    LLM_METHOD,
    NO_ACTIVE_TEMPLATES,
    match_template,
    match_templates,
)

MALAY_REQUEST = (
    "Saya ingin memohon cuti tahunan dari 12 Disember 2026 hingga 16 Disember 2026. "
    "Ketua jabatan perlu meluluskan permohonan ini."
)
HASH = "a" * 64


class _StubLlm:
    model_name = "stub-model"

    def __init__(self, json_value=None) -> None:
        self._json = json_value
        self.calls = 0

    async def generate_json(self, *args, **kwargs):
        self.calls += 1
        return self._json

    async def generate_text(self, *args, **kwargs):
        return "stub text"


def _extraction(**overrides) -> dict:
    payload = {
        "language": "ms",
        "intent": "annual leave application",
        "caseType": "leave",
        "urgency": "NORMAL",
        "facts": [
            {"field": "leave_type", "value": "cuti tahunan"},
            {"field": "start_date", "value": "12 Disember 2026"},
            {"field": "approver", "value": "Ketua jabatan"},
        ],
        "assumptions": [],
        "missingFields": [],
        "clarificationQuestion": None,
    }
    payload.update(overrides)
    return payload


def _template(name: str = "Road damage complaint handling") -> dict:
    return {
        "templateId": "t-1",
        "name": name,
        "version": 1,
        "steps": [
            {"id": "s1", "name": "Review the complaint", "type": "review", "description": ""}
        ],
        "isActive": True,
        "reviewStatus": "APPROVED",
        "templateHash": HASH,
    }


# ---------------------------------------------------------------------------
# Malay requests: the model understands both languages, and asks when needed
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_malay_request_keeps_only_grounded_facts_and_asks_for_the_rest():
    llm = _StubLlm(
        _extraction(
            missingFields=["staff_id"],
            clarificationQuestion="Apakah nombor pekerja pemohon?",
        )
    )

    extraction = await extract_request(MALAY_REQUEST, llm)

    assert isinstance(extraction, RequestExtraction)
    assert extraction.language == "ms"
    assert extraction.needs_clarification is True
    assert extraction.question() == "Apakah nombor pekerja pemohon?"
    assert extraction.fields() == {
        "leave_type": "cuti tahunan",
        "start_date": "12 Disember 2026",
        "approver": "Ketua jabatan",
    }
    assert llm.calls == 1


@pytest.mark.anyio
async def test_an_english_request_is_extracted_without_changing_its_language():
    llm = _StubLlm(
        _extraction(
            language="en",
            intent="pothole complaint",
            facts=[{"field": "location", "value": "Jalan Ampang"}],
        )
    )

    extraction = await extract_request(
        "Please repair the pothole on Jalan Ampang before Friday.", llm
    )

    assert extraction.language == "en"
    assert extraction.needs_clarification is False
    assert extraction.fields() == {"location": "Jalan Ampang"}


# ---------------------------------------------------------------------------
# Facts are what the request states; anything else is an assumption
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_value_the_request_does_not_state_becomes_an_assumption():
    llm = _StubLlm(
        _extraction(
            facts=[
                {"field": "leave_type", "value": "cuti tahunan"},
                {"field": "amount", "value": "RM 500"},
            ]
        )
    )

    extraction = await extract_request(MALAY_REQUEST, llm)

    assert extraction.fields() == {"leave_type": "cuti tahunan"}
    assert extraction.public()["facts"] == [
        {"field": "leave_type", "value": "cuti tahunan"}
    ]
    assert any("amount" in item for item in extraction.assumptions)
    assert "RM 500" not in " ".join(extraction.assumptions)


@pytest.mark.anyio
async def test_model_assumptions_are_delivered_separately_from_facts():
    llm = _StubLlm(_extraction(assumptions=["The leave is probably urgent."]))

    extraction = await extract_request(MALAY_REQUEST, llm)

    assert extraction.assumptions == ["The leave is probably urgent."]
    assert "The leave is probably urgent." not in [
        fact["value"] for fact in extraction.public()["facts"]
    ]


@pytest.mark.anyio
async def test_missing_fields_produce_a_question_without_inventing_them():
    llm = _StubLlm(_extraction(missingFields=["staff_id", "date"]))

    extraction = await extract_request(MALAY_REQUEST, llm)

    assert extraction.needs_clarification is True
    assert "staff_id" in extraction.question()
    assert "date" in extraction.question()
    assert "staff_id" not in extraction.fields()


@pytest.mark.anyio
async def test_a_short_request_asks_before_spending_a_model_call():
    llm = _StubLlm(_extraction())

    extraction = await extract_request("cuti", llm)

    assert extraction.needs_clarification is True
    # The fallback question is asked in the request's own language.
    assert extraction.question() == CLARIFY_QUESTION_MS
    assert llm.calls == 0


@pytest.mark.anyio
async def test_the_language_falls_back_to_malay_markers_when_the_model_is_unsure():
    llm = _StubLlm(_extraction(language="unknown"))

    extraction = await extract_request(MALAY_REQUEST, llm)

    assert extraction.language == "ms"


# ---------------------------------------------------------------------------
# Invalid model output is refused, never partially trusted
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_invalid_model_output_is_refused():
    for invalid in (["not", "a", "dict"], {"urgency": "MEDIUM"}, "json"):
        llm = _StubLlm(invalid)
        with pytest.raises(ExtractionError) as refused:
            await extract_request(MALAY_REQUEST, llm)

        assert refused.value.code == "INVALID_EXTRACTION"
        assert refused.value.status_code == 422


# ---------------------------------------------------------------------------
# Malay classification and matching (model and deterministic fallback)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_model_classifies_a_malay_request_without_candidates():
    llm = _StubLlm({"intentLabel": "leave application", "confidence": 0.8})

    match = await match_template(
        "Saya ingin memohon cuti tahunan minggu depan", [], llm
    )

    assert match.matched is False
    assert match.reason_code == NO_ACTIVE_TEMPLATES
    assert match.intent_label == "leave application"
    assert match.method == LLM_METHOD


def test_a_malay_request_matches_an_english_template_without_a_model():
    match = match_templates(
        "Saya ingin membuat aduan kerosakan jalan di Jalan Ampang",
        [_template()],
    )

    assert match.matched is True
    assert match.template_id == "t-1"
    assert float(match.confidence) > 0.2
