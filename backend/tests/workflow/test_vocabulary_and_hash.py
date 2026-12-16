import pytest
from pydantic import ValidationError

from src.workflow.db_query import QueryNotAllowed, run_query
from src.workflow.rules import validate_business_rules
from src.workflow.schemas import (
    NODE_BY_TYPE,
    QUERY_COLUMNS,
    STEP_TYPES,
    WorkflowStep,
)
from src.workflow.template_service import compute_template_hash


def test_d7_approval_is_not_a_template_step():
    assert "approval" not in STEP_TYPES
    assert "approval" not in NODE_BY_TYPE
    assert len(STEP_TYPES) == 17
    with pytest.raises(ValidationError):
        WorkflowStep.model_validate(
            {"id": "a", "name": "Approval", "type": "approval", "config": {}}
        )


def test_rules_accept_a_review_document_and_terminal_step():
    steps = [
        WorkflowStep.model_validate({"id": "r", "name": "Review", "type": "review", "config": {}}),
        WorkflowStep.model_validate(
            {"id": "d", "name": "Report", "type": "document", "config": {"title": "Report"}}
        ),
        WorkflowStep.model_validate(
            {"id": "g", "name": "Send", "type": "gmail", "config": {"emailRecipient": "ops@example.com"}}
        ),
    ]
    assert validate_business_rules("Weekly report", steps, max_steps=20, supported_roles=(), supported_channels=()) == []


def test_template_hash_ignores_canvas_position_and_wiring():
    plain = [
        {
            "id": "s1",
            "name": "Review",
            "type": "review",
            "description": "",
            "config": {},
        }
    ]
    canvas = [
        {
            "id": "s1",
            "name": "Review",
            "type": "review",
            "description": "",
            "config": {"__outgoing": ["s2"]},
            "position": {"x": 100, "y": 200},
        }
    ]
    assert compute_template_hash(plain) == compute_template_hash(canvas)

    changed = [{**plain[0], "config": {"assignedRole": "officer"}}]
    assert compute_template_hash(plain) != compute_template_hash(changed)


def test_query_catalogue_points_at_the_new_audit_columns():
    assert QUERY_COLUMNS["audit_events"].startswith("seq, event_timestamp")
    assert "event_seq" not in QUERY_COLUMNS["audit_events"]
    assert "recorded_at" not in QUERY_COLUMNS["audit_events"]


@pytest.mark.anyio
async def test_db_query_refuses_a_table_or_column_not_in_the_catalogue():
    with pytest.raises(QueryNotAllowed):
        await run_query(None, "auth_refresh_tokens", "operator_id", "x", 5)
    with pytest.raises(QueryNotAllowed):
        await run_query(None, "workflow_instances", "created_by", "x", 5)
