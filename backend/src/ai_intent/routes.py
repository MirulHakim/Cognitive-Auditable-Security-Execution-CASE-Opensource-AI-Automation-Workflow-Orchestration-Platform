"""CASE — AI intent surfaces (health and review rejection).

Drafting and matching are called by the workflow module; this router adds the
operator action that belongs to AI Intent: closing an unsupported request.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..security.deps import require_permission
from ..security.models import CurrentUser
from .llm import get_llm_client
from .request_flow import reject_request

router = APIRouter(prefix="/api/ai", tags=["ai"])

RESPOND_REQUESTS = "workflow:respond"


class RejectRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reasonCode: str | None = Field(default=None, max_length=64)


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


__all__ = ["router"]
