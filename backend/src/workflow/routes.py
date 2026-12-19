"""CASE — Workflow HTTP API (templates, runs, node catalogue)."""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

# `request.form()` returns Starlette's part type; FastAPI's `UploadFile` is a
# subclass used by the `File(...)` parameter, so the check needs this one.
from starlette.datastructures import UploadFile as UploadPart

from ..ai_intent.file_reader import MAX_UPLOAD_BYTES
from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger
from ..security.deps import get_audit, require_permission
from ..security.models import CurrentUser
from .attachments import (
    MAX_ATTACHMENT_BYTES,
    AttachmentError,
    remove_attachment,
    save_attachment,
)
from .context import WorkflowContext, get_workflow_context
from .errors import WorkflowError, conflict
from .schemas import (
    CATEGORY_LABELS,
    NODE_CATALOGUE,
    CreateTemplateRequest,
    GenerateTemplateRequest,
    RespondRequest,
    StartInstanceRequest,
    UpdateTemplateRequest,
    UpdateWorkingCopyRequest,
)

router = APIRouter(prefix="/api", tags=["workflow"])

logger = logging.getLogger(__name__)

READ_TEMPLATES = "template:read"
WRITE_TEMPLATES = "template:create"
GENERATE_TEMPLATES = "template:generate"
EDIT_TEMPLATES = "template:edit"
DELETE_TEMPLATES = "template:delete"
APPROVE_TEMPLATES = "template:approve"
READ_RUNS = "workflow:read"
START_RUNS = "workflow:start"
RESPOND_RUNS = "workflow:respond"
CANCEL_RUNS = "workflow:cancel"

# A run's File Intake step reads one document, so the only size bound is the
# per-file one, taken from the reader so both limits cannot drift apart.
MAX_INTAKE_BYTES = MAX_UPLOAD_BYTES


class CommentsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    comments: str | None = Field(default=None, max_length=2000)


class GenerateVersionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=200)


class MatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=8000)


class ResolveDeliveryBody(BaseModel):
    """A person resolves an uncertain or failed delivery; nothing is sent."""

    model_config = ConfigDict(extra="forbid")

    resolution: Literal["DELIVERED", "FAILED"]


def _no_store(response: Any) -> Any:
    response.headers["cache-control"] = "private, no-store"
    return response


def _payload(result: dict[str, Any], *, status: int = 200) -> JSONResponse:
    return _no_store(JSONResponse(result, status_code=status))


# ---------------------------------------------------------------------------
# Node catalogue
# ---------------------------------------------------------------------------


