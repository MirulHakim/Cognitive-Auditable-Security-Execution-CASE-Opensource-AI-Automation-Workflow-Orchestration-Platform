"""CASE — AI content generation for document and intake steps.

Ollama is always stubbed. Audit is the real `AuditService` over
`InMemoryAuditRepository`, so every event these paths emit is validated against
`catalogue.py` for real. The document builders are faked: this module is about
what content generation records, not about PDF rendering.
"""

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest

from src.ai_intent.content import generate_body
from src.ai_intent.llm import LlmUnavailable
from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.security.models import CurrentUser, Role
from src.standardization.utils import sha256_hex
from src.workflow.config import get_workflow_settings
from src.workflow.instance_service import InstanceService
from src.workflow.steps import ai_content_details, execute_step

WS = get_workflow_settings().workspace_id
BODY = "The complainant reports a damaged road outside their house."


class _StubLlm:
    """Stands in for the shared Ollama client and records every prompt."""

    model_name = "qwen3.5:9b"

    def __init__(self, *, text: str = BODY, failing: bool = False) -> None:
        self._text = text
        self._failing = failing
        self.prompts: list[str] = []

    async def generate_text(self, prompt: str, **kwargs) -> str:
        self.prompts.append(prompt)
        if self._failing:
            raise LlmUnavailable("OLLAMA_UNAVAILABLE")
        return self._text


def _user() -> CurrentUser:
    return CurrentUser(
        user_id="u-1", role=Role.OPERATOR, workspace_id=WS, email="u@example.com", display_name="U"
    )


def _document_event(result: dict) -> dict:
    return {
        "stepId": "doc-1",
        "stepType": "document",
        "status": "COMPLETED",
        "performedBy": None,
        "result": result,
    }


class _FakeInstances:
    """Only the reads and writes `_reconcile`/`submit_intake` perform."""

    def __init__(self, instance: dict | None = None) -> None:
        self.instance = instance or {
            "instanceId": "i-1",
            "status": "COMPLETED",
            "currentStep": None,
            "cursorIndex": 1,
            "input": {},
            "steps": [],
        }
        self.runs: list[dict] = []
        self.updates: list[dict] = []

    async def record_step_run(self, **kwargs) -> None:
        self.runs.append(kwargs)

    async def step_runs(self, instance_id: str) -> list[dict]:
        return list(self.runs)

    async def step_run_keys(
        self, instance_id: str, *, session=None
    ) -> set[tuple[str, str]]:
        return {(str(run["step_id"]), str(run["status"])) for run in self.runs}

    async def get(
        self, instance_id: str, *, session=None, for_update: bool = False
    ) -> dict | None:
        return self.instance

    async def update(self, instance_id: str, **kwargs) -> None:
        self.updates.append({"instanceId": instance_id, **kwargs})


class _FakeEngine:
    def __init__(self) -> None:
        self.resumed = 0

    async def resume(self, instance_id: str, payload) -> dict:
        self.resumed += 1
        return {"events": [], "cursor": 0, "finalStatus": "DELIVERED"}


class _FakeDatabase:
    """The one thing `InstanceService` needs from `Database` here: a transaction."""

    @asynccontextmanager
    async def transaction(self):
        yield None


def _service(llm, *, audit, instances=None, engine=None) -> InstanceService:
    return InstanceService(
        database=_FakeDatabase(),
        templates=None,
        instances=instances or _FakeInstances(),
        engine=engine or _FakeEngine(),
        llm=llm,
        audit=audit,
    )


# ---------------------------------------------------------------------------
# Body generation from workflow context
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_body_is_generated_from_the_supplied_case_context():
    llm = _StubLlm(text=f"  {BODY}  ")

    result = await generate_body(
        title="Road damage report",
        case_input={"complainant": "A. Rahman", "location": "Jalan Ampang"},
        instruction="Summarise the report formally",
        llm=llm,
        ai_output="The road is unsafe.",
    )

    assert result == {"body": BODY, "usedAi": True, "model": "qwen3.5:9b"}
    prompt = llm.prompts[0]
    assert "Road damage report" in prompt
    assert "A. Rahman" in prompt and "Jalan Ampang" in prompt
    assert "Summarise the report formally" in prompt
    assert "The road is unsafe." in prompt
    assert "do not invent" in prompt


