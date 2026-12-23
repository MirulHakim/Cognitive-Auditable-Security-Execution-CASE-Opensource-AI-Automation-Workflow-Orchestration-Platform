"""Phase A: the shared condition parser and the selection-condition rules.

The parser is shared with the execution engine, so the parity tests come first:
they pin the behaviour the engine has always had. The selection rules are new
and must not touch a legacy IF/ELSE step.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from src.workflow.conditions import (
    ConditionFieldMissing,
    ConditionInvalid,
    evaluate_condition,
    field_of,
    parse_condition,
)
from src.workflow.config import get_workflow_settings
from src.workflow.rules import validate_business_rules
from src.workflow.schemas import WorkflowStep
from src.workflow.template_service import compute_template_hash


# ---------------------------------------------------------------------------
# Shared parser: legacy execution behaviour must not change
# ---------------------------------------------------------------------------


def test_parse_condition_splits_field_operator_and_literal():
    assert parse_condition("amount > 400") == ("amount", ">", "400")
    assert parse_condition("  complainant   !=   'Aminah'  ") == (
        "complainant",
        "!=",
        "Aminah",
    )


def test_parse_condition_rejects_an_unreadable_expression():
    for expression in ("", "   ", "amount", "amount ~ 4", "== 'x'"):
        with pytest.raises(ConditionInvalid):
            parse_condition(expression)


def test_legacy_grammar_reads_javascript_style_equality_as_two_characters():
    # `===` was never part of the grammar. The pattern reads `==` and takes
    # `= 'x'` as the value, so such a condition is simply never true. The engine
    # has always behaved this way; this phase must not change it.
    assert parse_condition("subject === 'x'") == ("subject", "==", "= 'x")


def test_legacy_missing_field_keeps_its_shipped_result():
    # The engine has always treated a missing field as None.
    assert evaluate_condition("complainant != 'Aminah'", {}) is True
    assert evaluate_condition("complainant == 'Aminah'", {}) is False


def test_legacy_equality_and_numeric_comparisons():
    values = {"amount": "450", "status": "approved", "flag": 7}
    assert evaluate_condition("amount > 400", values) is True
    assert evaluate_condition("amount <= 400", values) is False
    assert evaluate_condition("status == 'approved'", values) is True
    assert evaluate_condition("status != 'rejected'", values) is True
    assert evaluate_condition("flag >= 7", values) is True


def test_legacy_non_numeric_ordering_is_false():
    assert evaluate_condition("amount > 400", {"amount": "many"}) is False


def test_fail_closed_policy_is_opt_in_and_never_used_by_execution():
    with pytest.raises(ConditionFieldMissing):
        evaluate_condition("body != ''", {}, fail_closed=True)
    with pytest.raises(ConditionFieldMissing):
        evaluate_condition("body != ''", {"body": "   "}, fail_closed=True)
    # The same expression under the default policy stays permissive.
    assert evaluate_condition("body != ''", {}) is True
    assert evaluate_condition("body == ''", {"body": ""}) is True


# ---------------------------------------------------------------------------
# Helpers for the rules
# ---------------------------------------------------------------------------


def _step(step_id: str, kind: str, config: dict | None = None) -> WorkflowStep:
    if kind == "gmail" and config is None:
        # A manual Gmail send must name a usable recipient; these tests are
        # about selection conditions, so give every send a plain address.
        config = {"emailRecipient": "ops@example.com"}
    return WorkflowStep.model_validate(
        {"id": step_id, "name": step_id, "type": kind, "config": config or {}}
    )


def _rules(steps: list[WorkflowStep]) -> list[dict]:
    return validate_business_rules(
        "Email intake",
        steps,
        max_steps=20,
        supported_roles=(),
        supported_channels=(),
    )


def _names(issues: list[dict]) -> set[str]:
    return {issue["rule"] for issue in issues}


# ---------------------------------------------------------------------------
# Valid positions
# ---------------------------------------------------------------------------


def test_selection_condition_may_open_a_workflow_without_a_trigger():
    steps = [
        _step("gate", "logic_condition", {"mode": "selection", "expression": "source == 'GMAIL'"}),
        _step("look", "notification"),
        _step("send", "gmail"),
    ]
    assert _names(_rules(steps)) == set()


def test_selection_condition_may_follow_an_email_trigger():
    steps = [
        _step("in", "trigger_email", {"senderScope": "ANY_WHITELISTED"}),
        _step("gate", "logic_condition", {"mode": "selection", "expression": "subject != ''"}),
        _step("send", "gmail"),
    ]
    assert _names(_rules(steps)) == set()


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


def test_two_selection_conditions_are_refused():
    steps = [
        _step("first", "logic_condition", {"mode": "selection", "expression": "source == 'GMAIL'"}),
        _step("second", "logic_condition", {"mode": "selection", "expression": "subject != ''"}),
        _step("send", "gmail"),
    ]
    assert "selection-condition-single" in _names(_rules(steps))


def test_selection_condition_after_another_decision_is_refused():
    steps = [
        _step("look", "notification"),
        _step("gate", "logic_condition", {"mode": "selection", "expression": "source == 'GMAIL'"}),
        _step("send", "gmail"),
    ]
    assert "selection-condition-position" in _names(_rules(steps))


def test_selection_condition_cannot_carry_execution_routes():
    steps = [
        _step(
            "gate",
            "logic_condition",
            {
                "mode": "selection",
                "expression": "source == 'GMAIL'",
                "routes": {"true": "look", "merge": "send"},
            },
        ),
        _step("look", "notification"),
        _step("send", "gmail"),
    ]
    assert "selection-no-routes" in _names(_rules(steps))


def test_selection_condition_reads_only_message_fields():
    steps = [
        _step("gate", "logic_condition", {"mode": "selection", "expression": "amount > 400"}),
        _step("send", "gmail"),
    ]
    assert "selection-field-unknown" in _names(_rules(steps))


def test_selection_condition_must_be_readable():
    steps = [
        _step("gate", "logic_condition", {"mode": "selection", "expression": "subject"}),
        _step("send", "gmail"),
    ]
    issues = _rules(steps)
    assert "selection-expression-invalid" in _names(issues)
    assert field_of("subject == 'x'") == "subject"


@pytest.mark.parametrize(
    "expression",
    ["subject == 'x'", "subject != 'x'", "body == ''", "source == 'GMAIL'", "subject >= 1"],
)
def test_selection_accepts_the_safe_operators(expression):
    steps = [
        _step("gate", "logic_condition", {"mode": "selection", "expression": expression}),
        _step("send", "gmail"),
    ]
    assert _names(_rules(steps)) == set()


@pytest.mark.parametrize(
    "expression",
    ["subject === 'x'", "subject !== 'x'", "body === ''", "payload.status === 'approved'"],
)
def test_selection_rejects_javascript_equality(expression):
    steps = [
        _step("gate", "logic_condition", {"mode": "selection", "expression": expression}),
        _step("send", "gmail"),
    ]
    assert "selection-expression-invalid" in _names(_rules(steps))


@pytest.mark.parametrize(
    "expression",
    ["subject ~ 'x'", "subject = 'x'", "subject ===", "subject", "subject ==", "== 'x'"],
)
def test_selection_rejects_unknown_operators_and_missing_operands(expression):
    steps = [
        _step("gate", "logic_condition", {"mode": "selection", "expression": expression}),
        _step("send", "gmail"),
    ]
    assert "selection-expression-invalid" in _names(_rules(steps))


def test_branch_mode_is_validated_as_a_branch_and_not_converted():
    """Branching now exists, so it is checked as a branch, never as selection."""
    steps = [
        _step("gate", "logic_condition", {"mode": "branch", "expression": "source == 'GMAIL'"}),
        _step("send", "gmail"),
    ]
    names = _names(_rules(steps))
    # No TRUE/FALSE/join targets yet: the branch rule reports that.
    assert "branch-routes" in names
    # It must not also be treated as a selection condition.
    assert "selection-condition-position" not in names
    assert "selection-no-routes" not in names


# ---------------------------------------------------------------------------
# Legacy steps stay informational
# ---------------------------------------------------------------------------


def test_legacy_condition_without_a_mode_is_untouched():
    steps = [
        _step("look", "notification"),
        _step("gate", "logic_condition", {"expression": "amount > 400"}),
        _step("send", "gmail"),
    ]
    assert _names(_rules(steps)) == set()


def test_legacy_if_else_value_is_not_a_selection_condition():
    steps = [
        _step("look", "notification"),
        _step(
            "gate",
            "logic_condition",
            {"mode": "if-else", "expression": "payload.status === 'approved'"},
        ),
        _step("send", "gmail"),
    ]
    assert _names(_rules(steps)) == set()


# ---------------------------------------------------------------------------
# Hashing
# ---------------------------------------------------------------------------


def _hashable(mode: str | None, expression: str = "source == 'GMAIL'") -> list[dict]:
    condition: dict = {"expression": expression}
    if mode is not None:
        condition["mode"] = mode
    return [
        {"id": "gate", "name": "Gate", "type": "logic_condition", "description": "", "config": condition},
        {"id": "send", "name": "Send", "type": "gmail", "description": "", "config": {}},
    ]


def test_selection_condition_is_part_of_the_template_hash():
    base = compute_template_hash(_hashable("selection"))
    assert base != compute_template_hash(_hashable("selection", "source == 'TELEGRAM'"))
    assert base != compute_template_hash(_hashable(None))
    # Canvas wiring stays excluded, so moving a wire does not change the hash.
    wired = _hashable("selection")
    wired[0]["config"]["__outgoing"] = [{"fromNodeId": "gate", "toNodeId": "send"}]
    assert compute_template_hash(wired) == base


def test_template_hash_is_stable_without_a_selection_condition():
    plain = [
        {"id": "look", "name": "Notify", "type": "notification", "description": "", "config": {}},
        {"id": "send", "name": "Send", "type": "gmail", "description": "", "config": {}},
    ]
    assert compute_template_hash(plain) == compute_template_hash(list(plain))


# ---------------------------------------------------------------------------
# Feature flag and the /api/nodes capabilities
# ---------------------------------------------------------------------------


def test_selection_conditions_default_to_off(monkeypatch):
    monkeypatch.delenv("SELECTION_CONDITIONS_ENABLED", raising=False)
    get_workflow_settings.cache_clear()
    try:
        assert get_workflow_settings().selection_conditions_enabled is False
    finally:
        get_workflow_settings.cache_clear()


@pytest.mark.anyio
async def test_nodes_endpoint_hides_enforcement_when_the_flag_is_off():
    from src.workflow.routes import list_nodes

    response = await list_nodes(_user=None, context=_nodes_context(False))
    payload = json.loads(response.body)
    assert payload["capabilities"] == {
        "selectionConditions": False,
        "selectionConditionsConfigured": False,
        "branchConditions": True,
    }
    # The existing fields keep their shape.
    assert payload["nodes"] and payload["categories"] and payload["limits"]


@pytest.mark.anyio
async def test_nodes_endpoint_reports_enforcement_when_the_flag_is_on():
    from src.workflow.routes import list_nodes

    response = await list_nodes(_user=None, context=_nodes_context(True))
    payload = json.loads(response.body)
    assert payload["capabilities"] == {
        "selectionConditions": True,
        "selectionConditionsConfigured": True,
        "branchConditions": True,
    }
    assert payload["nodes"] and payload["categories"] and payload["limits"]


def _nodes_context(enabled: bool):
    return SimpleNamespace(
        settings=SimpleNamespace(
            max_steps=50,
            supported_roles=("officer",),
            supported_channels=("email",),
            selection_conditions_enabled=enabled,
        )
    )


def test_selection_flag_reads_from_the_environment(monkeypatch):
    monkeypatch.setenv("SELECTION_CONDITIONS_ENABLED", "true")
    get_workflow_settings.cache_clear()
    try:
        # The runtime setting comes from the environment, and /api/nodes
        # reports it as the enforcement capability.
        assert get_workflow_settings().selection_conditions_enabled is True
    finally:
        get_workflow_settings.cache_clear()