@router.get("/nodes")
async def list_nodes(
    _user: CurrentUser = Depends(require_permission(READ_TEMPLATES)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    return _no_store(
        JSONResponse(
            {
                "nodes": [
                    {
                        "type": node.type,
                        "category": node.category,
                        "title": node.title,
                        "description": node.description,
                        "badge": node.badge,
                        "isTerminal": node.is_terminal,
                        "acceptsInput": node.accepts_input,
                        "defaults": node.defaults,
                        "fields": [field.model_dump(exclude_none=True) for field in node.fields],
                    }
                    for node in NODE_CATALOGUE
                ],
                "categories": [{"id": key, "label": label} for key, label in CATEGORY_LABELS.items()],
                "limits": {
                    "maxSteps": context.settings.max_steps,
                    "supportedRoles": list(context.settings.supported_roles),
                    "supportedChannels": list(context.settings.supported_channels),
                },
                # Optional flags. `selectionConditions` means the matching layer
                # ENFORCES selection conditions. It reports the runtime setting,
                # so the dashboard hides its warning exactly when enforcement is
                # on. The configuration itself is reported separately.
                "capabilities": {
                    "selectionConditions": context.settings.selection_conditions_enabled,
                    "selectionConditionsConfigured": context.settings.selection_conditions_enabled,
                    # Execution branching is implemented in the engine, so the
                    # editor may offer it.
                    "branchConditions": True,
                },
            }
        )
    )


@router.get("/nodes/health")
async def node_health(
    _user: CurrentUser = Depends(require_permission(READ_TEMPLATES)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    health = await context.llm.health()
    return _no_store(JSONResponse({"model": context.llm.model_name, **health}))


@router.post("/attachments", status_code=201)
async def upload_attachment(
    _user: CurrentUser = Depends(require_permission(EDIT_TEMPLATES)),
    audit: AuditLogger = Depends(get_audit),
    file: UploadFile = File(...),
):
    """Store a document that a terminal Gmail/Telegram node will send."""
    data = await file.read(MAX_ATTACHMENT_BYTES + 1)
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise WorkflowError(
            413, "ATTACHMENT_TOO_LARGE", "Each attachment must be 10 MB or smaller."
        )
    try:
        attachment = save_attachment(filename=file.filename or "document", data=data)
    except AttachmentError as exc:
        raise WorkflowError(exc.status_code, exc.code, exc.message) from None
    details = {
        "attachment_id": attachment["id"],
        "mime_type": attachment["mimeType"],
        "size_bytes": attachment["bytes"],
    }
    try:
        await audit.log_event(
            workspace_id=str(_user.workspace_id),
            actor=_user.user_id,
            role=_user.audit_role,
            action=AuditAction.ATTACHMENT_UPLOADED.value,
            target=f"attachment:{attachment['id']}",
            source="WEB_APP",
            outcome="SUCCESS",
            details=details,
            execution_id=None,
        )
    except Exception:
        # Fail closed: without its audit row the upload is not kept, so no
        # orphaned file can be sent later through a node config.
        remove_attachment(attachment["id"])
        logger.warning("attachment audit write failed")
        raise
    return _payload({"attachment": attachment}, status=201)


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------


@router.get("/templates")
async def list_templates(
    origin: str | None = None,
    status: str | None = None,
    is_active: str | None = None,
    archived: str | None = None,
    _user: CurrentUser = Depends(require_permission(READ_TEMPLATES)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    filters = {
        key: value
        for key, value in {
            "origin": origin,
            "status": status,
            "is_active": is_active,
            "archived": archived,
        }.items()
        if value
    }
    return _payload({"templates": await context.template_service.list(filters)})


@router.post("/templates", status_code=201)
async def create_template(
    body: CreateTemplateRequest,
    user: CurrentUser = Depends(require_permission(WRITE_TEMPLATES)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    template = await context.template_service.create(
        body.name, body.steps, user, purpose=body.purpose
    )
    return _payload({"template": template}, status=201)


@router.post("/templates/generate")
async def generate_template(
    body: GenerateTemplateRequest,
    user: CurrentUser = Depends(require_permission(GENERATE_TEMPLATES)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    result = await context.template_service.generate(
        body.prompt, user, execution_id=body.executionId
    )
    return _payload(result)


@router.post("/templates/match")
async def match_template(
    body: MatchBody,
    _user: CurrentUser = Depends(require_permission(READ_TEMPLATES)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    # A dry run: no AI audit event, because it has no execution id to belong to.
    return _payload(await context.template_service.preview(body.text))


@router.get("/templates/{template_id}")
async def get_template(
    template_id: str,
    _user: CurrentUser = Depends(require_permission(READ_TEMPLATES)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    return _payload({"template": await context.template_service.get(template_id)})


@router.get("/templates/{template_id}/versions")
async def list_versions(
    template_id: str,
    _user: CurrentUser = Depends(require_permission(READ_TEMPLATES)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    return _payload({"versions": await context.template_service.versions(template_id)})


@router.post("/templates/{template_id}/versions", status_code=201)
async def create_version(
    template_id: str,
    body: GenerateVersionBody,
    user: CurrentUser = Depends(require_permission(EDIT_TEMPLATES)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    template = await context.template_service.create_version(template_id, user, name=body.name)
    return _payload({"template": template}, status=201)


@router.put("/templates/{template_id}")
async def update_template(
    template_id: str,
    body: UpdateTemplateRequest,
    user: CurrentUser = Depends(require_permission(EDIT_TEMPLATES)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    template = await context.template_service.update(template_id, body, user)
    return _payload({"template": template})


@router.post("/templates/{template_id}/approve")
async def approve_template(
    template_id: str,
    body: CommentsBody,
    user: CurrentUser = Depends(require_permission(APPROVE_TEMPLATES)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    template = await context.template_service.approve(template_id, user, body.comments)
    return _payload({"template": template})


@router.post("/templates/{template_id}/reject")
async def reject_template(
    template_id: str,
    body: CommentsBody,
    user: CurrentUser = Depends(require_permission(APPROVE_TEMPLATES)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    template = await context.template_service.reject(template_id, user, body.comments or "")
    return _payload({"template": template})


@router.post("/templates/{template_id}/activate")
async def activate_template(
    template_id: str,
    user: CurrentUser = Depends(require_permission(APPROVE_TEMPLATES)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    template = await context.template_service.activate(template_id, user)
    return _payload({"template": template})


@router.post("/templates/{template_id}/archive")
async def archive_template(
    template_id: str,
    user: CurrentUser = Depends(require_permission("template:deactivate")),
    context: WorkflowContext = Depends(get_workflow_context),
):
    """Archive one workflow. Its versions, runs and audit trail stay."""
    template = await context.template_service.archive(template_id, user)
    return _payload({"template": template})


@router.delete("/templates/{template_id}")
async def deactivate_template(
    template_id: str,
    user: CurrentUser = Depends(require_permission("template:deactivate")),
    context: WorkflowContext = Depends(get_workflow_context),
):
    template = await context.template_service.deactivate(template_id, user)
    return _payload({"template": template})


@router.delete("/templates/{template_id}/permanent")
async def permanently_delete_template(
    template_id: str,
    user: CurrentUser = Depends(require_permission(DELETE_TEMPLATES)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    """Physically remove one workflow lineage. Runs and Audit stay."""
    result = await context.template_service.permanent_delete(template_id, user)
    return _payload(result)


# ---------------------------------------------------------------------------
# Instances
# ---------------------------------------------------------------------------


@router.get("/instances")
async def list_instances(
    status: str | None = None,
    template_id: str | None = None,
    _user: CurrentUser = Depends(require_permission(READ_RUNS)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    filters = {key: value for key, value in {"status": status, "template_id": template_id}.items() if value}
    return _payload({"instances": await context.instance_service.list(filters)})


@router.post("/instances", status_code=201)
async def start_instance(
    body: StartInstanceRequest,
    user: CurrentUser = Depends(require_permission(START_RUNS)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    detail = await context.instance_service.start(
        template_id=body.templateId,
        case_input=body.input,
        user=user,
        run_once=body.runOnce,
        instance_id=body.executionId,
    )
    return _payload(detail, status=201)


@router.get("/instances/{instance_id}")
async def get_instance(
    instance_id: str,
    user: CurrentUser = Depends(require_permission(READ_RUNS)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    # The caller is passed so a Gate 2 preview can say whether the resolved
    # destination is on their whitelist before they decide.
    return _payload(await context.instance_service.detail(instance_id, user=user))


@router.get("/instances/{instance_id}/deliveries")
async def list_deliveries(
    instance_id: str,
    _user: CurrentUser = Depends(require_permission(READ_RUNS)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    """Every intended delivery for this run, with its recorded outcome."""
    outbox = context.delivery_outbox
    if outbox is None:
        raise WorkflowError(
            503,
            "WORKFLOW_UNAVAILABLE",
            "Durable delivery is not available in this process.",
        )
    await context.instance_service.detail(instance_id)
    return _payload({"deliveries": await outbox.list_for_instance(instance_id)})


@router.post("/instances/{instance_id}/deliveries/{delivery_id}/resolve")
async def resolve_delivery(
    instance_id: str,
    delivery_id: str,
    body: ResolveDeliveryBody,
    _user: CurrentUser = Depends(require_permission(RESPOND_RUNS)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    """Record an operator's confirmation of an UNCERTAIN/FAILED delivery.

    This never sends: it records what the operator verified at the provider.
    Only a delivery whose outcome is genuinely unknown (UNCERTAIN) or definite
    (FAILED) can be resolved, and only once.
    """
    outbox = context.delivery_outbox
    if outbox is None:
        raise WorkflowError(
            503,
            "WORKFLOW_UNAVAILABLE",
            "Durable delivery is not available in this process.",
        )
    await context.instance_service.detail(instance_id)
    record = await outbox.resolve(instance_id, delivery_id, body.resolution)
    if record is None:
        raise conflict(
            "Only an uncertain or failed delivery can be resolved, and only once.",
            {"deliveryId": delivery_id},
        )
    return _payload({"delivery": record})


@router.post("/instances/{instance_id}/respond")
async def respond_instance(
    instance_id: str,
    body: RespondRequest,
    user: CurrentUser = Depends(require_permission(RESPOND_RUNS)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    detail = await context.instance_service.respond(
        instance_id,
        approved=body.approved,
        comments=body.comments,
        deliveries=body.deliveries,
        user=user,
    )
    return _payload(detail)


@router.put("/instances/{instance_id}/steps")
async def edit_instance_steps(
    instance_id: str,
    body: UpdateWorkingCopyRequest,
    user: CurrentUser = Depends(require_permission(RESPOND_RUNS)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    """Edit this run's steps while it waits at Gate 1. The template is not changed."""
    detail = await context.instance_service.edit_working_copy(
        instance_id, steps=body.steps, user=user
    )
    return _payload(detail)


@router.post("/instances/{instance_id}/intake")
async def submit_intake(
    instance_id: str,
    request: Request,
    user: CurrentUser = Depends(require_permission(RESPOND_RUNS)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    """Read the one file a paused intake step is waiting for.

    The multipart body is read here, not by a `File(...)` parameter, so a
    missing field, a repeated field or the retired `files` array each get a
    clear message instead of a generic "Some fields are not valid".
    """
    form = await request.form()
    selected = form.getlist("file")
    if form.getlist("files"):
        raise WorkflowError(
            422,
            "INTAKE_MULTIPLE_FILES",
            "Upload one file in the 'file' field. The 'files' field is no "
            "longer accepted.",
        )
    if not selected:
        raise WorkflowError(
            422, "INTAKE_NO_FILE", "Choose one file to upload."
        )
    if len(selected) > 1:
        raise WorkflowError(
            422,
            "INTAKE_MULTIPLE_FILES",
            "Upload one file per intake. Choose a single document, then upload "
            "again.",
        )

    item = selected[0]
    # `file` must be a file part. A text field with that name, or a part with
    # no file name, is not an upload and must not become a 500.
    if not isinstance(item, UploadPart) or not item.filename:
        raise WorkflowError(422, "INTAKE_NO_FILE", "Choose one file to upload.")
    data = await item.read(MAX_INTAKE_BYTES + 1)
    if len(data) > MAX_INTAKE_BYTES:
        raise WorkflowError(
            413, "FILE_TOO_LARGE", "The file must be 15 MB or smaller."
        )

    detail = await context.instance_service.submit_intake(
        instance_id,
        file_name=item.filename,
        mime_type=item.content_type or "application/octet-stream",
        data=data,
        user=user,
    )
    return _payload(detail)


@router.post("/instances/{instance_id}/cancel")
async def cancel_instance(
    instance_id: str,
    user: CurrentUser = Depends(require_permission(CANCEL_RUNS)),
    context: WorkflowContext = Depends(get_workflow_context),
):
    return _payload(await context.instance_service.cancel(instance_id, user))


@router.get("/instances/{instance_id}/documents/{step_id}")
async def download_document(
    instance_id: str,
    step_id: str,
    user: CurrentUser = Depends(require_permission(READ_RUNS)),
    audit: AuditLogger = Depends(get_audit),
    context: WorkflowContext = Depends(get_workflow_context),
):
    """Open or save one document a run produced.

    This is the run view's Open and Download action, so it is a read of the
    file: one `DOCUMENT_DOWNLOADED` row, with the same safe metadata the
    library uses. The file name can hold the request subject, so only the id,
    scope, format and size are recorded.
    """
    path, file_name, media_type = await context.instance_service.document(instance_id, step_id)
    detail = await context.instance_service.detail(instance_id)
    result = next(
        (
            run.get("result") or {}
            for run in detail.get("stepRuns") or []
            if run.get("stepId") == step_id
        ),
        {},
    )
    document_id = str(result.get("documentId") or f"{instance_id}:{step_id}")
    await audit.log_event(
        workspace_id=str(user.workspace_id),
        actor=user.user_id,
        role=user.audit_role,
        action=AuditAction.DOCUMENT_DOWNLOADED.value,
        target=f"generated_document:{document_id}",
        source="WEB_APP",
        outcome="SUCCESS",
        details={
            "document_id": document_id,
            "template_id": None,
            "scope": str(result.get("scope") or "WORKSPACE"),
            "format": str(result.get("format") or path.suffix.lstrip(".").upper() or "UNKNOWN"),
            "size_bytes": int(result.get("bytes") or path.stat().st_size),
        },
    )
    return FileResponse(
        path=str(path),
        filename=file_name,
        media_type=media_type,
        headers={"cache-control": "private, no-store"},
    )


__all__ = ["router"]
