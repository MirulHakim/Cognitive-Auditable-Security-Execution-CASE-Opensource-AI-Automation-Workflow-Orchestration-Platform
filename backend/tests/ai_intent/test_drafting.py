"""CASE — AI template drafting (drafter + TemplateService.generate).

Ollama is always stubbed, and Audit is the real `AuditService` over
`InMemoryAuditRepository`, so every event these paths emit is validated against
`catalogue.py` for real. The draft database is a fake transaction + fake repo:
these tests are about the decision, not persistence.
"""

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest

from src.ai_intent.drafter import CLARIFY_QUESTION, CLARIFY_QUESTION_MS, draft_template
from src.ai_intent.llm import LlmUnavailable
from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.security.models import CurrentUser, Role
from src.standardization.utils import sha256_hex
from src.workflow.config import get_workflow_settings
from src.workflow.errors import WorkflowError
from src.workflow.instance_service import template_executable
from src.workflow.rules import validate_business_rules
from src.workflow.schemas import NODE_BY_TYPE, WorkflowStep
from src.workflow.template_service import TemplateService

WS = get_workflow_settings().workspace_id
PROMPT = "Draft a workflow that reviews a leave application, reads the attached letter and writes a reply."

DRAFT_STEPS = [
    {
        "id": "step-1",
        "name": "Check the request",
        "type": "review",
        "description": "An officer checks the details.",
        "config": {},
    },
    {
        "id": "step-2",
        "name": "Read the letter",
        "type": "intake",
        "description": "The applicant uploads the letter.",
        "config": {"acceptedFileTypes": ["pdf"]},
    },
    {
        "id": "step-3",
        "name": "Write the reply",
        "type": "document",
        "description": "Generate the decision letter.",
        "config": {"title": "Leave decision"},
    },
]

TEMPLATE_ROW = {
    "templateId": "tpl-1",
    "name": "Leave reply",
    "version": 1,
    "steps": DRAFT_STEPS,
    "origin": "AI_DRAFTED",
    "reviewStatus": "PENDING",
    "isActive": False,
    "templateHash": "b" * 64,
}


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


class _FakeDb:
    """Only `transaction()` is used by TemplateService.generate."""

    @asynccontextmanager
    async def transaction(self):
        yield None


class _FakeTemplates:
    def __init__(self, row: dict | None = None) -> None:
        self.row = dict(row or TEMPLATE_ROW)
        self.created: list[dict] = []

    async def create(self, **kwargs):
        self.created.append(kwargs)
        return dict(self.row)


def _user() -> CurrentUser:
    return CurrentUser(
        user_id="u-1", role=Role.OPERATOR, workspace_id=WS, email="u@example.com", display_name="U"
    )


def _service(llm, *, audit=None, row: dict | None = None) -> tuple[TemplateService, _FakeTemplates]:
    templates = _FakeTemplates(row)
    return TemplateService(_FakeDb(), templates, llm, audit), templates


def _draft(steps: list[dict], name: str = "Leave reply") -> dict:
    return {"name": name, "steps": steps}


# ---------------------------------------------------------------------------
# Drafter: prompt contract and clarification
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_drafter_returns_a_clarifying_question_when_the_model_asks_one():
    draft, question = await draft_template(
        PROMPT,
        [{"type": "review", "title": "Review", "category": "manual", "description": "x"}],
        _StubLlm(json_value={"needsClarification": True, "question": "Who approves it?"}),
    )

    assert draft is None
    assert question == "Who approves it?"


@pytest.mark.anyio
async def test_drafter_prompt_offers_no_approval_step_and_bans_one_explicitly():
    from src.ai_intent.drafter import build_prompt

    prompt = build_prompt(PROMPT, [{"type": "review", "title": "Review", "category": "manual", "description": "x"}])

    assert "never add an approval" in prompt.lower()
    assert '"type": "approval"' not in prompt


