"""C4.4 — failure-mode and safety tests for the matching boundary.

These tests use stubs only. They prove what happens when the model is slow,
unavailable, wrong or ungrounded, and that no failure turns into a template
choice that the deterministic path did not support.
"""

from __future__ import annotations

import asyncio

import pytest

from src.ai_intent import matcher
from src.ai_intent.llm import LlmUnavailable
from src.ai_intent.matcher import (
    LLM_METHOD,
    MODEL_CONFIDENCE_THRESHOLD,
    NO_MATCH,
    TOKEN_METHOD,
    build_match_prompt,
    match_template,
)

from . import c44_dataset as dataset

LEAK_REQUEST = "The kitchen tap is leaking and water is pooling on the floor"


class _ValueLlm:
    model_name = "stub"

    def __init__(self, value: object) -> None:
        self.value = value
        self.calls = 0

    async def generate_json(self, *args, **kwargs):
        self.calls += 1
        return self.value


class _RaisingLlm:
    model_name = "stub"

    def __init__(self, code: str) -> None:
        self.code = code

    async def generate_json(self, *args, **kwargs):
        raise LlmUnavailable(self.code)


def _baseline(request: str):
    return matcher.match_tokens(request, dataset.TEMPLATES)


async def _match(request: str, llm) -> matcher.MatchResult:
    return await match_template(request, dataset.TEMPLATES, llm)


@pytest.mark.anyio
async def test_timeout_falls_back_to_the_grounded_lexical_result() -> None:
    result = await _match(LEAK_REQUEST, _RaisingLlm("OLLAMA_TIMEOUT"))

    baseline = _baseline(LEAK_REQUEST)
    assert result.status == baseline.status
    assert result.template_id == baseline.template_id
    assert result.method == TOKEN_METHOD
    # The run view can say keyword matching chose because the model timed out.
    assert result.fallback_reason == "OLLAMA_TIMEOUT"


@pytest.mark.anyio
async def test_unavailable_model_cannot_invent_a_choice() -> None:
    result = await _match("volunteer roster for the weekend", _RaisingLlm("OLLAMA_UNAVAILABLE"))

    assert result.status == NO_MATCH
    assert result.template_id is None
    assert result.fallback_reason == "OLLAMA_UNAVAILABLE"


@pytest.mark.anyio
async def test_invalid_json_falls_back_without_raising() -> None:
    result = await _match(LEAK_REQUEST, _RaisingLlm("OLLAMA_INVALID_JSON"))

    assert result.template_id == _baseline(LEAK_REQUEST).template_id


@pytest.mark.anyio
async def test_empty_model_answer_falls_back() -> None:
    result = await _match(LEAK_REQUEST, _RaisingLlm("OLLAMA_EMPTY_RESPONSE"))

    assert result.status == _baseline(LEAK_REQUEST).status


@pytest.mark.anyio
async def test_a_hallucinated_template_id_is_refused() -> None:
    llm = _ValueLlm({"templateId": "does-not-exist", "confidence": 0.99})
    result = await _match(LEAK_REQUEST, llm)

    assert result.template_id != "does-not-exist"
    assert result.template_id == _baseline(LEAK_REQUEST).template_id


@pytest.mark.anyio
async def test_low_model_confidence_is_no_match_not_the_least_bad_template() -> None:
    llm = _ValueLlm({"templateId": "leave", "confidence": 0.05})
    result = await _match("I want to take annual leave next month", llm)

    assert result.status == NO_MATCH
    assert result.template_id is None
    assert result.reason_code == "BELOW_THRESHOLD"
    assert result.method == LLM_METHOD


@pytest.mark.anyio
async def test_high_confidence_cannot_bypass_content_grounding() -> None:
    llm = _ValueLlm({"templateId": "pothole", "confidence": 0.99})
    result = await _match("volunteer roster for the weekend", llm)

    assert result.status == NO_MATCH
    assert result.reason_code == "NO_TOKEN_GROUNDING"


@pytest.mark.anyio
async def test_an_inactive_template_is_never_selected() -> None:
    inactive = [dict(dataset.TEMPLATES[0], isActive=False)]
    result = await match_template(
        "I want to take annual leave next month",
        inactive,
        _ValueLlm({"templateId": inactive[0]["templateId"], "confidence": 0.99}),
    )

    assert result.template_id != inactive[0]["templateId"]


@pytest.mark.anyio
async def test_an_archived_template_is_never_selected() -> None:
    archived = [dict(dataset.TEMPLATES[0], archivedAt="2026-12-01T00:00:00Z")]
    result = await match_template(
        "I want to take annual leave next month",
        archived,
        _ValueLlm({"templateId": archived[0]["templateId"], "confidence": 0.99}),
    )

    assert result.template_id != archived[0]["templateId"]


@pytest.mark.anyio
@pytest.mark.parametrize("request_text", ["", "   ", "\n\t "])
async def test_empty_and_whitespace_requests_are_safe(request_text: str) -> None:
    result = await _match(request_text, _ValueLlm({"templateId": None, "confidence": 0.9}))

    assert result.status == NO_MATCH
    assert result.template_id is None


@pytest.mark.anyio
async def test_a_very_long_request_is_bounded_and_safe() -> None:
    request_text = ("annual leave request for staff member " * 4000).strip()
    result = await _match(request_text, _ValueLlm({"templateId": None, "confidence": 0.9}))

    assert result.status in (NO_MATCH, "MATCH")
    prompt = build_match_prompt(request_text, dataset.TEMPLATES)
    assert len(prompt) < 30_000


