"""CASE — ingress listener HTTP API.

``GET /api/ingress/status`` answers, for the signed-in operator only:

* are the listeners enabled at all;
* is each channel polling, idle, erroring, unauthorised, conflicting or
  disconnected;
* when did it last poll and last succeed;
* the *code* of the most recent operational error (never the message);
* how many messages sit CLAIMED / FAILED / DEAD_LETTER.

It is read-only and exposes no credential, token, message body or sender. The
endpoint is scoped to the caller's own listeners because credentials are
personal: an operator cannot see another operator's mailbox health.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from ..security.config import get_settings
from ..security.deps import get_database, require_permission
from ..security.models import WORKFLOW_READ, CurrentUser
from ..storage.database import Database
from .config import get_ingress_settings
from .status import build_status, recent_requests

router = APIRouter(prefix="/api", tags=["ingress"])


@router.get("/ingress/status")
async def ingress_status(
    user: CurrentUser = Depends(require_permission(WORKFLOW_READ)),
    db: Database = Depends(get_database),
):
    payload = await build_status(
        db,
        workspace_id=str(get_settings().workspace_id),
        operator_id=user.user_id,
        settings=get_ingress_settings(),
    )
    response = JSONResponse(payload)
    # Personal, session-scoped health: never cached by a proxy.
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/ingress/requests")
async def ingress_requests(
    user: CurrentUser = Depends(require_permission(WORKFLOW_READ)),
    db: Database = Depends(get_database),
):
    """The caller's latest inbound messages and what became of each.

    Shows a message while it is still being classified or drafted, before any
    run exists, and one that ended without a run. Codes, timestamps and run ids
    only: no message body, sender or credential.
    """
    # Imported here so a test can change the module constant.
    from .worker import OPERATOR_TIMEOUT_SECONDS

    settings = get_ingress_settings()
    items = await recent_requests(
        db,
        workspace_id=str(get_settings().workspace_id),
        operator_id=user.user_id,
        claim_stale_seconds=settings.claim_stale_seconds,
        operator_timeout_seconds=OPERATOR_TIMEOUT_SECONDS,
    )
    response = JSONResponse({"requests": items})
    response.headers["Cache-Control"] = "no-store"
    return response


__all__ = ["router"]