# ---------------------------------------------------------------------------
# Successful drafting
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_draft_is_created_as_pending_inactive_and_ai_drafted():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    service, templates = _service(_StubLlm(json_value=_draft(DRAFT_STEPS)), audit=audit)

    result = await service.generate(PROMPT, _user())

    assert result["template"]["origin"] == "AI_DRAFTED"
    assert result["template"]["reviewStatus"] == "PENDING"
    assert result["template"]["isActive"] is False

    (created,) = templates.created
    assert created["origin"] == "AI_DRAFTED"
    assert created["review_status"] == "PENDING"
    assert created["created_by"] == "u-1"
    # The repo always inserts inactive rows; generate must not ask for anything else.
    assert "is_active" not in created

    # D2: a PENDING draft may run once for its request, never for general reuse.
    assert template_executable(result["template"], run_once=False) is False
    assert template_executable(result["template"], run_once=True) is True


@pytest.mark.anyio
async def test_ai_template_drafted_event_matches_the_catalogue_contract():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    service, templates = _service(_StubLlm(json_value=_draft(DRAFT_STEPS)), audit=audit)

    await service.generate(PROMPT, _user())

    events = await repository.list_events(WS)
    assert [event.action for event in events] == [
        "TEMPLATE_REQUESTED",
        "TEMPLATE_CREATED",
        "AI_TEMPLATE_DRAFTED",
    ]
    drafted = events[-1]
    assert set(drafted.details) == {"template_id", "template_version", "template_hash", "prompt_hash"}
    assert drafted.details["template_id"] == "tpl-1"
    assert drafted.details["template_version"] == 1
    assert drafted.details["template_hash"] == templates.created[0]["template_hash"]
    assert drafted.details["prompt_hash"] == sha256_hex(PROMPT)
    assert drafted.actor_id == "qwen3.5:9b"
    assert drafted.actor_role.value == "AI"
    assert "SYSTEM" in str(drafted.source)

    # Neither the prompt nor the drafted steps may leak into the audit trail.
    for event in events:
        rendered = str(event.details)
        assert PROMPT not in rendered
        assert "An officer checks the details." not in rendered


@pytest.mark.anyio
async def test_requested_draft_carries_the_request_execution_id():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    service, _ = _service(_StubLlm(json_value=_draft(DRAFT_STEPS)), audit=audit)
    run_id = str(uuid4())

    await service.generate(PROMPT, _user(), execution_id=run_id)

    events = await repository.list_events(WS)
    assert [event.action for event in events] == [
        "TEMPLATE_REQUESTED",
        "TEMPLATE_CREATED",
        "AI_TEMPLATE_DRAFTED",
    ]
    assert all(event.execution_id == run_id for event in events)


@pytest.mark.anyio
async def test_draft_outside_a_request_has_no_execution_id():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    service, _ = _service(_StubLlm(json_value=_draft(DRAFT_STEPS)), audit=audit)

    await service.generate(PROMPT, _user())

    events = await repository.list_events(WS)
    assert all(event.execution_id is None for event in events)


@pytest.mark.anyio
async def test_invalid_execution_id_is_refused_before_any_work():
    service, templates = _service(_StubLlm(json_value=_draft(DRAFT_STEPS)))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user(), execution_id="not-a-uuid")

    assert refused.value.status_code == 422
    assert templates.created == []


# ---------------------------------------------------------------------------
# Clarification from the model / from a prompt that is too short
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_model_clarification_creates_nothing_but_records_the_request():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    llm = _StubLlm(json_value={"needsClarification": True, "question": "Who approves it?"})
    service, templates = _service(llm, audit=audit)

    result = await service.generate(PROMPT, _user())

    assert result == {"needsClarification": True, "question": "Who approves it?"}
    assert templates.created == []
    assert [event.action for event in await repository.list_events(WS)] == ["TEMPLATE_REQUESTED"]


@pytest.mark.anyio
async def test_a_too_short_prompt_asks_for_detail_without_calling_the_model():
    repository = InMemoryAuditRepository()
    llm = _StubLlm(json_value=_draft(DRAFT_STEPS))
    service, templates = _service(llm, audit=AuditService(repository))

    result = await service.generate("help", _user())

    assert result == {"needsClarification": True, "question": CLARIFY_QUESTION}
    assert templates.created == []
    assert llm.json_calls == 0
    assert list(await repository.list_events(WS)) == []


# ---------------------------------------------------------------------------
# Invalid generated structures and rule violations
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_steps_that_are_not_a_list_are_rejected():
    service, templates = _service(_StubLlm(json_value={"name": "Bad", "steps": "not-a-list"}))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 422
    assert refused.value.code == "UNPROCESSABLE"
    assert templates.created == []


