"""CASE — template lifecycle with audit patterns A.

    create  (manual) -> PENDING + inactive -> approve -> APPROVED + active
    generate (AI)    -> PENDING + inactive -> approve -> APPROVED + active
                                         \\-> reject  -> REJECTED (inactive)

Every new template waits for a person. A human approval is the only path to an
active template (P3.1.3).

D6: an approved template is never edited, whatever its origin (P3.1 F2).
Editing a draft is allowed; a change to an approved workflow becomes a new
version row (`based_on_version`) that goes back through review.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any
from uuid import UUID, uuid4

from ..ai_intent.drafter import (
    clarify_question,
    draft_template,
    grounded_purpose,
    repair_draft,
)
from ..ai_intent.llm import LlmClient, LlmUnavailable
from ..ai_intent.matcher import (
    EVIDENCE_MATCH_BASIS,
    LLM_METHOD,
    NO_MATCH,
    TOKEN_METHOD,
    MatchResult,
    match_template,
    match_templates,
)
from ..ai_intent.selection import (
    NO_SELECTION_MATCH,
    filter_candidates,
    selection_order,
)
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
    PURPOSE_MAX_LENGTH,
    CreateTemplateRequest,
    UpdateTemplateRequest,
    WorkflowStep,
    normalise_purpose,
    normalise_steps,
    removed_step_details,
    step_to_json,
)
from .template_repo import TemplateRepo

logger = logging.getLogger(__name__)

DRAFT_REVIEW_COMMENT = "Awaiting operator review."
AI_DRAFT_REVIEW_COMMENT = "AI draft awaiting operator review."
MANUAL_REVIEW_COMMENT = "Manual template awaiting operator approval."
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


def compute_template_hash(
    steps: list[dict[str, Any]] | list[WorkflowStep],
    purpose: str | None = None,
) -> str:
    """Canonical hash of the executable content.

    C4.2 adds ``purpose`` to the content. It is included only when one is set,
    so every hash computed before C4.2 (and every legacy row) stays unchanged.
    A later purpose edit therefore changes the hash and cannot pass as the same
    approved content.
    """
    payload: dict[str, Any] = {"steps": canonical_steps(steps)}
    if purpose:
        payload["purpose"] = purpose
    return sha256_hex(payload)


def _request_purpose(value: str | None) -> str | None:
    """Validate a purpose at the service boundary.

    The HTTP models validate the same rule, but the service is also called by
    tests, ingress paths and AI drafting, so it must not trust its caller.
    """
    try:
        return normalise_purpose(value)
    except ValueError as exc:
        raise unprocessable(
            str(exc),
            {
                "structural": [
                    {
                        "path": "purpose",
                        "message": f"Purpose must be 10-{PURPOSE_MAX_LENGTH} characters.",
                        "code": "invalid",
                    }
                ],
                "businessRules": [],
            },
        ) from None


def _hash_comment(comments: str | None) -> str | None:
    return sha256_hex(comments.strip()) if comments and comments.strip() else None


def _confidence_basis(match: MatchResult) -> str:
    """Where the reported `confidence` came from.

    A model-chosen match reports the evidence-based score (fit, matched terms,
    margin). A model refusal reports the model's own estimate. The keyword path
    reports its lexical similarity.
    """
    if match.method != LLM_METHOD:
        return "LEXICAL_SIMILARITY"
    return EVIDENCE_MATCH_BASIS if match.matched else "MODEL_ESTIMATE"


def _score_fields(match: MatchResult) -> dict[str, Any]:
    """Keep the evidence apart instead of presenting one invented probability.

    `confidence` stays the deciding score for existing callers and the audit
    contract. These fields say where that score came from, and carry the other
    evidence beside it. A missing value stays null; nothing is filled in.
    """
    return {
        "confidenceBasis": _confidence_basis(match),
        "modelConfidence": match.model_confidence,
        "lexicalSimilarity": match.similarity,
        "matchedTerms": match.matched_terms,
        "ambiguous": match.ambiguous,
        # Set only when the model call failed and keyword matching decided.
        "fallbackReason": match.fallback_reason,
        # Set with an evidence-based confidence: lead over the next best row,
        # and that row's detail for the Gate 1 near-tie warning (not audit).
        "scoreMargin": match.score_margin,
        "marginCompetitorId": match.margin_competitor_id,
        "marginCompetitorName": match.margin_competitor_name,
        "marginCompetitorScore": match.margin_competitor_score,
        "marginTiedOthers": match.margin_tied_others,
    }


# One actionable sentence per failure class. The stable reason code stays in
# `details`, so the dashboard can branch on it without reading the sentence.
GENERATION_FAILURE_MESSAGES = {
    "OLLAMA_UNAVAILABLE": (
        "The AI service is not reachable. Start Ollama, then try again."
    ),
    "OLLAMA_TIMEOUT": (
        "The AI service took too long to answer. Check that the model is loaded, "
        "then try again."
    ),
    "OLLAMA_SDK_MISSING": "The AI client is not installed on this server.",
    "OLLAMA_TRUNCATED": (
        "The AI answer was cut short, so no template was saved. Try again, or "
        "shorten the request."
    ),
    "OLLAMA_PROMPT_TOO_LARGE": (
        "That request is too long for the AI model. Shorten it and try again."
    ),
    "OLLAMA_INVALID_JSON": (
        "The AI returned an answer that could not be read. No template was saved; "
        "try again."
    ),
    "OLLAMA_BAD_RESPONSE": (
        "The AI returned an incomplete answer. No template was saved; try again."
    ),
    "OLLAMA_EMPTY_RESPONSE": (
        "The AI returned an empty answer. No template was saved; try again."
    ),
}


def _generation_failure_message(reason_code: str) -> str:
    """A clear, safe message for one drafting failure; never the raw engine text."""
    return GENERATION_FAILURE_MESSAGES.get(
        str(reason_code or "").upper(), "AI template generation failed. Try again."
    )

def _generation_upstream_error(exc: LlmUnavailable) -> Exception:
    """One clean 502 for a failed draft or repair call, with the safe reason."""
    return upstream(
        _generation_failure_message(exc.reason_code),
        {"reason": exc.reason_code},
    )


def _grounded_draft_purpose(draft: dict[str, Any], prompt: str) -> dict[str, Any]:
    """Keep a drafted purpose only when the request supports it.

    The model may return a purpose that the user never supplied. That purpose
    is removed instead of being stored: a missing purpose is honest, an
    invented one would steer every future match. No purpose is ever filled in
    by the server.
    """
    raw = draft.get("purpose")
    if raw is None:
        return draft
    cleaned: str | None = None
    if isinstance(raw, str):
        try:
            cleaned = normalise_purpose(raw)
        except ValueError:
            cleaned = None
    if cleaned and grounded_purpose(cleaned, prompt):
        return {**draft, "purpose": cleaned}
    logger.info("template.generate.purpose_dropped reason=UNGROUNDED")
    return {key: value for key, value in draft.items() if key != "purpose"}


def _removed_node_labels(steps: Any) -> list[str]:
    """Labels of removed workflow nodes in a raw model draft, if any."""
    if not isinstance(steps, list):
        return []
    labels: list[str] = []
    for item in removed_step_details(steps):
        if item["label"] not in labels:
            labels.append(item["label"])
    return labels


def _removed_node_question(labels: list[str]) -> str:
    names = " and ".join(labels) if labels else "That step"
    if len(labels) > 1:
        reason = f"{names} are no longer supported workflow steps."
    elif labels:
        reason = f"{names} is no longer a supported workflow step."
    else:
        reason = "That step is no longer a supported workflow step."
    return (
        f"AI Thinker cannot build this workflow: {reason} "
        "Gate 1 and Gate 2 still require human approval before any run starts "
        "or delivers. How do you want to proceed using supported workflow steps?"
    )


def initial_review(origin: str) -> tuple[str, str]:
    """Review state for a newly stored template.

    Every new template — manual or AI-drafted — starts PENDING and inactive.
    A person must read it and approve it before it can be activated or run. A
    self-approval is allowed (D1) and is recorded as such in the audit trail.
    """
    if origin == "AI_DRAFTED":
        return "PENDING", AI_DRAFT_REVIEW_COMMENT
    return "PENDING", MANUAL_REVIEW_COMMENT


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

    def assert_valid(
        self, name: str, steps: list[WorkflowStep] | list[dict[str, Any]]
    ) -> None:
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
    def _refuse_archived(template: dict[str, Any]) -> None:
        """An archived workflow is frozen: no edit, review or lifecycle switch.

        Archive keeps the row (and every version, run and audit reference), so
        the guard is a conflict, never a delete.
        """
        if template.get("archivedAt"):
            raise conflict(
                "This workflow is archived. It cannot be changed.",
                {"templateId": template["templateId"], "archived": True},
            )

    async def _lock_lifecycle(self, template_id: str, tx: Any) -> dict[str, Any]:
        """Take the lineage lock before any row lock, then return the row.

        Every lifecycle write uses this order. It serializes version creation,
        archive, deletion, approval, activation and deactivation without a
        lock-order cycle.
        """
        current = await self._templates.get(template_id)
        if current is None:
            raise not_found(f"Template {template_id} not found.")
        await self._templates.lock_versions(current["lineageId"], session=tx)
        return current

    # -- create / generate ---------------------------------------------

    async def create(
        self,
        name: str,
        steps: list[WorkflowStep],
        user: CurrentUser,
        *,
        purpose: str | None = None,
    ) -> dict[str, Any]:
        self.assert_valid(name, steps)
        normalised = normalise_steps(steps)
        stored_purpose = _request_purpose(purpose)
        template_hash = compute_template_hash(normalised, stored_purpose)
        review_status, review_comments = initial_review("MANUAL")
        async with self._db.transaction() as tx:
            template = await self._templates.create(
                name=name.strip(),
                steps=normalised,
                purpose=stored_purpose,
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
        operator_requested: bool = True,
    ) -> dict[str, Any]:
        """Draft a template from a prompt, or ask for a clarification.

        When the draft is requested for an incoming request, `execution_id` makes
        TEMPLATE_REQUESTED, AI_TEMPLATE_DRAFTED and TEMPLATE_CREATED part of that
        request's lineage (audit plan scenario D). The prompt is only ever hashed.

        `operator_requested=False` is the automatic draft of an unmatched inbound
        request: nobody asked for it, so no TEMPLATE_REQUESTED is recorded and
        the provenance record reads AI_DRAFTED_NEW instead of
        OPERATOR_REQUESTED_NEW. AI_TEMPLATE_DRAFTED still carries the prompt hash.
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
        if operator_requested:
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
            raise _generation_upstream_error(exc) from None
        if question is not None:
            return {"needsClarification": True, "question": question}

        # The model's reason is shown at Gate 1 only: it is not part of the
        # template, its hash or the audit record.
        reason = draft.pop("reason", None)
        draft = _grounded_draft_purpose(draft, prompt)

        removed_labels = _removed_node_labels(draft.get("steps"))
        if removed_labels:
            logger.info(
                "template.generate.removed_node_requested labels=%s",
                ",".join(removed_labels),
            )
            return {
                "needsClarification": True,
                "question": _removed_node_question(removed_labels),
            }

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
            try:
                repaired = await repair_draft(prompt, draft, issues, self._llm)
            except LlmUnavailable as exc:
                # A timeout or outage on the repair call gets the same clean
                # 502 as a failed draft call, never an unhandled error.
                raise _generation_upstream_error(exc) from None
            if repaired is not None:
                repaired = _grounded_draft_purpose(repaired, prompt)
                repaired_removed = _removed_node_labels(repaired.get("steps"))
                if repaired_removed:
                    return {
                        "needsClarification": True,
                        "question": _removed_node_question(repaired_removed),
                    }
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
        return await self._persist_ai_draft(
            request, prompt, user, run_id=run_id, reason=reason
        )

    async def _persist_ai_draft(
        self,
        request: CreateTemplateRequest,
        prompt: str,
        user: CurrentUser,
        *,
        run_id: str | None,
        reason: Any,
    ) -> dict[str, Any]:
        """Save one validated AI draft and write its shared audit events."""
        self.assert_valid(request.name, request.steps)
        normalised = normalise_steps(request.steps)
        template_hash = compute_template_hash(normalised, request.purpose)
        prompt_hash = sha256_hex(prompt.strip())
        review_status, review_comments = initial_review("AI_DRAFTED")
        async with self._db.transaction() as tx:
            template = await self._templates.create(
                name=request.name.strip(),
                steps=normalised,
                purpose=request.purpose,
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
        return {"template": template, "reason": reason}

    async def generate_ai_draft(
        self,
        draft: dict[str, Any],
        prompt: str,
        user: CurrentUser,
        *,
        execution_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist one grounded AI draft without asking the model again.

        Used when the request itself already carries structured, grounded
        content (for example an Excel request with named worksheets, columns
        and rows).  The same validation, PENDING/inactive review state and
        audit events as `generate` apply; only the model call is skipped.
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
        payload = dict(draft)
        reason = payload.pop("reason", None)
        removed_labels = _removed_node_labels(payload.get("steps"))
        if removed_labels:
            raise unprocessable(
                _removed_node_question(removed_labels),
                {
                    "structural": [],
                    "businessRules": [
                        {
                            "rule": "removed-node",
                            "message": _removed_node_question(removed_labels),
                        }
                    ],
                    "removedSteps": removed_step_details(payload.get("steps")),
                },
            )
        try:
            request = CreateTemplateRequest.model_validate(payload)
        except Exception:
            raise unprocessable(
                "The AI response did not match the required template structure.",
                {
                    "structural": [
                        {
                            "path": "(root)",
                            "message": "invalid template JSON",
                            "code": "invalid",
                        }
                    ],
                    "businessRules": [],
                },
            ) from None
        unknown = sorted(
            {step.type for step in request.steps if step.type not in NODE_BY_TYPE}
        )
        if unknown:
            raise unprocessable(
                "The AI response used a step type that is not in the node catalogue.",
                {
                    "structural": [
                        {
                            "path": "steps",
                            "message": f"unknown step type: {kind}",
                            "code": "unknown-node",
                        }
                        for kind in unknown
                    ],
                    "businessRules": [],
                },
            )
        issues = validate_ai_draft(request.name, request.steps, prompt)
        if issues:
            raise unprocessable(
                "The AI draft did not contain executable step configurations.",
                {"structural": [], "businessRules": issues},
            )
        return await self._persist_ai_draft(
            request, prompt, user, run_id=run_id, reason=reason
        )

    # -- reads ---------------------------------------------------------

    async def list(self, filters: dict[str, str]) -> list[dict[str, Any]]:
        return await self._templates.list(filters)

    async def get(self, template_id: str) -> dict[str, Any]:
        template = await self._templates.get(template_id)
        if template is None:
            raise not_found(f"Template {template_id} not found.")
        if not template.get("templateHash"):
            # Legacy rows predate the Python hash; fill it once, on read.
            digest = compute_template_hash(template["steps"], template.get("purpose"))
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
            digest = compute_template_hash(row["steps"] or [], row.get("purpose"))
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
            "confidence": match.confidence_string(),
            "explanation": match.explanation,
            **_score_fields(match),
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
            "explanation": match.explanation,
            **_score_fields(match),
        }

    @staticmethod
    def _without_removed_steps(
        rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Drop stored templates the engine would refuse to run."""
        return [
            row for row in rows if not removed_step_details(row.get("steps") or [])
        ]

    async def _candidates(self) -> list[dict[str, Any]]:
        """Only APPROVED, active and supported templates may ever be matched (D2).

        Existing templates that still contain a removed node stay in storage and
        stay visible, but they are not offered to the matcher because the engine
        refuses to run them.
        """
        rows = await self.list({"is_active": "true", "status": "APPROVED"})
        return self._without_removed_steps(rows)

    async def preview(self, request_text: str) -> dict[str, Any]:
        """Which template would be chosen, without recording a decision.

        `POST /api/templates/match` is a dry run. It has no execution id, and
        every AI event must be attributable to one, so a preview never writes
        AI_TEMPLATE_SELECTED / AI_TEMPLATE_NO_MATCH.
        """
        match = await match_template(request_text, await self._candidates(), self._llm)
        return self._selected_payload(match) if match.matched else self._no_match_payload(match)

    async def match_candidates(
        self,
        request_text: str,
        templates: list[dict[str, Any]],
        *,
        selection_values: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Pick one best template from an eligible trigger subset, no audit.

        The caller has already enforced whitelist, sender scope and approval.
        The existing matcher applies the same confidence, grounding and
        ambiguity rules. The caller records the decision with `record_selected`
        or `record_no_match` once the execution id is known.
        """
        match = await self._match_for_selection(
            request_text, selection_values, candidates=templates
        )
        return (
            self._selected_payload(match)
            if match.matched
            else self._no_match_payload(match)
        )

    async def _match_for_selection(
        self,
        request_text: str,
        selection_values: dict[str, str] | None,
        *,
        candidates: list[dict[str, Any]] | None = None,
    ) -> MatchResult:
        """The candidates the matcher sees, after the selection filter.

        With the flag off this is exactly today's path: one query, the same
        repository order, no evaluation. With it on, a template whose selection
        condition is false (or cannot be answered) is removed before the matcher
        runs, so the matcher can never choose it. A caller that already built
        an eligible subset passes it in; the same filter and matcher then apply
        to that subset only.
        """
        if candidates is None:
            candidates = await self._candidates()
        else:
            candidates = self._without_removed_steps(list(candidates))
        if not (self.settings.selection_conditions_enabled and candidates):
            return await match_template(request_text, candidates, self._llm)

        eligible, declined = filter_candidates(
            selection_order(candidates), selection_values or {}
        )
        if eligible:
            return await match_template(request_text, eligible, self._llm)

        # Active templates exist, but none of them qualifies for this message.
        # Counts only: never the message, the subject or the expression.
        logger.info(
            "template.select.no_selection_match candidates=%s declined=%s",
            len(candidates),
            declined,
        )
        return MatchResult(
            status=NO_MATCH,
            template_id=None,
            template_version=None,
            source_template_hash=None,
            confidence="0.00",
            candidates_checked=len(candidates),
            reason_code=NO_SELECTION_MATCH,
            method=TOKEN_METHOD,
            explanation="No active template's selection condition matches this message.",
        )

    async def select(
        self,
        request_text: str,
        user: CurrentUser,
        *,
        execution_id: str | None = None,
        selection_values: dict[str, str] | None = None,
        defer_selected_audit: bool = False,
    ) -> dict[str, Any]:
        """Pick an active template and record the AI decision (§S3).

        The model chooses; a deterministic score answers when the model is down
        or picks an id that is not in the list. Only active templates are
        candidates (D2).

        `selection_values` are the normalized message's source, subject and body
        (see `ai_intent.selection.message_values`), built once per request. They
        are read only when selection conditions are enabled.

        With `defer_selected_audit=True`, a match is returned without writing
        `AI_TEMPLATE_SELECTED`. The caller must then call `record_selected` only
        after it accepts the match. A request refused for a format conflict must
        not carry a successful selection event, or its rejection cannot close it.
        A no-match event is still recorded as usual.
        """
        match = await self._match_for_selection(request_text, selection_values)
        if not match.matched:
            await self._audit_no_match(
                candidates_checked=match.candidates_checked,
                reason_code=match.reason_code or "NO_CONFIDENT_MATCH",
                intent_label=match.intent_label,
                execution_id=execution_id,
            )
            return self._no_match_payload(match)

        if not defer_selected_audit:
            await self._audit_selected(
                template_id=str(match.template_id),
                template_version=match.template_version,
                confidence=match.confidence_string(),
                intent_label=match.intent_label,
                execution_id=execution_id,
            )
        return self._selected_payload(match)

    async def _source_template_hash(self, template_id: str) -> str:
        template = await self._templates.get(template_id)
        return (template or {}).get("templateHash") or compute_template_hash(
            (template or {}).get("steps") or []
        )

    async def _audit_no_match(
        self,
        *,
        candidates_checked: Any,
        reason_code: str,
        intent_label: str | None,
        execution_id: str | None,
    ) -> None:
        details: dict[str, Any] = {
            "candidates_checked": max(0, int(candidates_checked or 0)),
            "reason_code": str(reason_code or "NO_CONFIDENT_MATCH"),
        }
        # Optional classification objective (docs/audit README §7): a label,
        # never the request text. Omitted when the model gave none.
        if intent_label:
            details["intent_label"] = intent_label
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

    async def _audit_selected(
        self,
        *,
        template_id: str,
        template_version: Any,
        confidence: str,
        intent_label: str | None,
        execution_id: str | None,
    ) -> None:
        source_hash = await self._source_template_hash(template_id)
        selected_details: dict[str, Any] = {
            "template_id": template_id,
            "template_version": template_version,
            "source_template_hash": source_hash,
            "confidence": confidence,
        }
        if intent_label:
            selected_details["intent_label"] = intent_label
        await self._audit.log_event(
            workspace_id=str(self.settings.workspace_id),
            actor=self._llm.model_name,
            role="AI",
            action=AuditAction.AI_TEMPLATE_SELECTED.value,
            target=f"template:{template_id}",
            source="SYSTEM",
            outcome="SUCCESS",
            details=selected_details,
            execution_id=execution_id,
        )

    async def record_selected(
        self,
        decision: Mapping[str, Any],
        *,
        execution_id: str | None = None,
    ) -> None:
        """Record AI_TEMPLATE_SELECTED for a match the caller accepted.

        Matches the deferred path in `select(defer_selected_audit=True)`. A
        non-match decision is ignored; `select` already recorded AI_TEMPLATE_NO_MATCH.
        """
        if not decision.get("matched"):
            return
        template_id = str(decision.get("templateId") or "").strip()
        if not template_id:
            return
        await self._audit_selected(
            template_id=template_id,
            template_version=decision.get("templateVersion"),
            confidence=str(decision.get("confidence") or "0.00"),
            intent_label=decision.get("intentLabel"),
            execution_id=execution_id,
        )

    async def record_no_match(
        self,
        decision: Mapping[str, Any],
        *,
        execution_id: str | None = None,
    ) -> None:
        """Record AI_TEMPLATE_NO_MATCH for a deferred match the caller rejected.

        Used when a semantic match cannot satisfy the request (for example a
        matched template without a document step). A match decision is ignored
        because `record_selected` owns that case.
        """
        if decision.get("matched"):
            return
        await self._audit_no_match(
            candidates_checked=decision.get("candidatesChecked"),
            reason_code=str(decision.get("reason") or "NO_DOCUMENT_STEP"),
            intent_label=decision.get("intentLabel"),
            execution_id=execution_id,
        )

    # -- edit / versions -----------------------------------------------

    async def update(
        self, template_id: str, patch: UpdateTemplateRequest, user: CurrentUser
    ) -> dict[str, Any]:
        purpose_supplied = "purpose" in patch.model_fields_set
        if patch.name is None and patch.steps is None and not purpose_supplied:
            raise unprocessable("Provide at least one of 'name', 'purpose' or 'steps'.")

        async with self._db.transaction() as tx:
            await self._lock_lifecycle(template_id, tx)
            current = await self._templates.get(template_id, session=tx, for_update=True)
            if current is None:
                raise not_found(f"Template {template_id} not found.")
            self._refuse_archived(current)
            if current["reviewStatus"] == "APPROVED":
                raise conflict(
                    "Approved templates cannot be edited directly. Create a new version instead.",
                    {"reviewStatus": current["reviewStatus"], "templateId": template_id},
                )
            name = (patch.name or current["name"]).strip()
            steps = (
                patch.steps
                if patch.steps is not None
                else current["steps"]
            )
            self.assert_valid(name, steps)
            normalised = normalise_steps(steps)
            # An absent purpose keeps the stored one; an explicit null clears it.
            stored_purpose = (
                _request_purpose(patch.purpose)
                if purpose_supplied
                else current.get("purpose")
            )
            previous_hash = current.get("templateHash") or compute_template_hash(
                current["steps"], current.get("purpose")
            )
            template_hash = compute_template_hash(normalised, stored_purpose)
            await self._templates.update_fields(
                template_id,
                name=name,
                steps=normalised,
                purpose=stored_purpose,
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
            if purpose_supplied:
                changed.append("purpose")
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
        async with self._db.transaction() as tx:
            await self._lock_lifecycle(template_id, tx)
            source = await self._templates.get(template_id, session=tx, for_update=True)
            if source is None:
                raise not_found(f"Template {template_id} not found.")
            self._refuse_archived(source)
            if source["reviewStatus"] != "APPROVED":
                raise conflict(
                    "Only an approved template can get a new version.",
                    {"reviewStatus": source["reviewStatus"]},
                )
            # F4: serialize version numbers per lineage. The statement after the
            # lock sees the versions the winner committed, so the numbers are
            # unique even when two requests arrive together. A same-name row
            # from another lineage can never take part in this count.
            next_version = await self._templates.next_version(source["lineageId"], session=tx)
            if int(source["version"]) < next_version - 1:
                raise conflict(
                    "A newer version of this template already exists. "
                    "Reload the latest version to create another one.",
                    {
                        "templateId": template_id,
                        "reviewStatus": source["reviewStatus"],
                        "latestVersion": next_version - 1,
                    },
                )
            steps = source["steps"]
            version_name = (name or source["name"]).strip()
            # A new version is a change to an approved workflow, so it must pass
            # the same structural and business-rule checks as any other save.
            self.assert_valid(version_name, source["steps"])
            template_hash = compute_template_hash(steps, source.get("purpose"))
            # A change to an approved workflow is a change: a person reviews it
            # before it can replace the version that is running.
            review_status, review_comments = initial_review(source["origin"])
            template = await self._templates.create(
                name=version_name,
                steps=steps,
                purpose=source.get("purpose"),
                origin=source["origin"],
                created_by=user.user_id,
                review_status=review_status,
                review_comments=review_comments,
                template_hash=template_hash,
                version=next_version,
                based_on_version=int(source["version"]),
                # Identity is inherited, never inferred from the name, so a
                # renamed version stays in the same logical workflow.
                lineage_id=source["lineageId"],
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
            await self._lock_lifecycle(template_id, tx)
            current = await self._templates.get(template_id, session=tx, for_update=True)
            if current is None:
                raise not_found(f"Template {template_id} not found.")
            self._refuse_archived(current)
            if current["reviewStatus"] != "PENDING":
                raise conflict(
                    f"Only PENDING templates can be approved; this template is {current['reviewStatus']}.",
                    {"reviewStatus": current["reviewStatus"]},
                )
            self.assert_valid(current["name"], current["steps"])
            template_hash = current.get("templateHash") or compute_template_hash(
                current["steps"], current.get("purpose")
            )
            await self._templates.insert_review(
                template_id, status="APPROVED", reviewed_by=user.user_id, comments=comments, session=tx
            )
            await self._templates.set_active(template_id, True, session=tx)
            await self._templates.deactivate_siblings(
                lineage_id=current["lineageId"], keep_id=template_id, session=tx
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
            await self._lock_lifecycle(template_id, tx)
            current = await self._templates.get(template_id, session=tx, for_update=True)
            if current is None:
                raise not_found(f"Template {template_id} not found.")
            self._refuse_archived(current)
            if current["reviewStatus"] != "PENDING":
                raise conflict(
                    f"Only PENDING templates can be rejected; this template is {current['reviewStatus']}.",
                    {"reviewStatus": current["reviewStatus"]},
                )
            # No assert_valid here: a draft that breaks a rule is exactly the
            # kind a reviewer must be able to reject. Approve keeps the check.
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
            await self._lock_lifecycle(template_id, tx)
            current = await self._templates.get(template_id, session=tx, for_update=True)
            if current is None:
                raise not_found(f"Template {template_id} not found.")
            self._refuse_archived(current)
            if current["reviewStatus"] != "APPROVED":
                raise conflict(
                    "Only approved templates can be activated. Approve this template first.",
                    {"reviewStatus": current["reviewStatus"], "templateId": template_id},
                )
            updated = await self._templates.set_active(template_id, True, session=tx)
            await self._templates.deactivate_siblings(
                lineage_id=current["lineageId"], keep_id=template_id, session=tx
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
            await self._lock_lifecycle(template_id, tx)
            current = await self._templates.get(template_id, session=tx, for_update=True)
            if current is None:
                raise not_found(f"Template {template_id} not found.")
            self._refuse_archived(current)
            # F6: only a template that could have been active may be
            # deactivated. A PENDING or REJECTED draft is already inactive and
            # must go through review, not a lifecycle switch.
            if current["reviewStatus"] != "APPROVED":
                raise conflict(
                    "Only an approved template can be deactivated.",
                    {
                        "reviewStatus": current["reviewStatus"],
                        "templateId": template_id,
                    },
                )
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

    async def archive(self, template_id: str, user: CurrentUser) -> dict[str, Any]:
        """Archive one logical workflow; every version row stays in place.

        Archive is a state, not a delete. It sets `archived_at`/`archived_by`
        and leaves `is_active` false, so the matcher and the start route refuse
        it while each existing run keeps its own step snapshot.

        Audit: the catalogue has no archive action and the audit module must not
        be changed, so this uses TEMPLATE_DEACTIVATED with the distinct
        `reason_code` OPERATOR_ARCHIVED. A dedicated TEMPLATE_ARCHIVED action
        needs Audit owner approval (see the Phase 1 report).

        A repeated archive is a no-op: the row comes back and no second event is
        written, so a double click cannot forge a second lifecycle change.
        """
        async with self._db.transaction() as tx:
            await self._lock_lifecycle(template_id, tx)
            current = await self._templates.get(template_id, session=tx, for_update=True)
            if current is None:
                raise not_found(f"Template {template_id} not found.")
            if current.get("archivedAt"):
                return current
            # F6: a draft is already inactive and must go through review, not
            # through archive. Only an approved workflow can be archived.
            if current["reviewStatus"] != "APPROVED":
                raise conflict(
                    "Only an approved workflow can be archived. Review or reject this draft instead.",
                    {
                        "reviewStatus": current["reviewStatus"],
                        "templateId": template_id,
                    },
                )
            archived = await self._templates.archive(
                template_id, archived_by=user.user_id, session=tx
            )
            await self._log(
                user=user,
                action=AuditAction.TEMPLATE_DEACTIVATED,
                target=f"template:{template_id}",
                details={
                    "template_id": template_id,
                    "template_version": current["version"],
                    "reason_code": "OPERATOR_ARCHIVED",
                },
                session=tx,
            )
        assert archived is not None
        return archived

    async def permanent_delete(self, template_id: str, user: CurrentUser) -> dict[str, Any]:
        """Physically delete one workflow lineage and keep its execution history.

        Template-owned rows are removed. Execution rows keep their own snapshot;
        migration 020 clears their live template reference and keeps the original
        template id and lineage id. No step run, checkpoint, generated document,
        attachment or Audit row is deleted.

        A running or paused run still depends on this lineage, so deletion is
        refused with 409. Completed, failed, rejected and cancelled runs do not
        block.
        """
        async with self._db.transaction() as tx:
            current = await self._lock_lifecycle(template_id, tx)
            await self._templates.lock_lineage_rows(current["lineageId"], session=tx)
            stored = await self._templates.get(template_id, session=tx)
            if stored is None:
                raise not_found(f"Template {template_id} not found.")
            active = await self._templates.active_executions(
                stored["lineageId"], session=tx
            )
            if active:
                raise conflict(
                    "This workflow has a running or paused execution. "
                    "Finish or cancel it before permanent deletion.",
                    {
                        "templateId": stored["templateId"],
                        "lineageId": stored["lineageId"],
                        "activeCount": len(active),
                        "activeInstanceId": str(active[0]["instance_id"]),
                        "instanceStatus": active[0]["status"],
                    },
                )
            await self._log(
                user=user,
                action=AuditAction.TEMPLATE_DELETED,
                target=f"template:{stored['templateId']}",
                details={
                    "template_id": stored["templateId"],
                    "lineage_id": stored["lineageId"],
                    "reason_code": "OPERATOR_PERMANENT_DELETE",
                },
                session=tx,
            )
            deleted = await self._templates.permanent_delete(
                stored["lineageId"], session=tx
            )
            if deleted < 1:
                raise not_found(f"Template {template_id} not found.")
        return {
            "deleted": True,
            "templateId": stored["templateId"],
            "lineageId": stored["lineageId"],
            "versionsDeleted": deleted,
        }


__all__ = [
    "TemplateService",
    "canonical_steps",
    "compute_template_hash",
    "DRAFT_REVIEW_COMMENT",
]