@pytest.mark.anyio
async def test_invalid_blank_output_falls_back_without_using_ai():
    result = await generate_body(
        title="Road damage report",
        case_input={"complainant": "A. Rahman"},
        instruction=None,
        llm=_StubLlm(text="   \n  "),
    )

    assert result["usedAi"] is False
    assert result["model"] is None
    assert result["body"].startswith("Road damage report")
    assert "complainant: A. Rahman" in result["body"]


@pytest.mark.anyio
async def test_ollama_failure_degrades_to_the_deterministic_body():
    result = await generate_body(
        title="Road damage report",
        case_input={"complainant": "A. Rahman"},
        instruction="Summarise",
        llm=_StubLlm(failing=True),
        ai_output="Earlier analysis",
    )

    assert result["usedAi"] is False
    assert result["model"] is None
    assert "Road damage report" in result["body"]
    assert "Earlier analysis" in result["body"]


# ---------------------------------------------------------------------------
# Document step: only the body hash and length leave the step
# ---------------------------------------------------------------------------


class _FakeDocument:
    def as_result(self) -> dict:
        return {
            "file": "/tmp/case-document.pdf",
            "fileName": "case-document.pdf",
            "mimeType": "application/pdf",
            "bytes": 1234,
            "documentHash": "c" * 64,
            "format": "PDF",
        }


async def _fake_generate_document(**kwargs):
    return _FakeDocument()


def _document_step() -> dict:
    return {
        "id": "doc-1",
        "name": "Case report",
        "type": "document",
        "config": {"title": "Road damage report", "templateFormat": "PDF"},
    }


def _document_state() -> dict:
    return {
        "instanceId": str(uuid4()),
        "input": {"complainant": "A. Rahman"},
        "events": [],
    }


@pytest.mark.anyio
async def test_document_step_hashes_the_ai_body_and_keeps_the_text_out(monkeypatch):
    monkeypatch.setattr(
        "src.workflow.steps.generate_legacy_document", _fake_generate_document
    )
    event = await execute_step(_document_step(), _document_state(), llm=_StubLlm())

    result = event["result"]
    assert event["status"] == "COMPLETED"
    assert result["usedAi"] is True
    assert result["bodyHash"] == sha256_hex(BODY)
    assert result["bodyChars"] == len(BODY)
    assert "body" not in result
    assert BODY not in str(result)


@pytest.mark.anyio
async def test_document_step_without_ai_text_has_no_body_hash(monkeypatch):
    monkeypatch.setattr(
        "src.workflow.steps.generate_legacy_document", _fake_generate_document
    )
    event = await execute_step(_document_step(), _document_state(), llm=_StubLlm(failing=True))

    result = event["result"]
    assert result["usedAi"] is False
    assert "bodyHash" not in result
    assert "bodyChars" not in result
    assert ai_content_details(event) is None


# ---------------------------------------------------------------------------
# AI_CONTENT_GENERATED contract for document output
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_document_ai_content_event_logs_hash_and_count_not_the_body(monkeypatch):
    monkeypatch.setattr(
        "src.workflow.steps.generate_legacy_document", _fake_generate_document
    )
    repository = InMemoryAuditRepository()
    service = _service(_StubLlm(), audit=AuditService(repository))
    instance_id = str(uuid4())
    event = await execute_step(_document_step(), _document_state(), llm=_StubLlm())

    await service._reconcile(
        instance_id,
        {"events": [event], "cursor": 1, "finalStatus": "DELIVERED"},
        _user(),
        set(),
    )

    events = await repository.list_events(WS)
    actions = [item.action for item in events]
    assert actions.index("AI_CONTENT_GENERATED") < actions.index("DOCUMENT_GENERATED")

    content = next(item for item in events if item.action == "AI_CONTENT_GENERATED")
    assert content.execution_id == instance_id
    assert content.actor_id == "qwen3.5:9b"
    assert content.actor_role.value == "AI"
    assert "SYSTEM" in str(content.source)
    assert set(content.details) == {"step_id", "output_hash", "output_chars", "model"}
    assert content.details["step_id"] == "doc-1"
    assert content.details["output_hash"] == sha256_hex(BODY)
    assert content.details["output_chars"] == len(BODY)
    assert BODY not in str(content.details)
    assert "Road damage report" not in str(content.details)


