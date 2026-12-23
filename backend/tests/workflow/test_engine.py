import pytest
from langgraph.checkpoint.memory import MemorySaver

from src.workflow.engine import WorkflowEngine


class _StubLlm:
    model_name = "stub-model"

    async def generate_text(self, *args, **kwargs):
        return "stub text"

    async def generate_json(self, *args, **kwargs):
        return {}

    async def health(self):
        return {"reachable": True, "models": ["stub-model"]}


def _state(instance_id: str):
    return {
        "instanceId": instance_id,
        "operatorId": "op-1",
        "templateName": "Gate test",
        "input": {"complainant": "A"},
        "steps": [
            {"id": "notify-1", "name": "Notify", "type": "notification", "description": "", "config": {}},
            {"id": "send-1", "name": "Send", "type": "gmail", "description": "", "config": {}},
        ],
        "cursor": 0,
        "outcome": "RUNNING",
        "finalStatus": None,
        "failureCode": None,
        "events": [],
    }


@pytest.mark.anyio
async def test_run_pauses_at_gate1_gate2_then_delivers_simulated():
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)
    started = await engine.start(_state("run-1"))
    interrupt = engine.interrupt_of(started)
    assert interrupt and interrupt["kind"] == "approval" and interrupt["gate"] == 1
    assert started.get("events", []) == []

    after_gate1 = await engine.resume(
        "run-1", {"approved": True, "by": "u-1", "comments": "ok"}
    )
    assert engine.interrupt_of(after_gate1)["gate"] == 2
    first_events = after_gate1["events"]
    assert [event["status"] for event in first_events if event["stepType"] == "gate_1"] == ["APPROVED"]
    assert [event["status"] for event in first_events if event["stepType"] == "notification"] == ["SIMULATED"]

    delivered = await engine.resume(
        "run-1", {"approved": True, "by": "u-1", "comments": "ship"}
    )
    assert delivered["finalStatus"] == "DELIVERED"
    delivery = next(event for event in delivered["events"] if event["stepType"] == "gmail")
    assert delivery["status"] == "COMPLETED"
    assert delivery["result"]["delivered"] is False
    assert delivery["result"]["mode"] == "simulated"


@pytest.mark.anyio
async def test_gate1_rejection_stops_before_any_step_runs():
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)
    await engine.start(_state("run-2"))
    result = await engine.resume("run-2", {"approved": False, "by": "u-1", "comments": "no"})
    assert result["finalStatus"] == "REJECTED_GATE1"
    assert {event["stepType"] for event in result["events"]} == {"gate_1"}
    assert all(event["status"] == "REJECTED" for event in result["events"])


@pytest.mark.anyio
async def test_gate2_rejection_is_distinct_from_gate1():
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)
    await engine.start(_state("run-3"))
    await engine.resume("run-3", {"approved": True, "by": "u-1", "comments": None})
    result = await engine.resume("run-3", {"approved": False, "by": "u-1", "comments": "no"})
    assert result["finalStatus"] == "REJECTED_GATE2"
    assert next(event for event in result["events"] if event["stepType"] == "gate_2")["status"] == "REJECTED"
