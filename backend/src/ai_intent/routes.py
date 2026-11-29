"""CASE — AI intent health surface.

Drafting, matching and content generation are called by the workflow module;
this router exists so the unified app exposes one AI status endpoint for the
editor's model badge.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ..security.deps import require_permission
from ..security.models import CurrentUser
from .llm import get_llm_client

router = APIRouter(prefix="/api/ai", tags=["ai"])


@router.get("/health")
async def ai_health(_user: CurrentUser = Depends(require_permission("template:read"))):
    llm = get_llm_client()
    return {"model": llm.model_name, **await llm.health()}


__all__ = ["router"]
