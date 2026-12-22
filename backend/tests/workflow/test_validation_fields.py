"""CASE — removed Validation Check and Human Review nodes.

Validation Check and Human Review are no longer workflow steps. These unit
tests pin the explicit refusal in the schema, business rules and execution
dispatch, while proving that system-level workflow validation still works.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.workflow.rules import validate_business_rules
from src.workflow.schemas import (
    NODE_BY_TYPE,
    STEP_TYPES,
    WorkflowStep,
    removed_step_kind,
)
from src.workflow.steps import StepFailure, execute_step


def _state(**case: object) -> dict:
    return {"instanceId": "i-1", "input": dict(case), "steps": [], "cursor": 0}


@pytest.mark.parametrize("step_type", ["validation", "review"])
def test_removed_nodes_are_not_in_the_supported_vocabulary(step_type: str) -> None:
    assert step_type not in STEP_TYPES
    assert step_type not in NODE_BY_TYPE


@pytest.mark.parametrize(
    "alias,canonical",
    [
        ("validation", "validation"),
        ("validation_check", "validation"),
        ("check_details", "validation"),
        ("review", "review"),
        ("human_review", "review"),
    ],
)
def test_removed_aliases_are_recognised(alias: str, canonical: str) -> None:
    assert removed_step_kind(alias) == canonical


@pytest.mark.parametrize("step_type", ["validation", "review", "validation_check", "human_review"])
def test_removed_nodes_are_refused_by_the_schema_with_a_clear_message(step_type: str) -> None:
    with pytest.raises(ValidationError) as failure:
        WorkflowStep.model_validate(
            {"id": "s1", "name": "Old step", "type": step_type, "config": {}}
        )
    text = str(failure.value)
    assert "not a supported workflow step" in text
    assert "AI Thinker" not in text


@pytest.mark.parametrize("step_type,label", [("validation", "Validation Check"), ("review", "Human Review")])
def test_business_rules_report_removed_nodes(step_type: str, label: str) -> None:
    issues = validate_business_rules(
        "Legacy workflow",
        [{"id": "old-1", "name": "Old step", "type": step_type, "config": {}}],
    )
    removed = [issue for issue in issues if issue["rule"] == "removed-node"]
    assert len(removed) == 1
    assert label in removed[0]["message"]
    assert "not a supported workflow step" in removed[0]["message"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "step_type,label",
    [("validation", "Validation Check"), ("review", "Human Review")],
)
async def test_removed_nodes_cannot_execute(step_type: str, label: str) -> None:
    step = {
        "id": "old-1",
        "name": "Old step",
        "type": step_type,
        "config": {"requiredFields": ["subject"]},
    }
    with pytest.raises(StepFailure) as failure:
        await execute_step(step, _state(subject="Leak"), llm=object())
    assert failure.value.code == "UNSUPPORTED_STEP"
    assert label in failure.value.message
    assert "not a supported workflow step" in failure.value.message


def test_system_level_workflow_validation_still_works() -> None:
    # Structural schema validation remains active for malformed input.
    with pytest.raises(ValidationError):
        WorkflowStep.model_validate(
            {"id": "", "name": "Bad", "type": "notification", "config": {}}
        )
    # Business rules still refuse duplicate ids, terminal placement and bad config.
    issues = validate_business_rules(
        "Bad workflow",
        [
            {"id": "n1", "name": "Notice", "type": "notification", "config": {}},
            {
                "id": "n1",
                "name": "Send",
                "type": "gmail",
                "config": {"emailRecipient": "not-an-address"},
            },
        ],
    )
    rules = {issue["rule"] for issue in issues}
    assert "duplicate-step-id" in rules
    assert "gmail-recipient-invalid" in rules
