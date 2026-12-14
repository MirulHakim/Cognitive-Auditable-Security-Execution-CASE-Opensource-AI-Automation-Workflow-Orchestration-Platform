"""C4.4 — different rows with similar wording are still handled safely.

The duplicate guard catches identical content. A wider similarity guard was
tried and removed: it changed no dev or validation case and refused a valid pair
that differs only by a selection condition. These tests keep the boundaries that
do hold: identical rows are ambiguous in every language, genuinely different
rows stay selectable, and concurrent calls stay isolated.

All tests use stubs; no model is called.
"""

from __future__ import annotations

import asyncio

import pytest

from src.ai_intent.matcher import (
    AMBIGUOUS_MATCH,
    NO_MATCH,
    _content_signature,
    match_template,
)

from . import c44_dataset as dataset


def _template(
    template_id: str,
    name: str,
    purpose: str,
    steps: list[tuple[str, str, str, str]],
) -> dict:
    return {
        "templateId": template_id,
        "name": name,
        "purpose": purpose,
        "version": 1,
        "steps": [
            {
                "id": f"s{index}",
                "name": step_name,
                "type": step_type,
                "description": description,
                "config": {"instruction": instruction} if instruction else {},
            }
            for index, (step_name, step_type, description, instruction) in enumerate(steps)
        ],
        "isActive": True,
        "reviewStatus": "APPROVED",
        "templateHash": "a" * 64,
    }


class _Choice:
    model_name = "stub"

    def __init__(self, template_id: str, confidence: float = 0.95) -> None:
        self.template_id = template_id
        self.confidence = confidence

    async def generate_json(self, *args, **kwargs):
        return {"templateId": self.template_id, "confidence": self.confidence}


LEAVE_STEPS = [
    ("Leave form intake", "intake", "Read the uploaded leave application form.", ""),
    (
        "Check leave balance",
        "validation",
        "Check the employee id and the requested leave dates.",
        "Check the annual leave balance against the leave policy.",
    ),
    ("Manager review", "review", "A manager approves or rejects the leave.", ""),
    (
        "Decision letter",
        "document",
        "Write the leave decision letter for the employee.",
        "",
    ),
]


@pytest.mark.anyio
async def test_identical_rows_are_ambiguous_in_malay() -> None:
    templates = [
        dict(item)
        for item in dataset.TEMPLATES
        if item["templateId"] in {"travel_a", "travel_b"}
    ]
    result = await match_template(
        "Saya perlu travel ke Johor untuk urusan kerja",
        templates,
        _Choice("travel_a", 0.97),
    )

    assert result.status == NO_MATCH
    assert result.template_id is None
    assert result.reason_code == AMBIGUOUS_MATCH


@pytest.mark.anyio
async def test_identical_rows_are_ambiguous_in_mixed_language() -> None:
    templates = [
        dict(item)
        for item in dataset.TEMPLATES
        if item["templateId"] in {"travel_a", "travel_b"}
    ]
    result = await match_template(
        "Saya nak book travel untuk site visit minggu depan",
        templates,
        _Choice("travel_b", 0.95),
    )

    assert result.status == NO_MATCH
    assert result.reason_code == AMBIGUOUS_MATCH


@pytest.mark.anyio
async def test_same_name_with_different_steps_stays_selectable() -> None:
    leave = _template(
        "leave_steps",
        "Staff Leave Application",
        "Handle staff leave applications and send a decision letter.",
        LEAVE_STEPS,
    )
    travel = _template(
        "same_name_travel",
        "Staff Leave Application",
        "Handle staff travel requests and book flights and hotels.",
        [
            ("Travel intake", "intake", "Read the travel request form.", ""),
            (
                "Book flight",
                "validation",
                "Check the travel dates and destination.",
                "Reserve a flight and a hotel for the traveller.",
            ),
            ("Finance review", "review", "A finance officer approves the travel cost.", ""),
        ],
    )

    result = await match_template(
        "Please approve my annual leave next week",
        [leave, travel],
        _Choice("leave_steps", 0.95),
    )

    assert result.status == "MATCH"
    assert result.template_id == "leave_steps"


