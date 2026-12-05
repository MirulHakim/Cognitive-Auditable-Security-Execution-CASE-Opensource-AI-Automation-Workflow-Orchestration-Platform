"""CASE — operator-requested, request-specific AI draft (HTTP, real app).

The application is the real `server.app`; only identity and the workflow
context are injected through FastAPI's supported overrides. Ollama is stubbed
(the extraction answer and the draft answer come from one stub), while Audit,
templates, instances and the database are real.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.security.deps import get_current_user
from src.security.store import SecurityStore
from src.workflow.config import get_workflow_settings
from src.workflow.context import WorkflowContext, get_workflow_context
from src.workflow.document_repo import DocumentRepo
from src.workflow.document_service import DocumentService

pytestmark = pytest.mark.anyio

MALAY_REQUEST = (
    "Saya ingin membuat aduan tentang jalan berlubang di Jalan Ampang. "
    "Sila baiki segera."
)

EXTRACTION = {
    "language": "ms",
    "intent": "road damage complaint",
    "caseType": "complaint",
    "urgency": "HIGH",
    "facts": [
        {"field": "location", "value": "Jalan Ampang"},
        {"field": "damage", "value": "jalan berlubang"},
    ],
    "assumptions": ["The pothole is on the main road."],
    "missingFields": [],
    "clarificationQuestion": None,
}

DRAFT = {
    "name": "Road damage complaint",
    "steps": [
        {
            "id": "step-1",
            "name": "Review the complaint",
            "type": "review",
            "description": "An officer checks the complaint.",
            "config": {},
        },
        {
            "id": "step-2",
            "name": "Summarise the complaint",
            "type": "llm_agent",
            "description": "The AI summarises the complaint.",
            "config": {
                "instruction": (
                    "Summarise the damage complaint and list what an approver must check."
                )
            },
        },
        {
            "id": "step-3",
            "name": "Generate the report",
            "type": "document",
            "description": "Write the damage report.",
            "config": {"title": "Damage report"},
        },
    ],
}


class _RequestLlm:
    """One stub for both AI calls: extraction and drafting."""

    model_name = "stub-request-model"

    def __init__(self, *, extraction: Any = None, draft: Any = None) -> None:
        self._extraction = EXTRACTION if extraction is None else extraction
        self._draft = DRAFT if draft is None else draft
        self.extractions = 0
        self.drafts = 0

    async def generate_json(self, prompt: str, *, system: str | None = None, **kwargs):
        if system and "extract case facts" in system:
            self.extractions += 1
            return self._extraction
        self.drafts += 1
        return self._draft

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        return "stub text"

    async def health(self) -> dict[str, Any]:
        return {"reachable": True, "models": [self.model_name]}


def _app(db, custom_stack, llm: _RequestLlm) -> FastAPI:
    import server

    application = server.app
    auditor = AuditService(PostgresAuditRepository(db))
    stack = custom_stack(llm)
    context = WorkflowContext(
        settings=get_workflow_settings(),
        llm=stack.llm,
        templates=stack.templates,
        template_service=stack.template_service,
        instances=stack.instances,
        instance_service=stack.instance_service,
        documents=DocumentRepo(db),
        document_service=DocumentService(DocumentRepo(db), stack.llm, auditor),
        engine=stack.engine,
    )
    application.state.audit_service = auditor
    application.state.security_store = SecurityStore(db)
    application.dependency_overrides[get_workflow_context] = lambda: context
    return application


@pytest.fixture
def request_app(db, custom_stack) -> FastAPI:
    application = _app(db, custom_stack, _RequestLlm())
    try:
        yield application
    finally:
        application.dependency_overrides.clear()


@pytest.fixture
def app_factory(db, custom_stack, user):
    """Build isolated apps and clear their overrides when the test ends."""
    built: list[FastAPI] = []

    def make(extraction=None) -> FastAPI:
        llm = (
            _RequestLlm()
            if extraction is None
            else _RequestLlm(extraction=extraction)
        )
        application = _app(db, custom_stack, llm)
        application.dependency_overrides[get_current_user] = lambda: user
        built.append(application)
        return application

    try:
        yield make
    finally:
        for application in built:
            application.dependency_overrides.clear()


@pytest.fixture
async def request_client(request_app, user):
    request_app.dependency_overrides[get_current_user] = lambda: user
    transport = httpx.ASGITransport(app=request_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as session:
        yield session


# ---------------------------------------------------------------------------
# Operator-requested draft: nothing happens until it is asked for
# ---------------------------------------------------------------------------


async def test_an_unmatched_request_drafts_nothing_until_an_operator_asks(
    request_client: httpx.AsyncClient, audit_actions
) -> None:
    before = await request_client.get("/api/templates")
    execution_id = str(uuid4())

    # Matching is a dry run: no template is created just because it finds none.
    match = await request_client.post(
        "/api/templates/match", json={"text": MALAY_REQUEST}
    )
    assert match.status_code == 200
    after = await request_client.get("/api/templates")
    assert len(after.json()["templates"]) == len(before.json()["templates"])
    assert await audit_actions(execution_id) == []


async def test_an_operator_can_draft_a_malay_request_once_as_pending(
    request_client: httpx.AsyncClient, audit_actions, db
) -> None:
    execution_id = str(uuid4())

    response = await request_client.post(
        f"/api/ai/requests/{execution_id}/draft", json={"text": MALAY_REQUEST}
    )

    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["status"] == "STARTED"
    assert payload["executionId"] == execution_id
    assert payload["runOnce"] is True

    template = payload["template"]
    assert template["origin"] == "AI_DRAFTED"
    assert template["reviewStatus"] == "PENDING"
    assert template["isActive"] is False
    # The draft is exactly the model's steps: nothing is added on the way in.
    assert [step["type"] for step in template["steps"]] == [
        "review",
        "llm_agent",
        "document",
    ]
    assert len(template["steps"]) == 3
    # Every step keeps an executable config: the engine reads these, not defaults.
    ai_step = template["steps"][1]
    assert ai_step["config"]["instruction"] == DRAFT["steps"][1]["config"]["instruction"]
    assert template["steps"][2]["config"] == {"title": "Damage report"}

    extraction = payload["extraction"]
    assert extraction["language"] == "ms"
    assert {fact["field"] for fact in extraction["facts"]} == {"location", "damage"}
    assert "The pothole is on the main road." in extraction["assumptions"]

    # The run keeps the request's id and the AI provenance of the draft.
    actions = await audit_actions(execution_id)
    # The run keeps the request's id; starting it submits Gate 1 as well.
    assert actions[:4] == [
        "TEMPLATE_REQUESTED",
        "TEMPLATE_CREATED",
        "AI_TEMPLATE_DRAFTED",
        "TEMPLATE_INSTANTIATED",
    ]
    assert actions[-1] == "GATE1_SUBMITTED"

    # Audit records the decision and provenance, never the request text.
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT details::text FROM audit_events WHERE execution_id = %s",
                (execution_id,),
            )
            rendered = " ".join(row[0] for row in await cur.fetchall())
    assert MALAY_REQUEST not in rendered
    assert "Jalan Ampang" not in rendered

    # It is not offered to later requests until a person approves it.
    approved = await request_client.get("/api/templates", params={"status": "APPROVED"})
    assert template["templateId"] not in [
        row["templateId"] for row in approved.json()["templates"]
    ]


async def test_a_second_draft_for_the_same_request_is_a_conflict(
    request_client: httpx.AsyncClient,
) -> None:
    execution_id = str(uuid4())

    first = await request_client.post(
        f"/api/ai/requests/{execution_id}/draft", json={"text": MALAY_REQUEST}
    )
    assert first.status_code == 201, first.text

    second = await request_client.post(
        f"/api/ai/requests/{execution_id}/draft", json={"text": MALAY_REQUEST}
    )
    assert second.status_code == 409
    assert second.json()["error"]["details"]["executionId"] == execution_id


async def test_a_request_that_already_ran_cannot_be_drafted(
    request_client: httpx.AsyncClient, approved_template
) -> None:
    execution_id = str(uuid4())
    started = await request_client.post(
        "/api/instances",
        json={
            "templateId": approved_template["templateId"],
            "executionId": execution_id,
        },
    )
    assert started.status_code == 201, started.text

    response = await request_client.post(
        f"/api/ai/requests/{execution_id}/draft", json={"text": MALAY_REQUEST}
    )
    assert response.status_code == 409


# ---------------------------------------------------------------------------
# Clarification comes before any draft
# ---------------------------------------------------------------------------


async def test_missing_details_ask_a_question_and_create_nothing(
    app_factory,
) -> None:
    extraction = dict(
        EXTRACTION,
        missingFields=["approval role"],
        clarificationQuestion="Siapakah pegawai yang perlu meluluskan permohonan ini?",
    )
    application = app_factory(extraction)
    execution_id = str(uuid4())

    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        before = await client.get("/api/templates")
        response = await client.post(
            f"/api/ai/requests/{execution_id}/draft", json={"text": MALAY_REQUEST}
        )
        after = await client.get("/api/templates")
        missing_instance = await client.get(f"/api/instances/{execution_id}")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "CLARIFICATION"
    assert payload["runOnce"] is False
    assert payload["question"] == "Siapakah pegawai yang perlu meluluskan permohonan ini?"
    assert payload["extraction"]["missingFields"] == ["approval role"]
    assert len(after.json()["templates"]) == len(before.json()["templates"])
    assert missing_instance.status_code == 404


async def test_optional_missing_details_never_block_a_sufficient_request(
    app_factory,
) -> None:
    extraction = dict(
        EXTRACTION,
        missingFields=["weather", "witnesses", "incident time", "image reference"],
        clarificationQuestion="Please provide the weather, witnesses and photos.",
    )
    application = app_factory(extraction)
    execution_id = str(uuid4())

    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            f"/api/ai/requests/{execution_id}/draft", json={"text": MALAY_REQUEST}
        )

    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["status"] == "STARTED"
    assert payload["extraction"]["missingFields"] == []
    assert payload["extraction"]["clarificationQuestion"] is None
    # Grounding is unchanged: assumptions stay separate from facts.
    assert payload["extraction"]["assumptions"] == ["The pothole is on the main road."]
    assert payload["template"]["reviewStatus"] == "PENDING"
    assert payload["template"]["isActive"] is False


async def test_an_invalid_model_extraction_is_refused_without_a_draft(
    app_factory,
) -> None:
    application = app_factory({"urgency": "MEDIUM"})
    execution_id = str(uuid4())

    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            f"/api/ai/requests/{execution_id}/draft", json={"text": MALAY_REQUEST}
        )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "UNPROCESSABLE"
    assert response.json()["error"]["details"]["structural"][0]["code"] == "INVALID_EXTRACTION"


async def test_the_draft_route_requires_a_session(request_app) -> None:
    transport = httpx.ASGITransport(app=request_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            f"/api/ai/requests/{uuid4()}/draft", json={"text": MALAY_REQUEST}
        )
    assert response.status_code == 401
