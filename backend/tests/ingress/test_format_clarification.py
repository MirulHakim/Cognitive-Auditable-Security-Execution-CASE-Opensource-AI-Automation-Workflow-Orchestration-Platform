"""Format-clarification reply handling for Telegram ingress.

No database or network is used. The flow double returns the real format
conflict question, so the dispatcher's answer parsing and pending state are
tested end to end.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import pytest

from src.ai_intent.document_request import (
    AMBIGUOUS_FORMAT_MESSAGE,
    SUPPORTED_FORMATS_QUESTION,
    UNSUPPORTED_FORMAT_MESSAGE,
    parse_document_request,
)
from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.ingress.clarifications import PendingClarifications
from src.ingress.dispatcher import IngressDispatcher
from src.security.whitelist import IngressGate
from src.workflow.config import get_workflow_settings

pytestmark = pytest.mark.anyio

WS = str(get_workflow_settings().workspace_id)
OPERATOR_ID = "11111111-1111-4111-8111-111111111111"


def _operator() -> dict[str, Any]:
    return {
        "operator_id": OPERATOR_ID,
        "display_name": "Operator",
        "email": "operator@example.com",
        "role": "operator",
    }


def _update(text: str, *, update_id: int, user_id: int = 777001) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": int(datetime.now(timezone.utc).timestamp()),
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id, "username": "samorynn", "first_name": "Sam"},
            "text": text,
        },
    }


class _WhitelistStore:
    def __init__(self, user_ids: tuple[int, ...] = (777001,)) -> None:
        self.rows = [
            {
                "id": uuid4(),
                "workspace_id": WS,
                "scope": "PERSONAL",
                "operator_id": OPERATOR_ID,
                "channel": "TELEGRAM",
                "match_type": "EXACT",
                "identifier_value": str(user_id),
                "identifier_hash": hashlib.sha256(
                    str(user_id).encode()
                ).hexdigest(),
                "label": None,
                "created_by": OPERATOR_ID,
                "created_at": datetime.now(timezone.utc),
            }
            for user_id in user_ids
        ]

    async def matching_rules(self, workspace_id: str, operator_id: str, channel: str):
        return [
            row
            for row in self.rows
            if row["workspace_id"] == workspace_id and row["channel"] == channel
        ]

    async def get(self, entry_id: str, workspace_id: str):
        return None


class _ConflictFlow:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, **kwargs: Any) -> dict[str, Any]:
        body = kwargs["message"].body_text
        self.calls.append(body)
        parsed = parse_document_request(body)
        if parsed.error_code == "DOCUMENT_FORMAT_AMBIGUOUS":
            return {
                "status": "CLARIFICATION",
                "executionId": kwargs["execution_id"],
                "question": AMBIGUOUS_FORMAT_MESSAGE,
            }
        if parsed.intent and parsed.format == "PDF" and "expenses" in body:
            return {
                "status": "STARTED",
                "executionId": kwargs["execution_id"],
                "instanceId": kwargs["execution_id"],
                "templateId": "tpl-pdf",
                "format": "PDF",
            }
        return {"status": "NO_MATCH", "reason": "NO_MATCH"}


def _dispatcher(
    flow: _ConflictFlow,
    pending: PendingClarifications,
    *,
    user_ids: tuple[int, ...] = (777001,),
) -> IngressDispatcher:
    audit = AuditService(InMemoryAuditRepository())
    return IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(
            _WhitelistStore(user_ids), audit=audit, workspace_id=WS
        ),
        templates=lambda _operator: [],
        start_workflow=lambda **kwargs: None,
        start_request=flow,
        audit=audit,
        pending_clarifications=pending,
    )


async def _start_conflict(dispatcher: IngressDispatcher, *, update_id: int = 1):
    return await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update(
            "Create a PDF and DOCX report about expenses", update_id=update_id
        ),
        operator=_operator(),
        templates=[],
    )


@pytest.mark.parametrize(
    "answer", ["pdf", "PDF", "Pdf", "make it pdf", "I choose PDF", "use PDF format"]
)
async def test_format_answer_resolves_conflict_for_supported_wording(
    answer: str,
) -> None:
    flow = _ConflictFlow()
    pending = PendingClarifications(ttl_seconds=60)
    dispatcher = _dispatcher(flow, pending)
    first = await _start_conflict(dispatcher)
    assert first.reason == "CLARIFICATION"
    assert first.clarification == AMBIGUOUS_FORMAT_MESSAGE

    resolved = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update(answer, update_id=2),
        operator=_operator(),
        templates=[],
    )
    assert resolved.reason is None
    assert resolved.triggered == ["tpl-pdf"]
    assert resolved.clarification is None
    assert len(flow.calls) == 2
    sent = flow.calls[-1]
    assert "expenses" in sent
    parsed = parse_document_request(sent)
    assert parsed.format == "PDF"
    assert parsed.error_code != "DOCUMENT_FORMAT_AMBIGUOUS"
    assert pending.get((WS, OPERATOR_ID, "TELEGRAM", "777001")) is None

    repeated = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update(answer, update_id=3),
        operator=_operator(),
        templates=[],
    )
    assert repeated.clarification is None
    assert repeated.reason == "NO_MATCH"
    assert flow.calls[-1] == answer


async def test_odf_and_invalid_answers_keep_pending_state_until_pdf() -> None:
    flow = _ConflictFlow()
    pending = PendingClarifications(ttl_seconds=60)
    dispatcher = _dispatcher(flow, pending)
    await _start_conflict(dispatcher)
    key = (WS, OPERATOR_ID, "TELEGRAM", "777001")

    unsupported = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("odf", update_id=2),
        operator=_operator(),
        templates=[],
    )
    assert unsupported.reason == "CLARIFICATION"
    assert unsupported.clarification == UNSUPPORTED_FORMAT_MESSAGE
    assert unsupported.triggered == []
    assert len(flow.calls) == 1
    stored = pending.get(key)
    assert stored is not None
    assert stored.question == AMBIGUOUS_FORMAT_MESSAGE
    assert stored.text == "Create a PDF and DOCX report about expenses"

    invalid = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("banana", update_id=3),
        operator=_operator(),
        templates=[],
    )
    assert invalid.reason == "CLARIFICATION"
    assert invalid.clarification == SUPPORTED_FORMATS_QUESTION
    assert invalid.triggered == []
    assert len(flow.calls) == 1
    assert pending.get(key) is not None

    resolved = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("pdf", update_id=4),
        operator=_operator(),
        templates=[],
    )
    assert resolved.reason is None
    assert resolved.triggered == ["tpl-pdf"]
    assert len(flow.calls) == 2
    assert "Use PDF format." in flow.calls[-1]
    assert pending.get(key) is None


async def test_replayed_update_while_pending_does_not_call_flow_twice() -> None:
    flow = _ConflictFlow()
    pending = PendingClarifications(ttl_seconds=60)
    dispatcher = _dispatcher(flow, pending)
    raw = _update("Create a PDF and DOCX report about expenses", update_id=10)
    first = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator(), templates=[]
    )
    assert first.reason == "CLARIFICATION"
    assert len(flow.calls) == 1

    replayed = await dispatcher.handle(
        channel="TELEGRAM", raw=raw, operator=_operator(), templates=[]
    )
    assert replayed.clarification == first.clarification
    assert len(flow.calls) == 1

    resolved = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("PDF", update_id=11),
        operator=_operator(),
        templates=[],
    )
    assert resolved.triggered == ["tpl-pdf"]
    assert len(flow.calls) == 2


async def test_answer_from_another_sender_does_not_resolve_pending_request() -> None:
    flow = _ConflictFlow()
    pending = PendingClarifications(ttl_seconds=60)
    dispatcher = _dispatcher(flow, pending, user_ids=(777001, 777002))
    await _start_conflict(dispatcher)

    other = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("pdf", update_id=2, user_id=777002),
        operator=_operator(),
        templates=[],
    )
    assert other.triggered == []
    assert other.reason == "NO_MATCH"
    assert len(flow.calls) == 2
    assert flow.calls[-1] == "pdf"
    stored = pending.get((WS, OPERATOR_ID, "TELEGRAM", "777001"))
    assert stored is not None and stored.question == AMBIGUOUS_FORMAT_MESSAGE

    resolved = await dispatcher.handle(
        channel="TELEGRAM",
        raw=_update("pdf", update_id=3, user_id=777001),
        operator=_operator(),
        templates=[],
    )
    assert resolved.triggered == ["tpl-pdf"]
    assert resolved.clarification is None
    assert pending.get((WS, OPERATOR_ID, "TELEGRAM", "777001")) is None
