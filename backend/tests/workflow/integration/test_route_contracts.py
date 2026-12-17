"""CASE — HTTP contracts that the route suite did not cover yet.

These tests run against the real `server.app` (routers, error handlers and the
real permission dependencies), over the isolated PostgreSQL database, and only
override identity/context through FastAPI's supported dependency overrides.

Covered here:
* POST /api/instances/{id}/intake (status mapping, limits, type filters)
* POST /api/attachments (metadata and upload limits)
* GET  /api/nodes/health
* POST /api/templates/match
* POST /api/templates/{id}/versions
* DELETE /api/documents/templates/{id} (personal and workspace scoping)
"""

from __future__ import annotations

import io
from typing import Any

import docx
import pymupdf
import httpx
import pytest
from fastapi import FastAPI

from src.ai_intent.file_reader import FileReadError
from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.security.deps import get_current_user
from src.security.models import CurrentUser
from src.workflow.config import get_workflow_settings
from src.workflow.context import WorkflowContext, get_workflow_context
from src.workflow.document_repo import DocumentRepo
from src.workflow.document_service import DocumentService
from src.workflow.schemas import WorkflowStep

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def managed(tmp_path, monkeypatch):
    """Keep template files in the temporary folder, never the repository."""
    root = (tmp_path / "managed").resolve()
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: root)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: root)
    return root


@pytest.fixture
def attachments_root(tmp_path, monkeypatch):
    root = (tmp_path / "attachments").resolve()
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.attachments.attachments_root", lambda: root)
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
    application.state.audit_service = auditor
    application.dependency_overrides[get_workflow_context] = lambda: context
    try:
        yield application
    finally:
        application.dependency_overrides.clear()
        application.state.audit_service = previous_audit


@pytest.fixture
async def client(api_app, user):
    api_app.dependency_overrides[get_current_user] = lambda: user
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


def _pdf_with_text() -> bytes:
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), "Maintenance request for Jalan Ampang, level 3.")
    data = document.tobytes()
    document.close()
    return data


def _intake_steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="review-1", name="Review the case", type="review"),
        WorkflowStep(
            id="intake-1",
            name="Upload the letter",
            type="intake",
            config={"acceptedFileTypes": ["pdf"]},
        ),
        WorkflowStep(
            id="send-1",
            name="Send the outcome",
            type="gmail",
            config={"emailRecipient": "ops@example.com"},
        ),
    ]


async def _paused_intake(stack, user: CurrentUser) -> str:
    created = await stack.template_service.create(
        "Intake contract workflow", _intake_steps(), user
    )
    await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    started = await stack.instance_service.start(
        template_id=created["templateId"], case_input={"subject": "Leak"}, user=user
    )
    instance_id = str(started["instance"]["instanceId"])
    await stack.instance_service.respond(
        instance_id, approved=True, comments="Run it.", user=user
    )
    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["currentStep"] == "intake-1"
    # Gate 1 comes first, then review-1, so this pause is the third position.
    assert detail["pendingApproval"]["stepNumber"] == 3
    assert detail["pendingApproval"]["totalSteps"] == len(_intake_steps()) + 2
    return instance_id


# ---------------------------------------------------------------------------
# Node health and matching
# ---------------------------------------------------------------------------


