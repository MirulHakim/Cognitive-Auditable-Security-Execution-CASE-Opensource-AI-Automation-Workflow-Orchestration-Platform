"""CASE — LangGraph execution with two fixed approval gates (D7).

    START -> Gate 1 -> automatic steps (intake may pause) -> Gate 2 -> deliver -> END

An `approval` node is no longer a template step. The only pauses a person can
answer are the two engine gates and an intake upload. Checkpoints are keyed by
the workflow instance id, so a restart resumes exactly where the run stopped.
"""

from __future__ import annotations

import logging
import operator
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from ..ai_intent.llm import LlmClient
from ..integrations import DeliveryService
from ..security.services import VaultService
from .branching import branch_plan, routes_of
from .document_service import DocumentService
from .outbound import DeliveryError, deliver_terminal
from .steps import (
    QueryRunner,
    StepFailure,
    attachment_event,
    evaluate_case_condition,
    execute_step,
    intake_payload,
)
from .schemas import TERMINAL_TYPES

logger = logging.getLogger(__name__)


def _step_failure_result(exc: StepFailure) -> dict[str, Any]:
    """The step result for a failed step: its code, and for a validation
    failure the missing field names and the safe message."""
    result: dict[str, Any] = {"reason": exc.code}
    if exc.fields is not None:
        result["missing_fields"] = list(exc.fields)
        result["message"] = exc.message
    return result


class ExecutionState(TypedDict, total=False):
    instanceId: str
    operatorId: str
    operatorRole: str
    templateName: str
    input: dict[str, str]
    steps: list[dict[str, Any]]
    cursor: int
    outcome: str  # RUNNING | REJECTED | FAILED
    finalStatus: str | None
    failureCode: str | None
    events: Annotated[list[dict[str, Any]], operator.add]
    # Gate 2 only: step id -> the recipient(s) the reviewer picked. Steps left
    # out keep the AI or configured destination list.
    deliveryChoices: dict[str, Any]


def _gate_payload(state: ExecutionState, gate: int) -> dict[str, Any]:
    # The two gates count in the run's step positions: gate 1 is step 1, then
    # each template step, then gate 2 after the steps that already ran. Gate 2
    # sits right after the cursor, so it is not always the last position when a
    # terminal step comes before a later non-terminal step.
    total = len(state.get("steps") or []) + 2
    step_number = 1 if gate == 1 else int(state.get("cursor") or 0) + 2
    return {
        "kind": "approval",
        "gate": gate,
        "instanceId": state["instanceId"],
        "stepNumber": step_number,
        "totalSteps": total,
        "step": {
            "id": f"gate_{gate}",
            "name": "Approval gate 1" if gate == 1 else "Approval gate 2",
            "type": "approval",
            "description": (
                "A person must approve the plan before any step runs."
                if gate == 1
                else "A person must approve the result before it is delivered."
            ),
            "config": {},
        },
    }


def _gate_event(gate: int, approved: bool, decision: dict[str, Any]) -> dict[str, Any]:
    return {
        "stepId": f"gate_{gate}",
        "stepType": f"gate_{gate}",
        "status": "APPROVED" if approved else "REJECTED",
        "performedBy": decision.get("by"),
        "result": {"comments": decision.get("comments")},
        "gate": gate,
    }