@pytest.mark.anyio
async def test_a_draft_with_no_steps_is_rejected():
    service, templates = _service(_StubLlm(json_value={"name": "Empty", "steps": []}))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 422
    assert templates.created == []


@pytest.mark.anyio
async def test_a_draft_that_breaks_a_workflow_rule_is_rejected_with_the_violation():
    steps = [
        {
            "id": "s1",
            "name": "Generate the letter",
            "type": "document",
            "description": "",
            "config": {"title": "Letter"},
        },
        {"id": "s2", "name": "Send it", "type": "gmail", "description": "", "config": {}},
    ]
    service, templates = _service(_StubLlm(json_value=_draft(steps)))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 422
    rules = {issue["rule"] for issue in refused.value.details["businessRules"]}
    assert "review-first" in rules
    assert templates.created == []


@pytest.mark.anyio
async def test_a_generated_approval_step_is_refused():
    steps = [
        {"id": "s1", "name": "Review", "type": "review", "description": "", "config": {}},
        {"id": "s2", "name": "Approve", "type": "approval", "description": "", "config": {}},
    ]
    repository = InMemoryAuditRepository()
    service, templates = _service(_StubLlm(json_value=_draft(steps)), audit=AuditService(repository))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 422
    assert templates.created == []


def test_approval_is_not_a_catalogue_node_and_the_rule_names_it():
    assert "approval" not in NODE_BY_TYPE

    issues = validate_business_rules(
        "Gate in a template",
        [{"id": "s1", "name": "Approve", "type": "approval", "description": ""}],
    )

    assert any(issue["rule"] == "gate-step-forbidden" for issue in issues)


def test_a_step_type_outside_the_catalogue_is_a_rule_violation():
    issues = validate_business_rules(
        "Unknown node",
        [{"id": "s1", "name": "Do it", "type": "review", "description": ""},
         {"id": "s2", "name": "Mystery", "type": "not_a_node", "description": ""}],
    )

    assert any(issue["rule"] == "unknown-node" for issue in issues)


@pytest.mark.anyio
async def test_ollama_unavailable_is_an_upstream_error_not_a_bad_draft():
    service, templates = _service(_StubLlm(failing=True))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 502
    assert refused.value.code == "UPSTREAM_UNAVAILABLE"
    assert refused.value.details["reason"] == "OLLAMA_UNAVAILABLE"
    assert templates.created == []


@pytest.mark.anyio
async def test_a_short_malay_prompt_asks_in_malay_without_calling_the_model():
    llm = _StubLlm(json_value=_draft(DRAFT_STEPS))
    service, templates = _service(llm)

    result = await service.generate("cuti", _user())

    assert result == {"needsClarification": True, "question": CLARIFY_QUESTION_MS}
    assert templates.created == []
    assert llm.json_calls == 0


@pytest.mark.anyio
async def test_the_saved_steps_are_exactly_what_the_model_returned():
    service, templates = _service(_StubLlm(json_value=_draft(DRAFT_STEPS)))

    await service.generate(PROMPT, _user())

    saved = templates.created[0]["steps"]
    assert len(saved) == len(DRAFT_STEPS)
    assert [(step["name"], step["type"]) for step in saved] == [
        (step["name"], step["type"]) for step in DRAFT_STEPS
    ]
    # No gate or extra step is ever appended on the way in.
    assert all(step["type"] not in {"approval", "gate_1", "gate_2"} for step in saved)


@pytest.mark.anyio
async def test_an_invalid_node_configuration_is_rejected():
    steps = [
        {"id": "s1", "name": "Review the request", "type": "review", "description": "", "config": {}},
        {
            "id": "s2",
            "name": "Notify the officer",
            "type": "notification",
            "description": "",
            "config": {"channel": "fax"},
        },
    ]
    service, templates = _service(_StubLlm(json_value=_draft(steps)))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 422
    rules = {issue["rule"] for issue in refused.value.details["businessRules"]}
    assert "notification-channel" in rules
    assert templates.created == []


def test_a_catalogue_step_type_survives_schema_validation():
    steps = [WorkflowStep.model_validate(step) for step in DRAFT_STEPS]

    assert [step.type for step in steps] == ["review", "intake", "document"]
    assert validate_business_rules("Leave reply", steps) == []
