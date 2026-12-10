"""CASE — template lifecycle with audit patterns A.

    create  (manual) -> APPROVED + inactive
    generate (AI)    -> PENDING + inactive -> approve -> APPROVED + active
                                         \\-> reject  -> REJECTED (inactive)

Only AI-drafted templates need an operator review: a manual template is the
author's own work, so it is approved on save and the operator just activates it.

D6: an approved template is never edited. Editing a draft is allowed; a change
to an approved workflow becomes a new version row (`based_on_version`).
Manual templates are the exception: they are approved on save, so their author
keeps editing them in place; only an approved AI draft is frozen by D6.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID, uuid4

from ..ai_intent.drafter import clarify_question, draft_template, repair_draft
from ..ai_intent.llm import LlmClient, LlmUnavailable
from ..ai_intent.matcher import MatchResult, match_template, match_templates
from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger, NullAuditLogger
from ..security.models import CurrentUser
from ..standardization.utils import sha256_hex
from ..storage.database import Database
from .config import get_workflow_settings
from .errors import conflict, not_found, unprocessable, upstream
from .rules import validate_ai_draft, validate_business_rules
from .schemas import (
    NODE_BY_TYPE,
    NODE_CATALOGUE,
    CreateTemplateRequest,
    UpdateTemplateRequest,
    WorkflowStep,
    normalise_steps,
    step_to_json,
)
from .template_repo import TemplateRepo

logger = logging.getLogger(__name__)

DRAFT_REVIEW_COMMENT = "Awaiting operator review."
AI_DRAFT_REVIEW_COMMENT = "AI draft awaiting operator review."
MANUAL_REVIEW_COMMENT = "Manual template — review not required."
CANVAS_ONLY_CONFIG_KEYS = ("__outgoing", "__incoming")


def canonical_steps(steps: list[dict[str, Any]] | list[WorkflowStep]) -> list[dict[str, Any]]:
    """Hash input excludes canvas placement and editor wiring."""
    canonical: list[dict[str, Any]] = []
    for step in steps:
        item = step_to_json(step)
        item.pop("position", None)
        config = dict(item.get("config") or {})
        for key in CANVAS_ONLY_CONFIG_KEYS:
            config.pop(key, None)
        item["config"] = config
        canonical.append(item)
    return canonical


def compute_template_hash(steps: list[dict[str, Any]] | list[WorkflowStep]) -> str:
    return sha256_hex({"steps": canonical_steps(steps)})


def _hash_comment(comments: str | None) -> str | None:
    return sha256_hex(comments.strip()) if comments and comments.strip() else None


def initial_review(origin: str) -> tuple[str, str]:
    """Review state for a newly stored template.

    An AI draft is unverified until an operator reads it; a manual template is
    authored in the canvas by the operator themselves, so it is approved as
    soon as it is saved.
    """
    if origin == "AI_DRAFTED":
        return "PENDING", AI_DRAFT_REVIEW_COMMENT
    return "APPROVED", MANUAL_REVIEW_COMMENT


class TemplateService:
    def __init__(
        self,
        database: Database,
        templates: TemplateRepo,
        llm: LlmClient,
        audit: AuditLogger | None = None,
    ) -> None:
        self._db = database
        self._templates = templates
        self._llm = llm
        self._audit = audit or NullAuditLogger()
        self.settings = get_workflow_settings()

    # -- helpers -------------------------------------------------------

    def assert_valid(self, name: str, steps: list[WorkflowStep]) -> None:
        issues = validate_business_rules(name, steps)
        if issues:
            raise unprocessable(
                "Template failed business-rule validation.",
                {"structural": [], "businessRules": issues},
            )

    async def _log(
        self,
        *,
        user: CurrentUser,
        action: AuditAction,
        target: str,
        details: dict[str, Any],
        session: Any = None,
        actor: str | None = None,
        role: str | None = None,
        source: str = "WEB_APP",
        execution_id: str | None = None,
    ) -> None:
        await self._audit.log_event(
            workspace_id=str(self.settings.workspace_id),
            actor=actor or user.user_id,
            role=role or user.audit_role,
            action=action.value,
            target=target,
            source=source,
            outcome="SUCCESS",
            details=details,
            execution_id=execution_id,
            session=session,
        )

    @staticmethod
    def _stored_steps(template: dict[str, Any]) -> list[WorkflowStep]:
        return [WorkflowStep.model_validate(item) for item in template["steps"]]

    # -- create / generate ---------------------------------------------

    async def create(self, name: str, steps: list[WorkflowStep], user: CurrentUser) -> dict[str, Any]:
        self.assert_valid(name, steps)
        normalised = normalise_steps(steps)
        template_hash = compute_template_hash(normalised)
        review_status, review_comments = initial_review("MANUAL")
        async with self._db.transaction() as tx:
            template = await self._templates.create(
                name=name.strip(),
                steps=normalised,
                origin="MANUAL",
                created_by=user.user_id,
                review_status=review_status,
                review_comments=review_comments,
                template_hash=template_hash,
                session=tx,
            )
            await self._log(
                user=user,
                action=AuditAction.TEMPLATE_CREATED,
                target=f"template:{template['templateId']}",
                details={
                    "template_id": template["templateId"],
                    "template_version": template["version"],
                    "template_hash": template_hash,
                    "origin": "MANUAL",
                },
                session=tx,
            )
        return template

    async def generate(
        self,
        prompt: str,
        user: CurrentUser,
        *,
        execution_id: str | None = None,
    ) -> dict[str, Any]:
        """Draft a template from a prompt, or ask for a clarification.

        When the draft is requested for an incoming request, `execution_id` makes
        TEMPLATE_REQUESTED, AI_TEMPLATE_DRAFTED and TEMPLATE_CREATED part of that
        request's lineage (audit plan scenario D). The prompt is only ever hashed.
        """
        run_id: str | None = None
        if execution_id:
            try:
                run_id = str(UUID(str(execution_id)))
            except (TypeError, ValueError):
                raise unprocessable(
                    "The request id is not a valid execution id.",
                    {"executionId": str(execution_id)},
                ) from None

        if len(prompt.strip()) < 20:
            return {"needsClarification": True, "question": clarify_question(prompt)}

        # TEMPLATE_REQUESTED happens before any state exists, so it is its own
        # short transaction; the prompt itself is never stored, only its hash.
        request_id = str(uuid4())
        async with self._db.transaction() as tx:
            await self._log(
                user=user,
                action=AuditAction.TEMPLATE_REQUESTED,
                target=f"template_request:{request_id}",
                details={"prompt_hash": sha256_hex(prompt.strip())},
                session=tx,
                execution_id=run_id,
            )

        catalogue = [
            {
                "type": node.type,
                "title": node.title,
                "category": node.category,
                "description": node.description,
                "settings": {field.key: field.default for field in node.fields},
            }
            for node in NODE_CATALOGUE
        ]
        try:
            draft, question = await draft_template(prompt, catalogue, self._llm)
        except LlmUnavailable as exc:
            raise upstream("AI template generation failed.", {"reason": exc.reason_code}) from None
        if question is not None:
            return {"needsClarification": True, "question": question}

        try:
            request = CreateTemplateRequest.model_validate(draft)
        except Exception:
            raise unprocessable(
                "The AI response did not match the required template structure.",
                {"structural": [{"path": "(root)", "message": "invalid template JSON", "code": "invalid"}], "businessRules": []},
            ) from None

        # The schema and the catalogue must agree: a step may only use a node the
        # editor can render and the engine can execute.
        unknown = sorted({step.type for step in request.steps if step.type not in NODE_BY_TYPE})
        if unknown:
            raise unprocessable(
                "The AI response used a step type that is not in the node catalogue.",
                {
                    "structural": [
                        {"path": "steps", "message": f"unknown step type: {kind}", "code": "unknown-node"}
                        for kind in unknown
                    ],
                    "businessRules": [],
                },
            )

        issues = validate_ai_draft(request.name, request.steps, prompt)
        if issues:
            # The model may complete its own draft once; the server never
            # fills in an instruction, recipient or endpoint itself.
            repaired = await repair_draft(prompt, draft, issues, self._llm)
            if repaired is not None:
                try:
                    candidate = CreateTemplateRequest.model_validate(repaired)
                except Exception:
                    candidate = None
                if candidate is not None and all(
                    step.type in NODE_BY_TYPE for step in candidate.steps
                ):
                    request = candidate
                    issues = validate_ai_draft(request.name, request.steps, prompt)
        if issues:
            raise unprocessable(
                "The AI draft did not contain executable step configurations.",
                {"structural": [], "businessRules": issues},
            )

        # The engine reads the stored config, so the model's own settings were
        # validated above; nothing is filled in on its behalf.
        self.assert_valid(request.name, request.steps)
        normalised = normalise_steps(request.steps)
        template_hash = compute_template_hash(normalised)
        prompt_hash = sha256_hex(prompt.strip())
        review_status, review_comments = initial_review("AI_DRAFTED")
        async with self._db.transaction() as tx:
            template = await self._templates.create(
                name=request.name.strip(),
                steps=normalised,
                origin="AI_DRAFTED",
                created_by=user.user_id,
                review_status=review_status,
                review_comments=review_comments,
                template_hash=template_hash,
                session=tx,
            )
            await self._log(
                user=user,
                action=AuditAction.TEMPLATE_CREATED,
                target=f"template:{template['templateId']}",
                details={
                    "template_id": template["templateId"],
                    "template_version": template["version"],
                    "template_hash": template_hash,
                    "origin": "AI_DRAFTED",
                },
                session=tx,
                execution_id=run_id,
            )
            await self._log(
                user=user,
                action=AuditAction.AI_TEMPLATE_DRAFTED,
                target=f"template:{template['templateId']}",
                details={
                    "template_id": template["templateId"],
                    "template_version": template["version"],
                    "template_hash": template_hash,
                    "prompt_hash": prompt_hash,
                },
                session=tx,
                actor=self._llm.model_name,
                role="AI",
                source="SYSTEM",
                execution_id=run_id,
            )
        return {"template": template}

    # -- reads ---------------------------------------------------------

    async def list(self, filters: dict[str, str]) -> list[dict[str, Any]]:
        return await self._templates.list(filters)

    async def get(self, template_id: str) -> dict[str, Any]:
        template = await self._templates.get(template_id)
        if template is None:
            raise not_found(f"Template {template_id} not found.")
        if not template.get("templateHash"):
            # Legacy rows predate the Python hash; fill it once, on read.
            digest = compute_template_hash(template["steps"])
            await self._templates.set_hash(template_id, digest)
            template["templateHash"] = digest
        template["reviews"] = await self._templates.reviews(template_id)
        return template

    async def versions(self, template_id: str) -> list[dict[str, Any]]:
        if await self._templates.get(template_id) is None:
            raise not_found(f"Template {template_id} not found.")
        return await self._templates.versions(template_id)

    async def backfill_hashes(self) -> int:
        rows = await self._templates.rows_missing_hash()
        for row in rows:
            digest = compute_template_hash(row["steps"] or [])
            await self._templates.set_hash(str(row["template_id"]), digest)
        return len(rows)

    def match(self, request_text: str, templates: list[dict[str, Any]]) -> MatchResult:
        return match_templates(request_text, templates)

    @staticmethod
    def _no_match_payload(match: MatchResult) -> dict[str, Any]:
        return {
            "matched": False,
            "reason": match.reason_code,
            "candidatesChecked": match.candidates_checked,
            "method": match.method,
            "intentLabel": match.intent_label,
        }

    @staticmethod
    def _selected_payload(match: MatchResult) -> dict[str, Any]:
        return {
            "matched": True,
            "templateId": match.template_id,
            "templateVersion": match.template_version,
            "confidence": match.confidence_string(),
            "candidatesChecked": match.candidates_checked,
            "method": match.method,
            "intentLabel": match.intent_label,
        }

    async def _candidates(self) -> list[dict[str, Any]]:
        """Only APPROVED and active templates may ever be matched (D2)."""
        return await self.list({"is_active": "true", "status": "APPROVED"})

    async def preview(self, request_text: str) -> dict[str, Any]:
        """Which template would be chosen, without recording a decision.

        `POST /api/templates/match` is a dry run. It has no execution id, and
        every AI event must be attributable to one, so a preview never writes
        AI_TEMPLATE_SELECTED / AI_TEMPLATE_NO_MATCH.
        """
        match = await match_template(request_text, await self._candidates(), self._llm)
        return self._selected_payload(match) if match.matched else self._no_match_payload(match)

    async def select(
        self,
        request_text: str,
        user: CurrentUser,
        *,
        execution_id: str | None = None,
    ) -> dict[str, Any]:
        """Pick an active template and record the AI decision (§S3).

        The model chooses; a deterministic score answers when the model is down
        or picks an id that is not in the list. Only active templates are
        candidates (D2).
        """
        match = await match_template(request_text, await self._candidates(), self._llm)
        if not match.matched:
            details: dict[str, Any] = {
                "candidates_checked": max(0, int(match.candidates_checked)),
                "reason_code": match.reason_code or "NO_CONFIDENT_MATCH",
            }
            # Optional classification objective (docs/audit README §7): a label,
            # never the request text. Omitted when the model gave none.
            if match.intent_label:
                details["intent_label"] = match.intent_label
            await self._audit.log_event(
                workspace_id=str(self.settings.workspace_id),
                actor=self._llm.model_name,
                role="AI",
                action=AuditAction.AI_TEMPLATE_NO_MATCH.value,
                target="template:none",
                source="SYSTEM",
                outcome="FAILURE",
                details=details,
                execution_id=execution_id,
            )
            return self._no_match_payload(match)

        template = await self._templates.get(str(match.template_id))
        source_hash = (template or {}).get("templateHash") or compute_template_hash(
            (template or {}).get("steps") or []
        )
        selected_details: dict[str, Any] = {
            "template_id": match.template_id,
            "template_version": match.template_version,
            "source_template_hash": source_hash,
            "confidence": match.confidence_string(),
        }
        if match.intent_label:
            selected_details["intent_label"] = match.intent_label
        await self._audit.log_event(
            workspace_id=str(self.settings.workspace_id),
            actor=self._llm.model_name,
            role="AI",
            action=AuditAction.AI_TEMPLATE_SELECTED.value,
            target=f"template:{match.template_id}",
            source="SYSTEM",
            outcome="SUCCESS",
            details=selected_details,
            execution_id=execution_id,
        )
        return self._selected_payload(match)

    # -- edit / versions -----------------------------------------------

    async def update(
        self, template_id: str, patch: UpdateTemplateRequest, user: CurrentUser
    ) -> dict[str, Any]:
        if patch.name is None and patch.steps is None:
            raise unprocessable("Provide at least one of 'name' or 'steps'.")

        async with self._db.transaction() as tx:
            current = await self._templates.get(template_id, session=tx, for_update=True)
            if current is None:
                raise not_found(f"Template {template_id} not found.")
            if current["reviewStatus"] == "APPROVED" and current["origin"] != "MANUAL":
                raise conflict(
                    "Approved templates cannot be edited directly. Create a new version instead.",
                    {"reviewStatus": current["reviewStatus"], "templateId": template_id},
                )
            name = (patch.name or current["name"]).strip()
            steps = (
                patch.steps
                if patch.steps is not None
                else [WorkflowStep.model_validate(item) for item in current["steps"]]
            )
            self.assert_valid(name, steps)
            normalised = normalise_steps(steps)
            previous_hash = current.get("templateHash") or compute_template_hash(current["steps"])
            template_hash = compute_template_hash(normalised)
            await self._templates.update_fields(
                template_id,
                name=name,
                steps=normalised,
                template_hash=template_hash,
                session=tx,
            )
            if current["reviewStatus"] == "REJECTED":
                # An edited manual template is the author's own work, so it is
                # approved again; an edited AI draft goes back to the queue.
                resubmit_status, resubmit_comment = initial_review(current["origin"])
                await self._templates.insert_review(
                    template_id,
                    status=resubmit_status,
                    reviewed_by=None,
                    comments=resubmit_comment,
                    session=tx,
                )
            changed = []
            if patch.name is not None:
                changed.append("name")
            if patch.steps is not None:
                changed.append("steps")
            await self._log(
                user=user,
                action=AuditAction.TEMPLATE_UPDATED,
                target=f"template:{template_id}",
                details={
                    "template_id": template_id,
                    "template_version": current["version"],
                    "previous_hash": previous_hash,
                    "template_hash": template_hash,
                    "changed_fields": changed,
                },
                session=tx,
            )
        return await self.get(template_id)

    async def create_version(
        self, template_id: str, user: CurrentUser, *, name: str | None = None
    ) -> dict[str, Any]:
        source = await self._templates.get(template_id)
        if source is None:
            raise not_found(f"Template {template_id} not found.")
        if source["reviewStatus"] != "APPROVED":
            raise conflict(
                "Only an approved template can get a new version.",
                {"reviewStatus": source["reviewStatus"]},
            )
        steps = source["steps"]
        template_hash = compute_template_hash(steps)
        review_status, review_comments = initial_review(source["origin"])
        async with self._db.transaction() as tx:
            template = await self._templates.create(
                name=(name or source["name"]).strip(),
                steps=steps,
                origin=source["origin"],
                created_by=user.user_id,
                review_status=review_status,
                review_comments=review_comments,
                template_hash=template_hash,
                version=int(source["version"]) + 1,
                based_on_version=int(source["version"]),
                session=tx,
            )
            await self._log(
                user=user,
                action=AuditAction.TEMPLATE_CREATED,
                target=f"template:{template['templateId']}",
                details={
                    "template_id": template["templateId"],
                    "template_version": template["version"],
                    "template_hash": template_hash,
                    "origin": source["origin"],
                    "based_on_version": int(source["version"]),
                },
                session=tx,
            )
        return template

    # -- lifecycle -----------------------------------------------------

    async def approve(
        self, template_id: str, user: CurrentUser, comments: str | None
    ) -> dict[str, Any]:
        async with self._db.transaction() as tx:
            current = await self._templates.get(template_id, session=tx, for_update=True)
            if current is None:
                raise not_found(f"Template {template_id} not found.")
            if current["reviewStatus"] != "PENDING":
                raise conflict(
                    f"Only PENDING templates can be approved; this template is {current['reviewStatus']}.",
                    {"reviewStatus": current["reviewStatus"]},
                )
            self.assert_valid(current["name"], self._stored_steps(current))
            template_hash = current.get("templateHash") or compute_template_hash(current["steps"])
            await self._templates.insert_review(
                template_id, status="APPROVED", reviewed_by=user.user_id, comments=comments, session=tx
            )
            await self._templates.set_active(template_id, True, session=tx)
            await self._templates.deactivate_siblings(
                name=current["name"], keep_id=template_id, session=tx
            )
            await self._log(
                user=user,
                action=AuditAction.TEMPLATE_APPROVED,
                target=f"template:{template_id}",
                details={
                    "template_id": template_id,
                    "template_version": current["version"],
                    "template_hash": template_hash,
                    "self_approved": bool(current.get("createdBy") == user.user_id),
                },
                session=tx,
            )
        return await self.get(template_id)

    async def reject(
        self, template_id: str, user: CurrentUser, comments: str
    ) -> dict[str, Any]:
        if not (comments or "").strip():
            raise unprocessable(
                "Rejecting a template needs a reason.", {"structural": [], "businessRules": []}
            )
        async with self._db.transaction() as tx:
            current = await self._templates.get(template_id, session=tx, for_update=True)
            if current is None:
                raise not_found(f"Template {template_id} not found.")
            if current["reviewStatus"] != "PENDING":
                raise conflict(
                    f"Only PENDING templates can be rejected; this template is {current['reviewStatus']}.",
                    {"reviewStatus": current["reviewStatus"]},
                )
            self.assert_valid(current["name"], self._stored_steps(current))
            await self._templates.insert_review(
                template_id, status="REJECTED", reviewed_by=user.user_id, comments=comments, session=tx
            )
            await self._templates.set_active(template_id, False, session=tx)
            await self._log(
                user=user,
                action=AuditAction.TEMPLATE_REJECTED,
                target=f"template:{template_id}",
                details={
                    "template_id": template_id,
                    "template_version": current["version"],
                    "reason_code": "OPERATOR_REJECTED",
                    "comment_hash": _hash_comment(comments),
                },
                session=tx,
            )
        return await self.get(template_id)

    async def activate(self, template_id: str, user: CurrentUser) -> dict[str, Any]:
        async with self._db.transaction() as tx:
            current = await self._templates.get(template_id, session=tx, for_update=True)
            if current is None:
                raise not_found(f"Template {template_id} not found.")
            if current["reviewStatus"] != "APPROVED":
                raise conflict(
                    "Only approved templates can be activated. Approve this template first.",
                    {"reviewStatus": current["reviewStatus"], "templateId": template_id},
                )
            updated = await self._templates.set_active(template_id, True, session=tx)
            await self._templates.deactivate_siblings(
                name=current["name"], keep_id=template_id, session=tx
            )
            await self._log(
                user=user,
                action=AuditAction.TEMPLATE_ACTIVATED,
                target=f"template:{template_id}",
                details={
                    "template_id": template_id,
                    "template_version": current["version"],
                },
                session=tx,
            )
        assert updated is not None
        return updated

    async def deactivate(self, template_id: str, user: CurrentUser) -> dict[str, Any]:
        async with self._db.transaction() as tx:
            current = await self._templates.get(template_id, session=tx, for_update=True)
            if current is None:
                raise not_found(f"Template {template_id} not found.")
            updated = await self._templates.set_active(template_id, False, session=tx)
            await self._log(
                user=user,
                action=AuditAction.TEMPLATE_DEACTIVATED,
                target=f"template:{template_id}",
                details={
                    "template_id": template_id,
                    "template_version": current["version"],
                    "reason_code": "OPERATOR_DEACTIVATED",
                },
                session=tx,
            )
        assert updated is not None
        return updated


__all__ = [
    "TemplateService",
    "canonical_steps",
    "compute_template_hash",
    "DRAFT_REVIEW_COMMENT",
]
