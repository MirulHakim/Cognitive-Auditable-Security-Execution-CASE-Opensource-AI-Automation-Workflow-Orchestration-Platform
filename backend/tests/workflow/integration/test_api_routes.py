"""CASE — HTTP-level tests for the workflow and document routes.

The application under test is the real `server.app` (routers, error handlers,
middleware), backed by the real services over the isolated PostgreSQL test
database from `conftest.py`. Only the identity and the workflow context are
injected, through FastAPI's supported `dependency_overrides`; the JWT session
path itself is untouched, which is why the 401 cases run with no override at
all and the 403 cases run through the real `require_permission` dependency.

Nothing here bypasses authentication in production code and no route is
invented: every path below exists in `src/workflow/routes.py` and
`src/workflow/document_routes.py`.
"""

from __future__ import annotations

import io
from typing import Any

import docx
import httpx
import pytest
from fastapi import FastAPI

from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.security.deps import get_current_user
from src.security.models import CurrentUser, Role
from src.security.store import SecurityStore
from src.workflow.config import get_workflow_settings
from src.workflow.context import WorkflowContext, get_workflow_context
from src.workflow.document_repo import DocumentRepo
from src.workflow.document_service import DocumentService

pytestmark = pytest.mark.anyio

WS = str(get_workflow_settings().workspace_id)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def managed(tmp_path, monkeypatch):
    """Point the managed document storage at a temporary folder.

    The service would otherwise write under `backend/src/document_generators`;
    the same two module attributes are redirected, exactly as the document
    engine tests already do.
    """
    root = (tmp_path / "managed").resolve()
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: root)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: root)
    return root


@pytest.fixture
def api_app(db, stack, managed) -> FastAPI:
    import server

    application = server.app
    auditor = AuditService(PostgresAuditRepository(db))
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
    previous_audit = getattr(application.state, "audit_service", None)
    previous_store = getattr(application.state, "security_store", None)
    application.state.audit_service = auditor
    # The lifespan sets this in production; the tests enter the same state so the
    # unauthenticated cases exercise the real session path, not a 503.
    application.state.security_store = SecurityStore(db)
    application.dependency_overrides[get_workflow_context] = lambda: context
    try:
        yield application
    finally:
        application.dependency_overrides.clear()
        application.state.audit_service = previous_audit
        application.state.security_store = previous_store


@pytest.fixture
async def client(api_app, user):
    api_app.dependency_overrides[get_current_user] = lambda: user
    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as session:
        yield session


@pytest.fixture
async def auditor_client(api_app, user):
    auditor = CurrentUser(
        user_id="u-auditor",
        role=Role.AUDITOR,
        workspace_id=user.workspace_id,
        email="auditor@example.com",
        display_name="Auditor",
    )
    api_app.dependency_overrides[get_current_user] = lambda: auditor
    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as session:
        yield session


@pytest.fixture
async def anonymous_client(api_app):
    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as session:
        yield session


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _docx_template() -> bytes:
    document = docx.Document()
    document.add_paragraph("Customer: {{customer_name}}")
    document.add_paragraph("Total: {{total}}")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _template_body(name: str = "Refund request") -> dict[str, Any]:
    return {
        "name": name,
        "steps": [
            {"id": "review-1", "name": "Review the case", "type": "review", "description": ""},
            {
                "id": "send-1",
                "name": "Send the outcome",
                "type": "gmail",
                "config": {"emailRecipient": "ops@example.com"},
            },
        ],
    }


async def _active_template(client: httpx.AsyncClient, name: str = "Refund request") -> str:
    created = await client.post("/api/templates", json=_template_body(name))
    assert created.status_code == 201, created.text
    template_id = created.json()["template"]["templateId"]
    approved = await client.post(f"/api/templates/{template_id}/approve", json={})
    assert approved.status_code == 200, approved.text
    return template_id


async def _start(client: httpx.AsyncClient, template_id: str) -> dict[str, Any]:
    started = await client.post(
        "/api/instances", json={"templateId": template_id, "input": {"subject": "Refund"}}
    )
    assert started.status_code == 201, started.text
    return started.json()


