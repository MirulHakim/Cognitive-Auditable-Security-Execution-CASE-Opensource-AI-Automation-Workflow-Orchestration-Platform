"""CASE — AI intent surfaces (health, review rejection, request drafts).

Drafting and matching are called by the workflow module; this router adds the
operator actions that belong to AI Intent: closing an unsupported request and
asking for a request-specific draft from an unmatched request.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..security.deps import require_permission
from ..security.models import CurrentUser
from ..workflow.context import WorkflowContext, get_workflow_context
from ..workflow.errors import conflict, unprocessable, upstream
from .extraction import ExtractionError, extract_request
from .llm import LlmUnavailable, get_llm_client
from .request_flow import reject_request, start_draft

router = APIRouter(prefix="/api/ai", tags=["ai"])

RESPOND_REQUESTS = "workflow:respond"
GENERATE_TEMPLATES = "template:generate"
START_RUNS = "workflow:start"


class RejectRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reasonCode: str | None = Field(default=None, max_length=64)


class RequestDraftBody(BaseModel):
    """The request text an operator asks a draft for (English or Malay)."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=8000)
    input: dict[str, str] | None = None


def _json(result: dict[str, Any], *, status: int = 200) -> JSONResponse:
    return JSONResponse(result, status_code=status, headers={"cache-control": "private, no-store"})


@router.get("/health")
async def ai_health(_user: CurrentUser = Depends(require_permission("template:read"))):
    llm = get_llm_client()
    return {"model": llm.model_name, **await llm.health()}


@router.post("/requests/{execution_id}/reject")
async def reject_unsupported_request(
    execution_id: UUID,
    request: Request,
    body: RejectRequestBody | None = None,
    user: CurrentUser = Depends(require_permission(RESPOND_REQUESTS)),
):
    """Close a request classification could not route (REQUEST_UNSUPPORTED).

    `execution_id` is the one returned by a NO_MATCH classification. Sealing uses
    the application's own AuditService, which is the only object allowed to seal.
    An id this workspace never received is 404, a request that is already closed
    for another reason (or that already started a run) is 409, and rejecting the
    same request again returns the first answer without a second terminal event.

    `audit.repository` is Audit's read-only surface for this request's lineage,
    and `app.state.database` is the shared pool: together they let the decision
    and its refusal share one transaction and Audit's per-workspace lock.
    """
    audit = getattr(request.app.state, "audit_service", None)
    result = await reject_request(
        user=user,
        execution_id=str(execution_id),
        audit=audit,
        sealer=audit,
        reason_code=(body.reasonCode if body else None) or "NO_TEMPLATE",
        ledger=getattr(audit, "repository", None),
        db=getattr(request.app.state, "database", None),
    )
    return JSONResponse(result, headers={"cache-control": "private, no-store"})


@router.post("/requests/{execution_id}/draft", status_code=201)
async def request_specific_draft(
    execution_id: UUID,
    body: RequestDraftBody,
    user: CurrentUser = Depends(require_permission(GENERATE_TEMPLATES)),
    _start_permission: CurrentUser = Depends(require_permission(START_RUNS)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    """Draft a template for one unmatched request, only when asked (P1/D2).

    Steps, in order: refuse a request that already owns a run (one draft per
    request), extract structured fields from the request text, ask a clarifying
    question when details are missing, then draft through the normal catalogue
    and business-rule validation. The new template is PENDING and inactive, and
    it runs once for this request's `execution_id`; it is never approved here.
    """
    run_id = str(execution_id)
    if await context.instance_service.exists(run_id):
        raise conflict(
            "This request already has a run; a second draft is not created.",
            {"executionId": run_id},
        )

    try:
        extraction = await extract_request(body.text, context.llm)
    except ExtractionError as exc:
        raise unprocessable(
            exc.message,
            {
                "structural": [
                    {"path": "extraction", "message": exc.message, "code": exc.code}
                ],
                "businessRules": [],
            },
        ) from None
    except LlmUnavailable as exc:
        raise upstream(
            "The AI could not read this request.", {"reason": exc.reason_code}
        ) from None

    if extraction.needs_clarification:
        return _json(
            {
                "status": "CLARIFICATION",
                "executionId": run_id,
                "runOnce": False,
                "question": extraction.question(),
                "extraction": extraction.public(),
            }
        )

    facts = extraction.fields()
    fact_lines = (
        "\n".join(f"- {field}: {value}" for field, value in facts.items())
        or "- none"
    )
    prompt = (
        f"{body.text.strip()}\n\n"
        "Facts extracted from the request (use only these; invent nothing else):\n"
        f"{fact_lines}"
    )
    generated = await context.template_service.generate(
        prompt, user, execution_id=run_id
    )
    if generated.get("needsClarification"):
        return _json(
            {
                "status": "CLARIFICATION",
                "executionId": run_id,
                "runOnce": False,
                "question": generated["question"],
                "extraction": extraction.public(),
            }
        )

    template = generated["template"]
    if template["reviewStatus"] != "PENDING" or template["isActive"]:
        # Defence in depth: a request draft never skips human review.
        raise conflict(
            "A request draft must stay pending and inactive.",
            {"reviewStatus": template["reviewStatus"]},
        )

    case_input: dict[str, str] = {
        "subject": (extraction.intent or "")[:500],
        "message": body.text[:4000],
        "source": "WEB_APP",
        "request_facts": json.dumps(facts, ensure_ascii=False)[:2000],
    }
    # Each grounded fact is also a run input field, so a drafted validation
    # step that checks e.g. `location` can actually execute (Phase 5 A).
    case_input.update(facts)
    case_input.update(body.input or {})
    started = await start_draft(
        instances=context.instance_service,
        template_id=template["templateId"],
        case_input=case_input,
        user=user,
        execution_id=run_id,
    )
    return _json(
        {
            "status": "STARTED",
            "executionId": run_id,
            "runOnce": True,
            "template": template,
            "extraction": extraction.public(),
            "instance": started["instance"],
        },
        status=201,
    )


__all__ = ["router"]
