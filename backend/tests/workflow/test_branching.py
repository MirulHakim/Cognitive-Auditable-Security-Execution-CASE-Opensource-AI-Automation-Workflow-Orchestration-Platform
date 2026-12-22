"""IF/ELSE execution branching (mode = "branch").

The engine test covers what actually happens: only the chosen block runs, the
other is stepped over, and the run continues at the join. The rule tests cover
what may be saved: an ambiguous layout is refused with a named rule.
"""

from __future__ import annotations

import copy

import pytest
from langgraph.checkpoint.memory import MemorySaver

from src.workflow.engine import WorkflowEngine
from src.workflow.rules import validate_business_rules


class _StubLlm:
    model_name = "stub-model"

    async def generate_text(self, *args, **kwargs):
        return "stub text"

    async def generate_json(self, *args, **kwargs):
        return {}

    async def health(self):
        return {"reachable": True, "models": ["stub-model"]}


def _step(step_id: str, kind: str, *, config: dict | None = None) -> dict:
    return {
        "id": step_id,
        "name": step_id,
        "type": kind,
        "description": "",
        "config": config or {},
    }


BRANCH_CONFIG = {
    "mode": "branch",
    "expression": "priority == 'HIGH'",
    "routes": {"true": "notify-urgent", "false": "notify-normal", "join": "send"},
}


def _steps() -> list[dict]:
    return [
        _step("notice-1", "notification"),
        _step("decide", "logic_condition", config=copy.deepcopy(BRANCH_CONFIG)),
        _step("notify-urgent", "notification", config={"channel": "email", "message": "urgent"}),
        _step("notify-normal", "notification", config={"channel": "email", "message": "normal"}),
        _step("send", "gmail", config={"recipientMode": "manual", "emailRecipient": "ops@example.com", "subject": "", "body": ""}),
    ]


def _state(instance_id: str, priority: str) -> dict:
    return {
        "instanceId": instance_id,
        "operatorId": "op-1",
        "templateName": "Branch test",
        "input": {"priority": priority},
        "steps": _steps(),
        "cursor": 0,
        "outcome": "RUNNING",
        "finalStatus": None,
        "failureCode": None,
        "events": [],
    }


async def _run_to_gate2(engine: WorkflowEngine, instance_id: str, priority: str) -> dict:
    await engine.start(_state(instance_id, priority))
    return await engine.resume(
        instance_id, {"approved": True, "by": "u-1", "comments": "ok"}
    )


def _executed(result: dict) -> list[str]:
    return [event["stepId"] for event in result["events"] if event["stepType"] != "gate_1"]


@pytest.mark.anyio
async def test_true_condition_runs_only_the_true_block_then_the_join():
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)
    result = await _run_to_gate2(engine, "branch-true", "HIGH")

    assert _executed(result) == ["notice-1", "decide", "notify-urgent"]
    decision = next(event for event in result["events"] if event["stepId"] == "decide")
    assert decision["status"] == "COMPLETED"
    assert decision["result"] == {"branch": "True", "matched": True}
    assert engine.interrupt_of(result)["gate"] == 2


@pytest.mark.anyio
async def test_false_condition_runs_only_the_false_block_then_the_join():
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)
    result = await _run_to_gate2(engine, "branch-false", "LOW")

    assert _executed(result) == ["notice-1", "decide", "notify-normal"]
    decision = next(event for event in result["events"] if event["stepId"] == "decide")
    assert decision["result"] == {"branch": "False", "matched": False}


@pytest.mark.anyio
async def test_the_unselected_block_never_executes_after_gate2():
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)
    await _run_to_gate2(engine, "branch-deliver", "HIGH")
    delivered = await engine.resume(
        "branch-deliver", {"approved": True, "by": "u-1", "comments": "ship"}
    )
    assert delivered["finalStatus"] == "DELIVERED"
    executed = _executed(delivered)
    assert "notify-normal" not in executed
    assert executed.count("notify-urgent") == 1
    assert executed.count("send") == 1


@pytest.mark.anyio
async def test_a_missing_condition_field_takes_the_false_path_without_crashing():
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)
    state = _state("branch-missing", "HIGH")
    state["input"] = {}
    await engine.start(state)
    result = await engine.resume(
        "branch-missing", {"approved": True, "by": "u-1", "comments": "ok"}
    )
    assert _executed(result) == ["notice-1", "decide", "notify-normal"]
    assert result["finalStatus"] is None  # still paused at gate 2


