"""C4.2 — template-purpose-aware matching.

Purpose is optional extra evidence: it says what the workflow is designed to
accomplish and which kind of request it handles. These tests prove that it
reaches the prompt, carries weight in the deterministic fallback, supplements
the step content instead of replacing it, and that an AI-drafted purpose is
kept only when the request supports it.

Every LLM is a stub. No live model call is made.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager

import pytest
from pydantic import ValidationError

from src.ai_intent.drafter import build_prompt, grounded_purpose
from src.ai_intent.matcher import (
    AMBIGUOUS_MATCH,
    NO_MATCH,
    _grounding,
    _prefer_content_winner,
    _tokens,
    _weighted_template,
    build_match_prompt,
    match_template,
    match_tokens,
)
from src.security.models import CurrentUser, Role
from src.workflow.config import get_workflow_settings
from src.workflow.schemas import CreateTemplateRequest
from src.workflow.template_service import TemplateService, compute_template_hash

WS = get_workflow_settings().workspace_id
STEPS = [
    {
        "id": "s1",
        "name": "Human Review",
        "type": "notification",
        "description": "An officer checks the case.",
        "config": {},
    }
]


def _template(
    template_id: str,
    name: str,
    *,
    purpose: str | None,
    steps: list[dict] | None = None,
) -> dict:
    return {
        "templateId": template_id,
        "name": name,
        "purpose": purpose,
        "version": 1,
        "steps": steps if steps is not None else [dict(STEPS[0])],
        "isActive": True,
        "reviewStatus": "APPROVED",
        "templateHash": "a" * 64,
    }


def _catalogue(prompt: str) -> list[dict]:
    start = prompt.index("Templates:\n") + len("Templates:\n")
    end = prompt.index("\n\nRequest:")
    return json.loads(prompt[start:end])


# ---------------------------------------------------------------------------
# Prompt content
# ---------------------------------------------------------------------------


def test_prompt_carries_each_template_purpose():
    prompt = build_match_prompt(
        "Staff leave application",
        [_template("A", "Leave request", purpose="Handle staff leave applications.")],
    )

    entry = _catalogue(prompt)[0]
    assert entry["purpose"] == "Handle staff leave applications."
    assert "purpose" in prompt.lower()
    # Purpose must be described as evidence together with the steps.
    assert "never\ninstead of them" in prompt or "instead of them" in prompt


def test_prompt_leaves_the_key_out_when_a_template_has_no_purpose():
    prompt = build_match_prompt("Staff leave application", [_template("A", "Leave request", purpose=None)])

    assert "purpose" not in _catalogue(prompt)[0]


def test_purpose_does_not_replace_step_content_in_the_prompt():
    template = _template(
        "A",
        "Leave request",
        purpose="Handle staff leave applications.",
        steps=[
            {
                "id": "s1",
                "name": "Read the letter",
                "type": "intake",
                "description": "Read the uploaded leave letter.",
                "config": {"acceptedFileTypes": ["pdf"]},
            }
        ],
    )

    entry = _catalogue(build_match_prompt("Staff leave application", [template]))[0]

    assert entry["purpose"] == "Handle staff leave applications."
    assert entry["steps"][0]["name"] == "Read the letter"
    assert entry["steps"][0]["acceptedFileTypes"] == ["pdf"]


# ---------------------------------------------------------------------------
# Deterministic fallback
# ---------------------------------------------------------------------------


def test_purpose_separates_two_workflows_that_share_a_name_and_steps():
    """Without purpose these rows are an ambiguity; purpose decides them."""
    leave = _template(
        "A",
        "Request Handling",
        purpose="Handle staff leave applications and send a decision letter.",
    )
    repair = _template(
        "B",
        "Request Handling",
        purpose="Report a broken air conditioner and dispatch a repair team.",
    )

    result = match_tokens("Staff leave application for three days", [leave, repair])

    assert result.matched
    assert result.template_id == "A"


def test_purpose_adds_evidence_to_the_fallback_score():
    """With the same steps, a purpose raises the score; it does not replace them."""
    request = "Staff leave application"
    steps = [
        {
            "id": "s1",
            "name": "Read the leave letter",
            "type": "intake",
            "description": "Read the attached leave application letter.",
            "config": {},
        }
    ]
    with_purpose = _template("A", "Case", purpose="Handle staff leave applications.", steps=steps)
    steps_only = _template("A", "Case", purpose=None, steps=steps)

    scored = match_tokens(request, [with_purpose])
    baseline = match_tokens(request, [steps_only])

    assert scored.matched and baseline.matched
    assert float(scored.confidence) > float(baseline.confidence)


def test_a_template_without_purpose_still_matches_as_before():
    template = _template(
        "A",
        "Maintenance request",
        purpose=None,
        steps=[
            {
                "id": "s1",
                "name": "Read the complaint",
                "type": "intake",
                "description": "Read the maintenance complaint form.",
                "config": {},
            }
        ],
    )

    result = match_tokens("Maintenance complaint about a broken air conditioner", [template])

    assert result.matched
    assert result.template_id == "A"


# ---------------------------------------------------------------------------
# Purpose coverage: exact, Malay, English and equivalent wording
# ---------------------------------------------------------------------------


def test_an_exact_purpose_match_is_selected():
    purpose = "Handle staff leave applications and send a decision letter."

    result = match_tokens(purpose, [_template("A", "Case", purpose=purpose)])

    assert result.matched
    assert result.template_id == "A"


def test_a_malay_purpose_matches_an_english_request():
    template = _template(
        "A",
        "Case",
        purpose=(
            "Mengendalikan permohonan cuti kakitangan dan menghantar surat keputusan."
        ),
    )

    result = match_tokens("Staff leave application", [template])

    assert result.matched
    assert result.template_id == "A"


def test_an_english_purpose_matches_a_malay_request():
    template = _template(
        "A",
        "Case",
        purpose="Handle staff leave applications and send a decision letter.",
    )

    result = match_tokens("Permohonan cuti kakitangan", [template])

    assert result.matched
    assert result.template_id == "A"


def test_different_wording_with_the_same_meaning_matches():
    template = _template(
        "A",
        "Case",
        purpose="Handle air conditioning repair and dispatch a facilities team.",
    )

    result = match_tokens("The aircon has a fault.", [template])

    assert result.matched
    assert result.template_id == "A"


# ---------------------------------------------------------------------------
# Purpose must not overpower workflow content
# ---------------------------------------------------------------------------


def test_purpose_cannot_overturn_clearly_better_workflow_content():
    broad = _template("broad", "Case", purpose="Handle staff leave applications.")
    strict = _template("strict", "Case", purpose="Handle staff requests.")
    full = [(0.90, broad, {}), (0.40, strict, {})]
    content = [(0.65, strict, {}), (0.05, broad, {})]

    ordered = _prefer_content_winner(full, content)

    assert ordered[0][1] is strict


def test_purpose_decides_a_near_tie_between_equal_content():
    leave = _template("leave", "Case", purpose="Handle staff leave applications.")
    invoice = _template("invoice", "Case", purpose="Handle supplier invoices.")
    full = [(0.62, leave, {}), (0.60, invoice, {})]
    content = [(0.55, invoice, {}), (0.50, leave, {})]

    ordered = _prefer_content_winner(full, content)

    assert ordered[0][1] is leave


def test_similar_purposes_with_incompatible_requirements_pick_the_compatible_one():
    leave = _template(
        "leave",
        "Case",
        purpose="Handle staff leave applications.",
        steps=[
            {
                "id": "s1",
                "name": "Check leave details",
                "type": "notification",
                "description": "Read the staff leave application and employee id.",
                "config": {"requiredFields": ["employee_id"]},
            }
        ],
    )
    invoice = _template(
        "invoice",
        "Case",
        purpose="Handle staff leave applications.",
        steps=[
            {
                "id": "s1",
                "name": "Check the invoice",
                "type": "notification",
                "description": "Check the supplier invoice number.",
                "config": {"requiredFields": ["invoice_number"]},
            }
        ],
    )

    result = match_tokens(
        "I need leave for three days. My employee id is 12345.", [leave, invoice]
    )

    assert result.matched
    assert result.template_id == "leave"


class _NameLlm:
    """A model that names one template with high confidence."""

    model_name = "qwen3.5:9b"

    def __init__(self, template_id: str) -> None:
        self._template_id = template_id

    async def generate_json(self, *args, **kwargs):
        return {
            "templateId": self._template_id,
            "confidence": 0.99,
            "intentLabel": "leave application",
            "reason": "The purpose matches.",
        }


@pytest.mark.anyio
async def test_an_ai_choice_grounded_only_in_purpose_is_not_used():
    purpose_only = _template(
        "purpose-only",
        "Invoice desk",
        purpose="Handle staff leave applications.",
        steps=[
            {
                "id": "s1",
                "name": "Check the invoice",
                "type": "notification",
                "description": "Check the supplier invoice number.",
                "config": {"requiredFields": ["invoice_number"]},
            }
        ],
    )
    content = _template(
        "content",
        "Staff leave application",
        purpose=None,
        steps=[
            {
                "id": "s1",
                "name": "Read the staff leave application",
                "type": "intake",
                "description": "Read the staff leave application letter.",
                "config": {},
            }
        ],
    )

    result = await match_template(
        "Staff leave application",
        [purpose_only, content],
        _NameLlm("purpose-only"),
    )

    # Purpose alone cannot validate the model's choice; deterministic checks win.
    assert result.template_id != "purpose-only"


def test_purpose_alone_does_not_ground_an_ai_choice():
    template = _template(
        "A",
        "Invoice desk",
        purpose="Handle staff leave applications.",
        steps=[
            {
                "id": "s1",
                "name": "Check the invoice",
                "type": "notification",
                "description": "Check the supplier invoice number.",
                "config": {"requiredFields": ["invoice_number"]},
            }
        ],
    )

    weighted = _weighted_template(template, include_purpose=False)
    shared, strongest = _grounding(_tokens("Staff leave application"), weighted)

    assert shared == 0
    assert strongest == 0


# ---------------------------------------------------------------------------
# Ambiguity and no-match
# ---------------------------------------------------------------------------


def test_identical_purposes_and_steps_are_ambiguous():
    first = _template("A", "Case", purpose="Handle staff leave applications.")
    second = _template("B", "Case", purpose="Handle staff leave applications.")

    result = match_tokens("Staff leave application", [first, second])

    assert not result.matched
    assert result.reason_code == AMBIGUOUS_MATCH


def test_an_unrelated_request_is_no_match_even_with_a_purpose():
    template = _template(
        "A", "Case", purpose="Handle staff leave applications and send a letter."
    )

    result = match_tokens("The printer prints blank pages.", [template])

    assert result.status == NO_MATCH


# ---------------------------------------------------------------------------
# Drafter grounding
# ---------------------------------------------------------------------------


def test_drafter_prompt_asks_for_a_grounded_purpose():
    prompt = build_prompt("Handle a staff leave application.", [{"type": "notification"}])

    assert '"purpose"' in prompt
    assert "never invent a purpose" in prompt.lower()


@pytest.mark.parametrize(
    "purpose, expected",
    [
        ("Handle staff leave applications.", True),
        ("Maintenance requests for a broken air conditioner.", False),
        ("Process invoices and payments.", False),
        ("", False),
    ],
)
def test_grounded_purpose_uses_only_the_request(purpose: str, expected: bool):
    request = "Draft a workflow that reviews a staff leave application and writes a reply."

    assert grounded_purpose(purpose, request) is expected


# ---------------------------------------------------------------------------
# Storage: validation, hashing and AI drafts
# ---------------------------------------------------------------------------


def test_purpose_shorter_than_ten_characters_is_refused():
    with pytest.raises(ValidationError):
        CreateTemplateRequest.model_validate(
            {"name": "Leave", "purpose": "short", "steps": STEPS}
        )


def test_an_empty_purpose_is_stored_as_no_purpose():
    request = CreateTemplateRequest.model_validate(
        {"name": "Leave", "purpose": "   ", "steps": STEPS}
    )

    assert request.purpose is None


def test_purpose_changes_the_template_hash():
    legacy = compute_template_hash(STEPS)
    with_purpose = compute_template_hash(STEPS, "Handle staff leave applications.")

    assert with_purpose != legacy
    # A purpose-free template keeps the pre-C4.2 hash, so old rows stay valid.
    assert compute_template_hash(STEPS, None) == legacy


class _StubLlm:
    model_name = "qwen3.5:9b"

    def __init__(self, value: dict) -> None:
        self._value = value

    async def generate_json(self, *args, **kwargs):
        return self._value

    async def generate_text(self, *args, **kwargs):
        return "stub"


class _FakeDb:
    @asynccontextmanager
    async def transaction(self):
        yield None


class _FakeTemplates:
    def __init__(self) -> None:
        self.created: list[dict] = []

    async def create(self, **kwargs):
        self.created.append(kwargs)
        return {
            "templateId": "tpl-1",
            "name": kwargs["name"],
            "purpose": kwargs.get("purpose"),
            "version": 1,
            "steps": kwargs["steps"],
            "origin": kwargs["origin"],
            "reviewStatus": "PENDING",
            "isActive": False,
            "templateHash": kwargs["template_hash"],
        }


def _user() -> CurrentUser:
    return CurrentUser(
        user_id="u-1",
        role=Role.OPERATOR,
        workspace_id=WS,
        email="u@example.com",
        display_name="U",
    )


def _service(value: dict) -> tuple[TemplateService, _FakeTemplates]:
    templates = _FakeTemplates()
    return TemplateService(_FakeDb(), templates, _StubLlm(value)), templates


@pytest.mark.anyio
async def test_a_grounded_drafted_purpose_is_stored():
    service, templates = _service(
        {
            "name": "Leave reply",
            "purpose": "Handle staff leave applications and send a decision letter.",
            "steps": STEPS,
        }
    )

    await service.generate(
        "Draft a workflow that reviews a staff leave application and writes a reply.",
        _user(),
    )

    assert templates.created[0]["purpose"] == (
        "Handle staff leave applications and send a decision letter."
    )


@pytest.mark.anyio
async def test_an_invented_drafted_purpose_is_dropped():
    service, templates = _service(
        {
            "name": "Leave reply",
            "purpose": "Process supplier invoices and reconcile payments.",
            "steps": STEPS,
        }
    )

    result = await service.generate(
        "Draft a workflow that reviews a staff leave application and writes a reply.",
        _user(),
    )

    assert templates.created[0]["purpose"] is None
    assert result["template"]["purpose"] is None
