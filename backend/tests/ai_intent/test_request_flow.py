"""CASE — AI classification, request flow and AI-content audit.

Ollama is always stubbed here: these are unit tests, so they must not need a
model. Audit is the real `AuditService` over `InMemoryAuditRepository`, so every
event these paths emit is validated against `catalogue.py` for real.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.ai_intent.matcher import LLM_METHOD, TOKEN_METHOD, match_template
from src.ai_intent.request_flow import start_request
from src.ai_intent.llm import LlmUnavailable
from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.security.models import CurrentUser, Role
from src.standardization.schemas import MessageSource
from src.standardization.utils import sha256_hex
from src.workflow.config import get_workflow_settings
from src.audit.catalogue import AuditAction
from src.workflow.instance_service import InstanceService, template_executable
from src.workflow.steps import ai_content_details
from src.workflow.template_service import TemplateService

WS = get_workflow_settings().workspace_id
HASH = "a" * 64


class _StubLlm:
    """Stands in for the shared Ollama client."""

    model_name = "qwen3.5:9b"

    def __init__(self, *, json_value=None, failing: bool = False) -> None:
        self._json = json_value
        self._failing = failing

    async def generate_json(self, *args, **kwargs):
        if self._failing:
            raise LlmUnavailable("OLLAMA_UNAVAILABLE")
        return self._json

    async def generate_text(self, *args, **kwargs):
        if self._failing:
            raise LlmUnavailable("OLLAMA_UNAVAILABLE")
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


def _template(
    template_id: str = "t-1",
    name: str = "Invoice payment approval",
    *,
    active: bool = True,
    status: str = "APPROVED",
    origin: str = "MANUAL",
) -> dict:
    return {
        "templateId": template_id,
        "name": name,
        "version": 1,
        "steps": [
            {"id": "s1", "name": "Review invoice", "type": "review", "description": "Check it"}
        ],
        "isActive": active,
        "reviewStatus": status,
        "origin": origin,
        "templateHash": HASH,
    }


def _user() -> CurrentUser:
    return CurrentUser(
        user_id="u-1", role=Role.OPERATOR, workspace_id=WS, email="u@example.com", display_name="U"
    )


def _message(source: MessageSource = MessageSource.GMAIL, body: str = "Please approve the invoice payment for supplier X"):
    # Only source, subject and body_text are read by the request flow.
    return SimpleNamespace(source=source, subject="Invoice approval", body_text=body)


def _service(rows, llm, audit) -> TemplateService:
    return TemplateService(None, _FakeTemplates(rows), llm, audit)


# ---------------------------------------------------------------------------
# Matcher: model first, deterministic score as the safety net
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_llm_matcher_uses_the_model_choice_and_a_string_confidence():
    templates = [_template(), _template("t-2", "Pothole complaint handling")]
    llm = _StubLlm(
        json_value={"templateId": "t-2", "confidence": 0.87, "intentLabel": "complaint"}
    )

    match = await match_template("a pothole complaint about the main road", templates, llm)

    assert match.matched is True
    assert match.template_id == "t-2"
    assert match.confidence_string() == "0.87"
    assert isinstance(match.confidence, str)
    assert match.method == LLM_METHOD
    assert match.intent_label == "complaint"


@pytest.mark.anyio
async def test_llm_matcher_falls_back_when_the_id_is_not_a_candidate():
    llm = _StubLlm(json_value={"templateId": "ghost", "confidence": 0.99})

    match = await match_template("invoice payment approval for a supplier", [_template()], llm)

    assert match.method == TOKEN_METHOD
    assert match.template_id == "t-1"


@pytest.mark.anyio
async def test_llm_matcher_falls_back_when_ollama_is_down():
    match = await match_template(
        "invoice payment approval for a supplier", [_template()], _StubLlm(failing=True)
    )

    assert match.method == TOKEN_METHOD
    assert match.matched is True


@pytest.mark.anyio
async def test_llm_no_match_is_respected_and_counted():
    llm = _StubLlm(json_value={"templateId": None, "confidence": 0.12})
    templates = [_template(), _template("t-2", "Pothole complaint handling")]

    match = await match_template("a volunteer roster for the weekend", templates, llm)

    assert match.matched is False
    assert match.reason_code == "NO_CONFIDENT_MATCH"
    assert match.candidates_checked == 2
    assert match.method == LLM_METHOD


# ---------------------------------------------------------------------------
# Selection events
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_selection_is_recorded_under_the_request_execution_id():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    service = _service(
        [_template()], _StubLlm(json_value={"templateId": "t-1", "confidence": 0.9}), audit
    )
    run_id = str(uuid4())

    result = await service.select(
        "invoice payment approval", _user(), execution_id=run_id
    )

    assert result["matched"] is True
    assert result["confidence"] == "0.90"
    events = await repository.list_events(WS)
    assert [event.action for event in events] == ["AI_TEMPLATE_SELECTED"]
    assert events[0].execution_id == run_id
    assert events[0].actor_role.value == "AI"
    assert events[0].actor_id == "qwen3.5:9b"
    assert "SYSTEM" in str(events[0].source)


@pytest.mark.anyio
async def test_no_match_is_recorded_under_the_request_execution_id():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    service = _service(
        [_template()], _StubLlm(json_value={"templateId": None, "confidence": 0.1}), audit
    )
    run_id = str(uuid4())

    result = await service.select(
        "volunteer roster for the weekend", _user(), execution_id=run_id
    )

    assert result["matched"] is False
    events = await repository.list_events(WS)
    assert events[-1].action == "AI_TEMPLATE_NO_MATCH"
    assert events[-1].execution_id == run_id
    assert events[-1].details["reason_code"] == "NO_CONFIDENT_MATCH"
    assert "SYSTEM" in str(events[-1].source)


# ---------------------------------------------------------------------------
# start_request
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_start_request_starts_the_matched_template_under_one_execution_id():
    audit = AuditService(InMemoryAuditRepository())
    service = _service(
        [_template()], _StubLlm(json_value={"templateId": "t-1", "confidence": 0.88}), audit
    )
    instances = _FakeInstances()
    run_id = str(uuid4())

    result = await start_request(
        templates=service,
        instances=instances,
        message=_message(),
        user=_user(),
        execution_id=run_id,
    )

    assert result["status"] == "STARTED"
    assert result["executionId"] == run_id
    call = instances.calls[0]
    assert call["template_id"] == "t-1"
    assert call["instance_id"] == run_id
    assert call["source"] == "GMAIL"
    assert call["run_once"] is False
    assert call["ai_template_id"] == "t-1"
    assert call["case_input"]["subject"] == "Invoice approval"


@pytest.mark.anyio
async def test_start_request_without_a_match_starts_nothing():
    audit = AuditService(InMemoryAuditRepository())
    service = _service(
        [_template()], _StubLlm(json_value={"templateId": None, "confidence": 0.1}), audit
    )
    instances = _FakeInstances()

    result = await start_request(
        templates=service,
        instances=instances,
        message=_message(body="a volunteer roster for the weekend"),
        user=_user(),
        execution_id=str(uuid4()),
    )

    assert result["status"] == "NO_MATCH"
    assert instances.calls == []


@pytest.mark.anyio
async def test_start_request_runs_a_request_draft_once_after_no_match():
    audit = AuditService(InMemoryAuditRepository())
    service = _service(
        [_template()], _StubLlm(json_value={"templateId": None, "confidence": 0.1}), audit
    )
    instances = _FakeInstances()

    result = await start_request(
        templates=service,
        instances=instances,
        message=_message(body="a volunteer roster for the weekend"),
        user=_user(),
        execution_id=str(uuid4()),
        draft_template_id="draft-1",
    )

    assert result["status"] == "STARTED"
    assert result["runOnce"] is True
    assert instances.calls[0]["template_id"] == "draft-1"
    assert instances.calls[0]["run_once"] is True
    assert instances.calls[0]["ai_template_id"] is None


# ---------------------------------------------------------------------------
# D2 run-once rule and AI-content audit details
# ---------------------------------------------------------------------------


def test_run_once_allows_only_a_pending_ai_draft():
    assert template_executable(_template()) is True

    pending_ai = _template("d2", status="PENDING", active=False, origin="AI_DRAFTED")
    assert template_executable(pending_ai) is False
    assert template_executable(pending_ai, run_once=True) is True

    pending_manual = _template("m", status="PENDING", active=False, origin="MANUAL")
    assert template_executable(pending_manual, run_once=True) is False

    rejected_ai = _template("r", status="REJECTED", active=False, origin="AI_DRAFTED")
    assert template_executable(rejected_ai, run_once=True) is False


def test_ai_content_audit_uses_hash_and_counts_not_the_text():
    event = {
        "stepId": "s1",
        "stepType": "llm_agent",
        "status": "COMPLETED",
        "result": {"text": "Sensitive case summary", "usedAi": True, "model": "qwen3.5:9b"},
    }

    details = ai_content_details(event)

    assert details is not None
    assert details["output_hash"] == sha256_hex("Sensitive case summary")
    assert details["output_chars"] == len("Sensitive case summary")
    assert details["step_id"] == "s1"
    assert "text" not in details

    degraded = {
        "stepId": "s1",
        "stepType": "llm_agent",
        "status": "COMPLETED",
        "result": {"text": "", "usedAi": False, "degraded": True},
    }
    assert ai_content_details(degraded) is None
    assert ai_content_details({"stepId": "s2", "stepType": "review", "status": "COMPLETED"}) is None


@pytest.mark.anyio
async def test_ai_content_event_is_attributed_to_the_model():
    repository = InMemoryAuditRepository()
    service = InstanceService(
        database=None,
        templates=None,
        instances=None,
        engine=None,
        llm=_StubLlm(),
        audit=AuditService(repository),
    )

    await service._log(
        user=_user(),
        action=AuditAction.AI_CONTENT_GENERATED,
        instance_id=str(uuid4()),
        details={"step_id": "s1", "output_hash": HASH, "output_chars": 10},
        actor=service._llm.model_name,
        role="AI",
        source="SYSTEM",
    )

    event = (await repository.list_events(WS))[-1]
    assert event.action == "AI_CONTENT_GENERATED"
    assert event.actor_id == "qwen3.5:9b"
    assert event.actor_role.value == "AI"
    assert "SYSTEM" in str(event.source)
