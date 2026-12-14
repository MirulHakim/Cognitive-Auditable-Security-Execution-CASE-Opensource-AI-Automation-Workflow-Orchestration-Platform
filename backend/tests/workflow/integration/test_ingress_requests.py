"""`recent_requests`: inbound messages are visible before a run exists (PostgreSQL).

The claim store and the audit service are real. The test claims a message,
writes the AI events the request flow would write under the claim's AI request
id, and reads what the Runs page shows at each point.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.ingress.identity import AI_REQUEST_KEY, instance_id_for
from src.ingress.state import ClaimStore
from src.ingress.status import STAGE_CLASSIFYING, STAGE_DRAFTING, recent_requests
from src.standardization.utils import sha256_hex
from src.workflow.config import get_workflow_settings

pytestmark = pytest.mark.integration

WS = str(get_workflow_settings().workspace_id)
OPERATOR = "u-operator"


async def _claim(db) -> tuple[ClaimStore, str, int]:
    claims = ClaimStore(db)
    result = await claims.acquire(
        workspace_id=WS,
        operator_id=OPERATOR,
        channel="TELEGRAM",
        account_key=f"bot-{uuid4().hex[:8]}",
        message_key=sha256_hex(uuid4().hex),
        message_kind="TELEGRAM_UPDATE",
        request_ref=sha256_hex(uuid4().hex),
    )
    assert result.acquired and result.claim_id
    return claims, result.claim_id, result.attempts


async def _read(db, claim_id: str, *, timeout: int = 120) -> dict:
    items = await recent_requests(
        db,
        workspace_id=WS,
        operator_id=OPERATOR,
        claim_stale_seconds=600,
        operator_timeout_seconds=timeout,
        limit=200,
    )
    return next(item for item in items if item["id"] == claim_id)


@pytest.mark.anyio
async def test_a_request_is_visible_while_it_is_classified_and_drafted(db):
    claims, claim_id, attempts = await _claim(db)

    item = await _read(db, claim_id)
    assert item["status"] == "CLAIMED"
    assert item["stage"] == STAGE_CLASSIFYING
    assert item["stalled"] is False

    # The request flow records its AI decision under the claim's AI request id.
    audit = AuditService(PostgresAuditRepository(db))
    await audit.log_event(
        workspace_id=WS,
        actor="stub-model",
        role="AI",
        action="AI_TEMPLATE_NO_MATCH",
        target="template:none",
        source="SYSTEM",
        outcome="FAILURE",
        details={
            "candidates_checked": 1,
            "reason_code": "NO_CONFIDENT_MATCH",
            "intent_label": "leave request",
        },
        execution_id=instance_id_for(claim_id, AI_REQUEST_KEY),
    )

    item = await _read(db, claim_id)
    assert item["stage"] == STAGE_DRAFTING
    assert item["intentLabel"] == "leave request"
    # The refusal reason comes from the audit event, not a new column.
    assert item["reasonCode"] == "NO_CONFIDENT_MATCH"

    run_id = str(uuid4())
    await claims.complete(
        claim_id,
        execution_ids=[run_id],
        std_message_output_hash=None,
        outcome_code="HANDLED",
        attempts=attempts,
    )

    item = await _read(db, claim_id)
    assert item["status"] == "COMPLETED"
    assert item["stage"] is None
    assert item["executionIds"] == [run_id]


@pytest.mark.anyio
async def test_a_request_the_worker_stopped_waiting_for_is_reported_stalled(db):
    _, claim_id, _ = await _claim(db)
    async with db.connection() as conn:
        await conn.execute(
            "UPDATE ingress_message_claims SET updated_at = now() - interval '5 minutes' "
            " WHERE claim_id = %s",
            (claim_id,),
        )

    item = await _read(db, claim_id, timeout=120)

    assert item["stalled"] is True
    assert item["retryAt"] is not None


@pytest.mark.anyio
async def test_no_message_content_or_sender_is_returned(db):
    _, claim_id, _ = await _claim(db)

    item = await _read(db, claim_id)

    assert set(item) == {
        "id", "channel", "label", "status", "stage", "stalled", "retryAt",
        "attempts", "outcome", "error", "executionIds", "intentLabel",
        "reasonCode", "receivedAt", "updatedAt", "completedAt",
    }
