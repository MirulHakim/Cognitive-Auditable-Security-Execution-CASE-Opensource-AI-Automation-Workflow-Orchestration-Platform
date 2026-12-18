"""CASE — LangGraph execution with two fixed approval gates (D7).

    START -> Gate 1 -> automatic steps (intake may pause) -> Gate 2 -> deliver -> END

An `approval` node is no longer a template step. The only pauses a person can
answer are the two engine gates and an intake upload. Checkpoints are keyed by
the workflow instance id, so a restart resumes exactly where the run stopped.
"""

from __future__ import annotations

import asyncio
import logging
import operator
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from ..ai_intent.extraction import ExtractionError, extract_request
from ..ai_intent.file_reader import FileReadError, read_upload
from ..ai_intent.llm import LlmClient, LlmUnavailable
from ..integrations import DeliveryService
from ..security.services import VaultService
from ..security.whitelist import WhitelistStore, evaluate_ingress
from .branching import branch_plan, routes_of
from .config import get_workflow_settings
from .document_service import DocumentService
from .inbound_attachments import (
    StagedAttachmentError,
    discard_staged_attachments,
    load_staged_attachment,
)
from .outbound import DeliveryError, deliver_terminal
from .steps import (
    QueryRunner,
    StepFailure,
    attachment_event,
    evaluate_case_condition,
    execute_step,
    file_hash,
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
    # Gate 2 only: step id -> the recipient the reviewer picked. Steps left out
    # keep the AI or configured destination.
    deliveryChoices: dict[str, str]
    # Gate 2 only: step id -> the authorised recipient resolved by the system
    # (for example a single whitelisted Telegram contact).
    resolvedDeliveries: dict[str, str]
    # Gate 2 approval: step id -> the immutable payload snapshot the reviewer
    # approved, plus the reviewer id kept for the pre-send whitelist recheck.
    deliverySnapshots: dict[str, dict[str, Any]]
    deliveryApprovedBy: str
    # Opaque references to staged raw Gmail/Telegram attachments that arrived
    # with the request. They are read and consumed by the first intake step
    # after Gate 1.
    inboundAttachments: list[dict[str, Any]]


def _missing_requested_document(state: ExecutionState) -> str | None:
    """Return the requested format when no matching file was actually generated."""
    requested = str((state.get("input") or {}).get("_document_format") or "").strip().upper()
    if not requested:
        return None
    for event in state.get("events") or []:
        if event.get("stepType") != "document" or event.get("status") != "COMPLETED":
            continue
        result = event.get("result") or {}
        fmt = str(result.get("format") or "").strip().upper()
        if fmt == requested and str(result.get("file") or "").strip():
            return None
    return requested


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


async def _read_inbound_attachments(
    refs: list[dict[str, Any]],
    *,
    accepted: list[str] | tuple[str, ...] | None = None,
    include_spreadsheet: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, str] | None]:
    """Read staged Gmail/Telegram files after Gate 1 with the shared reader.

    Every staged file is discarded afterwards, whether reading succeeded or
    failed. A failed file stops the batch with the reader's stable code so the
    intake step can fail cleanly instead of passing partial content on.
    """
    readings: list[dict[str, Any]] = []
    failed: dict[str, str] | None = None
    try:
        for ref in refs:
            if not isinstance(ref, dict):
                failed = {
                    "errorCode": "ATTACHMENT_UNAVAILABLE",
                    "error": "An inbound attachment is no longer available.",
                }
                break
            error_code = str(ref.get("errorCode") or "")
            if error_code:
                failed = {
                    "errorCode": error_code,
                    "error": str(ref.get("error") or ""),
                }
                break
            try:
                data = await asyncio.to_thread(load_staged_attachment, ref)
            except StagedAttachmentError as exc:
                failed = {"errorCode": exc.code, "error": exc.message}
                break
            digest = file_hash(data)
            try:
                reading = await asyncio.to_thread(
                    read_upload,
                    file_name=str(ref.get("fileName") or "attachment"),
                    mime_type=str(ref.get("mimeType") or "application/octet-stream"),
                    data=data,
                    accepted=accepted,
                    include_spreadsheet=include_spreadsheet,
                )
            except FileReadError as exc:
                failed = {"errorCode": exc.code, "error": exc.message}
                break
            entry = dict(reading)
            entry["fileHash"] = digest
            readings.append(entry)
    finally:
        await asyncio.to_thread(discard_staged_attachments, refs)
    return readings, failed