@pytest.mark.anyio
async def test_same_steps_with_different_purpose_stays_selectable() -> None:
    shared_steps = [
        ("Request intake", "intake", "Read the submitted request form.", ""),
        ("Check details", "validation", "Check the leave dates and employee id.", ""),
        ("Manager review", "review", "A manager approves or rejects the request.", ""),
    ]
    leave = _template(
        "leave_purpose",
        "Staff Request",
        "Handle staff leave applications and send a decision letter.",
        shared_steps,
    )
    training = _template(
        "training_purpose",
        "Staff Request",
        "Register staff for a training course and send the joining details.",
        shared_steps,
    )

    result = await match_template(
        "I want to apply for annual leave for three days",
        [leave, training],
        _Choice("leave_purpose", 0.95),
    )

    assert result.status == "MATCH"
    assert result.template_id == "leave_purpose"


@pytest.mark.anyio
async def test_a_unique_choice_wins_against_the_whole_catalogue() -> None:
    result = await match_template(
        "I want to apply for annual leave next week",
        dataset.TEMPLATES,
        _Choice("leave", 0.95),
    )

    assert result.status == "MATCH"
    assert result.template_id == "leave"
    assert result.reason_code is None


@pytest.mark.anyio
async def test_a_unique_maintenance_choice_wins_against_the_whole_catalogue() -> None:
    result = await match_template(
        "The air conditioner in the office is broken and the room is hot",
        dataset.TEMPLATES,
        _Choice("maintenance", 0.95),
    )

    assert result.status == "MATCH"
    assert result.template_id == "maintenance"


@pytest.mark.anyio
async def test_an_unknown_id_is_still_refused() -> None:
    result = await match_template(
        "I want to apply for annual leave next week",
        dataset.TEMPLATES,
        _Choice("not-a-template", 0.99),
    )

    assert result.template_id != "not-a-template"


class _EchoCatalogue:
    """Returns the id of the first template in the prompt it receives."""

    model_name = "stub"

    def __init__(self) -> None:
        self.active = 0
        self.peak = 0

    async def generate_json(self, prompt: str, *args, **kwargs):
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0)
            marker = '"id": "'
            start = prompt.index(marker) + len(marker)
            template_id = prompt[start : prompt.index('"', start)]
            return {"templateId": template_id, "confidence": 0.95}
        finally:
            self.active -= 1


@pytest.mark.anyio
async def test_concurrent_calls_keep_their_own_candidate_list() -> None:
    llm = _EchoCatalogue()
    cases = [
        (item["templateId"], item["templateId"], item)
        for item in dataset.TEMPLATES
        if item["templateId"] in {"leave", "maintenance", "room", "pothole"}
    ]
    requests = {
        "leave": "I want to apply for annual leave next week",
        "maintenance": "The air conditioner in the office is broken and warm",
        "room": "Book the meeting room for Thursday afternoon",
        "pothole": "There is a deep pothole on the entrance road",
    }

    results = await asyncio.gather(
        *[
            match_template(requests[template_id], [template], llm)
            for template_id, _expected, template in cases
        ]
    )

    assert [result.template_id for result in results] == [
        template_id for template_id, _expected, _template in cases
    ]
    assert llm.peak > 1


@pytest.mark.anyio
async def test_identical_wording_with_different_step_ids_is_not_rejected() -> None:
    """Documents the exact-comparison limit: step ids are part of the signature.

    Two workflows with the same name, the same purpose and the same step content,
    but different step ids, are not treated as duplicates. This test records the
    boundary so no document can claim semantic duplicate detection.
    """
    purpose = "Handle staff travel requests and book transport."
    steps = [
        ("Check travel details", "validation", "Check the dates and the destination.", ""),
        ("Manager review", "review", "A manager approves the trip.", ""),
    ]
    first = _template("travel_x", "Travel Request", purpose, steps)
    second = _template("travel_y", "Travel Request", purpose, steps)
    for step in second["steps"]:
        step["id"] = f"copy-{step['id']}"

    assert _content_signature(first) != _content_signature(second)

    result = await match_template(
        "Please check the travel details and approve the travel request",
        [first, second],
        _Choice("travel_x", 0.97),
    )

    # Known limit, not a desired end state. If this assertion changes, the guard
    # became wider and the reports must be corrected with it.
    assert result.status == "MATCH"
    assert result.template_id == "travel_x"
