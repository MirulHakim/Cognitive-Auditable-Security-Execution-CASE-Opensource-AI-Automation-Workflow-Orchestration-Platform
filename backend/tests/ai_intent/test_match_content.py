"""C4.1 — matching uses the workflow's actual step content.

These tests are read-only with respect to the production model: every LLM is a
stub. They prove the prompt content, the safe configuration allow-list, the
removal of the 12-step cap, the weighted fallback, ambiguity handling and the
lifecycle filter.
"""

from __future__ import annotations

import json

import pytest

from src.ai_intent.llm import LlmUnavailable
from src.ai_intent.matcher import (
    AMBIGUOUS_MATCH,
    LLM_METHOD,
    NO_ACTIVE_TEMPLATES,
    TOKEN_METHOD,
    build_match_prompt,
    match_template,
    match_tokens,
)

HASH = "a" * 64


def _step(
    index: int,
    name: str,
    step_type: str,
    description: str = "",
    config: dict | None = None,
) -> dict:
    return {
        "id": f"s{index}",
        "name": name,
        "type": step_type,
        "description": description,
        "config": config or {},
    }


def _template(
    template_id: str,
    name: str,
    steps: list[dict],
    *,
    active: bool = True,
    status: str = "APPROVED",
    archived: bool = False,
) -> dict:
    return {
        "templateId": template_id,
        "name": name,
        "version": 1,
        "steps": steps,
        "isActive": active,
        "reviewStatus": status,
        "archivedAt": "2026-12-01T00:00:00.000Z" if archived else None,
        "templateHash": HASH,
    }


def _catalogue(prompt: str) -> list[dict]:
    start = prompt.index("Templates:\n") + len("Templates:\n")
    end = prompt.index("\n\nRequest:")
    return json.loads(prompt[start:end])


def _maintenance_templates() -> tuple[dict, dict]:
    a = _template(
        "A",
        "Maintenance Request",
        [
            _step(0, "File Intake", "intake", "Read the uploaded complaint form.",
                  {"acceptedFileTypes": ["pdf", "jpg"]}),
            _step(1, "Check Information", "validation", "Check the location and fault details.",
                  {"requiredFields": ["location", "fault_type"]}),
            _step(2, "AI Thinker", "llm_agent", "Decide the maintenance action and team.",
                  {"instruction": "Decide the maintenance action and which facilities team should go."}),
            _step(3, "Human Review", "review"),
            _step(4, "Send Message", "gmail", "Notify the facilities team.",
                  {"instruction": "Send a maintenance notification to the facilities team."}),
        ],
    )
    b = _template(
        "B",
        "Maintenance Request",
        [
            _step(0, "File Intake", "intake", "Read the uploaded maintenance report."),
            _step(1, "AI Thinker", "llm_agent", "Extract the report data.",
                  {"instruction": "Extract tables and totals from the uploaded report."}),
            _step(2, "Document Generator", "document", "Generate a report from the extraction.",
                  {"outputFormat": "DOCX"}),
        ],
    )
    return a, b


class _StubLlm:
    model_name = "stub-model"

    def __init__(self, value=None, error: str | None = None) -> None:
        self.value = value
        self.error = error
        self.prompts: list[str] = []

    async def generate_json(self, prompt: str, *args, **kwargs):
        self.prompts.append(prompt)
        if self.error:
            raise LlmUnavailable(self.error)
        return self.value


# ---------------------------------------------------------------------------
# Prompt content
# ---------------------------------------------------------------------------


def test_prompt_includes_step_types_descriptions_instructions_and_safe_config():
    template = _template(
        "t-1",
        "Facilities workflow",
        [
            _step(0, "File Intake", "intake", "Read the request.",
                  {"acceptedFileTypes": ["pdf", "xlsx"]}),
            _step(1, "Check Details", "validation", "Check the case.",
                  {"requiredFields": ["site_address", "fault_code"]}),
            _step(2, "AI Thinker", "llm_agent", "Decide the action.",
                  {"instruction": "Inspect the fault and choose the right team."}),
            _step(3, "Document", "document", "Write the report.",
                  {"outputFormat": "DOCX"}),
            _step(4, "Notify", "notification", "Send the result.",
                  {"channel": "email"}),
        ],
    )

    catalogue = _catalogue(build_match_prompt("maintenance request", [template]))
    entry = catalogue[0]

    assert entry["id"] == "t-1"
    assert entry["name"] == "Facilities workflow"
    assert [step["name"] for step in entry["steps"]] == [
        "File Intake", "Check Details", "AI Thinker", "Document", "Notify"
    ]
    assert entry["steps"][0]["type"] == "intake"
    assert entry["steps"][0]["acceptedFileTypes"] == ["pdf", "xlsx"]
    assert entry["steps"][1]["requiredFields"] == ["site_address", "fault_code"]
    assert entry["steps"][2]["instruction"] == "Inspect the fault and choose the right team."
    assert entry["steps"][3]["outputFormat"] == "DOCX"
    assert entry["steps"][4]["channel"] == "email"


