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
from .status import build_status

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


__all__ = ["router"]