class _DraftLlm:
    """A model that answers with one allowed draft (no Ollama call)."""

    model_name = "stub-draft-model"

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        return "stub text"

    async def generate_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "name": "AI refund workflow",
            "steps": [
                {
                    "id": "step-1",
                    "name": "Review the refund",
                    "type": "review",
                    "description": "",
                    "config": {},
                }
            ],
        }

    async def health(self) -> dict[str, Any]:
        return {"reachable": True, "models": [self.model_name]}


@pytest.fixture
def draft_app(api_app, db, custom_stack) -> FastAPI:
    """The same real app, with a stack whose model can draft a template."""
    stack = custom_stack(_DraftLlm())
    auditor = AuditService(PostgresAuditRepository(db))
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
    api_app.dependency_overrides[get_workflow_context] = lambda: context
    return api_app


@pytest.fixture
async def draft_client(draft_app, user):
    draft_app.dependency_overrides[get_current_user] = lambda: user
    transport = httpx.ASGITransport(app=draft_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as session:
        yield session


# ---------------------------------------------------------------------------
# Authentication: the real session dependency, no override
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/api/templates", None),
        ("POST", "/api/templates", _template_body()),
        ("GET", "/api/instances", None),
        ("GET", "/api/instances/00000000-0000-0000-0000-000000000000", None),
        ("POST", "/api/instances", {"templateId": "tpl-x"}),
        ("GET", "/api/nodes", None),
        ("GET", "/api/documents", None),
    ],
)
async def test_every_workflow_route_requires_a_session(
    anonymous_client: httpx.AsyncClient, method: str, path: str, body: Any
) -> None:
    response = await anonymous_client.request(method, path, json=body)
    assert response.status_code == 401, response.text
    payload = response.json()
    assert payload["error"]["code"] == "SESSION_MISSING"
    assert payload["error"]["details"] == {}


# ---------------------------------------------------------------------------
# Permissions: the real require_permission dependency
# ---------------------------------------------------------------------------


async def test_auditor_cannot_write_workflow_resources(
    auditor_client: httpx.AsyncClient,
) -> None:
    create = await auditor_client.post("/api/templates", json=_template_body())
    assert create.status_code == 403
    assert create.json()["error"]["code"] == "ACCESS_FORBIDDEN"
    assert create.json()["error"]["details"] == {"permission": "template:create"}

    start = await auditor_client.post(
        "/api/instances", json={"templateId": "tpl-x"}
    )
    assert start.status_code == 403
    assert start.json()["error"]["details"] == {"permission": "workflow:start"}

    upload = await auditor_client.post(
        "/api/documents/templates",
        files={"file": ("refund.docx", _docx_template())},
    )
    assert upload.status_code == 403
    assert upload.json()["error"]["details"] == {"permission": "template:edit"}


async def test_auditor_can_still_read_workflow_resources(
    auditor_client: httpx.AsyncClient,
) -> None:
    for path in ("/api/templates", "/api/instances", "/api/nodes", "/api/documents"):
        response = await auditor_client.get(path)
        assert response.status_code == 200, (path, response.text)
        assert response.headers["cache-control"] == "private, no-store"


