"""C4.3 — semantic matching, calibration and purpose grounding.

Every test is deterministic. The model is stubbed or absent; no live Ollama call
is made and no test depends on a network.
"""

from __future__ import annotations

import pytest

from src.ai_intent.concepts import WORD_CONCEPTS, tokenise
from src.ai_intent.drafter import build_prompt, grounded_purpose
from src.ai_intent.matcher import (
    AMBIGUOUS_MATCH,
    MATCH_THRESHOLD,
    MODEL_CONFIDENCE_THRESHOLD,
    NO_MATCH,
    TOKEN_METHOD,
    build_match_prompt,
    match_template,
    match_tokens,
)

from . import c43_dataset as dataset

HASH = "a" * 64


def _step(name: str, step_type: str, description: str = "", config: dict | None = None) -> dict:
    return {
        "id": name.lower().replace(" ", "-"),
        "name": name,
        "type": step_type,
        "description": description,
        "config": config or {},
    }


def _template(
    template_id: str,
    name: str,
    purpose: str | None,
    steps: list[dict],
) -> dict:
    return {
        "templateId": template_id,
        "name": name,
        "purpose": purpose,
        "version": 1,
        "steps": steps,
        "isActive": True,
        "reviewStatus": "APPROVED",
        "templateHash": HASH,
    }


def _leave() -> dict:
    return _template(
        "leave",
        "Staff Leave Application",
        "Handle staff leave applications, check the leave balance and send a decision letter.",
        [
            _step("Leave form intake", "intake", "Read the uploaded leave application form."),
            _step("Check leave details", "validation",
                  "Check the employee id and the requested leave dates."),
            _step("Manager review", "review", "A manager approves or rejects the leave."),
        ],
    )


def _maintenance() -> dict:
    return _template(
        "maintenance",
        "Facilities Maintenance Request",
        "Handle complaints about broken facilities and dispatch a repair team.",
        [
            _step("Complaint intake", "intake", "Read the photograph of the broken facility."),
            _step("Check the fault", "validation",
                  "Check the building location and the fault details."),
            _step("Choose the repair team", "llm_agent", "",
                  {"instruction": "Fix the air conditioner or other fault."}),
        ],
    )


def _itaccess() -> dict:
    return _template(
        "itaccess",
        "IT Access Request",
        "Grant an employee access to a system after manager approval.",
        [
            _step("Check the request", "validation",
                  "Check the employee id and the system name."),
            _step("Manager approval", "review", "The manager approves the system access."),
        ],
    )


def _room() -> dict:
    return _template(
        "room",
        "Meeting Room Booking",
        "Book a meeting room for a requested date and time and confirm the booking.",
        [
            _step("Check booking details", "validation",
                  "Check the requested meeting date and time."),
            _step("Find a free room", "db_query", "Find a free meeting room."),
        ],
    )


# ---------------------------------------------------------------------------
# Malay, English and mixed-language semantic matching
# ---------------------------------------------------------------------------


def test_malay_access_request_matches_english_it_template():
    """'akses' and 'sistem' survive the plural normaliser and map to English."""
    result = match_tokens(
        "Sistem kewangan tidak membenarkan saya masuk, saya perlu akses",
        [_itaccess(), _leave(), _maintenance()],
    )

    assert result.template_id == "itaccess"


def test_malay_course_registration_keeps_the_kursus_concept():
    """A Malay word ending in 's' must still reach WORD_CONCEPTS."""
    assert "course" in tokenise("kursus keselamatan")
    assert WORD_CONCEPTS["kursus"] == "course training"


def test_english_paraphrase_matches_the_cooling_workflow():
    """'cooling unit' means the same as 'air conditioner' for routing."""
    result = match_tokens(
        "The air conditioning has stopped cooling the office", dataset.TEMPLATES
    )

    assert result.template_id == "maintenance"


def test_mixed_language_request_matches_the_booking_workflow():
    result = match_tokens(
        "Meeting room booking untuk petang ini, please confirm",
        [_room(), _leave(), _itaccess()],
    )

    assert result.template_id == "room"


def test_time_off_paraphrase_is_not_a_false_positive():
    """A concept expansion must not make an unrelated workflow match."""
    result = match_tokens("Order lunch for the team tomorrow", [_leave(), _maintenance()])

    assert result.status == NO_MATCH
    assert result.reason_code != AMBIGUOUS_MATCH


# ---------------------------------------------------------------------------
# Purpose grounding
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "purpose, user_request",
    [
        (
            "Handle staff time-off requests and send a decision letter.",
            "Draft a workflow for employee vacation requests and an approval letter.",
        ),
        (
            "Manage requests from staff who need time away from work.",
            "Create a workflow when an employee asks for five days off work.",
        ),
        (
            "Handle complaints about a broken cooling unit and send a repair team.",
            "Draft a workflow for a faulty air conditioner in the office.",
        ),
        (
            "Process a supplier bill and record the outgoing payment.",
            "Create a workflow to handle an invoice from a vendor and settle it.",
        ),
    ],
)
def test_valid_paraphrase_grounds_a_drafted_purpose(purpose: str, user_request: str):
    assert grounded_purpose(purpose, user_request) is True