def _combine_spreadsheet_payloads(readings: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Combine structured CSV/XLSX readings into one bounded XLSX payload."""
    sheets: list[dict[str, Any]] = []
    seen: set[str] = set()
    title = "Excel workbook"
    for reading in readings:
        payload = reading.get("spreadsheet")
        if not isinstance(payload, dict):
            continue
        if not title or title == "Excel workbook":
            candidate = str(payload.get("title") or "").strip()
            if candidate:
                title = candidate
        for raw_sheet in payload.get("sheets") or []:
            if not isinstance(raw_sheet, dict):
                continue
            base = str(raw_sheet.get("name") or "Sheet").strip()[:31] or "Sheet"
            name = base
            suffix = 2
            while name.casefold() in seen:
                tail = f"_{suffix}"
                name = (base[: 31 - len(tail)] + tail) or f"Sheet{suffix}"
                suffix += 1
            seen.add(name.casefold())
            sheets.append(
                {
                    **raw_sheet,
                    "name": name,
                    "title": raw_sheet.get("title") or title,
                }
            )
    if not sheets:
        return None
    return {"title": title, "sheets": sheets}


def build_execution_graph(
    *,
    llm: LlmClient,
    vault: VaultService | None,
    query_runner: QueryRunner | None,
    document_service: DocumentService | None = None,
    delivery: DeliveryService | None = None,
    outbox: Any = None,
    whitelist: WhitelistStore | None = None,
):
    recipient_authorizer = None
    if whitelist is not None:

        async def authorise_recipient(
            operator_id: str, channel: str, recipient: str
        ) -> bool:
            decision = await evaluate_ingress(
                store=whitelist,
                workspace_id=str(get_workflow_settings().workspace_id),
                operator_id=operator_id,
                channel=channel,
                sender_identifier=recipient,
            )
            return decision.allowed

        recipient_authorizer = authorise_recipient

    async def gate1(state: ExecutionState) -> dict[str, Any]:
        decision = interrupt(_gate_payload(state, 1))
        decision = decision if isinstance(decision, dict) else {}
        approved = bool(decision.get("approved"))
        if not approved:
            staged = state.get("inboundAttachments") or []
            if staged:
                await asyncio.to_thread(discard_staged_attachments, staged)
            return {
                "outcome": "REJECTED",
                "finalStatus": "REJECTED_GATE1",
                "inboundAttachments": [],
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
            step_config = dict(step.get("config") or {})
            source_mode = bool(step_config.get("spreadsheetSource"))
            accepted = (
                step.get("acceptedFileTypes") or step_config.get("acceptedFileTypes")
                if source_mode
                else None
            )
            inbound = [
                item
                for item in (state.get("inboundAttachments") or [])
                if isinstance(item, dict)
            ]
            if inbound:
                readings, failed = await _read_inbound_attachments(
                    inbound,
                    accepted=accepted,
                    include_spreadsheet=source_mode,
                )
                if failed is not None:
                    code = str(failed.get("errorCode") or "ATTACHMENT_READ_FAILED")
                    return {
                        "outcome": "FAILED",
                        "finalStatus": "FAILED",
                        "failureCode": code,
                        "inboundAttachments": [],
                        "events": [
                            {
                                "stepId": step["id"],
                                "stepType": "intake",
                                "status": "FAILED",
                                "performedBy": None,
                                "result": {
                                    "reason": code,
                                    "message": str(failed.get("error") or ""),
                                },
                            }
                        ],
                    }
                inbound = readings
                spreadsheet_payload = (
                    _combine_spreadsheet_payloads(inbound) if source_mode else None
                )
                if source_mode and spreadsheet_payload is None:
                    return {
                        "outcome": "FAILED",
                        "finalStatus": "FAILED",
                        "failureCode": "XLSX_SOURCE_INVALID",
                        "inboundAttachments": [],
                        "events": [
                            {
                                "stepId": step["id"],
                                "stepType": "intake",
                                "status": "FAILED",
                                "performedBy": None,
                                "result": {
                                    "reason": "XLSX_SOURCE_INVALID",
                                    "message": "The attached file has no usable spreadsheet data.",
                                },
                            }
                        ],
                    }
                combined_text = "\n\n".join(
                    str(item.get("text") or "").strip()
                    for item in inbound
                    if str(item.get("text") or "").strip()
                )
                if not combined_text.strip():
                    return {
                        "outcome": "FAILED",
                        "finalStatus": "FAILED",
                        "failureCode": "INTAKE_NO_TEXT",
                        "inboundAttachments": [],
                        "events": [
                            {
                                "stepId": step["id"],
                                "stepType": "intake",
                                "status": "FAILED",
                                "performedBy": None,
                                "result": {
                                    "reason": "No readable file was supplied at the intake step."
                                },
                            }
                        ],
                    }
                wanted: list[str] = []
                for candidate in state.get("steps") or []:
                    if candidate.get("type") != "validation":
                        continue
                    config = dict(candidate.get("config") or {})
                    for name in config.get("requiredFields") or []:
                        name = str(name).strip()
                        if name and name not in wanted:
                            wanted.append(name)
                facts: dict[str, str] = {}
                extraction_status = "SKIPPED"
                if not source_mode:
                    try:
                        extracted = await extract_request(
                            combined_text, llm, wanted_fields=wanted or None
                        )
                        facts = {fact.field: fact.value for fact in extracted.facts}
                        extraction_status = "EXTRACTED" if facts else "NO_FACTS"
                    except (ExtractionError, LlmUnavailable):
                        extraction_status = "FAILED"
                file_hashes = [
                    str(item.get("fileHash"))
                    for item in inbound
                    if item.get("fileHash")
                ]
                page_values = [
                    int(item["pages"])
                    for item in inbound
                    if isinstance(item.get("pages"), int)
                ]
                first = inbound[0]
                submission = {
                    "fileName": first.get("fileName"),
                    "mimeType": first.get("mimeType"),
                    "bytes": sum(int(item.get("bytes") or 0) for item in inbound),
                    "method": (
                        first.get("method")
                        if len(inbound) == 1
                        else "combined"
                    ),
                    "chars": sum(int(item.get("chars") or 0) for item in inbound),
                    "text": combined_text,
                    "totalChars": sum(
                        int(item.get("totalChars") or item.get("chars") or 0)
                        for item in inbound
                    ),
                    "truncated": any(bool(item.get("truncated")) for item in inbound),
                    "pages": sum(page_values) if page_values else None,
                    "fileHash": first.get("fileHash") if len(inbound) == 1 else None,
                    "fileHashes": file_hashes,
                    "attachmentCount": len(inbound),
                    "facts": facts,
                    "factCount": len(facts),
                    "extractionStatus": extraction_status,
                    "source": "INBOUND",
                    "by": state.get("operatorId"),
                }
                updated_input = dict(state.get("input") or {})
                for key, value in facts.items():
                    if not str(updated_input.get(key) or "").strip():
                        updated_input[key] = value
                updated_input[f"intake.{step['id']}"] = combined_text
                if spreadsheet_payload is not None:
                    updated_input["_xlsx_payload"] = spreadsheet_payload
                return {
                    "cursor": plan.next_after(cursor),
                    "input": updated_input,
                    "inboundAttachments": [],
                    "events": [attachment_event(step, submission)],
                }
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
        # No intake step can run after Gate 2, so staged files left unconsumed
        # (for example a workflow without an intake step) are removed here.
        staged = state.get("inboundAttachments") or []
        if staged:
            await asyncio.to_thread(discard_staged_attachments, staged)
        decision = interrupt(_gate_payload(state, 2))
        decision = decision if isinstance(decision, dict) else {}
        approved = bool(decision.get("approved"))
        if not approved:
            return {
                "outcome": "REJECTED",
                "finalStatus": "REJECTED_GATE2",
                "inboundAttachments": [],
                "events": [_gate_event(2, False, decision)],
            }
        update: dict[str, Any] = {
            "events": [_gate_event(2, True, decision)],
            "inboundAttachments": [],
        }
        chosen = decision.get("deliveries")
        if isinstance(chosen, dict) and chosen:
            update["deliveryChoices"] = {
                str(key): str(value).strip()
                for key, value in chosen.items()
                if str(value or "").strip()
            }
        resolved = decision.get("resolvedDeliveries")
        if isinstance(resolved, dict) and resolved:
            update["resolvedDeliveries"] = {
                str(key): str(value).strip()
                for key, value in resolved.items()
                if str(value or "").strip()
            }
        snapshots = decision.get("deliverySnapshots")
        if isinstance(snapshots, dict) and snapshots:
            update["deliverySnapshots"] = {
                str(key): value
                for key, value in snapshots.items()
                if isinstance(value, dict)
            }
        approved_by = str(decision.get("by") or "").strip()
        if approved_by:
            update["deliveryApprovedBy"] = approved_by
        return update

    async def deliver(state: ExecutionState) -> dict[str, Any]:
        steps = state.get("steps") or []
        cursor = int(state.get("cursor") or 0)
        missing_format = _missing_requested_document(state)
        if missing_format is not None:
            target = steps[cursor] if cursor < len(steps) else None
            return {
                "outcome": "FAILED",
                "finalStatus": "FAILED",
                "failureCode": "DOCUMENT_GENERATION_REQUIRED",
                "events": [
                    {
                        "stepId": str((target or {}).get("id") or "document"),
                        "stepType": str((target or {}).get("type") or "document"),
                        "status": "FAILED",
                        "performedBy": None,
                        "result": {
                            "reason": "DOCUMENT_GENERATION_REQUIRED",
                            "format": missing_format,
                        },
                    }
                ],
            }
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
                    resolved_recipient=(state.get("resolvedDeliveries") or {}).get(
                        str(step["id"])
                    ),
                    approved_snapshot=(state.get("deliverySnapshots") or {}).get(
                        str(step["id"])
                    ),
                    approved_by=state.get("deliveryApprovedBy"),
                    authorise_recipient=recipient_authorizer,
                )
            except DeliveryError as exc:
                failed_result: dict[str, Any] = {"reason": exc.code}
                integrity = getattr(exc, "integrity_verified", None)
                if integrity is not None:
                    failed_result["integrityVerified"] = bool(integrity)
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
                            "result": failed_result,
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
        whitelist: WhitelistStore | None = None,
    ) -> None:
        self._outbox = outbox
        self._graph = build_execution_graph(
            llm=llm,
            vault=vault,
            query_runner=query_runner,
            document_service=document_service,
            delivery=delivery,
            outbox=outbox,
            whitelist=whitelist,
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