@pytest.mark.anyio
async def test_resume_does_not_run_a_completed_branch_step_twice():
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)
    first = await _run_to_gate2(engine, "branch-resume", "HIGH")
    assert _executed(first).count("notify-urgent") == 1

    # Gate 2 is pending; resuming continues from the join, never from the block.
    delivered = await engine.resume(
        "branch-resume", {"approved": True, "by": "u-1", "comments": "ship"}
    )
    assert _executed(delivered).count("notify-urgent") == 1


@pytest.mark.anyio
async def test_a_retry_reaches_the_same_branch():
    """Evaluation is deterministic, so a second start from the same input agrees."""
    first = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)
    second = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)
    one = await _run_to_gate2(first, "retry-a", "LOW")
    two = await _run_to_gate2(second, "retry-b", "LOW")
    assert _executed(one) == _executed(two) == ["notice-1", "decide", "notify-normal"]


@pytest.mark.anyio
async def test_an_invalid_expression_fails_the_run_instead_of_picking_a_path():
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)
    state = _state("branch-invalid", "HIGH")
    state["steps"][1]["config"]["expression"] = "priority HIGH"
    await engine.start(state)
    result = await engine.resume(
        "branch-invalid", {"approved": True, "by": "u-1", "comments": "ok"}
    )
    assert result["finalStatus"] == "FAILED"
    assert result["failureCode"] == "CONDITION_INVALID"
    # The notice before the condition ran; no branch step did.
    assert _executed(result) == ["notice-1", "decide"]
    decide = next(event for event in result["events"] if event["stepId"] == "decide")
    assert decide["status"] == "FAILED"
    assert decide["result"]["reason"] == "CONDITION_INVALID"


@pytest.mark.anyio
async def test_an_informational_condition_still_runs_as_a_normal_step():
    """The legacy meaning is unchanged: record the result, route nothing."""
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)
    state = _state("informational", "HIGH")
    state["steps"][1]["config"] = {"expression": "priority == 'HIGH'"}
    await engine.start(state)
    result = await engine.resume(
        "informational", {"approved": True, "by": "u-1", "comments": "ok"}
    )
    # Both notification steps follow in order, because nothing routed.
    assert _executed(result) == [
        "notice-1",
        "decide",
        "notify-urgent",
        "notify-normal",
    ]


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _rules(steps: list[dict]) -> list[str]:
    return [issue["rule"] for issue in validate_business_rules("Branch test", steps)]


def test_a_well_formed_branch_passes_validation():
    assert _rules(_steps()) == []


def test_a_branch_without_routes_is_refused():
    steps = _steps()
    steps[1]["config"] = {"mode": "branch", "expression": "priority == 'HIGH'"}
    assert "branch-routes" in _rules(steps)


def test_a_branch_target_that_does_not_exist_is_refused():
    steps = _steps()
    steps[1]["config"]["routes"]["true"] = "not-a-step"
    assert "branch-target-missing" in _rules(steps)


def test_a_branch_whose_paths_are_out_of_order_is_refused():
    steps = _steps()
    steps[1]["config"]["routes"] = {
        "true": "notify-normal",
        "false": "notify-urgent",
        "join": "send",
    }
    assert "branch-order" in _rules(steps)


def test_a_branch_without_a_join_is_refused():
    steps = _steps()
    steps[1]["config"]["routes"]["join"] = ""
    assert "branch-routes" in _rules(steps)


def test_nested_branches_are_refused():
    steps = _steps()
    # A second branch inside the TRUE block (between true and false).
    steps.insert(
        3,
        _step(
            "inner",
            "logic_condition",
            config={
                "mode": "branch",
                "expression": "priority == 'HIGH'",
                "routes": {"true": "notify-urgent", "false": "notify-normal", "join": "send"},
            },
        ),
    )
    assert "branch-nested" in _rules(steps)


def test_a_branch_mode_step_still_needs_a_condition():
    steps = _steps()
    steps[1]["config"]["expression"] = ""
    assert "logic-expression" in _rules(steps)


def test_a_workflow_without_a_condition_still_passes():
    steps = [
        _step("notice-1", "notification"),
        _step("notify-1", "notification", config={"channel": "email", "message": "hi"}),
        _step("send", "gmail", config={"recipientMode": "manual", "emailRecipient": "ops@example.com"}),
    ]
    assert _rules(steps) == []
