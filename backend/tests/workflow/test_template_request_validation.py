"""CASE — template request shape and the business rules it must satisfy.

These are the refusals that happen before a row is written. Service-level
behaviour and the audit trail are covered by
``tests/workflow/integration/test_template_lifecycle.py``.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.workflow.rules import validate_business_rules
from src.workflow.schemas import (
    CreateTemplateRequest,
    UpdateTemplateRequest,
    WorkflowStep,
)

STEPS = [
    {"id": "review-1", "name": "Review", "type": "review", "config": {}},
    {"id": "doc-1", "name": "Write", "type": "document", "config": {"title": "Letter"}},
    {
        "id": "send-1",
        "name": "Send",
        "type": "gmail",
        "config": {"emailRecipient": "ops@example.com"},
    },
]


def test_a_valid_create_request_is_accepted() -> None:
    request = CreateTemplateRequest.model_validate({"name": "Case", "steps": STEPS})

    assert [step.type for step in request.steps] == ["review", "document", "gmail"]
    # The document node's catalogue default is overlaid with what was sent.
    assert request.steps[1].effective_config()["title"] == "Letter"
    # develop's document node now describes its output with outputFormat.
    assert request.steps[1].effective_config()["outputFormat"] == "DOCX"


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "Case"},  # no steps at all
        {"name": "Case", "steps": []},  # empty step list
        {"name": "Case", "steps": STEPS, "owner": "someone"},  # unknown field
        {"name": "Case", "steps": [{"id": "", "name": "x", "type": "review"}]},  # blank id
    ],
)
def test_a_malformed_create_request_is_refused(payload) -> None:
    with pytest.raises(ValidationError):
        CreateTemplateRequest.model_validate(payload)


def test_a_whitespace_name_is_refused_by_the_business_rules_not_the_schema() -> None:
    # The schema only checks min_length=1, so '   ' passes it; the service-level
    # rule refuses it with 422 before the DB CHECK could raise an error.
    request = CreateTemplateRequest.model_validate({"name": "   ", "steps": STEPS})
    assert request.name == "   "
    issues = validate_business_rules(request.name, request.steps)
    assert {issue["rule"] for issue in issues} == {"name-required"}


def test_an_update_request_cannot_empty_the_steps() -> None:
    with pytest.raises(ValidationError):
        UpdateTemplateRequest.model_validate({"steps": []})
    # Omitted fields are allowed; the service merges them with the stored row.
    assert UpdateTemplateRequest.model_validate({"name": "Renamed"}).steps is None


def test_an_unknown_step_type_is_refused_by_the_schema() -> None:
    with pytest.raises(ValidationError):
        WorkflowStep.model_validate(
            {"id": "s1", "name": "Mystery", "type": "not_a_node", "config": {}}
        )


def test_the_request_cannot_carry_an_approval_step() -> None:
    # D7: the gates are fixed engine steps, so the vocabulary refuses 'approval'.
    with pytest.raises(ValidationError):
        WorkflowStep.model_validate(
            {"id": "s1", "name": "Gate", "type": "approval", "config": {}}
        )


def test_creation_rules_accept_any_opening_step() -> None:
    # `review-first` is gone: the engine's approval gates already stop every
    # run for a person, so a workflow may open with any step.
    issues = validate_business_rules(
        "Document first",
        [
            {"id": "doc-1", "name": "Write", "type": "document", "config": {"title": "L"}},
            {
                "id": "send-1",
                "name": "Send",
                "type": "gmail",
                "config": {"emailRecipient": "ops@example.com"},
            },
        ],
    )

    assert issues == []


def test_creation_rules_refuse_a_terminal_step_that_is_not_last() -> None:
    issues = validate_business_rules(
        "Terminal first",
        [
            {"id": "review-1", "name": "Review", "type": "review", "config": {}},
            {
                "id": "send-1",
                "name": "Send",
                "type": "gmail",
                "config": {"emailRecipient": "ops@example.com"},
            },
            {"id": "review-2", "name": "Second review", "type": "review", "config": {}},
        ],
    )

    assert any(issue["rule"] == "terminal-last" for issue in issues)


def test_creation_rules_refuse_two_steps_with_the_same_id() -> None:
    issues = validate_business_rules(
        "Duplicated ids",
        [
            {"id": "review-1", "name": "Review", "type": "review", "config": {}},
            {"id": "review-1", "name": "Review again", "type": "review", "config": {}},
        ],
    )

    assert any(issue["rule"] == "duplicate-step-id" for issue in issues)


def test_creation_rules_refuse_more_steps_than_the_limit() -> None:
    steps = [
        {"id": f"review-{index}", "name": "Review", "type": "review", "config": {}}
        for index in range(3)
    ]
    issues = validate_business_rules("Too many", steps, max_steps=2)

    assert any(issue["rule"] == "max-steps" for issue in issues)


def test_a_manual_gmail_step_needs_a_usable_recipient() -> None:
    def steps(recipient: str) -> list[dict]:
        return [
            {"id": "review-1", "name": "Review", "type": "review", "config": {}},
            {
                "id": "send-1",
                "name": "Send",
                "type": "gmail",
                "config": {"emailRecipient": recipient},
            },
        ]

    assert {issue["rule"] for issue in validate_business_rules("Case", steps("  "))} == {
        "gmail-recipient-required"
    }
    assert {issue["rule"] for issue in validate_business_rules("Case", steps("not-an-address"))} == {
        "gmail-recipient-invalid"
    }
    assert validate_business_rules("Case", steps("ops@example.com")) == []
    assert validate_business_rules("Case", steps("{{sender}}")) == []


def test_an_ai_gmail_step_names_its_recipient_at_run_time() -> None:
    issues = validate_business_rules(
        "Case",
        [
            {"id": "review-1", "name": "Review", "type": "review", "config": {}},
            {
                "id": "send-1",
                "name": "Send",
                "type": "gmail",
                "config": {"recipientMode": "ai", "emailRecipient": ""},
            },
        ],
    )

    assert issues == []


def test_a_starter_has_to_be_the_first_step() -> None:
    issues = validate_business_rules(
        "Starter late",
        [
            {"id": "review-1", "name": "Review", "type": "review", "config": {}},
            {"id": "hook-1", "name": "Webhook", "type": "trigger_webhook", "config": {}},
        ],
    )

    assert any(issue["rule"] == "trigger-first" for issue in issues)
