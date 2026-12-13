"""An unmatched inbound request is drafted and waits at Gate 1 (real PostgreSQL).

Only the model is a stub. Templates, instances, the LangGraph checkpointer and
the audit repository are real, so this proves the whole path: NO_MATCH, the
draft stays PENDING, the run stops at Gate 1 with the AI's explanation stored
on the run (migration 016), and that explanation never reaches the audit log.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import pytest
from psycopg.rows import dict_row

from src.ai_intent.request_flow import start_request
from src.standardization.schemas import (
    MessageSource,
    Sender,
    StandardMessage,
    VerificationMethod,
)
from src.workflow.config import get_workflow_settings

pytestmark = pytest.mark.integration

WS = str(get_workflow_settings().workspace_id)
REQUEST = "Saya ingin memohon permit untuk sarang lebah di atas bumbung di Jalan Ampang."
NO_MATCH_WHY = "None of the approved templates handle beekeeping permits."
DRAFT_WHY = "The steps review the permit request and summarise it for the approver."

EXTRACTION = {
    "language": "ms",
    "intent": "beekeeping permit application",
    "caseType": "application",
    "urgency": "NORMAL",
    "facts": [{"field": "location", "value": "Jalan Ampang"}],
    "assumptions": [],
    "missingFields": [],
    "clarificationQuestion": None,
}

DRAFT = {
    "name": "Beekeeping permit",
    "reason": DRAFT_WHY,
    "steps": [
        {
            "id": "step-1",
            "name": "Review the permit request",
            "type": "review",
            "description": "An officer checks the request.",
            "config": {},
        },
        {
            "id": "step-2",
            "name": "Summarise the request",
            "type": "llm_agent",
            "description": "The AI summarises the request.",
            "config": {"instruction": "Summarise the permit request for the approver."},
        },
    ],
}


class _UnmatchedLlm:
    """Refuses every template, then extracts and drafts like the real model."""

    model_name = "stub-auto-draft-model"

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def generate_json(self, prompt: str, *, system: str | None = None, **kwargs):
        system = system or ""
        if "route incoming cases" in system:
            self.calls.append("match")
            return {"templateId": None, "confidence": 0.08, "reason": NO_MATCH_WHY}
        if "classify incoming cases" in system:
            self.calls.append("classify")
            return {"intentLabel": "permit application", "confidence": 0.7}
        if "extract case facts" in system:
            self.calls.append("extract")
            return EXTRACTION
        self.calls.append("draft")
        return json.loads(json.dumps(DRAFT))

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        return "stub text"


def _message() -> StandardMessage:
    return StandardMessage(
        workspace_id=WS,
        source=MessageSource.WEB_FORM,
        source_message_id=str(uuid4()),
        sender=Sender(
            id="resident@example.com", verified=True, verification_method=VerificationMethod.JWT
        ),
        received_at=datetime.now(timezone.utc),
        subject=None,  # only GMAIL messages carry a subject
        body_text=REQUEST,
        raw_hash="a" * 64,
    )


async def _audit_rows(db, execution_id: str) -> list[dict[str, Any]]:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT action, details FROM audit_events WHERE execution_id = %s ORDER BY seq",
                (execution_id,),
            )
            return list(await cur.fetchall())


@pytest.mark.anyio
async def test_an_unmatched_request_is_drafted_and_waits_at_gate_1(custom_stack, user, db):
    llm = _UnmatchedLlm()
    stack = custom_stack(llm)
    run_id = str(uuid4())

    result = await start_request(
        templates=stack.template_service,
        instances=stack.instance_service,
        message=_message(),
        user=user,
        execution_id=run_id,
        auto_draft_llm=stack.llm,
    )

    assert result["status"] == "STARTED"
    assert result["drafted"] is True
    assert "extract" in llm.calls and "draft" in llm.calls

    # The draft is a normal AI draft: PENDING, inactive, never offered to others.
    template = await stack.template_service.get(result["templateId"])
    assert template["origin"] == "AI_DRAFTED"
    assert template["reviewStatus"] == "PENDING"
    assert template["isActive"] is False

    # The run stops at Gate 1 and the approver sees why.
    detail = await stack.instance_service.detail(run_id)
    assert detail["instance"]["status"] == "PAUSED"
    assert detail["instance"]["currentStep"] == "gate_1"
    assert detail["instance"]["input"]["location"] == "Jalan Ampang"
    decision = detail["pendingApproval"]["aiDecision"]
    assert decision["drafted"] is True
    assert decision["explanation"] == DRAFT_WHY
    assert decision["draftName"] == "Beekeeping permit"
    assert decision["noMatchExplanation"]

    # Audit has the usual draft lineage under the request's id, but not the text.
    rows = await _audit_rows(db, run_id)
    actions = [row["action"] for row in rows]
    for action in (
        "AI_TEMPLATE_NO_MATCH",
        "TEMPLATE_REQUESTED",
        "TEMPLATE_CREATED",
        "AI_TEMPLATE_DRAFTED",
        "TEMPLATE_INSTANTIATED",
        "GATE1_SUBMITTED",
    ):
        assert action in actions
    assert actions.index("AI_TEMPLATE_NO_MATCH") < actions.index("AI_TEMPLATE_DRAFTED")
    recorded = json.dumps([row["details"] for row in rows], default=str)
    assert DRAFT_WHY not in recorded
    assert NO_MATCH_WHY not in recorded


@pytest.mark.anyio
async def test_a_matched_request_keeps_its_ai_decision_on_the_run(
    custom_stack, user, approved_template
):
    class _ChoosingLlm(_UnmatchedLlm):
        async def generate_json(self, prompt: str, *, system: str | None = None, **kwargs):
            if "route incoming cases" in (system or ""):
                return {
                    "templateId": approved_template["templateId"],
                    "confidence": 0.91,
                    "reason": "The request is a refund, which this template handles.",
                }
            return await super().generate_json(prompt, system=system, **kwargs)

    stack = custom_stack(_ChoosingLlm())
    run_id = str(uuid4())
    message = _message()
    message = message.model_copy(update={"body_text": "Please process my refund request."})

    result = await start_request(
        templates=stack.template_service,
        instances=stack.instance_service,
        message=message,
        user=user,
        execution_id=run_id,
    )

    assert result["status"] == "STARTED"
    detail = await stack.instance_service.detail(run_id)
    decision = detail["pendingApproval"]["aiDecision"]
    assert decision["confidence"] == "0.91"
    assert decision["explanation"] == "The request is a refund, which this template handles."
    assert decision["method"] == "LLM"