@pytest.mark.anyio
async def test_concurrent_identical_requests_are_deterministic() -> None:
    request_text = "The air conditioner in the office is broken and the room is warm"
    llm = _ValueLlm({"templateId": "maintenance", "confidence": 0.9})
    results = await asyncio.gather(
        *[_match(request_text, llm) for _ in range(20)]
    )

    assert {r.template_id for r in results} == {"maintenance"}
    assert {r.model_confidence for r in results} == {"0.90"}
    assert len({r.confidence for r in results}) == 1


@pytest.mark.anyio
async def test_a_model_null_choice_is_a_no_match_with_no_side_effect() -> None:
    result = await _match(
        "please look into this",
        _ValueLlm({"templateId": None, "confidence": 0.9}),
    )

    assert result.status == NO_MATCH
    assert result.template_id is None
    assert result.candidates_checked == len(dataset.TEMPLATES)


@pytest.mark.anyio
async def test_the_model_cannot_break_a_deterministic_ambiguity() -> None:
    templates = [
        dict(item)
        for item in dataset.TEMPLATES
        if item["templateId"] in {"travel_a", "travel_b"}
    ]
    request_text = "Please approve my travel request for the manager"
    baseline = matcher.match_tokens(request_text, templates)
    assert baseline.reason_code == matcher.AMBIGUOUS_MATCH

    result = await match_template(
        request_text, templates, _ValueLlm({"templateId": "travel_a", "confidence": 0.99})
    )

    assert result.status == NO_MATCH
    assert result.template_id is None
    assert result.reason_code == matcher.AMBIGUOUS_MATCH
    assert result.method == LLM_METHOD


@pytest.mark.anyio
async def test_a_unique_model_choice_still_matches() -> None:
    leave = [next(t for t in dataset.TEMPLATES if t["templateId"] == "leave")]
    result = await match_template(
        "I want to apply for annual leave next week",
        leave,
        _ValueLlm({"templateId": "leave", "confidence": 0.9}),
    )

    assert result.status == "MATCH"
    assert result.template_id == "leave"
    assert result.reason_code is None


def test_the_safety_tests_do_not_change_the_thresholds() -> None:
    assert matcher.MATCH_THRESHOLD == 0.15
    assert matcher.MODEL_CONFIDENCE_THRESHOLD == 0.20
    assert MODEL_CONFIDENCE_THRESHOLD == 0.20


def test_an_empty_purpose_and_a_missing_purpose_are_the_same_content() -> None:
    empty = {"name": "X", "purpose": "", "steps": []}
    missing = {"name": "X", "steps": []}
    empty_text = {"name": "X", "purpose": None, "purpose_text": "", "steps": []}

    assert matcher._content_signature(empty) == matcher._content_signature(missing)
    assert matcher._content_signature(empty_text) == matcher._content_signature(missing)


@pytest.mark.anyio
async def test_a_model_choice_below_the_near_duplicate_floor_is_accepted() -> None:
    # Two rows with different purposes are not near-duplicates.
    other = dict(dataset.TEMPLATES[0], templateId="leave_report", name="Leave Balance Report",
                 purpose="Report the remaining leave balance for a staff member.")
    templates = [dataset.TEMPLATES[0], other]

    result = await match_template(
        "I want to apply for annual leave next week",
        templates,
        _ValueLlm({"templateId": "leave", "confidence": 0.95}),
    )

    assert result.status == "MATCH"
    assert result.template_id == "leave"


class _EchoLlm:
    """Answers with the first candidate id in the prompt after a short delay."""

    model_name = "stub"

    def __init__(self) -> None:
        self.active = 0
        self.peak = 0

    async def generate_json(self, prompt: str, *args, **kwargs):
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0.01)
            marker = '"id": "'
            start = prompt.index(marker) + len(marker)
            return {
                "templateId": prompt[start : prompt.index('"', start)],
                "confidence": 0.95,
            }
        finally:
            self.active -= 1


@pytest.mark.anyio
async def test_concurrent_calls_do_not_share_a_choice_or_a_candidate_list() -> None:
    llm = _EchoLlm()
    leave = next(t for t in dataset.TEMPLATES if t["templateId"] == "leave")
    maintenance = next(t for t in dataset.TEMPLATES if t["templateId"] == "maintenance")

    results = await asyncio.gather(
        *[
            match_template("I want to take annual leave next week", [leave], llm)
            for _ in range(10)
        ],
        *[
            match_template("The office air conditioner is broken", [maintenance], llm)
            for _ in range(10)
        ],
    )

    assert {result.template_id for result in results[:10]} == {"leave"}
    assert {result.template_id for result in results[10:]} == {"maintenance"}
    assert llm.peak > 1


@pytest.mark.anyio
async def test_malformed_model_answer_marks_keyword_fallback() -> None:
    result = await _match(LEAK_REQUEST, _ValueLlm(["not", "a", "dict"]))

    assert result.template_id == _baseline(LEAK_REQUEST).template_id
    assert result.method == TOKEN_METHOD
    assert result.fallback_reason == "OLLAMA_INVALID_JSON"


@pytest.mark.anyio
async def test_unknown_model_template_marks_keyword_fallback() -> None:
    result = await _match(
        LEAK_REQUEST, _ValueLlm({"templateId": "does-not-exist", "confidence": 0.99})
    )

    assert result.template_id == _baseline(LEAK_REQUEST).template_id
    assert result.method == TOKEN_METHOD
    assert result.fallback_reason == "OLLAMA_UNKNOWN_TEMPLATE_ID"
