"""Delete and preview actions for generated documents."""

from __future__ import annotations

import io
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import docx
import pytest
from openpyxl import Workbook
from reportlab.pdfgen import canvas

from src.audit.catalogue import REQUIRED_DETAILS, AuditAction, find_forbidden_keys
from src.security.models import CurrentUser, Role
from src.workflow.config import get_workflow_settings
from src.workflow.document_engine import (
    DocumentError,
    preview_document,
    resolve_stored_path,
    store_file,
)
from src.workflow.document_repo import generated_to_json
from src.workflow.document_routes import (
    delete_generated_document,
    preview_generated_document,
    preview_template_document,
)
from src.workflow.document_service import DocumentService
from tests.workflow.test_document_engine import managed  # noqa: F401  (fixture)

WS = str(get_workflow_settings().workspace_id)


def _user(operator_id: str = "op-1") -> CurrentUser:
    return CurrentUser(
        user_id=operator_id,
        role=Role.OPERATOR,
        workspace_id=WS,
        email=f"{operator_id}@example.com",
        display_name=operator_id,
    )


class _Repo:
    """Only the lookups these actions use."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.templates: dict[str, dict[str, Any]] = {}

    async def generated_row(self, document_id: str) -> dict[str, Any] | None:
        return self.rows.get(document_id)

    async def template_row(self, template_id: str) -> dict[str, Any] | None:
        return self.templates.get(template_id)

    async def delete_generated(self, document_id: str) -> dict[str, Any] | None:
        row = self.rows.pop(document_id, None)
        return generated_to_json(row) if row else None


class _NoLlm:
    model_name = "unused"


class _Db:
    """A null transaction for route tests with an in-memory repository."""

    @asynccontextmanager
    async def transaction(self):
        yield None


def _seed(
    repo: _Repo,
    *,
    document_id: str = "doc-1",
    fmt: str = "DOCX",
    data: bytes = b"PK\x03\x04",
    operator_id: str = "op-1",
    scope: str = "PERSONAL",
    name: str = "Invoice_ACME.docx",
) -> str:
    storage = store_file(kind="generated", workspace_id=WS, fmt=fmt, data=data)
    repo.rows[document_id] = {
        "document_id": document_id,
        "workspace_id": WS,
        "scope": scope,
        "operator_id": operator_id,
        "template_id": None,
        "workflow_instance_id": None,
        "name": name,
        "format": fmt,
        "mime_type": "application/octet-stream",
        "storage_path": storage,
        "size_bytes": len(data),
        "created_at": datetime.now(timezone.utc),
    }
    return storage


@pytest.mark.anyio
async def test_delete_removes_the_row_and_the_stored_file(managed: Path) -> None:
    repo = _Repo()
    storage = _seed(repo)
    service = DocumentService(repo, _NoLlm())  # type: ignore[arg-type]

    deleted = await service.delete_generated("doc-1", _user())

    assert deleted["id"] == "doc-1"
    assert "doc-1" not in repo.rows
    with pytest.raises(DocumentError) as error:
        resolve_stored_path(storage)
    assert error.value.code == "DOCUMENT_NOT_FOUND"


@pytest.mark.anyio
async def test_delete_refuses_another_operators_personal_document(managed: Path) -> None:
    repo = _Repo()
    _seed(repo, operator_id="someone-else")
    service = DocumentService(repo, _NoLlm())  # type: ignore[arg-type]

    with pytest.raises(DocumentError) as error:
        await service.delete_generated("doc-1", _user("op-1"))

    assert error.value.code == "DOCUMENT_NOT_FOUND"
    assert error.value.status_code == 404
    assert "doc-1" in repo.rows


@pytest.mark.anyio
async def test_delete_allows_a_workspace_document(managed: Path) -> None:
    repo = _Repo()
    _seed(repo, operator_id="someone-else", scope="WORKSPACE")
    service = DocumentService(repo, _NoLlm())  # type: ignore[arg-type]

    deleted = await service.delete_generated("doc-1", _user("op-1"))

    assert deleted["scope"] == "WORKSPACE"
    assert "doc-1" not in repo.rows


@pytest.mark.anyio
async def test_preview_returns_the_text_of_a_generated_document(managed: Path) -> None:
    repo = _Repo()
    document = docx.Document()
    document.add_paragraph("Complaint from A. Rahman")
    document.add_paragraph("Blocked drain at Jalan Ampang.")
    buffer = io.BytesIO()
    document.save(buffer)
    _seed(repo, data=buffer.getvalue(), name="Complaint_A_Rahman.docx")
    service = DocumentService(repo, _NoLlm())  # type: ignore[arg-type]

    preview = await service.preview_generated("doc-1", _user())

    assert preview["documentId"] == "doc-1"
    assert preview["format"] == "DOCX"
    assert "Complaint from A. Rahman" in preview["text"]
    assert "Blocked drain" in preview["text"]


def test_preview_reads_all_four_formats() -> None:
    document = docx.Document()
    document.add_paragraph("Word body")
    buffer = io.BytesIO()
    document.save(buffer)
    assert "Word body" in preview_document("DOCX", buffer.getvalue())["text"]

    workbook = Workbook()
    sheet = workbook.active
    sheet["A1"] = "Complainant"
    sheet["A2"] = "A. Rahman"
    excel = io.BytesIO()
    workbook.save(excel)
    sheet_text = preview_document("XLSX", excel.getvalue())["text"]
    assert "Complainant" in sheet_text and "A. Rahman" in sheet_text

    pdf_buffer = io.BytesIO()
    pdf = canvas.Canvas(pdf_buffer)
    pdf.drawString(72, 720, "Invoice ACME")
    pdf.save()
    assert "Invoice ACME" in preview_document("PDF", pdf_buffer.getvalue())["text"]

    payload = json.dumps({"customer": "ACME"}).encode()
    json_text = preview_document("JSON", payload)["text"]
    assert json.loads(json_text) == {"customer": "ACME"}


def test_preview_marks_a_long_text_as_truncated() -> None:
    payload = json.dumps({"content": "x" * 500}).encode()

    preview = preview_document("JSON", payload, max_chars=50)

    assert preview["truncated"] is True
    assert len(preview["text"]) == 50


def test_preview_rejects_unknown_or_empty_content() -> None:
    with pytest.raises(DocumentError):
        preview_document("EXE", b"data")
    with pytest.raises(DocumentError) as error:
        preview_document("DOCX", b"")
    assert error.value.code == "DOCUMENT_EMPTY"


class _Audit:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def log_event(self, **kwargs: Any) -> None:
        self.events.append(kwargs)


def _context(service: DocumentService) -> Any:
    return SimpleNamespace(document_service=service)


def _assert_catalogue_event(audit: _Audit, action: AuditAction) -> dict[str, Any]:
    assert len(audit.events) == 1
    event = audit.events[0]
    assert event["action"] == action.value
    assert event["outcome"] == "SUCCESS"
    details = event["details"]
    REQUIRED_DETAILS[action].model_validate(details)
    assert find_forbidden_keys(details) == []
    assert "name" not in details and "text" not in details
    return details


@pytest.mark.anyio
async def test_delete_route_writes_a_catalogue_audit_row(
    managed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fallback_must_not_run(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("DOCUMENT_DELETED fell back to mapping-pending logging")

    monkeypatch.setattr(
        "src.workflow.document_routes.log_pending_mapping", _fallback_must_not_run
    )
    repo = _Repo()
    _seed(repo, data=b"PK\x03\x04delete")
    service = DocumentService(repo, _NoLlm())  # type: ignore[arg-type]
    audit = _Audit()

    await delete_generated_document("doc-1", _user(), audit, _context(service), _Db())

    details = _assert_catalogue_event(audit, AuditAction.DOCUMENT_DELETED)
    assert details == {
        "document_id": "doc-1",
        "template_id": None,
        "scope": "PERSONAL",
        "format": "DOCX",
        "size_bytes": len(b"PK\x03\x04delete"),
    }
    assert audit.events[0]["target"] == "generated_document:doc-1"


@pytest.mark.anyio
async def test_preview_route_writes_a_catalogue_audit_row_without_text(
    managed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fallback_must_not_run(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("DOCUMENT_PREVIEWED fell back to mapping-pending logging")

    monkeypatch.setattr(
        "src.workflow.document_routes.log_pending_mapping", _fallback_must_not_run
    )
    repo = _Repo()
    document = docx.Document()
    document.add_paragraph("Complaint from A. Rahman")
    buffer = io.BytesIO()
    document.save(buffer)
    data = buffer.getvalue()
    _seed(repo, data=data, name="Complaint_A_Rahman.docx")
    repo.rows["doc-1"]["template_id"] = "tpl-9"
    service = DocumentService(repo, _NoLlm())  # type: ignore[arg-type]
    audit = _Audit()

    await preview_generated_document("doc-1", _user(), audit, _context(service))

    details = _assert_catalogue_event(audit, AuditAction.DOCUMENT_PREVIEWED)
    assert details == {
        "document_id": "doc-1",
        "template_id": "tpl-9",
        "scope": "PERSONAL",
        "format": "DOCX",
        "size_bytes": len(data),
    }
    assert audit.events[0]["target"] == "generated_document:doc-1"
    assert "A. Rahman" not in json.dumps(details)
    assert "Complaint_A_Rahman.docx" not in json.dumps(details)


@pytest.mark.anyio
async def test_template_preview_route_writes_a_catalogue_audit_row(
    managed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fallback_must_not_run(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("DOCUMENT_PREVIEWED fell back to mapping-pending logging")

    monkeypatch.setattr(
        "src.workflow.document_routes.log_pending_mapping", _fallback_must_not_run
    )
    repo = _Repo()
    document = docx.Document()
    document.add_paragraph("Letter for A. Rahman")
    buffer = io.BytesIO()
    document.save(buffer)
    data = buffer.getvalue()
    storage = store_file(kind="templates", workspace_id=WS, fmt="DOCX", data=data)
    repo.templates["tpl-1"] = {
        "template_id": "tpl-1",
        "workspace_id": WS,
        "scope": "PERSONAL",
        "operator_id": "op-1",
        "name": "Letter_A_Rahman.docx",
        "format": "DOCX",
        "storage_path": storage,
        "size_bytes": len(data),
    }
    service = DocumentService(repo, _NoLlm())  # type: ignore[arg-type]
    audit = _Audit()

    await preview_template_document("tpl-1", _user(), audit, _context(service))

    details = _assert_catalogue_event(audit, AuditAction.DOCUMENT_PREVIEWED)
    assert details == {
        "document_id": "tpl-1",
        "template_id": "tpl-1",
        "scope": "PERSONAL",
        "format": "DOCX",
        "size_bytes": len(data),
    }
    assert audit.events[0]["target"] == "document_template:tpl-1"
    assert "A. Rahman" not in json.dumps(details)
    assert "Letter_A_Rahman.docx" not in json.dumps(details)