async def test_auditor_can_read_an_instance_detail(
    api_app: FastAPI, auditor_client: httpx.AsyncClient, user: CurrentUser
) -> None:
    api_app.dependency_overrides[get_current_user] = lambda: user
    template_id = await _active_template(auditor_client, "Auditor detail read")
    started = await _start(auditor_client, template_id)
    instance_id = started["instance"]["instanceId"]

    auditor = CurrentUser(
        user_id="u-auditor",
        role=Role.AUDITOR,
        workspace_id=user.workspace_id,
        email="auditor@example.com",
        display_name="Auditor",
    )
    api_app.dependency_overrides[get_current_user] = lambda: auditor
    detail = await auditor_client.get(f"/api/instances/{instance_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["instance"]["instanceId"] == instance_id


# ---------------------------------------------------------------------------
# Template routes
# ---------------------------------------------------------------------------


async def test_create_get_list_versions_activate_and_deactivate_a_template(
    client: httpx.AsyncClient,
) -> None:
    created = await client.post("/api/templates", json=_template_body())
    assert created.status_code == 201
    assert created.headers["cache-control"] == "private, no-store"
    template = created.json()["template"]
    assert template["reviewStatus"] == "PENDING"
    assert template["isActive"] is False
    assert template["version"] == 1
    assert len(template["templateHash"]) == 64
    template_id = template["templateId"]

    listed = await client.get("/api/templates")
    assert listed.status_code == 200
    assert template_id in [row["templateId"] for row in listed.json()["templates"]]

    filtered = await client.get("/api/templates", params={"is_active": "false"})
    assert filtered.status_code == 200
    assert template_id in [row["templateId"] for row in filtered.json()["templates"]]

    detail = await client.get(f"/api/templates/{template_id}")
    assert detail.status_code == 200
    body = detail.json()["template"]
    assert body["templateId"] == template_id
    assert body["steps"][0]["type"] == "review"
    assert isinstance(body["reviews"], list) and body["reviews"]

    versions = await client.get(f"/api/templates/{template_id}/versions")
    assert versions.status_code == 200
    assert [row["version"] for row in versions.json()["versions"]] == [1]

    # A PENDING template can never be activated; only a person approves it.
    refused = await client.post(f"/api/templates/{template_id}/activate")
    assert refused.status_code == 409

    approved = await client.post(f"/api/templates/{template_id}/approve", json={})
    assert approved.status_code == 200
    assert approved.json()["template"]["reviewStatus"] == "APPROVED"
    assert approved.json()["template"]["isActive"] is True

    # An approved template is frozen: no in-place rename or edit.
    renamed = await client.put(
        f"/api/templates/{template_id}", json={"name": "Renamed in place"}
    )
    assert renamed.status_code == 409
    edited = await client.put(
        f"/api/templates/{template_id}",
        json={"steps": _template_body()["steps"]},
    )
    assert edited.status_code == 409
    unchanged = await client.get(f"/api/templates/{template_id}")
    assert unchanged.json()["template"]["name"] == "Refund request"

    deactivated = await client.delete(f"/api/templates/{template_id}")
    assert deactivated.status_code == 200
    assert deactivated.json()["template"]["isActive"] is False


async def test_permanent_delete_is_authorized_and_returns_the_deletion_result(
    client: httpx.AsyncClient,
) -> None:
    template_id = await _active_template(client, "Permanent delete route")

    deleted = await client.delete(f"/api/templates/{template_id}/permanent")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True
    assert deleted.json()["templateId"] == template_id
    assert deleted.json()["versionsDeleted"] == 1

    missing = await client.get(f"/api/templates/{template_id}")
    assert missing.status_code == 404


async def test_auditor_cannot_permanently_delete_a_template(
    client: httpx.AsyncClient, api_app: FastAPI, user: CurrentUser
) -> None:
    template_id = await _active_template(client, "Protected delete route")
    auditor = CurrentUser(
        user_id="u-auditor",
        role=Role.AUDITOR,
        workspace_id=user.workspace_id,
        email="auditor@example.com",
        display_name="Auditor",
    )
    api_app.dependency_overrides[get_current_user] = lambda: auditor

    forbidden = await client.delete(f"/api/templates/{template_id}/permanent")
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "ACCESS_FORBIDDEN"
    assert forbidden.json()["error"]["details"] == {"permission": "template:delete"}
    assert (await client.get(f"/api/templates/{template_id}")).status_code == 200


async def test_archive_a_template_hides_it_and_the_auditor_cannot_archive(
    client: httpx.AsyncClient, api_app: FastAPI, user: CurrentUser
) -> None:
    created = await client.post("/api/templates", json=_template_body())
    template_id = created.json()["template"]["templateId"]
    assert (
        await client.post(f"/api/templates/{template_id}/approve", json={})
    ).status_code == 200

    archived = await client.post(f"/api/templates/{template_id}/archive")
    assert archived.status_code == 200
    body = archived.json()["template"]
    assert body["archivedAt"] is not None
    assert body["isActive"] is False

    listed = await client.get("/api/templates")
    assert template_id not in [row["templateId"] for row in listed.json()["templates"]]
    archived_list = await client.get("/api/templates", params={"archived": "true"})
    assert template_id in [row["templateId"] for row in archived_list.json()["templates"]]

    # An auditor may read the archive but not add to it. The identity override
    # is swapped for this request only; the api_app fixture clears it.
    auditor = CurrentUser(
        user_id="u-auditor",
        role=Role.AUDITOR,
        workspace_id=user.workspace_id,
        email="auditor@example.com",
        display_name="Auditor",
    )
    api_app.dependency_overrides[get_current_user] = lambda: auditor
    forbidden = await client.post(f"/api/templates/{template_id}/archive")
    assert forbidden.status_code == 403


async def test_create_template_rejects_an_invalid_body(
    client: httpx.AsyncClient,
) -> None:
    response = await client.post("/api/templates", json={})
    assert response.status_code == 422
    payload = response.json()["error"]
    assert payload["code"] == "VALIDATION_ERROR"
    assert set(payload["details"]["fields"]) == {"name", "steps"}


async def test_unknown_template_is_404(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/templates/00000000-0000-0000-0000-000000000000")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


async def test_generate_draft_then_approve_keeps_it_pending_until_reviewed(
    draft_client: httpx.AsyncClient,
) -> None:
    generated = await draft_client.post(
        "/api/templates/generate",
        json={"prompt": "Design a refund approval workflow that a person reviews before sending."},
    )
    assert generated.status_code == 200, generated.text
    template = generated.json()["template"]
    template_id = template["templateId"]
    assert template["reviewStatus"] == "PENDING"
    assert template["isActive"] is False
    assert template["origin"] == "AI_DRAFTED"

    pending = await draft_client.get("/api/templates", params={"status": "PENDING"})
    assert template_id in [row["templateId"] for row in pending.json()["templates"]]

    # A pending draft is not executable before a person approves it.
    blocked = await draft_client.post(
        "/api/instances", json={"templateId": template_id}
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["details"]["reviewStatus"] == "PENDING"

    approved = await draft_client.post(
        f"/api/templates/{template_id}/approve", json={"comments": "Looks auditable."}
    )
    assert approved.status_code == 200
    assert approved.json()["template"]["reviewStatus"] == "APPROVED"

    started = await draft_client.post(
        "/api/instances", json={"templateId": template_id}
    )
    assert started.status_code == 201


async def test_generate_with_a_short_prompt_asks_for_clarification(
    client: httpx.AsyncClient,
) -> None:
    response = await client.post("/api/templates/generate", json={"prompt": "refund"})
    assert response.status_code == 200
    body = response.json()
    assert body["needsClarification"] is True
    assert body["question"]


async def test_generate_fails_when_the_model_returns_nothing(
    client: httpx.AsyncClient,
) -> None:
    response = await client.post(
        "/api/templates/generate",
        json={"prompt": "Draft a workflow that reviews a refund and then emails the result."},
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "UPSTREAM_UNAVAILABLE"


async def test_reject_marks_a_draft_rejected_and_blocks_activation(
    draft_client: httpx.AsyncClient,
) -> None:
    generated = await draft_client.post(
        "/api/templates/generate",
        json={"prompt": "Design a refund approval workflow that a person reviews before sending."},
    )
    template_id = generated.json()["template"]["templateId"]

    rejected = await draft_client.post(
        f"/api/templates/{template_id}/reject",
        json={"comments": "The steps are not specific enough."},
    )
    assert rejected.status_code == 200
    assert rejected.json()["template"]["reviewStatus"] == "REJECTED"
    assert rejected.json()["template"]["isActive"] is False

    blocked = await draft_client.post(f"/api/templates/{template_id}/activate")
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "CONFLICT"

    # Approving a rejected (non-PENDING) template is a conflict, not a surprise.
    conflict = await draft_client.post(
        f"/api/templates/{template_id}/approve", json={"comments": None}
    )
    assert conflict.status_code == 409


# ---------------------------------------------------------------------------
# Instance routes
# ---------------------------------------------------------------------------


async def test_start_instance_returns_the_gate_one_detail(
    client: httpx.AsyncClient,
) -> None:
    template_id = await _active_template(client)
    detail = await _start(client, template_id)

    assert set(detail) >= {"instance", "stepRuns", "pendingApproval", "provenance"}
    instance = detail["instance"]
    assert instance["templateId"] == template_id
    assert instance["status"] == "PAUSED"
    assert detail["pendingApproval"]["kind"] == "approval"
    assert detail["pendingApproval"]["step"]["id"] == "gate_1"
    assert detail["stepRuns"] == []


async def test_start_refuses_an_unknown_or_inactive_template(
    client: httpx.AsyncClient,
) -> None:
    unknown = await client.post(
        "/api/instances", json={"templateId": "00000000-0000-0000-0000-000000000000"}
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "NOT_FOUND"

    created = await client.post("/api/templates", json=_template_body("Inactive run"))
    template_id = created.json()["template"]["templateId"]
    inactive = await client.post("/api/instances", json={"templateId": template_id})
    assert inactive.status_code == 409
    assert inactive.json()["error"]["code"] == "CONFLICT"
    assert inactive.json()["error"]["details"]["isActive"] is False


async def test_start_instance_rejects_an_invalid_body(
    client: httpx.AsyncClient,
) -> None:
    response = await client.post("/api/instances", json={"input": {"a": "b"}})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert response.json()["error"]["details"]["fields"] == ["templateId"]


async def test_list_and_detail_instances(client: httpx.AsyncClient) -> None:
    template_id = await _active_template(client, "Listed run")
    started = await _start(client, template_id)
    instance_id = started["instance"]["instanceId"]

    listed = await client.get("/api/instances", params={"status": "PAUSED"})
    assert listed.status_code == 200
    assert listed.headers["cache-control"] == "private, no-store"
    rows = listed.json()["instances"]
    assert instance_id in [row["instanceId"] for row in rows]
    assert {row["status"] for row in rows} == {"PAUSED"}

    detail = await client.get(f"/api/instances/{instance_id}")
    assert detail.status_code == 200
    assert detail.headers["cache-control"] == "private, no-store"
    body = detail.json()
    assert set(body) == {"instance", "stepRuns", "pendingApproval", "provenance"}
    assert body["instance"]["instanceId"] == instance_id
    assert body["instance"]["templateName"] == "Listed run"
    assert body["instance"]["status"] == "PAUSED"
    assert body["instance"]["input"]["subject"] == "Refund"
    assert isinstance(body["stepRuns"], list)
    assert body["pendingApproval"]["step"]["id"] == "gate_1"
    assert body["provenance"]["status"] in {"UNKNOWN", "SEALED", "FAILED"}

    missing = await client.get("/api/instances/00000000-0000-0000-0000-000000000000")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "NOT_FOUND"
    assert missing.json()["error"]["message"] == (
        "Workflow instance 00000000-0000-0000-0000-000000000000 not found."
    )


async def test_instance_detail_preserves_mixed_input_and_execution_id(
    client: httpx.AsyncClient, stack: Any
) -> None:
    template_id = await _active_template(client, "Structured input run")
    execution_id = "11111111-1111-4111-8111-111111111111"
    started = await client.post(
        "/api/instances",
        json={
            "templateId": template_id,
            "executionId": execution_id,
            "input": {"subject": "Budget workbook", "message": "Create a workbook"},
        },
    )
    assert started.status_code == 201, started.text
    assert started.json()["instance"]["instanceId"] == execution_id

    await stack.instances.update(
        execution_id,
        status="PAUSED",
        current_step="gate_1",
        cursor=0,
        input_data={
            "_document_format": "XLSX",
            "_document_payload": {
                "title": "Budget",
                "sheets": [{"name": "Sheet1", "rows": [["Item", "Cost"]]}],
            },
            "_xlsx_payload": {"sheets": []},
        },
    )

    detail = await client.get(f"/api/instances/{execution_id}")
    assert detail.status_code == 200, detail.text
    assert detail.headers["cache-control"] == "private, no-store"
    body = detail.json()
    assert set(body) == {"instance", "stepRuns", "pendingApproval", "provenance"}
    assert body["instance"]["instanceId"] == execution_id
    assert body["instance"]["templateName"] == "Structured input run"
    assert body["instance"]["status"] == "PAUSED"
    assert body["instance"]["currentStep"] == "gate_1"
    assert body["instance"]["input"]["subject"] == "Budget workbook"
    assert body["instance"]["input"]["_document_format"] == "XLSX"
    assert body["instance"]["input"]["_document_payload"] == {
        "title": "Budget",
        "sheets": [{"name": "Sheet1", "rows": [["Item", "Cost"]]}],
    }
    assert body["instance"]["input"]["_xlsx_payload"] == {"sheets": []}
    assert body["pendingApproval"]["step"]["id"] == "gate_1"


async def test_gate_one_then_gate_two_then_the_run_is_closed(
    client: httpx.AsyncClient,
) -> None:
    template_id = await _active_template(client, "Gated run")
    instance = (await _start(client, template_id))["instance"]
    instance_id = instance["instanceId"]

    gate_one = await client.post(
        f"/api/instances/{instance_id}/respond",
        json={"approved": True, "comments": "The plan is fine."},
    )
    assert gate_one.status_code == 200
    detail = gate_one.json()
    assert detail["instance"]["status"] == "PAUSED"
    assert detail["pendingApproval"]["step"]["id"] == "gate_2"
    assert detail["pendingApproval"]["deliveries"][0]["channel"] == "GMAIL"
    assert {run["stepId"] for run in detail["stepRuns"]} == {"gate_1", "review-1"}

    gate_two = await client.post(
        f"/api/instances/{instance_id}/respond",
        json={"approved": True, "comments": "Send it."},
    )
    assert gate_two.status_code == 200
    completed = gate_two.json()
    assert completed["instance"]["status"] == "COMPLETED"
    assert completed["instance"]["finalStatus"] == "DELIVERED"
    assert completed["pendingApproval"] is None
    delivery = next(run for run in completed["stepRuns"] if run["stepId"] == "send-1")
    assert delivery["result"]["mode"] == "simulated"
    assert delivery["result"]["delivered"] is False

    # A finished run cannot be answered again.
    again = await client.post(
        f"/api/instances/{instance_id}/respond",
        json={"approved": True, "comments": None},
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "CONFLICT"


async def test_gate_one_rejection_and_cancel_are_reported(
    client: httpx.AsyncClient,
) -> None:
    template_id = await _active_template(client, "Rejected run")
    instance = (await _start(client, template_id))["instance"]
    instance_id = instance["instanceId"]

    rejected = await client.post(
        f"/api/instances/{instance_id}/respond",
        json={"approved": False, "comments": "Not this plan."},
    )
    assert rejected.status_code == 200
    assert rejected.json()["instance"]["status"] == "REJECTED"
    assert rejected.json()["instance"]["finalStatus"] == "REJECTED_GATE1"
    assert [run["stepId"] for run in rejected.json()["stepRuns"]] == ["gate_1"]

    cancelled_template = await _active_template(client, "Cancelled run")
    cancelled = (await _start(client, cancelled_template))["instance"]
    cancelled_id = cancelled["instanceId"]

    cancel = await client.post(f"/api/instances/{cancelled_id}/cancel")
    assert cancel.status_code == 200
    assert cancel.json()["instance"]["status"] == "CANCELLED"
    assert cancel.json()["instance"]["finalStatus"] == "CANCELLED"

    again = await client.post(f"/api/instances/{cancelled_id}/cancel")
    assert again.status_code == 409
    assert again.json()["error"]["details"]["instanceStatus"] == "CANCELLED"

    respond_after_cancel = await client.post(
        f"/api/instances/{cancelled_id}/respond",
        json={"approved": True, "comments": None},
    )
    assert respond_after_cancel.status_code == 409


async def test_respond_rejects_an_invalid_body(client: httpx.AsyncClient) -> None:
    template_id = await _active_template(client, "Validation run")
    instance_id = (await _start(client, template_id))["instance"]["instanceId"]

    response = await client.post(
        f"/api/instances/{instance_id}/respond", json={"comments": "no decision"}
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert response.json()["error"]["details"]["fields"] == ["approved"]


async def test_execution_history_and_document_download_are_exposed(
    client: httpx.AsyncClient,
) -> None:
    template_id = await _active_template(client, "History run")
    instance_id = (await _start(client, template_id))["instance"]["instanceId"]
    await client.post(
        f"/api/instances/{instance_id}/respond",
        json={"approved": True, "comments": None},
    )
    await client.post(
        f"/api/instances/{instance_id}/respond",
        json={"approved": True, "comments": None},
    )

    detail = await client.get(f"/api/instances/{instance_id}")
    history = detail.json()["stepRuns"]
    assert [run["stepId"] for run in history] == ["gate_1", "review-1", "gate_2", "send-1"]
    assert detail.json()["provenance"]["status"] in {"UNKNOWN", "SEALED", "PENDING"}

    missing = await client.get(f"/api/instances/{instance_id}/documents/not-a-step")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "NOT_FOUND"


# ---------------------------------------------------------------------------
# Document routes
# ---------------------------------------------------------------------------


async def test_upload_list_test_generate_and_download_documents(
    client: httpx.AsyncClient,
) -> None:
    uploaded = await client.post(
        "/api/documents/templates",
        files={"file": ("refund.docx", _docx_template())},
        data={"scope": "PERSONAL", "name": "Refund template"},
    )
    assert uploaded.status_code == 201, uploaded.text
    template = uploaded.json()["template"]
    template_id = template["id"]
    assert template["format"] == "DOCX"
    assert template["scope"] == "PERSONAL"
    assert template["placeholderCount"] >= 2

    listed = await client.get("/api/documents")
    assert listed.status_code == 200
    library = listed.json()
    assert set(library) >= {
        "workspaceTemplates",
        "personalTemplates",
        "workspaceGenerated",
        "personalGenerated",
        "canManageWorkspace",
    }
    assert template_id in [row["id"] for row in library["personalTemplates"]]
    assert library["canManageWorkspace"] is False

    generated = await client.post(
        "/api/documents/test-generate",
        json={
            "templateId": template_id,
            "values": {"customer_name": "Ada", "total": "42.00"},
            "name": "refund-preview",
        },
    )
    assert generated.status_code == 201, generated.text
    document = generated.json()["document"]
    document_id = document["id"]
    assert document["format"] == "DOCX"
    assert document["scope"] == "PERSONAL"

    template_file = await client.get(f"/api/documents/templates/{template_id}/download")
    assert template_file.status_code == 200
    assert template_file.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument"
    )
    assert "refund" in template_file.headers["content-disposition"].lower()
    assert template_file.content[:2] == b"PK"

    generated_file = await client.get(f"/api/documents/generated/{document_id}/download")
    assert generated_file.status_code == 200
    assert generated_file.content[:2] == b"PK"
    assert generated_file.headers["cache-control"] == "private, no-store"


async def test_document_upload_validates_type_and_scope(
    client: httpx.AsyncClient,
) -> None:
    unsupported = await client.post(
        "/api/documents/templates",
        files={"file": ("payload.exe", b"MZ\x90\x00")},
    )
    assert unsupported.status_code == 422
    assert unsupported.json()["error"]["code"] == "DOCUMENT_TYPE_NOT_ALLOWED"

    invalid_scope = await client.post(
        "/api/documents/templates",
        files={"file": ("refund.docx", _docx_template())},
        data={"scope": "EVERYWHERE"},
    )
    assert invalid_scope.status_code == 422
    assert invalid_scope.json()["error"]["code"] == "DOCUMENT_SCOPE_INVALID"


async def test_document_download_reports_missing_and_invalid_kind(
    client: httpx.AsyncClient,
) -> None:
    missing = await client.get(
        "/api/documents/generated/00000000-0000-0000-0000-000000000000/download"
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "DOCUMENT_NOT_FOUND"

    invalid = await client.get("/api/documents/unknown/doc-1/download")
    assert invalid.status_code == 404
    assert invalid.json()["error"]["code"] == "DOCUMENT_KIND_INVALID"


async def test_test_generate_reports_an_unknown_template_and_invalid_body(
    client: httpx.AsyncClient,
) -> None:
    unknown = await client.post(
        "/api/documents/test-generate",
        json={"templateId": "00000000-0000-0000-0000-000000000000", "values": {}},
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "DOCUMENT_TEMPLATE_NOT_FOUND"

    invalid = await client.post("/api/documents/test-generate", json={"values": {}})
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "VALIDATION_ERROR"
    assert invalid.json()["error"]["details"]["fields"] == ["templateId"]


async def test_a_duplicate_manual_start_returns_the_conflict_envelope(
    client: httpx.AsyncClient,
) -> None:
    """Design §8: the HTTP response names the active run and its count."""
    template_id = await _active_template(client, "Duplicate start")
    first = await _start(client, template_id)

    again = await client.post(
        "/api/instances",
        json={"templateId": template_id, "input": {"subject": "Refund"}},
    )

    assert again.status_code == 409
    body = again.json()
    assert body["error"]["code"] == "CONFLICT"
    assert body["error"]["message"]
    assert body["error"]["details"] == {
        "activeInstanceId": first["instance"]["instanceId"],
        "activeCount": 1,
        "instanceStatus": "PAUSED",
        "templateId": template_id,
    }
