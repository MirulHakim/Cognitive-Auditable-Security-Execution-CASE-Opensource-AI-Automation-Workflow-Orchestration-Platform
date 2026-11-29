"""CASE — run orchestration: gates, intake, cancellation, delivery, close.

Audit patterns (UNIFICATION_PLAN §6):

* Pattern A — the row and its audit event share one transaction:
  TEMPLATE_MANUALLY_SELECTED and TEMPLATE_INSTANTIATED at start.
* Pattern B — log first, then resume the graph, so a failed audit write stops
  the run before it moves: GATE1_*, GATE2_*, EXECUTION_STARTED,
  ATTACHMENT_EXTRACTED, EXECUTION_CANCELLED.
* Completion logs EXECUTION_CLOSED and immediately seals provenance.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
from uuid import UUID

from ..ai_intent.llm import LlmClient, LlmUnavailable
from ..ai_intent.file_reader import FileReadError, read_upload
from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger, NullAuditLogger
from ..security.models import CurrentUser
from ..security.services import VaultService
from ..standardization.utils import sha256_hex
from ..storage.database import Database
from .config import get_workflow_settings
from .documents import resolve_document
from .engine import WorkflowEngine
from .errors import conflict, not_found, unprocessable
from .instance_repo import InstanceRepo, instance_to_json
from .schemas import (
    QUERYABLE_TABLES,
    QUERY_COLUMNS,
    TERMINAL_TYPES,
    StartInstanceRequest,
    step_to_json,
)
from .steps import ai_content_details, attachment_event, file_hash, intake_payload
from .template_repo import TemplateRepo
from .template_service import compute_template_hash

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = {"COMPLETED", "REJECTED", "CANCELLED", "FAILED"}
GATE_STEPS = {"gate_1", "gate_2"}


def template_executable(template: dict[str, Any], *, run_once: bool = False) -> bool:
    """Whether this template may run now.

    D2: a template drafted for one request runs once under Gate 1 and stays
    PENDING (inactive) until it is approved, so later requests cannot pick it.
    """
    if template.get("reviewStatus") == "APPROVED" and template.get("isActive"):
        return True
    return bool(
        run_once
        and template.get("origin") == "AI_DRAFTED"
        and template.get("reviewStatus") == "PENDING"
    )


def execution_id_of(value: str) -> str:
    """Normalise the id Ingress supplied; it becomes the instance and thread id."""
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError):
        raise unprocessable(
            "The request id is not a valid execution id.", {"executionId": str(value)}
        ) from None


class InstanceService:
    def __init__(
        self,
        database: Database,
        templates: TemplateRepo,
        instances: InstanceRepo,
        engine: WorkflowEngine,
        llm: LlmClient,
        vault: VaultService | None = None,
        audit: AuditLogger | None = None,
    ) -> None:
        self._db = database
        self._templates = templates
        self._instances = instances
        self._engine = engine
        self._llm = llm
        self._vault = vault
        self._audit = audit or NullAuditLogger()
        self.settings = get_workflow_settings()

    # ------------------------------------------------------------------
    # Audit / helpers
    # ------------------------------------------------------------------

    async def _log(
        self,
        *,
        user: CurrentUser,
        action: AuditAction,
        instance_id: str,
        details: dict[str, Any],
        session: Any = None,
        outcome: str = "SUCCESS",
        source: str = "WEB_APP",
        actor: str | None = None,
        role: str | None = None,
    ) -> None:
        await self._audit.log_event(
            workspace_id=str(self.settings.workspace_id),
            actor=actor or user.user_id,
            role=role or user.audit_role,
            action=action.value,
            target=f"instance:{instance_id}",
            source=source,
            outcome=outcome,
            details=details,
            execution_id=instance_id,
            session=session,
        )

    async def _seal(self, instance_id: str) -> None:
        try:
            await self._audit.seal_provenance(str(self.settings.workspace_id), instance_id)
        except Exception:
            # The run is already closed; a sealing failure is an audit problem,
            # not a reason to change the workflow outcome.
            logger.warning("provenance seal failed instance=%s", instance_id)

    async def _latest_document_hash(self, instance_id: str) -> str:
        for run in reversed(await self._instances.step_runs(instance_id)):
            if run["stepType"] == "document" and run["result"].get("documentHash"):
                return str(run["result"]["documentHash"])
        instance = await self._instances.get(instance_id)
        return sha256_hex({"input": (instance or {}).get("input") or {}})

    def _comment_hash(self, comments: str | None) -> str | None:
        return sha256_hex(comments.strip()) if comments and comments.strip() else None

    async def _query_runner(self, table: str, column: str, value: str, limit: int) -> list[dict[str, Any]]:
        if table not in QUERYABLE_TABLES:
            raise ValueError("table not allowed")
        columns = QUERY_COLUMNS[table]
        allowed_columns = {part.strip() for part in columns.split(",")}
        if column not in allowed_columns:
            raise ValueError("column not allowed")
        limit = max(1, min(int(limit or 10), 50))
        sql = f"SELECT {columns} FROM {table}"  # noqa: S608 - both parts come from constants
        params: list[Any] = []
        if value != "":
            sql += f" WHERE {column}::text = %s"
            params.append(value)
        sql += " LIMIT %s"
        params.append(limit)
        async with self._db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, params)
                rows = await cur.fetchall()
                names = [item.name for item in cur.description or []]
        return [dict(zip(names, row)) for row in rows]

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    async def list(self, filters: dict[str, str]) -> list[dict[str, Any]]:
        return await self._instances.list(filters)

    async def detail(self, instance_id: str) -> dict[str, Any]:
        instance = await self._instances.get(instance_id)
        if instance is None:
            raise not_found(f"Workflow instance {instance_id} not found.")
        return {
            "instance": instance,
            "stepRuns": await self._instances.step_runs(instance_id),
            "pendingApproval": self.pending_gate(instance),
        }

    def pending_gate(self, instance: dict[str, Any]) -> dict[str, Any] | None:
        if instance.get("status") != "PAUSED":
            return None
        current = instance.get("currentStep")
        steps = instance.get("steps") or []
        if not current:
            return None
        if current in GATE_STEPS:
            gate = 1 if current == "gate_1" else 2
            total = len(steps) + 2
            return {
                "kind": "approval",
                "instanceId": instance["instanceId"],
                "stepNumber": gate if gate == 1 else total - 1,
                "totalSteps": total,
                "step": {
                    "id": current,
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
        step = next((item for item in steps if item.get("id") == current), None)
        if step is None:
            return None
        if step.get("type") == "intake":
            payload = intake_payload(
                {"instanceId": instance["instanceId"], "cursor": int(instance["cursorIndex"]), "steps": steps},
                step,
            )
            return {
                "kind": "intake",
                "instanceId": instance["instanceId"],
                "stepNumber": int(instance["cursorIndex"]) + 1,
                "totalSteps": len(steps),
                "step": step,
                "acceptedFileTypes": payload["acceptedFileTypes"],
                "instruction": payload["instruction"],
            }
        return None

    # ------------------------------------------------------------------
    # Start
    # ------------------------------------------------------------------

    async def start(
        self,
        *,
        template_id: str,
        case_input: dict[str, str] | None,
        user: CurrentUser,
        run_once: bool = False,
        source: str = "WEB_APP",
        ai_template_id: str | None = None,
        instance_id: str | None = None,
    ) -> dict[str, Any]:
        template = await self._templates.get(template_id)
        if template is None:
            raise not_found(f"Template {template_id} not found.")
        if not template_executable(template, run_once=run_once):
            raise conflict(
                "Only templates that are APPROVED and active can be executed.",
                {"reviewStatus": template["reviewStatus"], "isActive": template["isActive"]},
            )
        if instance_id is not None:
            instance_id = execution_id_of(instance_id)

        steps = [step_to_json(item) for item in template["steps"]]
        template_hash = template.get("templateHash") or compute_template_hash(steps)
        executed_hash = compute_template_hash(steps)

        async with self._db.transaction() as tx:
            instance = await self._instances.create(
                template_id=template["templateId"],
                template_name=template["name"],
                template_version=template["version"],
                steps=steps,
                input_data=dict(case_input or {}),
                created_by=user.user_id,
                approved_template_hash=template_hash,
                executed_template_hash=executed_hash,
                source=source,
                instance_id=instance_id,
                session=tx,
            )
            await self._log(
                user=user,
                action=AuditAction.TEMPLATE_MANUALLY_SELECTED,
                instance_id=instance["instanceId"],
                source=source,
                details={
                    "ai_template_id": ai_template_id,
                    "template_id": template["templateId"],
                    "template_version": template["version"],
                    "source_template_hash": template_hash,
                },
                session=tx,
            )
            await self._log(
                user=user,
                action=AuditAction.TEMPLATE_INSTANTIATED,
                instance_id=instance["instanceId"],
                details={
                    "template_id": template["templateId"],
                    "template_version": template["version"],
                    "working_copy_id": instance["instanceId"],
                    "revision": 0,
                    "content_hash": executed_hash,
                },
                source=source,
                session=tx,
            )

        # Pattern B: Gate 1 is not "submitted" until the audit row exists.
        await self._log(
            user=user,
            action=AuditAction.GATE1_SUBMITTED,
            instance_id=instance["instanceId"],
            source=source,
            details={
                "revision": 0,
                "template_id": template["templateId"],
                "template_version": template["version"],
            },
        )

        state = {
            "instanceId": instance["instanceId"],
            "operatorId": user.user_id,
            "templateName": instance["templateName"],
            "input": instance["input"],
            "steps": steps,
            "cursor": 0,
            "outcome": "RUNNING",
            "finalStatus": None,
            "failureCode": None,
            "events": [],
        }
        try:
            result = await self._engine.start(state)
        except Exception:
            logger.exception("workflow engine failed to start instance=%s", instance["instanceId"])
            await self._fail_instance(instance["instanceId"], user, "ENGINE_START_FAILED")
            return await self.detail(instance["instanceId"])

        return await self._reconcile(instance["instanceId"], result, user, set())

    # ------------------------------------------------------------------
    # Respond (Gate 1 / Gate 2)
    # ------------------------------------------------------------------

    async def respond(
        self,
        instance_id: str,
        *,
        approved: bool,
        comments: str | None,
        user: CurrentUser,
    ) -> dict[str, Any]:
        instance = await self._instances.get(instance_id)
        if instance is None:
            raise not_found(f"Workflow instance {instance_id} not found.")
        if instance["status"] != "PAUSED":
            raise conflict(
                f"This workflow is {instance['status']}; only a PAUSED workflow is waiting for a decision.",
                {"instanceStatus": instance["status"]},
            )
        current = instance.get("currentStep")
        if current not in GATE_STEPS:
            raise conflict(
                "This workflow is not waiting for an approval decision.",
                {"instanceStatus": instance["status"], "currentStep": current},
            )
        gate = 1 if current == "gate_1" else 2
        comment_hash = self._comment_hash(comments)
        decision = {"approved": approved, "by": user.user_id, "comments": comments}

        if gate == 1:
            action = AuditAction.GATE1_APPROVED if approved else AuditAction.GATE1_REJECTED
            details: dict[str, Any] = {"revision": 0, "approved_template_hash": instance["approvedTemplateHash"]}
            if not approved:
                details = {"revision": 0}
            if comment_hash:
                details["comment_hash"] = comment_hash
            await self._log(
                user=user,
                action=action,
                instance_id=instance_id,
                details=details,
                outcome="SUCCESS" if approved else "FAILURE",
            )
            if approved:
                await self._log(
                    user=user,
                    action=AuditAction.EXECUTION_STARTED,
                    instance_id=instance_id,
                    details={
                        "approved_template_hash": instance["approvedTemplateHash"],
                        "executed_template_hash": instance["executedTemplateHash"],
                    },
                )
        else:
            action = AuditAction.GATE2_APPROVED if approved else AuditAction.GATE2_REJECTED
            details = {"document_hash": await self._latest_document_hash(instance_id)}
            if comment_hash:
                details["comment_hash"] = comment_hash
            await self._log(
                user=user,
                action=action,
                instance_id=instance_id,
                details=details,
                outcome="SUCCESS" if approved else "FAILURE",
            )

        existing = {(run["stepId"], run["status"]) for run in await self._instances.step_runs(instance_id)}

        if not approved:
            final_status = "REJECTED_GATE1" if gate == 1 else "REJECTED_GATE2"
            await self._instances.record_step_run(
                instance_id=instance_id,
                step_id=current,
                step_type=current,
                gate=gate,
                status="REJECTED",
                performed_by=user.user_id,
                result={"comments": comments},
            )
            await self._instances.update(
                instance_id,
                status="REJECTED",
                current_step=current,
                cursor=int(instance["cursorIndex"]),
                final_status=final_status,
                closed=True,
            )
            await self._log(
                user=user,
                action=AuditAction.EXECUTION_CLOSED,
                instance_id=instance_id,
                details={"final_status": final_status},
            )
            await self._seal(instance_id)
            return await self.detail(instance_id)

        try:
            result = await self._engine.resume(instance_id, decision)
        except Exception:
            logger.exception("workflow resume failed instance=%s", instance_id)
            await self._fail_instance(instance_id, user, "ENGINE_RESUME_FAILED")
            return await self.detail(instance_id)

        return await self._reconcile(instance_id, result, user, existing)

    # ------------------------------------------------------------------
    # Intake
    # ------------------------------------------------------------------

    async def submit_intake(
        self,
        instance_id: str,
        *,
        file_name: str,
        mime_type: str,
        data: bytes,
        user: CurrentUser,
    ) -> dict[str, Any]:
        instance = await self._instances.get(instance_id)
        if instance is None:
            raise not_found(f"Workflow instance {instance_id} not found.")
        if instance["status"] != "PAUSED":
            raise conflict(
                f"This workflow is {instance['status']}; only a PAUSED workflow is waiting for a file.",
                {"instanceStatus": instance["status"]},
            )
        step = next(
            (item for item in instance["steps"] if item.get("id") == instance.get("currentStep")), None
        )
        if step is None or step.get("type") != "intake":
            raise conflict("This workflow is not waiting for a file.", {"instanceStatus": instance["status"]})

        gate = self.pending_gate(instance) or {}
        accepted = gate.get("acceptedFileTypes") or ["pdf", "jpg", "jpeg", "png"]
        try:
            reading = read_upload(
                file_name=file_name, mime_type=mime_type, data=data, accepted=accepted
            )
        except FileReadError as exc:
            raise unprocessable(exc.message, {"code": exc.code}) from None

        digest = file_hash(data)
        instruction = gate.get("instruction")
        ai_summary = None
        if instruction:
            try:
                ai_summary = await self._llm.generate_text(
                    f"Instruction: {instruction}\n\nDocument:\n{reading['text'][:12_000]}\n\nAnswer:",
                    temperature=0.2,
                )
            except LlmUnavailable:
                ai_summary = None
        reading["aiSummary"] = ai_summary
        reading["fileHash"] = digest

        # Pattern B: no resume until the attachment event is recorded.
        await self._log(
            user=user,
            action=AuditAction.ATTACHMENT_EXTRACTED,
            instance_id=instance_id,
            details={
                "attachment_count": 1,
                "file_hashes": [digest],
                "extracted_chars": int(reading["chars"]),
            },
        )

        existing = {(run["stepId"], run["status"]) for run in await self._instances.step_runs(instance_id)}
        submission = {
            "by": user.user_id,
            "fileName": reading["fileName"],
            "mimeType": reading["mimeType"],
            "bytes": reading["bytes"],
            "method": reading["method"],
            "chars": reading["chars"],
            "text": reading["text"],
            "aiSummary": ai_summary,
            "fileHash": digest,
        }
        try:
            result = await self._engine.resume(instance_id, submission)
        except Exception:
            logger.exception("workflow intake resume failed instance=%s", instance_id)
            await self._fail_instance(instance_id, user, "ENGINE_RESUME_FAILED")
            return await self.detail(instance_id)
        return await self._reconcile(instance_id, result, user, existing)

    # ------------------------------------------------------------------
    # Cancel / document / failures
    # ------------------------------------------------------------------

    async def cancel(self, instance_id: str, user: CurrentUser) -> dict[str, Any]:
        instance = await self._instances.get(instance_id)
        if instance is None:
            raise not_found(f"Workflow instance {instance_id} not found.")
        if instance["status"] in TERMINAL_STATUSES:
            raise conflict(
                f"This workflow already finished ({instance['status']}).",
                {"instanceStatus": instance["status"]},
            )
        await self._log(
            user=user,
            action=AuditAction.EXECUTION_CANCELLED,
            instance_id=instance_id,
            details={"reason_code": "OPERATOR_CANCELLED"},
        )
        await self._instances.update(
            instance_id,
            status="CANCELLED",
            current_step=None,
            cursor=int(instance["cursorIndex"]),
            final_status="CANCELLED",
            closed=True,
        )
        await self._log(
            user=user,
            action=AuditAction.EXECUTION_CLOSED,
            instance_id=instance_id,
            details={"final_status": "CANCELLED"},
        )
        await self._seal(instance_id)
        return await self.detail(instance_id)

    async def document(self, instance_id: str, step_id: str) -> tuple[Path, str, str]:
        instance = await self._instances.get(instance_id)
        if instance is None:
            raise not_found(f"Workflow instance {instance_id} not found.")
        step = next((item for item in instance["steps"] if item.get("id") == step_id), None)
        if step is None or step.get("type") != "document":
            raise not_found(f"This instance has no document step '{step_id}'.")
        run = await self._instances.step_run(instance_id, step_id)
        result = (run or {}).get("result") or {}
        path = resolve_document(result.get("file"))
        if path is None:
            raise not_found("The generated document file no longer exists on disk.")
        return path, path.name, str(result.get("mimeType") or "application/octet-stream")

    async def _fail_instance(self, instance_id: str, user: CurrentUser, reason: str) -> None:
        await self._log(
            user=user,
            action=AuditAction.EXECUTION_FAILED,
            instance_id=instance_id,
            details={"reason_code": reason},
            outcome="FAILURE",
        )
        await self._instances.update(
            instance_id,
            status="FAILED",
            current_step=None,
            cursor=0,
            final_status="FAILED",
            failure_code=reason,
            closed=True,
        )
        await self._log(
            user=user,
            action=AuditAction.EXECUTION_CLOSED,
            instance_id=instance_id,
            details={"final_status": "FAILED"},
            outcome="FAILURE",
        )
        await self._seal(instance_id)

    # ------------------------------------------------------------------
    # Reconcile graph result with PostgreSQL
    # ------------------------------------------------------------------

    async def _reconcile(
        self,
        instance_id: str,
        result: dict[str, Any] | None,
        user: CurrentUser,
        existing: set[tuple[str, str]],
    ) -> dict[str, Any]:
        result = result or {}
        interrupt = WorkflowEngine.interrupt_of(result)
        state = {key: value for key, value in result.items() if not key.startswith("__")}
        events = list(state.get("events") or [])

        for event in events:
            key = (str(event.get("stepId")), str(event.get("status")))
            gate = event.get("gate")
            if gate is None and str(event.get("stepType")).startswith("gate_"):
                gate = int(str(event["stepType"]).split("_")[1])
            await self._instances.record_step_run(
                instance_id=instance_id,
                step_id=str(event["stepId"]),
                step_type=str(event["stepType"]),
                gate=gate,
                status=str(event["status"]),
                performed_by=event.get("performedBy"),
                result=dict(event.get("result") or {}),
            )
            if key in existing:
                continue
            ai_details = ai_content_details(event)
            if ai_details is not None:
                # Rule 5: the text itself never reaches Audit, only its hash.
                await self._log(
                    user=user,
                    action=AuditAction.AI_CONTENT_GENERATED,
                    instance_id=instance_id,
                    details=ai_details,
                    actor=self._llm.model_name,
                    role="AI",
                    source="SYSTEM",
                )
            elif event.get("stepType") == "document" and event.get("status") == "COMPLETED":
                payload = dict(event.get("result") or {})
                await self._log(
                    user=user,
                    action=AuditAction.DOCUMENT_GENERATED,
                    instance_id=instance_id,
                    details={
                        "step_id": event["stepId"],
                        "document_hash": payload.get("documentHash"),
                        "format": payload.get("format"),
                        "bytes": payload.get("bytes"),
                    },
                )
            elif event.get("stepType") in TERMINAL_TYPES and event.get("status") == "COMPLETED":
                payload = dict(event.get("result") or {})
                await self._log(
                    user=user,
                    action=AuditAction.JOB_DELIVERED,
                    instance_id=instance_id,
                    details={
                        "channel": payload.get("channel"),
                        "delivered": bool(payload.get("delivered")),
                        "mode": payload.get("mode", "simulated"),
                    },
                )
            elif event.get("status") == "FAILED":
                await self._log(
                    user=user,
                    action=AuditAction.EXECUTION_FAILED,
                    instance_id=instance_id,
                    details={"reason_code": str((event.get("result") or {}).get("reason") or "STEP_FAILED")},
                    outcome="FAILURE",
                )

        cursor = int(state.get("cursor") or 0)
        if interrupt is not None:
            kind = interrupt.get("kind")
            current_step = (
                f"gate_{int(interrupt.get('gate') or 1)}"
                if kind == "approval"
                else str((interrupt.get("step") or {}).get("id") or "")
            )
            await self._instances.update(
                instance_id,
                status="PAUSED",
                current_step=current_step or None,
                cursor=cursor,
                final_status=None,
                closed=False,
            )
            return await self.detail(instance_id)

        final_status = state.get("finalStatus") or "FAILED"
        outcome = state.get("outcome") or "FAILED"
        if final_status == "DELIVERED":
            status = "COMPLETED"
        elif final_status.startswith("REJECTED"):
            status = "REJECTED"
        else:
            status = "FAILED"
        await self._instances.update(
            instance_id,
            status=status,
            current_step=None,
            cursor=cursor,
            final_status=final_status,
            failure_code=state.get("failureCode"),
            closed=True,
        )
        if outcome == "FAILED":
            await self._log(
                user=user,
                action=AuditAction.EXECUTION_FAILED,
                instance_id=instance_id,
                details={"reason_code": str(state.get("failureCode") or "EXECUTION_FAILED")},
                outcome="FAILURE",
            )
        await self._log(
            user=user,
            action=AuditAction.EXECUTION_CLOSED,
            instance_id=instance_id,
            details={"final_status": final_status},
            outcome="SUCCESS" if status == "COMPLETED" else "FAILURE",
        )
        await self._seal(instance_id)
        return await self.detail(instance_id)


__all__ = ["InstanceService"]