def test_prompt_excludes_sensitive_configuration():
    secret = "do-not-leak-7f3a"
    template = _template(
        "t-1",
        "Safe workflow",
        [
            _step(
                0,
                "Send",
                "gmail",
                "Send the result.",
                {
                    "emailRecipient": f"{secret}@example.com",
                    "telegramChatId": secret,
                    "endpoint": f"https://{secret}.example",
                    "apiKey": secret,
                    "password": secret,
                    "token": secret,
                    "folderPath": f"/{secret}",
                    "filenamePattern": secret,
                    "templateId": secret,
                    "recipientMode": "ai",
                },
            )
        ],
    )

    prompt = build_match_prompt("send a message", [template])

    assert secret not in prompt
    assert "emailRecipient" not in prompt
    assert "telegramChatId" not in prompt
    assert "apiKey" not in prompt
    assert '"config"' not in prompt


def test_prompt_keeps_every_step_in_order_past_fifteen():
    steps = [_step(i, f"Step {i}", "review", f"Description {i}") for i in range(1, 51)]
    template = _template("t-long", "Long workflow", steps)

    catalogue = _catalogue(build_match_prompt("long workflow", [template]))
    names = [step["name"] for step in catalogue[0]["steps"]]

    assert names == [f"Step {i}" for i in range(1, 51)]
    assert len(names) == 50


# ---------------------------------------------------------------------------
# Deterministic fallback uses content
# ---------------------------------------------------------------------------


def test_same_name_different_content_selects_the_maintenance_workflow():
    a, b = _maintenance_templates()
    request = (
        "Please inspect the air-conditioning problem and send a maintenance "
        "notification to the facilities team."
    )

    match = match_tokens(request, [a, b])

    assert match.matched is True
    assert match.template_id == "A"
    assert match.method == TOKEN_METHOD
    assert float(match.confidence) >= 0.2


def test_different_name_same_content_still_selects_the_right_workflow():
    a, b = _maintenance_templates()
    renamed_a = {**a, "name": "Facilities Maintenance Request"}
    renamed_b = {**b, "name": "Document Extraction Request"}
    request = (
        "Please inspect the air-conditioning fault and notify the facilities team "
        "about the maintenance."
    )

    match = match_tokens(request, [renamed_a, renamed_b])

    assert match.matched is True
    assert match.template_id == "A"


def test_step_instruction_distinguishes_otherwise_identical_templates():
    summarise = _template(
        "sum", "Report Request",
        [_step(0, "AI Thinker", "llm_agent", "", {"instruction": "Summarise the document."})],
    )
    extract = _template(
        "ext", "Report Request",
        [_step(0, "AI Thinker", "llm_agent", "", {"instruction": "Extract every table and total."})],
    )

    first = match_tokens("Please summarise the attached document.", [summarise, extract])
    second = match_tokens("Extract every table and total from the file.", [summarise, extract])

    assert first.matched is True and first.template_id == "sum"
    assert second.matched is True and second.template_id == "ext"


def test_required_fields_contribute_to_the_fallback():
    base = _template(
        "base", "Case Request",
        [_step(0, "Notify", "notification", "Handle the case.")],
    )
    with_field = _template(
        "field", "Case Request",
        [_step(0, "Notify", "notification", "Handle the case.", {"requiredFields": ["parcel_weight"]})],
    )

    match = match_tokens("Check the parcel weight and hand over the case.", [base, with_field])

    assert match.matched is True
    assert match.template_id == "field"


def test_step_type_contributes_to_the_fallback():
    # Both have the step name "Send"; only the type separates gmail from document.
    gmail = _template("gmail", "Case Handler", [_step(0, "Send", "gmail", "Finish the case.")])
    document = _template("doc", "Case Handler", [_step(0, "Send", "document", "Finish the case.")])

    match = match_tokens("Send the result by gmail.", [gmail, document])

    assert match.matched is True
    assert match.template_id == "gmail"