def build_execution_graph(
    *,
    llm: LlmClient,
    vault: VaultService | None,
    query_runner: QueryRunner | None,
    document_service: DocumentService | None = None,
    delivery: DeliveryService | None = None,
    outbox: Any = None,
):
    async def gate1(state: ExecutionState) -> dict[str, Any]:
        decision = interrupt(_gate_payload(state, 1))
        decision = decision if isinstance(decision, dict) else {}
        approved = bool(decision.get("approved"))
        if not approved:
            return {
                "outcome": "REJECTED",
                "finalStatus": "REJECTED_GATE1",
                "events": [_gate_event(1, False, decision)],
            }
        update: dict[str, Any] = {"events": [_gate_event(1, True, decision)]}
        edited = decision.get("steps")
        if isinstance(edited, list) and edited:
            # The operator edited this run's steps at Gate 1 and Gate 1
            # approved that working copy: run it, not the copy this run
            # started with.
            update["steps"] = edited
        return update

    async def run_step(state: ExecutionState) -> dict[str, Any]:
        steps = state.get("steps") or []
        cursor = int(state.get("cursor") or 0)
        if cursor >= len(steps):
            return {}
        step = steps[cursor]
        # Where this step continues. A branch adds jumps to this table; without
        # one, `next_after` is simply cursor + 1.
        plan = branch_plan(steps)

        routes = routes_of(step)
        if routes is not None:
            expression = str((step.get("config") or {}).get("expression") or "").strip()
            try:
                matched = evaluate_case_condition(
                    expression, dict(state.get("input") or {})
                )
            except StepFailure as exc:
                return {
                    "outcome": "FAILED",
                    "finalStatus": "FAILED",
                    "failureCode": exc.code,
                    "events": [
                        {
                            "stepId": step["id"],
                            "stepType": "logic_condition",
                            "status": "FAILED",
                            "performedBy": None,
                            "result": _step_failure_result(exc),
                        }
                    ],
                }
            target = plan.target(str(step["id"]), matched)
            if target is None:
                # Validation refuses such a template; this guard keeps a stored
                # bad row from sending the run down an arbitrary path.
                return {
                    "outcome": "FAILED",
                    "finalStatus": "FAILED",
                    "failureCode": "BRANCH_TARGET_MISSING",
                    "events": [
                        {
                            "stepId": step["id"],
                            "stepType": "logic_condition",
                            "status": "FAILED",
                            "performedBy": None,
                            "result": {"reason": "BRANCH_TARGET_MISSING"},
                        }
                    ],
                }
            # Only the selected block is entered; the other is never visited.
            return {
                "cursor": target,
                "events": [
                    {
                        "stepId": step["id"],
                        "stepType": "logic_condition",
                        "status": "COMPLETED",
                        "performedBy": None,
                        "result": {
                            "branch": "True" if matched else "False",
                            "matched": matched,
                        },
                    }
                ],
            }

        if step["type"] == "intake":
            submission = interrupt(intake_payload(state, step))
            submission = submission if isinstance(submission, dict) else {}
            if not submission.get("text"):
                return {
                    "outcome": "FAILED",
                    "finalStatus": "FAILED",
                    "failureCode": "INTAKE_NO_TEXT",
                    "events": [
                        {
                            "stepId": step["id"],
                            "stepType": "intake",
                            "status": "FAILED",
                            "performedBy": submission.get("by"),
                            "result": {"reason": "No readable file was supplied at the intake step."},
                        }
                    ],
                }
            updated_input = dict(state.get("input") or {})
            # Grounded facts from the intake text become case fields, but never
            # overwrite a value the case already holds.
            for key, value in (submission.get("facts") or {}).items():
                if not str(updated_input.get(key) or "").strip():
                    updated_input[key] = value
            # The whole reading is kept. The shared client's prompt budget
            # refuses a prompt that cannot fit, so this must not cut the text
            # first and then report success on a partial document.
            updated_input[f"intake.{step['id']}"] = (
                submission.get("aiSummary") or submission.get("text", "")
            )
            return {
                "cursor": plan.next_after(cursor),
                "input": updated_input,
                "events": [attachment_event(step, submission)],
            }

        try:
            event = await execute_step(
                step,
                state,
                llm=llm,
                query_runner=query_runner,
                document_service=document_service,
            )
        except StepFailure as exc:
            return {
                "outcome": "FAILED",
                "finalStatus": "FAILED",
                "failureCode": exc.code,
                "events": [
                    {
                        "stepId": step["id"],
                        "stepType": step["type"],
                        "status": "FAILED",
                        "performedBy": None,
                        "result": _step_failure_result(exc),
                    }
                ],
            }
        except Exception:
            logger.exception("workflow step failed step_type=%s", step.get("type"))
            return {
                "outcome": "FAILED",
                "finalStatus": "FAILED",
                "failureCode": "STEP_FAILED",
                "events": [
                    {
                        "stepId": step["id"],
                        "stepType": step["type"],
                        "status": "FAILED",
                        "performedBy": None,
                        "result": {"reason": "STEP_FAILED"},
                    }
                ],
            }
        # Leaving the TRUE block jumps to the join; every other step continues
        # with the next one in the list.
        return {"cursor": plan.next_after(cursor), "events": [event]}

    async def gate2(state: ExecutionState) -> dict[str, Any]:
        decision = interrupt(_gate_payload(state, 2))
        decision = decision if isinstance(decision, dict) else {}
        approved = bool(decision.get("approved"))
        if not approved:
            return {
                "outcome": "REJECTED",
                "finalStatus": "REJECTED_GATE2",
                "events": [_gate_event(2, False, decision)],
            }
        update: dict[str, Any] = {"events": [_gate_event(2, True, decision)]}
        chosen = decision.get("deliveries")
        if isinstance(chosen, dict) and chosen:
            cleaned: dict[str, Any] = {}
            for key, value in chosen.items():
                if isinstance(value, (list, tuple)):
                    items = [str(item).strip() for item in value if str(item or "").strip()]
                    if items:
                        cleaned[str(key)] = items
                elif str(value or "").strip():
                    cleaned[str(key)] = str(value).strip()
            if cleaned:
                update["deliveryChoices"] = cleaned
        return update

    async def deliver(state: ExecutionState) -> dict[str, Any]:
        steps = state.get("steps") or []
        cursor = int(state.get("cursor") or 0)
        events: list[dict[str, Any]] = []
        for step in steps[cursor:]:
            if step["type"] not in TERMINAL_TYPES:
                try:
                    events.append(
                        await execute_step(
                            step,
                            state,
                            llm=llm,
                            query_runner=query_runner,
                            document_service=document_service,
                        )
                    )
                except StepFailure as exc:
                    return {
                        "outcome": "FAILED",
                        "finalStatus": "FAILED",
                        "failureCode": exc.code,
                        "events": events
                        + [
                            {
                                "stepId": step["id"],
                                "stepType": step["type"],
                                "status": "FAILED",
                                "performedBy": None,
                                "result": _step_failure_result(exc),
                            }
                        ],
                    }
                continue

            # Gate 2 has already been approved. Credentials are decrypted just
            # in time inside deliver_terminal and dropped after the send; the
            # event carries only a recipient hash.
            try:
                result = await deliver_terminal(
                    step,
                    state=state,
                    vault=vault,
                    delivery=delivery,
                    outbox=outbox,
                    recipient_choice=(state.get("deliveryChoices") or {}).get(
                        str(step["id"])
                    ),
                )
            except DeliveryError as exc:
                failure_result: dict[str, Any] = {"reason": exc.code}
                if getattr(exc, "details", None):
                    failure_result["delivery"] = exc.details
                return {
                    "outcome": "FAILED",
                    "finalStatus": "FAILED",
                    "failureCode": exc.code,
                    "events": events
                    + [
                        {
                            "stepId": step["id"],
                            "stepType": step["type"],
                            "status": "FAILED",
                            "performedBy": None,
                            "result": failure_result,
                        }
                    ],
                }
            except Exception:
                logger.exception("workflow delivery failed step_type=%s", step.get("type"))
                return {
                    "outcome": "FAILED",
                    "finalStatus": "FAILED",
                    "failureCode": "STEP_FAILED",
                    "events": events
                    + [
                        {
                            "stepId": step["id"],
                            "stepType": step["type"],
                            "status": "FAILED",
                            "performedBy": None,
                            "result": {"reason": "STEP_FAILED"},
                        }
                    ],
                }
            events.append(
                {
                    "stepId": step["id"],
                    "stepType": step["type"],
                    "status": "COMPLETED",
                    "performedBy": None,
                    "result": result,
                }
            )

        return {
            "cursor": len(steps),
            "finalStatus": "DELIVERED",
            "events": events,
        }

    def after_gate1(state: ExecutionState) -> str:
        return END if state.get("outcome") != "RUNNING" else "run_step"

    def after_step(state: ExecutionState) -> str:
        if state.get("outcome") != "RUNNING":
            return END
        steps = state.get("steps") or []
        cursor = int(state.get("cursor") or 0)
        if cursor >= len(steps):
            return "gate2"
        if steps[cursor].get("type") in TERMINAL_TYPES:
            return "gate2"
        return "run_step"

    def after_gate2(state: ExecutionState) -> str:
        return END if state.get("outcome") != "RUNNING" else "deliver"

    builder = StateGraph(ExecutionState)
    builder.add_node("gate1", gate1)
    builder.add_node("run_step", run_step)
    builder.add_node("gate2", gate2)
    builder.add_node("deliver", deliver)
    builder.add_edge(START, "gate1")
    builder.add_conditional_edges("gate1", after_gate1, ["run_step", END])
    builder.add_conditional_edges("run_step", after_step, ["run_step", "gate2", END])
    builder.add_conditional_edges("gate2", after_gate2, ["deliver", END])
    builder.add_edge("deliver", END)
    return builder


