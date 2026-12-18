"""CASE — AI classification, request flow and AI-content audit.

Ollama is always stubbed here: these are unit tests, so they must not need a
model. Audit is the real `AuditService` over `InMemoryAuditRepository`, so every
event these paths emit is validated against `catalogue.py` for real.
"""

import re
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.ai_intent.matcher import (
    LLM_METHOD,
    NO_ACTIVE_TEMPLATES,
    TOKEN_METHOD,
    match_template,
)
from src.ai_intent.request_flow import reject_request, start_request
from src.ai_intent.llm import LlmUnavailable
from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.security.models import CurrentUser, Role
from src.standardization.schemas import MessageSource
from src.standardization.utils import sha256_hex
from src.workflow.config import get_workflow_settings
from src.workflow.errors import WorkflowError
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
        self.json_calls = 0

    async def generate_json(self, *args, **kwargs):
        self.json_calls += 1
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

    async def reviews(self, template_id):
        return []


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
    assert match.model_confidence == "0.87"
    assert isinstance(match.confidence, str)
    assert 0.0 <= float(match.confidence_string()) <= 1.0
    assert match.confidence_string() != match.model_confidence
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
    assert result["modelConfidence"] == "0.90"
    assert result["confidenceBasis"] == "MATCHING_EVIDENCE"
    assert 0.0 <= float(result["confidence"]) <= 1.0
    assert result["confidence"] != result["modelConfidence"]
    assert result["scoreMargin"] is not None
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
    request_ref = "b" * 64
    std_hash = "c" * 64

    result = await start_request(
        templates=service,
        instances=instances,
        message=_message(),
        user=_user(),
        execution_id=run_id,
        request_ref=request_ref,
        std_message_output_hash=std_hash,
    )

    assert result["status"] == "STARTED"
    assert result["executionId"] == run_id
    call = instances.calls[0]
    assert call["template_id"] == "t-1"
    # The run carries the ingress request and the standardized-message hash.
    assert call["request_ref"] == request_ref
    assert call["std_message_output_hash"] == std_hash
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
    # Nothing is invented when the caller has no ingress request reference.
    assert instances.calls[0]["request_ref"] is None
    assert instances.calls[0]["std_message_output_hash"] is None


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


def test_a_document_step_records_the_hash_of_the_ai_payload():
    # A templated or custom document has no `bodyHash`, so the AI payload it was
    # compiled from is measured instead: otherwise a report the model wrote
    # would record no AI_CONTENT_GENERATED at all.
    event = {
        "stepId": "doc-1",
        "stepType": "document",
        "status": "COMPLETED",
        "result": {
            "usedAi": True,
            "model": "qwen3.5:9b",
            "payloadHash": HASH,
            "payloadChars": 42,
        },
    }
    details = ai_content_details(event)
    assert details is not None
    assert details["output_hash"] == HASH
    assert details["output_chars"] == 42
    assert details["model"] == "qwen3.5:9b"
    assert "text" not in details
    assert "payload" not in details

    malformed = dict(event, result={"usedAi": True, "payloadHash": "short", "payloadChars": 42})
    assert ai_content_details(malformed) is None
    assert ai_content_details(dict(event, result={"usedAi": True})) is None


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


# ---------------------------------------------------------------------------
# Classification objective: intent_label is audited, never the request text
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_selection_event_records_the_intent_label():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    llm = _StubLlm(
        json_value={"templateId": "t-1", "confidence": 0.9, "intentLabel": "invoice approval"}
    )
    service = _service([_template()], llm, audit)

    await service.select("invoice payment approval", _user(), execution_id=str(uuid4()))

    event = (await repository.list_events(WS))[-1]
    assert event.action == "AI_TEMPLATE_SELECTED"
    assert event.details["intent_label"] == "invoice approval"
    # The objective is readable, but the request text itself never reaches audit.
    assert "invoice payment approval" not in str(event.details)