@pytest.mark.parametrize(
    "purpose, user_request",
    [
        (
            "Process supplier invoices and reconcile payments.",
            "Draft a workflow that reviews a staff leave application and writes a reply.",
        ),
        (
            "Book flights and hotels for business travel.",
            "Create a workflow to check a damaged road and notify public works.",
        ),
        ("", "Draft a workflow that reviews a staff leave application."),
    ],
)
def test_invented_purpose_is_still_refused(purpose: str, user_request: str):
    assert grounded_purpose(purpose, user_request) is False


def test_a_purpose_alone_cannot_validate_a_model_choice():
    """The drafter prompt and the matcher both keep purpose as support only."""

    prompt = build_match_prompt("Staff leave application", [_leave()])
    assert "never\ninstead of them" in prompt or "instead of them" in prompt

    drafter_prompt = build_prompt("Handle a staff leave application.", [{"type": "notification"}])
    assert "never invent a purpose" in drafter_prompt.lower()


# ---------------------------------------------------------------------------
# Ranking guards
# ---------------------------------------------------------------------------


def test_incompatible_workflow_steps_keep_the_content_winner():
    """Purpose text cannot lift a workflow whose steps do not fit."""
    leave = _leave()
    leave["purpose"] = "Handle leave applications."
    invoice = _template(
        "invoice",
        "Invoice desk",
        "Handle leave applications.",
        [_step("Check the invoice", "validation", "Check the supplier invoice number.")],
    )

    result = match_tokens("I need leave for three days, my employee id is 12345", [leave, invoice])

    assert result.template_id == "leave"


def test_identical_candidates_are_ambiguous():
    travel = [item for item in dataset.TEMPLATES if item["templateId"].startswith("travel_")]

    result = match_tokens("I need approval for my travel request", travel)

    assert result.status == NO_MATCH
    assert result.reason_code == AMBIGUOUS_MATCH


def test_legacy_template_without_purpose_still_matches():
    legacy = _template(
        "legacy",
        "Monthly Report Generation",
        None,
        [
            _step("Report intake", "intake", "Read the monthly sales report."),
            _step("Extract the tables", "llm_agent", "",
                  {"instruction": "Extract the tables and totals from the report."}),
        ],
    )

    result = match_tokens("Generate the monthly sales report as a document", [legacy])

    assert result.template_id == "legacy"


# ---------------------------------------------------------------------------
# Confidence behaviour
# ---------------------------------------------------------------------------


def test_threshold_is_the_documented_evaluated_value():
    assert MATCH_THRESHOLD == 0.15


def test_a_weak_match_below_the_threshold_stays_no_match():
    """Three shared words are not enough when the weighted score is too low."""
    result = match_tokens(
        "Please approve the purchase of new chairs for the office", dataset.TEMPLATES
    )

    # The displayed value is rounded to two decimals, so it can equal the
    # threshold while the raw score is just below it.
    assert result.status == NO_MATCH
    assert not result.matched


def test_token_confidence_is_marked_as_lexical():
    result = match_tokens("Staff leave application", [_leave()])

    assert result.matched
    assert result.method == TOKEN_METHOD
    assert result.confidence == f"{float(result.confidence):.2f}"


# ---------------------------------------------------------------------------
# C4.3 follow-up: the lexical score and the model confidence have separate
# floors. A model answer is never accepted because the lexical bar is low.
# ---------------------------------------------------------------------------


def test_the_two_confidence_floors_are_separate_constants():
    assert MATCH_THRESHOLD == 0.15
    assert MODEL_CONFIDENCE_THRESHOLD == 0.20


@pytest.mark.anyio
async def test_a_model_confidence_equal_to_the_match_threshold_is_rejected():
    result = await match_template(
        "Staff leave application",
        [_leave(), _maintenance()],
        _BrokenLlm({"templateId": "leave", "confidence": 0.15}),
    )

    assert result.status == NO_MATCH
    assert result.reason_code == "BELOW_THRESHOLD"
    assert result.method == "LLM"


@pytest.mark.anyio
async def test_a_model_confidence_just_below_its_own_floor_is_rejected():
    result = await match_template(
        "Staff leave application",
        [_leave(), _maintenance()],
        _BrokenLlm({"templateId": "leave", "confidence": 0.19}),
    )

    assert result.status == NO_MATCH
    assert result.reason_code == "BELOW_THRESHOLD"


@pytest.mark.anyio
async def test_a_model_confidence_at_its_own_floor_is_still_grounded():
    result = await match_template(
        "Staff leave application",
        [_leave(), _maintenance()],
        _BrokenLlm({"templateId": "leave", "confidence": 0.20}),
    )

    assert result.matched
    assert result.template_id == "leave"
    assert result.method == "LLM"
    # A model estimate at its floor is accepted; the reported score is evidence.
    assert result.model_confidence == "0.20"
    assert 0.0 <= float(result.confidence) <= 1.0
    assert result.confidence != result.model_confidence