class WorkflowEngine:
    def __init__(
        self,
        *,
        checkpointer: Any,
        llm: LlmClient,
        vault: VaultService | None = None,
        query_runner: QueryRunner | None = None,
        document_service: DocumentService | None = None,
        delivery: DeliveryService | None = None,
        outbox: Any = None,
    ) -> None:
        self._outbox = outbox
        self._graph = build_execution_graph(
            llm=llm,
            vault=vault,
            query_runner=query_runner,
            document_service=document_service,
            delivery=delivery,
            outbox=outbox,
        ).compile(checkpointer=checkpointer)

    @property
    def outbox(self) -> Any:
        return self._outbox

    @staticmethod
    def _config(instance_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": instance_id}, "recursion_limit": 100}

    async def start(self, state: ExecutionState) -> dict[str, Any]:
        return await self._graph.ainvoke(state, self._config(state["instanceId"]))

    async def resume(self, instance_id: str, value: dict[str, Any]) -> dict[str, Any]:
        return await self._graph.ainvoke(Command(resume=value), self._config(instance_id))

    @staticmethod
    def interrupt_of(result: dict[str, Any] | None) -> dict[str, Any] | None:
        if not result:
            return None
        interrupts = result.get("__interrupt__")
        if not interrupts:
            return None
        first = interrupts[0]
        value = getattr(first, "value", None)
        return value if isinstance(value, dict) else None


__all__ = ["WorkflowEngine", "ExecutionState", "build_execution_graph"]