@pytest.mark.anyio
async def test_no_match_event_records_the_intent_label():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    llm = _StubLlm(
        json_value={"templateId": None, "confidence": 0.1, "intentLabel": "volunteer roster"}
    )
    service = _service([_template()], llm, audit)

    result = await service.select(
        "a volunteer roster for the weekend", _user(), execution_id=str(uuid4())
    )

    assert result["matched"] is False
    assert result["intentLabel"] == "volunteer roster"
    event = (await repository.list_events(WS))[-1]
    assert event.action == "AI_TEMPLATE_NO_MATCH"
    assert event.details["intent_label"] == "volunteer roster"


@pytest.mark.anyio
async def test_intent_label_is_omitted_when_the_model_gives_none():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    service = _service([_template()], _StubLlm(json_value={"templateId": "t-1", "confidence": 0.9}), audit)

    result = await service.select("invoice payment approval", _user(), execution_id=str(uuid4()))

    assert result["matched"] is True
    assert result["intentLabel"] is None
    events = await repository.list_events(WS)
    # Audit's Label type rejects an empty string, so the key must be absent.
    assert "intent_label" not in events[-1].details


# ---------------------------------------------------------------------------
# Cold start: no candidates, and a model that is down
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_no_active_templates_still_classifies_the_request():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    llm = _StubLlm(json_value={"intentLabel": "leave application", "confidence": 0.7})
    service = _service([_template(active=False)], llm, audit)
    run_id = str(uuid4())

    result = await service.select("I need annual leave next week", _user(), execution_id=run_id)

    assert result["matched"] is False
    assert result["candidatesChecked"] == 0
    assert result["reason"] == NO_ACTIVE_TEMPLATES
    assert result["intentLabel"] == "leave application"
    event = (await repository.list_events(WS))[-1]
    assert event.action == "AI_TEMPLATE_NO_MATCH"
    assert event.details["candidates_checked"] == 0
    assert event.details["intent_label"] == "leave application"
    assert event.execution_id == run_id
    assert llm.json_calls == 1


@pytest.mark.anyio
async def test_no_active_templates_with_the_model_down_is_a_plain_no_match():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    service = _service([_template(active=False)], _StubLlm(failing=True), audit)

    result = await service.select("I need annual leave next week", _user(), execution_id=str(uuid4()))

    assert result["matched"] is False
    assert result["reason"] == NO_ACTIVE_TEMPLATES
    assert result["intentLabel"] is None
    event = (await repository.list_events(WS))[-1]
    assert event.action == "AI_TEMPLATE_NO_MATCH"
    assert "intent_label" not in event.details


# ---------------------------------------------------------------------------
# Only APPROVED + active templates are candidates
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pending_template_is_never_a_candidate():
    pending = _template("p-1", status="PENDING")
    assert pending["isActive"] is True  # proves the review-status guard, not is_active

    llm = _StubLlm(json_value={"templateId": "p-1", "confidence": 0.99})
    match = await match_template("invoice payment approval", [pending], llm)

    assert match.matched is False
    assert match.template_id is None
    assert match.candidates_checked == 0


@pytest.mark.anyio
async def test_inactive_template_is_not_chosen_even_if_the_model_names_it():
    inactive = _template("t-off", active=False)
    llm = _StubLlm(json_value={"templateId": "t-off", "confidence": 0.99, "intentLabel": "invoice"})

    match = await match_template("invoice payment approval", [inactive], llm)

    assert match.status == "NO_MATCH"
    assert match.template_id is None
    assert match.candidates_checked == 0


# ---------------------------------------------------------------------------
# Ambiguity and unsafe model answers
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_ambiguous_request_with_a_weak_model_confidence_is_no_match():
    templates = [_template(), _template("t-2", "Pothole complaint handling")]
    llm = _StubLlm(json_value={"templateId": "t-1", "confidence": 0.1})

    match = await match_template("something about the invoice maybe", templates, llm)

    assert match.matched is False
    assert match.template_id is None
    assert match.reason_code == "BELOW_THRESHOLD"
    assert match.method == LLM_METHOD


@pytest.mark.anyio
async def test_ambiguous_request_without_a_model_is_no_match():
    templates = [_template(), _template("t-2", "Pothole complaint handling")]

    match = await match_template("the weather is nice today", templates, None)

    assert match.matched is False
    assert match.template_id is None
    assert match.method == TOKEN_METHOD