def test_malay_request_matches_the_maintenance_workflow():
    a, b = _maintenance_templates()
    request = (
        "Sila periksa masalah penghawa dingin dan hantar pemberitahuan "
        "penyelenggaraan kepada pasukan fasiliti."
    )

    match = match_tokens(request, [a, b])

    assert match.matched is True
    assert match.template_id == "A"


def test_incomplete_request_is_a_safe_no_match():
    a, b = _maintenance_templates()

    match = match_tokens("Please inspect the air-conditioning problem.", [a, b])

    assert match.matched is False
    assert match.template_id is None
    assert match.reason_code == "NO_CONFIDENT_MATCH"


def test_unrelated_request_is_a_safe_no_match():
    a, b = _maintenance_templates()

    match = match_tokens("The weather is nice today.", [a, b])

    assert match.matched is False
    assert match.reason_code == "NO_CONFIDENT_MATCH"


def test_identical_candidates_return_an_explicit_ambiguity():
    first = _template("i-1", "Same workflow", [_step(0, "Review", "review")])
    second = _template("i-2", "Same workflow", [_step(0, "Review", "review")])

    match = match_tokens("review the same workflow", [first, second])

    assert match.matched is False
    assert match.reason_code == AMBIGUOUS_MATCH


# ---------------------------------------------------------------------------
# LLM and fallback behaviour
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_timeout_falls_back_to_the_weighted_score():
    template = _template("t-1", "Invoice payment approval", [_step(0, "Review", "review")])
    llm = _StubLlm(error="OLLAMA_TIMEOUT")

    match = await match_template("invoice payment approval", [template], llm)

    assert match.matched is True
    assert match.method == TOKEN_METHOD
    assert match.template_id == "t-1"


@pytest.mark.anyio
async def test_malformed_model_json_falls_back_to_the_weighted_score():
    template = _template("t-1", "Invoice payment approval", [_step(0, "Review", "review")])
    llm = _StubLlm(error="OLLAMA_INVALID_JSON")

    match = await match_template("invoice payment approval", [template], llm)

    assert match.matched is True
    assert match.method == TOKEN_METHOD


@pytest.mark.anyio
async def test_a_high_model_confidence_does_not_bypass_grounding():
    template = _template("t-1", "Volunteer roster", [_step(0, "Review", "review")])
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.99})

    match = await match_template("invoice payment approval", [template], llm)

    assert match.matched is False
    assert match.reason_code == "NO_TOKEN_GROUNDING"
    assert match.confidence == "0.99"


@pytest.mark.anyio
async def test_a_grounded_model_choice_is_still_used():
    template = _template("t-1", "Invoice payment approval", [_step(0, "Review", "review")])
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.9, "intentLabel": "invoice"})

    match = await match_template("invoice payment approval", [template], llm)

    assert match.matched is True
    assert match.method == LLM_METHOD
    assert match.model_confidence == "0.90"
    assert 0.0 <= float(match.confidence) <= 1.0
    assert match.confidence != match.model_confidence


# ---------------------------------------------------------------------------
# Lifecycle filtering
# ---------------------------------------------------------------------------


def test_pending_rejected_inactive_and_archived_rows_are_not_candidates():
    steps = [_step(0, "Review", "review")]
    rows = [
        _template("pending", "Maintenance Request", steps, status="PENDING"),
        _template("rejected", "Maintenance Request", steps, status="REJECTED"),
        _template("inactive", "Maintenance Request", steps, active=False),
        _template("archived", "Maintenance Request", steps, archived=True),
    ]

    match = match_tokens("maintenance request", rows)

    assert match.matched is False
    assert match.candidates_checked == 0
    assert match.reason_code == "NO_CONFIDENT_MATCH"


@pytest.mark.anyio
async def test_only_eligible_candidates_reach_the_model():
    eligible = _template("ok", "Invoice payment approval", [_step(0, "Review", "review")])
    pending = _template(
        "pending", "Invoice payment approval", [_step(0, "Review", "review")], status="PENDING"
    )
    llm = _StubLlm({"templateId": "ok", "confidence": 0.9})

    match = await match_template("invoice payment approval", [pending, eligible], llm)

    assert match.matched is True
    assert match.template_id == "ok"
    assert match.candidates_checked == 1
    assert "pending" not in llm.prompts[0]


@pytest.mark.anyio
async def test_no_eligible_candidates_returns_no_active_templates():
    pending = _template(
        "pending", "Invoice payment approval", [_step(0, "Review", "review")], status="PENDING"
    )

    match = await match_template("invoice payment approval", [pending], None)

    assert match.matched is False
    assert match.reason_code == NO_ACTIVE_TEMPLATES
    assert match.candidates_checked == 0