@pytest.mark.anyio
async def test_degraded_document_still_logs_the_file_but_no_ai_content(monkeypatch):
    monkeypatch.setattr(
        "src.workflow.steps.generate_legacy_document", _fake_generate_document
    )
    repository = InMemoryAuditRepository()
    service = _service(_StubLlm(failing=True), audit=AuditService(repository))
    event = await execute_step(_document_step(), _document_state(), llm=_StubLlm(failing=True))

    await service._reconcile(
        str(uuid4()),
        {"events": [event], "cursor": 1, "finalStatus": "DELIVERED"},
        _user(),
        set(),
    )

    actions = [item.action for item in await repository.list_events(WS)]
    assert "AI_CONTENT_GENERATED" not in actions
    assert "DOCUMENT_GENERATED" in actions


# ---------------------------------------------------------------------------
# AI_CONTENT_GENERATED contract for the intake summary
# ---------------------------------------------------------------------------


def _intake_instance() -> dict:
    return {
        "instanceId": str(uuid4()),
        "status": "PAUSED",
        "currentStep": "intake-1",
        "cursorIndex": 0,
        "input": {},
        "steps": [
            {
                "id": "intake-1",
                "name": "Upload the letter",
                "type": "intake",
                "description": "",
                "config": {"instruction": "Summarise the uploaded letter"},
            }
        ],
    }


@pytest.mark.anyio
async def test_intake_summary_is_audited_as_ai_content(monkeypatch):
    monkeypatch.setattr(
        "src.workflow.instance_service.read_upload",
        lambda **kwargs: {
            "fileName": "letter.pdf",
            "mimeType": "application/pdf",
            "bytes": 5,
            "method": "pdf-text",
            "pages": 1,
            "chars": 11,
            "text": "hello world",
        },
    )
    repository = InMemoryAuditRepository()
    instance = _intake_instance()
    instances = _FakeInstances(instance)
    llm = _StubLlm(text="The applicant requests annual leave.")
    service = _service(llm, audit=AuditService(repository), instances=instances)

    await service.submit_intake(
        instance["instanceId"],
        file_name="letter.pdf",
        mime_type="application/pdf",
        data=b"12345",
        user=_user(),
    )

    events = await repository.list_events(WS)
    actions = [item.action for item in events]
    assert actions.index("ATTACHMENT_EXTRACTED") < actions.index("AI_CONTENT_GENERATED")

    content = next(item for item in events if item.action == "AI_CONTENT_GENERATED")
    assert content.execution_id == instance["instanceId"]
    assert content.actor_id == "qwen3.5:9b"
    assert content.actor_role.value == "AI"
    assert "SYSTEM" in str(content.source)
    assert set(content.details) == {"step_id", "output_hash", "output_chars", "model"}
    assert content.details["step_id"] == "intake-1"
    assert content.details["output_hash"] == sha256_hex("The applicant requests annual leave.")
    assert content.details["output_chars"] == len("The applicant requests annual leave.")
    rendered = str(content.details)
    assert "The applicant requests annual leave." not in rendered
    assert "Summarise the uploaded letter" not in rendered
    assert "hello world" not in rendered


@pytest.mark.anyio
async def test_intake_with_ollama_down_extracts_without_ai_content(monkeypatch):
    monkeypatch.setattr(
        "src.workflow.instance_service.read_upload",
        lambda **kwargs: {
            "fileName": "letter.pdf",
            "mimeType": "application/pdf",
            "bytes": 5,
            "method": "pdf-text",
            "pages": 1,
            "chars": 11,
            "text": "hello world",
        },
    )
    repository = InMemoryAuditRepository()
    instance = _intake_instance()
    service = _service(
        _StubLlm(failing=True),
        audit=AuditService(repository),
        instances=_FakeInstances(instance),
    )

    await service.submit_intake(
        instance["instanceId"],
        file_name="letter.pdf",
        mime_type="application/pdf",
        data=b"12345",
        user=_user(),
    )

    events = await repository.list_events(WS)
    actions = [item.action for item in events]
    assert "ATTACHMENT_EXTRACTED" in actions
    assert "AI_CONTENT_GENERATED" not in actions
    attachment = next(item for item in events if item.action == "ATTACHMENT_EXTRACTED")
    assert attachment.details["extracted_chars"] == 11


# ---------------------------------------------------------------------------
# Details contract
# ---------------------------------------------------------------------------


def test_document_details_are_rejected_when_the_hash_is_not_sha256():
    event = _document_event(
        {"usedAi": True, "model": "qwen3.5:9b", "bodyHash": "not-a-hash", "bodyChars": 10}
    )

    assert ai_content_details(event) is None


def test_document_details_are_absent_without_a_content_count():
    event = _document_event({"usedAi": True, "bodyHash": "a" * 64})

    assert ai_content_details(event) is None