@pytest.mark.anyio
async def test_model_confidence_is_always_a_decimal_string_in_range():
    pattern = re.compile(r"\d+(\.\d+)?")
    for raw in ("0.9999", 1, 0.5, "abc", -1, 1.5, None):
        llm = _StubLlm(json_value={"templateId": "t-1", "confidence": raw})
        match = await match_template("invoice payment approval", [_template()], llm)

        assert pattern.fullmatch(match.confidence), raw
        assert 0.0 <= float(match.confidence) <= 1.0, raw
        assert match.matched is True, raw


@pytest.mark.anyio
async def test_non_dict_model_answer_falls_back_to_tokens():
    llm = _StubLlm(json_value=["not", "a", "dict"])

    match = await match_template("invoice payment approval", [_template()], llm)

    assert match.method == TOKEN_METHOD
    assert match.template_id == "t-1"


# ---------------------------------------------------------------------------
# Rejecting a request classification could not route
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_reject_request_closes_and_seals_an_unsupported_request():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    run_id = str(uuid4())

    result = await reject_request(
        user=_user(),
        execution_id=run_id,
        audit=audit,
        sealer=audit,
        source="GMAIL",
        reason_code="NO_TEMPLATE",
    )

    assert result["status"] == "UNSUPPORTED"
    assert result["executionId"] == run_id
    assert result["sealed"] is True

    events = await repository.list_events(WS)
    actions = [event.action for event in events]
    assert actions[:2] == ["REQUEST_UNSUPPORTED", "EXECUTION_CLOSED"]
    assert actions[-1] == "PROVENANCE_RECORDED"
    assert all(event.execution_id == run_id for event in events)
    assert events[1].details["final_status"] == "UNSUPPORTED"
    assert events[0].details["reason_code"] == "NO_TEMPLATE"
    assert events[0].actor_role.value == "OPERATOR"
    assert "GMAIL" in str(events[0].source)


@pytest.mark.anyio
async def test_reject_request_is_closed_even_when_sealing_fails():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)

    class _BrokenSealer:
        async def seal_provenance(self, workspace_id: str, execution_id: str) -> None:
            raise RuntimeError("chain unavailable")

    run_id = str(uuid4())
    result = await reject_request(
        user=_user(), execution_id=run_id, audit=audit, sealer=_BrokenSealer()
    )

    assert result["sealed"] is False
    assert [event.action for event in await repository.list_events(WS)] == [
        "REQUEST_UNSUPPORTED",
        "EXECUTION_CLOSED",
    ]


@pytest.mark.anyio
async def test_reject_request_refuses_a_non_uuid_execution_id():
    with pytest.raises(ValueError):
        await reject_request(user=_user(), execution_id="not-a-uuid", audit=AuditService(InMemoryAuditRepository()))


# ---------------------------------------------------------------------------
# Rejection happens once, and only for a request that never started
# ---------------------------------------------------------------------------


async def _received(
    audit: AuditService,
    run_id: str,
    action: str = AuditAction.JOB_RECEIVED.value,
    details: dict | None = None,
) -> None:
    """Ingress logs JOB_RECEIVED before any request can be rejected."""
    await audit.log_event(
        workspace_id=str(WS),
        actor="u-ingress",
        role="OPERATOR",
        action=action,
        target=f"execution:{run_id}",
        source="GMAIL",
        outcome="SUCCESS",
        details=details or {},
        execution_id=run_id,
    )


async def _reject(audit: AuditService, repository: InMemoryAuditRepository, run_id: str, **kwargs):
    return await reject_request(
        user=_user(),
        execution_id=run_id,
        audit=audit,
        sealer=kwargs.pop("sealer", audit),
        ledger=repository,
        **kwargs,
    )


@pytest.mark.anyio
async def test_reject_request_is_404_for_an_id_this_workspace_never_received():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)

    with pytest.raises(WorkflowError) as refused:
        await _reject(audit, repository, str(uuid4()))

    assert refused.value.status_code == 404
    assert refused.value.code == "NOT_FOUND"
    # Nothing was recorded and nothing was sealed.
    assert [event.action for event in await repository.list_events(WS)] == []


