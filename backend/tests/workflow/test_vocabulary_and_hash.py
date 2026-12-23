import pytest
from pydantic import ValidationError

from src.workflow.db_query import QueryNotAllowed, run_query
from src.workflow.rules import validate_business_rules
from src.workflow.schemas import (
    NODE_BY_TYPE,
    QUERY_COLUMNS,
    STEP_TYPES,
    WorkflowStep,
    normalise_steps,
    step_to_json,
)
from src.workflow.template_service import compute_template_hash


def test_d7_approval_is_not_a_template_step():
    assert "approval" not in STEP_TYPES
    assert "approval" not in NODE_BY_TYPE
    assert len(STEP_TYPES) == 15
    with pytest.raises(ValidationError):
        WorkflowStep.model_validate(
            {"id": "a", "name": "Approval", "type": "approval", "config": {}}
        )


def test_rules_accept_a_notification_document_and_terminal_step():
    steps = [
        WorkflowStep.model_validate({"id": "r", "name": "Notify", "type": "notification", "config": {}}),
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
            "name": "Notify",
            "type": "notification",
            "description": "",
            "config": {},
        }
    ]
    canvas = [
        {
            "id": "s1",
            "name": "Notify",
            "type": "notification",
            "description": "",
            "config": {"__outgoing": ["s2"]},
            "position": {"x": 100, "y": 200},
        }
    ]
    assert compute_template_hash(plain) == compute_template_hash(canvas)

    changed = [{**plain[0], "config": {"channel": "telegram"}}]
    assert compute_template_hash(plain) != compute_template_hash(changed)


def test_template_hash_ignores_json_key_order_in_steps_and_config():
    first = [
        {
            "id": "s1",
            "name": "Notify",
            "type": "notification",
            "description": "",
            "config": {"channel": "email", "note": "Check"},
        }
    ]
    reordered = [
        {
            "config": {"note": "Check", "channel": "email"},
            "description": "",
            "type": "notification",
            "name": "Notify",
            "id": "s1",
        }
    ]
    assert compute_template_hash(first) == compute_template_hash(reordered)
    assert compute_template_hash(first, "Handle staff leave applications.") == compute_template_hash(
        reordered, "Handle staff leave applications."
    )


def test_missing_and_explicit_empty_config_use_the_same_stored_schema():
    omitted = WorkflowStep(id="r", name="Notify", type="notification")
    explicit = WorkflowStep(id="r", name="Notify", type="notification", config={})

    assert step_to_json(omitted) == step_to_json(explicit)
    assert normalise_steps([omitted]) == normalise_steps([explicit])
    assert compute_template_hash([omitted]) == compute_template_hash([explicit])


def test_effective_node_defaults_do_not_mutate_stored_step_content():
    step = WorkflowStep(id="r", name="Notify", type="notification")
    before = step_to_json(step)
    before_hash = compute_template_hash([step])

    assert step.effective_config()["channel"] == "email"
    # Runtime defaults are derived for execution; the stored approved content is unchanged.
    assert step_to_json(step) == before
    assert compute_template_hash([step]) == before_hash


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
