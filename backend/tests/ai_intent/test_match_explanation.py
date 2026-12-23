"""Gate 1 shows why the AI chose a template and how sure it was.

The model's reason is free text, so it is kept on the run (ai_decision) and is
never written to the audit log. These tests stub Ollama; no model is needed.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.ai_intent.llm import LlmUnavailable
from src.ai_intent.matcher import (
    BELOW_THRESHOLD_EXPLANATION,
    EXPLANATION_LIMIT,
    MODEL_MATCH_EXPLANATION,
    TOKEN_MATCH_EXPLANATION,
    match_template,
)
from src.ai_intent.request_flow import start_request
from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.security.models import CurrentUser, Role
from src.standardization.schemas import MessageSource
from src.workflow.config import get_workflow_settings
from src.workflow.instance_service import InstanceService
from src.workflow.template_service import TemplateService

WS = get_workflow_settings().workspace_id
HASH = "a" * 64
REASON = "The request asks to approve a supplier invoice, which this template handles."


class _StubLlm:
    model_name = "qwen3.5:9b"

    def __init__(self, *, json_value=None, failing: bool = False) -> None:
        self._json = json_value
        self._failing = failing

    async def generate_json(self, *args, **kwargs):
        if self._failing:
            raise LlmUnavailable("OLLAMA_UNAVAILABLE")
        return self._json

    async def generate_text(self, *args, **kwargs):
        return "stub text"


class _FakeTemplates:
    def __init__(self, rows) -> None:
        self.rows = rows

    async def list(self, filters):
        return self.rows

    async def get(self, template_id):
        return next((row for row in self.rows if row["templateId"] == template_id), None)


class _FakeInstances:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def start(self, **kwargs):
        self.calls.append(kwargs)
        return {"instance": {"instanceId": kwargs.get("instance_id")}}


def _template(template_id: str = "t-1", name: str = "Invoice payment approval") -> dict:
    return {
        "templateId": template_id,
        "name": name,
        "version": 1,
        "steps": [{"id": "s1", "name": "Notify finance", "type": "notification", "description": ""}],
        "isActive": True,
        "reviewStatus": "APPROVED",
        "templateHash": HASH,
    }


def _user() -> CurrentUser:
    return CurrentUser(
        user_id="u-1", role=Role.OPERATOR, workspace_id=WS, email="u@example.com", display_name="U"
    )


def _message(body: str = "Please approve the invoice payment for supplier X"):
    return SimpleNamespace(source=MessageSource.GMAIL, subject="Invoice approval", body_text=body)


# ---------------------------------------------------------------------------
# The matcher always carries an explanation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_model_match_carries_the_model_reason():
    llm = _StubLlm(json_value={"templateId": "t-1", "confidence": 0.87, "reason": REASON})

    match = await match_template("invoice payment approval", [_template()], llm)

    assert match.matched is True
    assert match.explanation == REASON


@pytest.mark.anyio
async def test_the_model_reason_is_collapsed_and_capped():
    long_reason = "invoice   payment\n" * 100
    llm = _StubLlm(json_value={"templateId": "t-1", "confidence": 0.87, "reason": long_reason})

    match = await match_template("invoice payment approval", [_template()], llm)

    assert match.explanation is not None
    assert len(match.explanation) <= EXPLANATION_LIMIT
    assert "\n" not in match.explanation
    assert "  " not in match.explanation


@pytest.mark.anyio
async def test_a_model_match_without_a_reason_says_so():
    llm = _StubLlm(json_value={"templateId": "t-1", "confidence": 0.87, "reason": 42})

    match = await match_template("invoice payment approval", [_template()], llm)

    assert match.explanation == MODEL_MATCH_EXPLANATION


@pytest.mark.anyio
async def test_the_keyword_fallback_explains_that_the_model_was_not_used():
    match = await match_template(
        "invoice payment approval", [_template()], _StubLlm(failing=True)
    )

    assert match.matched is True
    assert match.explanation == TOKEN_MATCH_EXPLANATION


@pytest.mark.anyio
async def test_a_weak_choice_does_not_repeat_the_model_argument():
    llm = _StubLlm(json_value={"templateId": "t-1", "confidence": 0.05, "reason": REASON})

    match = await match_template("invoice payment approval", [_template()], llm)

    assert match.matched is False
    assert match.explanation == BELOW_THRESHOLD_EXPLANATION


@pytest.mark.anyio
async def test_a_model_no_match_carries_its_reason():
    why = "None of the templates handle volunteer rosters."
    llm = _StubLlm(json_value={"templateId": None, "confidence": 0.1, "reason": why})

    match = await match_template("volunteer roster for the weekend", [_template()], llm)

    assert match.matched is False
    assert match.explanation == why


# ---------------------------------------------------------------------------
# The decision reaches the run, but not the audit log
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_matched_request_hands_the_decision_to_the_run():
    llm = _StubLlm(json_value={"templateId": "t-1", "confidence": 0.87, "reason": REASON})
    service = TemplateService(None, _FakeTemplates([_template()]), llm, AuditService(InMemoryAuditRepository()))
    instances = _FakeInstances()

    await start_request(
        templates=service,
        instances=instances,
        message=_message(),
        user=_user(),
        execution_id=str(uuid4()),
    )

    decision = instances.calls[0]["ai_decision"]
    assert {key: decision[key] for key in ("explanation", "intentLabel", "method", "reasonCode")} == {
        "explanation": REASON,
        "intentLabel": None,
        "method": "LLM",
        "reasonCode": None,
    }
    # The two scores travel together and stay distinguishable.
    assert decision["confidenceBasis"] == "MATCHING_EVIDENCE"
    assert decision["modelConfidence"] == "0.87"
    assert 0.0 <= float(decision["confidence"]) <= 1.0
    assert decision["confidence"] != decision["modelConfidence"]
    assert float(decision["lexicalSimilarity"]) > 0
    assert decision["matchedTerms"] >= 2
    assert decision["scoreMargin"] is not None
    assert decision["ambiguous"] is False


@pytest.mark.anyio
async def test_the_explanation_never_enters_the_audit_log():
    repository = InMemoryAuditRepository()
    llm = _StubLlm(json_value={"templateId": "t-1", "confidence": 0.87, "reason": REASON})
    service = TemplateService(None, _FakeTemplates([_template()]), llm, AuditService(repository))

    await service.select("invoice payment approval", _user(), execution_id=str(uuid4()))

    events = await repository.list_events(WS)
    assert [event.action for event in events] == ["AI_TEMPLATE_SELECTED"]
    assert 0.0 <= float(events[0].details["confidence"]) <= 1.0
    assert events[0].details["confidence"] != "0.87"
    assert REASON not in str(events[0].details)


# ---------------------------------------------------------------------------
# Gate 1 shows the decision
# ---------------------------------------------------------------------------


def _paused(current: str, ai_decision=None) -> dict:
    return {
        "instanceId": str(uuid4()),
        "status": "PAUSED",
        "currentStep": current,
        "cursorIndex": 0,
        "steps": [{"id": "s1", "type": "llm_agent"}],
        "aiDecision": ai_decision,
    }


def _instance_service() -> InstanceService:
    return InstanceService(
        database=None, templates=None, instances=None, engine=None, llm=_StubLlm()
    )


def test_gate_1_shows_the_ai_decision():
    decision = {"confidence": "0.87", "explanation": REASON, "intentLabel": None, "method": "LLM"}

    pending = _instance_service().pending_gate(_paused("gate_1", decision))

    assert pending is not None
    assert pending["aiDecision"] == decision


def test_gate_2_does_not_repeat_the_ai_decision():
    decision = {"confidence": "0.87", "explanation": REASON, "intentLabel": None, "method": "LLM"}

    pending = _instance_service().pending_gate(_paused("gate_2", decision))

    assert pending is not None
    assert "aiDecision" not in pending


def test_a_hand_started_run_has_no_ai_decision_at_gate_1():
    pending = _instance_service().pending_gate(_paused("gate_1"))

    assert pending is not None
    assert "aiDecision" not in pending