@pytest.mark.anyio
async def test_rejecting_the_same_request_twice_writes_one_terminal_pair():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    run_id = str(uuid4())
    await _received(audit, run_id)

    first = await _reject(audit, repository, run_id)
    second = await _reject(audit, repository, run_id)

    assert first["status"] == "UNSUPPORTED"
    assert first["sealed"] is True
    # The repeat answers exactly what the first call answered.
    assert second == first
    assert [event.action for event in await repository.list_events(WS)] == [
        "JOB_RECEIVED",
        "REQUEST_UNSUPPORTED",
        "EXECUTION_CLOSED",
        "PROVENANCE_RECORDED",
    ]


@pytest.mark.anyio
async def test_a_request_closed_for_another_reason_is_not_reinterpreted():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    run_id = str(uuid4())
    await _received(audit, run_id)
    await _received(audit, run_id, "EXECUTION_CLOSED", {"final_status": "FAILED"})

    with pytest.raises(WorkflowError) as refused:
        await _reject(audit, repository, run_id)

    assert refused.value.status_code == 409
    assert refused.value.details["finalStatus"] == "FAILED"
    # The execution keeps its own decision: no new close, no seal.
    assert [event.action for event in await repository.list_events(WS)] == [
        "JOB_RECEIVED",
        "EXECUTION_CLOSED",
    ]


@pytest.mark.anyio
async def test_a_request_that_already_started_a_run_is_not_rejected():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    run_id = str(uuid4())
    await _received(audit, run_id)
    await _received(
        audit,
        run_id,
        "TEMPLATE_INSTANTIATED",
        {
            "template_id": "t-1",
            "template_version": 1,
            "working_copy_id": run_id,
            "revision": 0,
            "content_hash": HASH,
        },
    )

    with pytest.raises(WorkflowError) as refused:
        await _reject(audit, repository, run_id)

    assert refused.value.status_code == 409
    # A run exists, so closing it here would add a second terminal event.
    assert refused.value.details["actions"] == ["TEMPLATE_INSTANTIATED"]
    assert [event.action for event in await repository.list_events(WS)] == [
        "JOB_RECEIVED",
        "TEMPLATE_INSTANTIATED",
    ]


@pytest.mark.anyio
async def test_a_repeated_rejection_completes_a_missing_seal_without_new_events():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    run_id = str(uuid4())
    await _received(audit, run_id)

    class _BrokenSealer:
        calls = 0

        async def seal_provenance(self, workspace_id: str, execution_id: str) -> None:
            _BrokenSealer.calls += 1
            raise RuntimeError("chain unavailable")

    first = await _reject(audit, repository, run_id, sealer=_BrokenSealer())

    assert first["sealed"] is False
    assert _BrokenSealer.calls == 1
    assert [event.action for event in await repository.list_events(WS)] == [
        "JOB_RECEIVED",
        "REQUEST_UNSUPPORTED",
        "EXECUTION_CLOSED",
    ]

    # The repeat writes no event: it only writes the record the first call could
    # not, so a request closed by a failed seal is still sealed exactly once.
    second = await _reject(audit, repository, run_id)

    assert second["status"] == "UNSUPPORTED"
    assert second["executionId"] == first["executionId"]
    assert second["sealed"] is True
    assert [event.action for event in await repository.list_events(WS)] == [
        "JOB_RECEIVED",
        "REQUEST_UNSUPPORTED",
        "EXECUTION_CLOSED",
        "PROVENANCE_RECORDED",
    ]