@pytest.mark.anyio
@pytest.mark.parametrize("match_threshold", [0.01, 0.05, 0.50])
async def test_the_match_threshold_does_not_move_the_model_floor(
    monkeypatch, match_threshold
):
    monkeypatch.setattr("src.ai_intent.matcher.MATCH_THRESHOLD", match_threshold)

    rejected = await match_template(
        "Staff leave application",
        [_leave(), _maintenance()],
        _BrokenLlm({"templateId": "leave", "confidence": 0.15}),
    )
    accepted = await match_template(
        "Staff leave application",
        [_leave(), _maintenance()],
        _BrokenLlm({"templateId": "leave", "confidence": 0.20}),
    )

    assert rejected.status == NO_MATCH
    assert rejected.reason_code == "BELOW_THRESHOLD"
    assert accepted.template_id == "leave"


@pytest.mark.anyio
@pytest.mark.parametrize("model_floor", [0.01, 0.99])
async def test_the_model_floor_does_not_move_deterministic_matching(
    monkeypatch, model_floor
):
    before = match_tokens("Staff leave application", [_leave(), _maintenance()])

    monkeypatch.setattr("src.ai_intent.matcher.MODEL_CONFIDENCE_THRESHOLD", model_floor)
    after = match_tokens("Staff leave application", [_leave(), _maintenance()])

    assert (before.status, before.template_id, before.confidence) == (
        after.status,
        after.template_id,
        after.confidence,
    )
    assert after.template_id == "leave"


@pytest.mark.anyio
async def test_the_separate_model_floor_does_not_weaken_grounding():
    """A high model confidence still needs content support."""
    result = await match_template(
        "Order lunch for the team tomorrow",
        [_leave(), _maintenance()],
        _BrokenLlm({"templateId": "leave", "confidence": 0.99}),
    )

    assert result.status == NO_MATCH
    assert result.reason_code == "NO_TOKEN_GROUNDING"


@pytest.mark.anyio
async def test_missing_model_confidence_falls_back_to_the_lexical_baseline():
    request = "Staff leave application"
    templates = [_leave(), _maintenance()]
    baseline = match_tokens(request, templates)

    result = await match_template(
        request, templates, _BrokenLlm({"templateId": "leave"})
    )

    assert baseline.matched and baseline.template_id == "leave"
    assert result.matched and result.method == TOKEN_METHOD
    assert result.template_id == baseline.template_id
    assert result.confidence == baseline.confidence
    assert result.similarity == baseline.similarity
    assert result.model_confidence is None
    assert result.fallback_reason == "OLLAMA_INVALID_JSON"


@pytest.mark.anyio
async def test_malformed_model_confidence_falls_back_to_the_lexical_baseline():
    request = "Staff leave application"
    templates = [_leave(), _maintenance()]
    baseline = match_tokens(request, templates)

    result = await match_template(
        request,
        templates,
        _BrokenLlm({"templateId": "leave", "confidence": "high"}),
    )

    assert baseline.matched and baseline.template_id == "leave"
    assert result.matched and result.method == TOKEN_METHOD
    assert result.template_id == baseline.template_id
    assert result.confidence == baseline.confidence
    assert result.similarity == baseline.similarity
    assert result.model_confidence is None
    assert result.fallback_reason == "OLLAMA_INVALID_JSON"


# ---------------------------------------------------------------------------
# LLM unavailable or malformed: the lexical fallback answers
# ---------------------------------------------------------------------------


class _BrokenLlm:
    model_name = "stub"

    def __init__(self, value=None, error: str | None = None) -> None:
        self.value = value
        self.error = error

    async def generate_json(self, *args, **kwargs):
        if self.error:
            from src.ai_intent.llm import LlmUnavailable

            raise LlmUnavailable(self.error)
        return self.value


@pytest.mark.anyio
async def test_llm_unavailable_falls_back_to_tokens():
    result = await match_template(
        "Staff leave application", [_leave(), _maintenance()], _BrokenLlm(error="OLLAMA_TIMEOUT")
    )

    assert result.matched
    assert result.template_id == "leave"
    assert result.method == TOKEN_METHOD


@pytest.mark.anyio
@pytest.mark.parametrize("value", ["not json", [], {"templateId": None, "confidence": "high"}])
async def test_malformed_model_answer_falls_back_or_refuses_safely(value):
    result = await match_template("Staff leave application", [_leave(), _maintenance()], _BrokenLlm(value))

    # A malformed answer must never invent a template.
    if result.matched:
        assert result.template_id == "leave"


@pytest.mark.anyio
async def test_no_model_configured_uses_the_lexical_fallback():
    result = await match_template("The air conditioner is broken, send a repair team",
                                  [_leave(), _maintenance()], None)

    assert result.template_id == "maintenance"
    assert result.method == TOKEN_METHOD
