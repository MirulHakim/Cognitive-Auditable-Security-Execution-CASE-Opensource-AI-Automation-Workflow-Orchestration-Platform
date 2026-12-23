"""CASE — Documents library API.

Every route authenticates through the existing session dependency and audits via
the existing port. Actions that are not yet in the read-only Audit catalogue use
the same structured fallback as the attachment upload route.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger
from ..security.deps import get_audit, require_permission
from ..security.models import CurrentUser
from ..security.whitelist import log_pending_mapping
from ..storage.database import Database
from .context import WorkflowContext, get_workflow_context
from .document_engine import MAX_TEMPLATE_BYTES, DocumentError, remove_stored_file
from .errors import WorkflowError

router = APIRouter(prefix="/api/documents", tags=["documents"])
logger = logging.getLogger(__name__)

READ_DOCUMENTS = "template:read"
EDIT_DOCUMENTS = "template:edit"


class TestGenerateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    templateId: str = Field(min_length=1, max_length=64)
    values: dict[str, Any] = Field(default_factory=dict)
    name: str | None = Field(default=None, max_length=200)


def get_document_database(
    request: Request,
    context: WorkflowContext = Depends(get_workflow_context),
) -> Database:
    """Use the app database, or the one the document service was built with."""
    database = getattr(context.document_service, "database", None)
    if database is None:
        database = getattr(request.app.state, "database", None)
    if database is None:
        raise WorkflowError(503, "DATABASE_UNAVAILABLE", "Database is not ready.")
    return database


def _no_store(response: Any) -> Any:
    response.headers["cache-control"] = "private, no-store"
    return response


def _payload(result: dict[str, Any], *, status: int = 200) -> JSONResponse:
    return _no_store(JSONResponse(result, status_code=status))


async def _audit(
    audit: AuditLogger,
    user: CurrentUser,
    action_name: str,
    *,
    target: str,
    details: dict[str, Any],
    outcome: str = "SUCCESS",
    session: Any = None,
    fail_closed: bool = False,
) -> None:
    """Pattern A for a library action, with the catalogue fallback if needed."""
    try:
        action = AuditAction(action_name)
    except ValueError:
        log_pending_mapping(
            action_name,
            actor=user.user_id,
            role=user.audit_role,
            source="WEB_APP",
            target=target,
            workspace_id=str(user.workspace_id),
            correlation_id=target,
            details=details,
        )
        return
    try:
        await audit.log_event(
            workspace_id=str(user.workspace_id),
            actor=user.user_id,
            role=user.audit_role,
            action=action.value,
            target=target,
            source="WEB_APP",
            outcome=outcome,
            details=details,
            execution_id=None,
            session=session,
        )
    except Exception:
        logger.warning("document audit write failed action=%s", action_name)
        if fail_closed:
            # The caller's transaction is rolled back and the failure is raised.
            raise
        # Read-only actions stay available; an audit outage is only reported.


@router.get("")
async def list_documents(
    user: CurrentUser = Depends(require_permission(READ_DOCUMENTS)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    return _payload(await context.document_service.list(user))


@router.post("/templates", status_code=201)
async def upload_template(
    user: CurrentUser = Depends(require_permission(EDIT_DOCUMENTS)),
    audit: AuditLogger = Depends(get_audit),
    context: WorkflowContext = Depends(get_workflow_context),
    file: UploadFile = File(...),
    scope: str = Form("PERSONAL"),
    name: str | None = Form(None),
    description: str | None = Form(None),
    db: Database = Depends(get_document_database),
):
    data = await file.read(MAX_TEMPLATE_BYTES + 1)
    if len(data) > MAX_TEMPLATE_BYTES:
        raise WorkflowError(413, "DOCUMENT_TOO_LARGE", "Templates must be 15 MB or smaller.")
    filename = file.filename or "template"
    safe_details = {"scope": (scope or "PERSONAL").upper(), "size_bytes": len(data)}
    storage_path = ""
    try:
        async with db.transaction() as tx:
            template = await context.document_service.upload_template(
                user,
                filename=filename,
                data=data,
                scope=scope,
                name=name,
                description=description,
                session=tx,
            )
            storage_path = str(template.get("storagePath") or "")
            details = {
                "template_id": template["id"],
                "scope": template["scope"],
                "format": template["format"],
                "size_bytes": template["sizeBytes"],
                "placeholder_count": template["placeholderCount"],
            }
            await _audit(
                audit,
                user,
                "DOCUMENT_TEMPLATE_UPLOADED",
                target=f"document_template:{template['id']}",
                details=details,
                session=tx,
                fail_closed=True,
            )
    except DocumentError as exc:
        remove_stored_file(storage_path)
        await _audit(
            audit,
            user,
            "DOCUMENT_TEMPLATE_UPLOADED",
            target="document_template:pending",
            details={**safe_details, "error_code": exc.code},
            outcome="FAILURE",
        )
        raise WorkflowError(exc.status_code, exc.code, exc.message) from None
    except Exception:
        remove_stored_file(storage_path)
        raise
    return _payload({"template": template}, status=201)


@router.delete("/templates/{template_id}")
async def delete_template(
    template_id: str,
    user: CurrentUser = Depends(require_permission(EDIT_DOCUMENTS)),
    audit: AuditLogger = Depends(get_audit),
    context: WorkflowContext = Depends(get_workflow_context),
    db: Database = Depends(get_document_database),
):
    try:
        async with db.transaction() as tx:
            template = await context.document_service.delete_template(
                template_id, user, session=tx, remove_file=False
            )
            storage_path = str(template.get("storagePath") or "")
            await _audit(
                audit,
                user,
                "DOCUMENT_TEMPLATE_DELETED",
                target=f"document_template:{template_id}",
                details={
                    "template_id": template_id,
                    "scope": template.get("scope"),
                    "format": template.get("format"),
                    "size_bytes": template.get("sizeBytes", 0),
                },
                session=tx,
                fail_closed=True,
            )
    except DocumentError as exc:
        raise WorkflowError(exc.status_code, exc.code, exc.message) from None
    remove_stored_file(storage_path)
    return _payload({"deleted": True, "templateId": template_id})


@router.post("/test-generate")
async def test_generate(
    body: TestGenerateBody,
    user: CurrentUser = Depends(require_permission(EDIT_DOCUMENTS)),
    audit: AuditLogger = Depends(get_audit),
    context: WorkflowContext = Depends(get_workflow_context),
    db: Database = Depends(get_document_database),
):
    storage_path = ""
    try:
        async with db.transaction() as tx:
            document = await context.document_service.test_generate(
                user,
                template_id=body.templateId,
                values=body.values,
                name=body.name,
                session=tx,
            )
            storage_path = str(document.get("storagePath") or "")
            await _audit(
                audit,
                user,
                "DOCUMENT_GENERATED",
                target=f"generated_document:{document['id']}",
                details={
                    "document_id": document["id"],
                    "template_id": body.templateId,
                    "scope": document["scope"],
                    "format": document["format"],
                    "size_bytes": document["sizeBytes"],
                    "placeholder_count": document["placeholderCount"],
                },
                session=tx,
                fail_closed=True,
            )
    except DocumentError as exc:
        remove_stored_file(storage_path)
        await _audit(
            audit,
            user,
            "DOCUMENT_GENERATION_FAILED",
            target=f"document_template:{body.templateId}",
            details={"template_id": body.templateId, "error_code": exc.code},
            outcome="FAILURE",
        )
        raise WorkflowError(exc.status_code, exc.code, exc.message) from None
    except Exception:
        remove_stored_file(storage_path)
        raise
    return _payload({"document": document}, status=201)


@router.get("/templates/{template_id}/preview")
async def preview_template_document(
    template_id: str,
    user: CurrentUser = Depends(require_permission(READ_DOCUMENTS)),
    audit: AuditLogger = Depends(get_audit),
    context: WorkflowContext = Depends(get_workflow_context),
):
    try:
        preview = await context.document_service.preview_template(template_id, user)
    except DocumentError as exc:
        raise WorkflowError(exc.status_code, exc.code, exc.message) from None
    await _audit(
        audit,
        user,
        "DOCUMENT_PREVIEWED",
        target=f"document_template:{template_id}",
        details={
            # A template preview has no generated document id; the target
            # distinguishes document templates from generated documents.
            "document_id": template_id,
            "template_id": template_id,
            "scope": preview.get("scope"),
            "format": preview.get("format"),
            "size_bytes": preview.get("sizeBytes", 0),
        },
    )
    return _payload({"preview": preview})


@router.get("/generated/{document_id}/preview")
async def preview_generated_document(
    document_id: str,
    user: CurrentUser = Depends(require_permission(READ_DOCUMENTS)),
    audit: AuditLogger = Depends(get_audit),
    context: WorkflowContext = Depends(get_workflow_context),
):
    try:
        preview = await context.document_service.preview_generated(document_id, user)
    except DocumentError as exc:
        raise WorkflowError(exc.status_code, exc.code, exc.message) from None
    # Never log name or text: both can hold request content.
    await _audit(
        audit,
        user,
        "DOCUMENT_PREVIEWED",
        target=f"generated_document:{document_id}",
        details={
            "document_id": document_id,
            "template_id": preview.get("templateId"),
            "scope": preview.get("scope"),
            "format": preview.get("format"),
            "size_bytes": preview.get("sizeBytes", 0),
        },
    )
    return _payload({"preview": preview})


@router.delete("/generated/{document_id}")
async def delete_generated_document(
    document_id: str,
    user: CurrentUser = Depends(require_permission(EDIT_DOCUMENTS)),
    audit: AuditLogger = Depends(get_audit),
    context: WorkflowContext = Depends(get_workflow_context),
    db: Database = Depends(get_document_database),
):
    try:
        async with db.transaction() as tx:
            document = await context.document_service.delete_generated(
                document_id, user, session=tx, remove_file=False
            )
            storage_path = str(document.get("storagePath") or "")
            await _audit(
                audit,
                user,
                "DOCUMENT_DELETED",
                target=f"generated_document:{document_id}",
                details={
                    "document_id": document_id,
                    "template_id": document.get("templateId"),
                    "scope": document.get("scope"),
                    "format": document.get("format"),
                    "size_bytes": document.get("sizeBytes", 0),
                },
                session=tx,
                fail_closed=True,
            )
    except DocumentError as exc:
        raise WorkflowError(exc.status_code, exc.code, exc.message) from None
    remove_stored_file(storage_path)
    return _payload({"deleted": True, "documentId": document_id})


@router.get("/{kind}/{document_id}/download")
async def download_document(
    kind: str,
    document_id: str,
    user: CurrentUser = Depends(require_permission(READ_DOCUMENTS)),
    audit: AuditLogger = Depends(get_audit),
    context: WorkflowContext = Depends(get_workflow_context),
):
    if kind not in {"templates", "generated"}:
        raise WorkflowError(404, "DOCUMENT_KIND_INVALID", "That document kind is not available.")
    try:
        if kind == "templates":
            row = await context.document_service.get_template_row(document_id, user)
            path, name, mime = context.document_service.template_download(
                document_id, user, row
            )
            details = {
                "template_id": document_id,
                "scope": row.get("scope"),
                "format": row.get("format"),
                "size_bytes": int(row.get("size_bytes") or 0),
            }
            target = f"document_template:{document_id}"
        else:
            row = await context.document_service.get_generated_row(document_id, user)
            path, name, mime = context.document_service.generated_download(row, user)
            details = {
                "document_id": document_id,
                "template_id": str(row["template_id"]) if row.get("template_id") else None,
                "scope": row.get("scope"),
                "format": row.get("format"),
                "size_bytes": int(row.get("size_bytes") or 0),
            }
            target = f"generated_document:{document_id}"
    except DocumentError as exc:
        raise WorkflowError(exc.status_code, exc.code, exc.message) from None

    await _audit(
        audit,
        user,
        "DOCUMENT_DOWNLOADED",
        target=target,
        details=details,
    )
    return FileResponse(
        path=str(path),
        filename=name,
        media_type=mime,
        headers={"cache-control": "private, no-store"},
    )


__all__ = ["router"]
