from uuid import UUID

import pytest

from src.ai_intent.config import get_ai_settings
from src.ai_intent.content import fallback_body, generate_body
from src.ai_intent.drafter import draft_template
from src.ai_intent.file_reader import FileReadError, read_upload
from src.ai_intent.llm import LlmUnavailable
from src.ai_intent.matcher import NO_MATCH, match_templates
from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.security.models import CurrentUser, Role
from src.workflow.config import get_workflow_settings
from src.workflow.template_service import TemplateService

WS = get_workflow_settings().workspace_id
HASH = "a" * 64


class _StubLlm:
    def __init__(self, json_value=None, text="stub text", failing=False):
        self.model_name = "stub-model"
        self._json = json_value
        self._text = text
        self._failing = failing

    async def generate_json(self, *args, **kwargs):
        if self._failing:
            raise LlmUnavailable("OLLAMA_UNAVAILABLE")
        return self._json

    async def generate_text(self, *args, **kwargs):
        if self._failing:
            raise LlmUnavailable("OLLAMA_UNAVAILABLE")
        return self._text


def _template(name: str, steps=None, active=True):
    return {
        "templateId": "t-1",
        "name": name,
        "version": 1,
        "steps": steps or [{"id": "s", "name": "Notify", "type": "notification", "description": ""}],
        "isActive": active,
        "templateHash": HASH,
    }


def test_matcher_chooses_the_active_template_and_refuses_a_weak_match():
    templates = [
        _template("Invoice payment approval"),
        _template("Pothole complaint handling"),
        _template("Archived invoice workflow", active=False),
    ]
    match = match_templates("invoice payment approval for a supplier", templates)
    assert match.matched is True
    assert match.template_id == "t-1"
    assert match.confidence_string().count(".") == 1

    no_match = match_templates("volunteer roster for the weekend", templates)
    assert no_match.status == NO_MATCH
    assert no_match.template_id is None


def test_default_ollama_endpoint_is_loopback(monkeypatch):
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    get_ai_settings.cache_clear()
    try:
        assert get_ai_settings().base_url == "http://127.0.0.1:11434"
    finally:
        get_ai_settings.cache_clear()


@pytest.mark.anyio
async def test_file_reader_rejects_empty_and_unsupported_uploads():
    with pytest.raises(FileReadError) as empty:
        read_upload(file_name="a.pdf", mime_type="application/pdf", data=b"")
    assert empty.value.code == "EMPTY_FILE"

    with pytest.raises(FileReadError) as unsupported:
        read_upload(file_name="a.exe", mime_type="application/octet-stream", data=b"x")
    assert unsupported.value.code == "UNSUPPORTED_FILE_TYPE"


@pytest.mark.anyio
async def test_drafter_returns_a_clarification_or_a_draft():
    draft, question = await draft_template(
        "Make something useful please", [], _StubLlm(json_value={"needsClarification": True, "question": "What case?"})
    )
    assert draft is None
    assert question == "What case?"

    draft, question = await draft_template(
        "Invoice approval workflow with a review and a document",
        [],
        _StubLlm(json_value={"name": "Invoice", "steps": []}),
    )
    assert question is None
    assert draft == {"name": "Invoice", "steps": []}


@pytest.mark.anyio
async def test_content_degrades_to_a_deterministic_body_when_ollama_is_down():
    result = await generate_body(
        title="Report",
        case_input={"complainant": "A"},
        instruction="Summarise",
        llm=_StubLlm(failing=True),
    )
    assert result["usedAi"] is False
    assert "complainant" in result["body"]
    assert fallback_body(title="Report", case_input={"a": "b"}, ai_output=None).startswith("Report")


class _FakeTemplates:
    def __init__(self, rows):
        self.rows = rows

    async def list(self, filters):
        return self.rows

    async def get(self, template_id):
        return self.rows[0] if self.rows else None


@pytest.mark.anyio
async def test_ai_selection_events_are_mapped_and_carry_no_prompt():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    service = TemplateService(
        None, _FakeTemplates([_template("Invoice payment approval")]), _StubLlm(), audit
    )
    user = CurrentUser(
        user_id="u-1", role=Role.OPERATOR, workspace_id=WS, email="u@example.com", display_name="U"
    )

    result = await service.select("invoice payment approval", user)
    assert result["matched"] is True
    events = await repository.list_events(WS)
    assert [event.action for event in events] == ["AI_TEMPLATE_SELECTED"]
    assert events[0].actor_role.value == "AI"
    assert float(events[0].details["confidence"]) >= 0.5
    assert events[0].details["template_id"] == "t-1"

    service._templates = _FakeTemplates([_template("Pothole complaint handling")])
    result = await service.select("volunteer roster for the weekend", user)
    assert result["matched"] is False
    events = await repository.list_events(WS)
    assert [event.action for event in events][-1] == "AI_TEMPLATE_NO_MATCH"
    assert events[-1].details["reason_code"] == "NO_CONFIDENT_MATCH"