async def test_node_health_reports_the_shared_model(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get("/api/nodes/health")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["reachable"] is True
    assert isinstance(body["model"], str) and body["model"]
    assert response.headers["cache-control"] == "private, no-store"


async def test_template_match_is_a_dry_run_with_a_structured_answer(
    client: httpx.AsyncClient,
) -> None:
    before = await client.get("/api/templates")
    response = await client.post(
        "/api/templates/match", json={"text": "zzz qqq xyzzy unrelated request"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) >= {"matched", "candidatesChecked", "method", "intentLabel"}
    assert body["matched"] is False
    after = await client.get("/api/templates")
    assert len(after.json()["templates"]) == len(before.json()["templates"])

    invalid = await client.post("/api/templates/match", json={"text": ""})
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "VALIDATION_ERROR"


# ---------------------------------------------------------------------------
# Template versions
# ---------------------------------------------------------------------------


async def test_create_version_returns_the_next_version_waiting_for_review(
    client: httpx.AsyncClient,
) -> None:
    created = await client.post(
        "/api/templates",
        json={
            "name": "Versioned workflow",
            "steps": [
                {"id": "review-1", "name": "Review", "type": "review"},
                {
                    "id": "send-1",
                    "name": "Send",
                    "type": "gmail",
                    "config": {"emailRecipient": "ops@example.com"},
                },
            ],
        },
    )
    assert created.status_code == 201, created.text
    template_id = created.json()["template"]["templateId"]
    assert created.json()["template"]["reviewStatus"] == "PENDING"

    # Only an approved template can get a new version.
    refused = await client.post(f"/api/templates/{template_id}/versions", json={})
    assert refused.status_code == 409
    approved_v1 = await client.post(f"/api/templates/{template_id}/approve", json={})
    assert approved_v1.status_code == 200, approved_v1.text

    version = await client.post(f"/api/templates/{template_id}/versions", json={})
    assert version.status_code == 201, version.text
    second = version.json()["template"]
    # A version is its own immutable row, linked by the shared template name.
    assert second["templateId"] != template_id
    assert second["version"] == 2
    assert second["name"] == "Versioned workflow"
    # P3.1 F2: a change to an approved workflow goes through review, so a new
    # version is a draft and never inherits approval or active status.
    assert second["reviewStatus"] == "PENDING"
    assert second["isActive"] is False

    approved = await client.post(
        f"/api/templates/{second['templateId']}/approve",
        json={"comments": "Version two reviewed."},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["template"]["reviewStatus"] == "APPROVED"
    assert approved.json()["template"]["isActive"] is True

    listing = await client.get(f"/api/templates/{template_id}/versions")
    assert listing.status_code == 200
    assert [row["version"] for row in listing.json()["versions"]] == [2, 1]

    unknown = await client.post(
        "/api/templates/00000000-0000-0000-0000-000000000000/versions", json={}
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "NOT_FOUND"


# ---------------------------------------------------------------------------
# Document template deletion and limits
# ---------------------------------------------------------------------------


async def test_template_purpose_round_trip_and_freeze(client: httpx.AsyncClient) -> None:
    """C4.2: purpose reaches the API, follows lifecycle rules, and is versioned."""
    steps = [
        {"id": "review-1", "name": "Review", "type": "review"},
        {
            "id": "send-1",
            "name": "Send",
            "type": "gmail",
            "config": {"emailRecipient": "ops@example.com"},
        },
    ]
    purpose = "Handle staff leave applications and send the decision letter."

    short = await client.post(
        "/api/templates",
        json={"name": "Too short", "purpose": "leave", "steps": steps},
    )
    assert short.status_code == 422
    assert short.json()["error"]["code"] == "VALIDATION_ERROR"

    created = await client.post(
        "/api/templates",
        json={"name": "Purpose workflow", "purpose": purpose, "steps": steps},
    )
    assert created.status_code == 201, created.text
    template = created.json()["template"]
    template_id = template["templateId"]
    assert template["purpose"] == purpose

    detail = await client.get(f"/api/templates/{template_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["template"]["purpose"] == purpose

    # A draft may change its purpose; no endpoint was added for it.
    changed = await client.put(
        f"/api/templates/{template_id}",
        json={"purpose": "Handle staff leave applications for this office."},
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["template"]["purpose"] == (
        "Handle staff leave applications for this office."
    )

    approved = await client.post(f"/api/templates/{template_id}/approve", json={})
    assert approved.status_code == 200, approved.text

    # The approved content is frozen, purpose included.
    refused = await client.put(
        f"/api/templates/{template_id}", json={"purpose": "A different purpose entirely."}
    )
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "CONFLICT"

    version = await client.post(f"/api/templates/{template_id}/versions", json={})
    assert version.status_code == 201, version.text
    second = version.json()["template"]
    assert second["purpose"] == "Handle staff leave applications for this office."
    assert second["reviewStatus"] == "PENDING"


async def test_a_personal_template_can_be_deleted_only_once(
    client: httpx.AsyncClient,
) -> None:
    uploaded = await client.post(
        "/api/documents/templates",
        files={"file": ("refund.docx", _docx_template())},
        data={"scope": "PERSONAL"},
    )
    assert uploaded.status_code == 201, uploaded.text
    template_id = uploaded.json()["template"]["id"]

    deleted = await client.delete(f"/api/documents/templates/{template_id}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"deleted": True, "templateId": template_id}

    again = await client.delete(f"/api/documents/templates/{template_id}")
    assert again.status_code == 404
    assert again.json()["error"]["code"] == "DOCUMENT_TEMPLATE_NOT_FOUND"


async def test_an_html_template_can_be_uploaded_and_previewed(
    client: httpx.AsyncClient,
) -> None:
    uploaded = await client.post(
        "/api/documents/templates",
        files={
            "file": (
                "invoice.html",
                b"<html><body><h1>Invoice {{customer_name}}</h1></body></html>",
                "text/html",
            )
        },
        data={"scope": "PERSONAL"},
    )
    assert uploaded.status_code == 201, uploaded.text
    template = uploaded.json()["template"]
    assert template["format"] == "HTML"
    template_id = template["id"]

    preview = await client.get(f"/api/documents/templates/{template_id}/preview")
    assert preview.status_code == 200, preview.text
    body = preview.json()["preview"]
    assert body["templateId"] == template_id
    assert body["format"] == "HTML"
    assert "Invoice {{customer_name}}" in body["text"]

    deleted = await client.delete(f"/api/documents/templates/{template_id}")
    assert deleted.status_code == 200, deleted.text


async def test_a_workspace_template_requires_an_admin_to_upload_or_delete(
    api_app, user: CurrentUser, approver: CurrentUser
) -> None:
    import server

    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as session:
        # Identity is switched per request because the app has one override map.
        server.app.dependency_overrides[get_current_user] = lambda: user
        forbidden = await session.post(
            "/api/documents/templates",
            files={"file": ("shared.docx", _docx_template())},
            data={"scope": "WORKSPACE"},
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["error"]["code"] == "DOCUMENT_SCOPE_FORBIDDEN"

        server.app.dependency_overrides[get_current_user] = lambda: approver
        uploaded = await session.post(
            "/api/documents/templates",
            files={"file": ("shared.docx", _docx_template())},
            data={"scope": "WORKSPACE"},
        )
        assert uploaded.status_code == 201, uploaded.text
        template_id = uploaded.json()["template"]["id"]

        server.app.dependency_overrides[get_current_user] = lambda: user
        blocked = await session.delete(f"/api/documents/templates/{template_id}")
        assert blocked.status_code == 403
        assert blocked.json()["error"]["code"] == "DOCUMENT_SCOPE_FORBIDDEN"

        server.app.dependency_overrides[get_current_user] = lambda: approver
        deleted = await session.delete(f"/api/documents/templates/{template_id}")
        assert deleted.status_code == 200, deleted.text


async def test_a_document_upload_over_the_limit_is_413(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("src.workflow.document_routes.MAX_TEMPLATE_BYTES", 4)
    response = await client.post(
        "/api/documents/templates",
        files={"file": ("refund.docx", b"12345")},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "DOCUMENT_TOO_LARGE"


# ---------------------------------------------------------------------------
# Intake
# ---------------------------------------------------------------------------


async def test_intake_accepts_a_pdf_and_pauses_at_gate_two(
    client: httpx.AsyncClient, stack, user: CurrentUser
) -> None:
    instance_id = await _paused_intake(stack, user)

    response = await client.post(
        f"/api/instances/{instance_id}/intake",
        files={"file": ("letter.pdf", _pdf_with_text(), "application/pdf")},
    )
    assert response.status_code == 200, response.text
    detail = response.json()
    runs = {run["stepId"]: run for run in detail["stepRuns"]}
    assert runs["intake-1"]["status"] == "COMPLETED"
    assert runs["intake-1"]["result"]["method"].startswith("pdf")
    assert detail["pendingApproval"]["step"]["id"] == "gate_2"
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize(
    "code,status",
    [
        ("PDF_UNREADABLE", 422),
        ("OCR_UNAVAILABLE", 503),
        ("PDF_READER_UNAVAILABLE", 503),
        ("NO_READABLE_TEXT", 503),
        ("PDF_TOO_MANY_PAGES", 413),
        ("FILE_TOO_LARGE", 413),
    ],
)
async def test_intake_forwards_the_reader_status(
    client: httpx.AsyncClient,
    stack,
    user: CurrentUser,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    status: int,
) -> None:
    def fail(**_kwargs: Any) -> dict[str, Any]:
        raise FileReadError(code, "The upload could not be read.", status)

    monkeypatch.setattr("src.workflow.instance_service.read_upload", fail)
    instance_id = await _paused_intake(stack, user)

    response = await client.post(
        f"/api/instances/{instance_id}/intake",
        files={"file": ("letter.pdf", b"%PDF-1.4", "application/pdf")},
    )
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code

    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["currentStep"] == "intake-1"


async def test_intake_rejects_unsupported_and_filtered_types(
    client: httpx.AsyncClient, stack, user: CurrentUser
) -> None:
    unsupported_id = await _paused_intake(stack, user)
    unsupported = await client.post(
        f"/api/instances/{unsupported_id}/intake",
        files={"file": ("payload.exe", b"MZ", "application/octet-stream")},
    )
    assert unsupported.status_code == 422
    assert unsupported.json()["error"]["code"] == "UNSUPPORTED_FILE_TYPE"

    filtered_id = await _paused_intake(stack, user)
    filtered = await client.post(
        f"/api/instances/{filtered_id}/intake",
        files={"file": ("photo.png", b"x", "image/png")},
    )
    assert filtered.status_code == 422
    assert filtered.json()["error"]["code"] == "FILE_TYPE_NOT_ALLOWED"


async def test_an_intake_over_the_route_limit_is_413(
    client: httpx.AsyncClient, stack, user: CurrentUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("src.workflow.routes.MAX_INTAKE_BYTES", 4)
    instance_id = await _paused_intake(stack, user)
    response = await client.post(
        f"/api/instances/{instance_id}/intake",
        files={"file": ("letter.pdf", b"12345", "application/pdf")},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "FILE_TOO_LARGE"


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


async def test_an_attachment_returns_its_display_metadata(
    client: httpx.AsyncClient, attachments_root
) -> None:
    data = _pdf_with_text()
    response = await client.post(
        "/api/attachments", files={"file": ("letter.pdf", data, "application/pdf")}
    )
    assert response.status_code == 201, response.text
    attachment = response.json()["attachment"]
    assert attachment["name"] == "letter.pdf"
    assert attachment["mimeType"] == "application/pdf"
    assert attachment["bytes"] == len(data)
    assert (attachments_root / attachment["id"]).is_file()


async def test_attachment_upload_rejects_bad_type_and_empty_files(
    client: httpx.AsyncClient, attachments_root
) -> None:
    wrong_type = await client.post(
        "/api/attachments", files={"file": ("payload.exe", b"MZ")}
    )
    assert wrong_type.status_code == 422
    assert wrong_type.json()["error"]["code"] == "ATTACHMENT_TYPE_NOT_ALLOWED"

    empty = await client.post(
        "/api/attachments", files={"file": ("empty.pdf", b"", "application/pdf")}
    )
    assert empty.status_code == 422
    assert empty.json()["error"]["code"] == "ATTACHMENT_EMPTY"


async def test_an_attachment_over_the_limit_is_413(
    client: httpx.AsyncClient,
    attachments_root,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.workflow.routes.MAX_ATTACHMENT_BYTES", 4)
    monkeypatch.setattr("src.workflow.attachments.MAX_ATTACHMENT_BYTES", 4)
    response = await client.post(
        "/api/attachments", files={"file": ("letter.pdf", b"12345", "application/pdf")}
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "ATTACHMENT_TOO_LARGE"
