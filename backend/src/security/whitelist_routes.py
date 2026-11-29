"""CASE — Whitelist HTTP API.

Endpoints (all authenticated, same-origin mutation guard):

* GET    /api/whitelist          workspace + own personal rules
* POST   /api/whitelist          add a rule (WORKSPACE requires ADMIN)
* DELETE /api/whitelist/{id}     remove a rule (owner or ADMIN)
* POST   /api/whitelist/test     dry-run the layered evaluator

Mutations open one transaction and append the audit event inside it (Pattern A),
so a rule and its audit row cannot exist without each other. Audit details carry
only identifier_hash, never a raw sender.
"""

from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from ..storage.database import Database
from .config import get_settings
from .deps import (
    get_current_user,
    get_database,
    get_audit,
    require_same_origin,
)
from .models import CurrentUser
from .whitelist import WhitelistService, WhitelistStore

router = APIRouter(
    prefix="/api",
    tags=["whitelist"],
    dependencies=[Depends(require_same_origin)],
)


class WhitelistEntryBody(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    scope: Literal["WORKSPACE", "PERSONAL"]
    channel: Literal["TELEGRAM", "GMAIL"]
    match_type: Literal["EXACT", "DOMAIN"] = Field(alias="matchType")
    identifier: str = Field(min_length=1, max_length=320)
    label: Optional[str] = Field(default=None, max_length=128)


class TestIngressBody(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    channel: Literal["TELEGRAM", "GMAIL"]
    sender_identifier: str = Field(alias="senderIdentifier", min_length=1, max_length=320)


def whitelist_service(
    request: Request, db: Database = Depends(get_database)
) -> WhitelistService:
    return WhitelistService(
        WhitelistStore(db),
        audit=get_audit(request),
        workspace_id=str(get_settings().workspace_id),
    )


@router.get("/whitelist")
async def list_whitelist(
    user: CurrentUser = Depends(get_current_user),
    service: WhitelistService = Depends(whitelist_service),
):
    return await service.list(user)


@router.post("/whitelist", status_code=201)
async def create_whitelist_entry(
    body: WhitelistEntryBody,
    user: CurrentUser = Depends(get_current_user),
    service: WhitelistService = Depends(whitelist_service),
    db: Database = Depends(get_database),
):
    # Pattern A: the rule and WHITELIST_ADDED commit or roll back together.
    async with db.transaction() as tx:
        entry = await service.add(
            user,
            scope=body.scope,
            channel=body.channel,
            match_type=body.match_type,
            identifier=body.identifier,
            label=body.label,
            session=tx,
        )
    return {"entry": entry}


@router.delete("/whitelist/{entry_id}")
async def delete_whitelist_entry(
    entry_id: str,
    user: CurrentUser = Depends(get_current_user),
    service: WhitelistService = Depends(whitelist_service),
    db: Database = Depends(get_database),
):
    async with db.transaction() as tx:
        result = await service.remove(user, entry_id, session=tx)
    return result


@router.post("/whitelist/test")
async def test_whitelist_ingress(
    body: TestIngressBody,
    user: CurrentUser = Depends(get_current_user),
    service: WhitelistService = Depends(whitelist_service),
):
    # A dry run changes nothing, so it is deliberately not audited.
    return await service.test(
        user,
        channel=body.channel,
        sender_identifier=body.sender_identifier,
    )


__all__ = ["router"]