@pytest.mark.anyio
async def test_format_conflict_audit_lineage_can_be_rejected_and_closed():
    """A format conflict must not record a successful selection before refusal."""
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    template = {
        **_template("t-doc", "Report generation"),
        "steps": [
            {
                "id": "doc-1",
                "name": "Generate report",
                "type": "document",
                "description": "Make the report.",
                "config": {
                    "templateId": "CUSTOM_FORMAT",
                    "outputFormat": "DOCX",
                    "outputScope": "PERSONAL",
                },
            }
        ],
    }
    service = _service(
        [template],
        _StubLlm(json_value={"templateId": "t-doc", "confidence": 0.9}),
        audit,
    )
    instances = _FakeInstances()
    run_id = str(uuid4())
    await _received(audit, run_id)

    result = await start_request(
        templates=service,
        instances=instances,
        message=SimpleNamespace(
            source=MessageSource.WEB_FORM,
            subject="",
            body_text="Generate a PDF report containing a title and summary.",
        ),
        user=_user(),
        execution_id=run_id,
    )

    assert result["status"] == "UNSUPPORTED"
    assert result["reason"] == "DOCUMENT_FORMAT_CONFLICT"
    assert result["error"]["code"] == "DOCUMENT_FORMAT_CONFLICT"
    assert instances.calls == []
    assert [event.action for event in await repository.list_events(WS)] == [
        "JOB_RECEIVED"
    ]

    rejected = await _reject(
        audit, repository, run_id, reason_code="DOCUMENT_FORMAT_CONFLICT"
    )

    assert rejected["status"] == "UNSUPPORTED"
    assert rejected["executionId"] == run_id
    assert rejected["sealed"] is True
    events = await repository.list_events(WS)
    assert [event.action for event in events] == [
        "JOB_RECEIVED",
        "REQUEST_UNSUPPORTED",
        "EXECUTION_CLOSED",
        "PROVENANCE_RECORDED",
    ]
    assert events[2].details["final_status"] == "UNSUPPORTED"

    repeated = await _reject(
        audit, repository, run_id, reason_code="DOCUMENT_FORMAT_CONFLICT"
    )
    assert repeated == rejected
    assert len(await repository.list_events(WS)) == 4


@pytest.mark.anyio
async def test_matched_document_template_records_selection_after_format_check():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    template = {
        **_template("t-doc", "Report generation"),
        "steps": [
            {
                "id": "doc-1",
                "name": "Generate report",
                "type": "document",
                "description": "Make the report.",
                "config": {
                    "templateId": "CUSTOM_FORMAT",
                    "outputFormat": "PDF",
                    "outputScope": "PERSONAL",
                },
            }
        ],
    }
    service = _service(
        [template],
        _StubLlm(json_value={"templateId": "t-doc", "confidence": 0.9}),
        audit,
    )
    instances = _FakeInstances()
    run_id = str(uuid4())

    result = await start_request(
        templates=service,
        instances=instances,
        message=SimpleNamespace(
            source=MessageSource.WEB_FORM,
            subject="",
            body_text="Generate a PDF report containing a title and summary.",
        ),
        user=_user(),
        execution_id=run_id,
    )

    assert result["status"] == "STARTED"
    assert instances.calls
    events = await repository.list_events(WS)
    assert [event.action for event in events] == ["AI_TEMPLATE_SELECTED"]
    assert events[0].execution_id == run_id
    assert events[0].details["template_id"] == "t-doc"
    assert events[0].details["source_template_hash"] == HASH


@pytest.mark.anyio
async def test_deferred_match_without_document_step_records_no_match(
    monkeypatch,
) -> None:
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    template = _template("t-chat", "Report generation")
    service = _service(
        [template],
        _StubLlm(json_value={"templateId": "t-chat", "confidence": 0.9}),
        audit,
    )
    instances = _FakeInstances()
    run_id = str(uuid4())

    async def no_draft(**kwargs):
        return None

    monkeypatch.setattr("src.ai_intent.request_flow.auto_draft", no_draft)
    result = await start_request(
        templates=service,
        instances=instances,
        message=SimpleNamespace(
            source=MessageSource.WEB_FORM,
            subject="",
            body_text="Generate a PDF report containing a title and summary.",
        ),
        user=_user(),
        execution_id=run_id,
    )

    assert result["status"] == "NO_MATCH"
    assert result["reason"] == "NO_DOCUMENT_STEP"
    assert instances.calls == []
    events = await repository.list_events(WS)
    assert [event.action for event in events] == ["AI_TEMPLATE_NO_MATCH"]
    assert events[0].execution_id == run_id
    assert events[0].details["reason_code"] == "NO_DOCUMENT_STEP"
    assert events[0].details["candidates_checked"] == 1
