"""CASE — orchestration for the managed document library.

The service owns authorization, storage and DB records; the heavy binary work
stays in :mod:`document_engine`. Workflow generation deliberately does **not**
write audit rows here: `InstanceService` is the single writer for run events and
already records DOCUMENT_GENERATED / EXECUTION_FAILED. The document routes use
their own audit helper for library actions.
"""

from __future__ import annotations

import copy
import json
import logging
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import anyio

from ..ai_intent.llm import LlmClient, LlmUnavailable
from ..audit.port import AuditLogger, NullAuditLogger
from ..security.models import CurrentUser, Role
from ..standardization.utils import sha256_hex
from .config import get_workflow_settings
from .document_engine import (
    EXTENSION_BY_FORMAT,
    MIME_BY_FORMAT,
    NAMING_PATTERN,
    DocumentError,
    auto_document_name,
    compile_custom_document,
    compile_document,
    custom_schema,
    extract_template_schema,
    format_from_filename,
    managed_root,
    naming_mode,
    preview_document,
    remove_stored_file,
    render_filename,
    resolve_stored_path,
    safe_filename_stem,
    store_file,
    synthesize_custom_payload,
    synthesize_payload,
    take_suggested_filename,
)
from .document_repo import DocumentRepo, generated_to_json, template_to_json

logger = logging.getLogger(__name__)

MIME_BY_EXTENSION = {
    EXTENSION_BY_FORMAT[fmt]: mime for fmt, mime in MIME_BY_FORMAT.items()
}


def _payload_digest(payload: dict[str, Any]) -> tuple[str, int]:
    """Hash and length of the AI's structured answer, never its values.

    A document step that used AI must record `AI_CONTENT_GENERATED`, and the
    audit contract takes a hash and a character count. Measuring the answer
    here keeps the generated data itself out of the run result and audit row.
    """
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return sha256_hex(text), len(text)


def _json(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value if value is not None else default


def _session_kwargs(session: Any) -> dict[str, Any]:
    """Pass a transaction only when the caller supplied one."""
    return {"session": session} if session is not None else {}


async def _read_stored_bytes(storage_path: str, *, label: str) -> bytes:
    path = resolve_stored_path(storage_path)
    try:
        return await anyio.to_thread.run_sync(path.read_bytes)
    except OSError:
        raise DocumentError(
            "DOCUMENT_STORAGE_FAILED", f"The {label} file could not be read.", 500
        ) from None


class DocumentService:
    def __init__(
        self,
        repo: DocumentRepo,
        llm: LlmClient,
        audit: AuditLogger | None = None,
    ) -> None:
        self._repo = repo
        self._llm = llm
        self._audit = audit or NullAuditLogger()
        self.settings = get_workflow_settings()

    @property
    def database(self) -> Any:
        return getattr(self._repo, "database", None)

    # ------------------------------------------------------------------
    # Access
    # ------------------------------------------------------------------

    @staticmethod
    def _can_manage_workspace(user: CurrentUser) -> bool:
        return user.role is Role.ADMIN

    @staticmethod
    def _template_allowed(row: dict[str, Any], user: CurrentUser) -> bool:
        if str(row.get("workspace_id")) != str(user.workspace_id):
            return False
        if row.get("scope") == "WORKSPACE":
            return True
        return str(row.get("operator_id") or "") == str(user.user_id)

    @staticmethod
    def _generated_allowed(row: dict[str, Any], user: CurrentUser) -> bool:
        if str(row.get("workspace_id")) != str(user.workspace_id):
            return False
        if row.get("scope") == "WORKSPACE":
            return True
        return str(row.get("operator_id") or "") == str(user.user_id)

    async def _accessible_template(self, template_id: str, user: CurrentUser) -> dict[str, Any]:
        row = await self._repo.template_row(template_id)
        if row is None or not self._template_allowed(row, user):
            raise DocumentError("DOCUMENT_TEMPLATE_NOT_FOUND", "That template was not found.", 404)
        return row

    # ------------------------------------------------------------------
    # Library
    # ------------------------------------------------------------------

    async def list(self, user: CurrentUser) -> dict[str, Any]:
        templates = await self._repo.list_templates(
            workspace_id=str(user.workspace_id), operator_id=str(user.user_id)
        )
        generated = await self._repo.list_generated(
            workspace_id=str(user.workspace_id), operator_id=str(user.user_id)
        )
        workspace_templates = [item for item in templates if item["scope"] == "WORKSPACE"]
        personal_templates = [item for item in templates if item["scope"] == "PERSONAL"]
        workspace_generated = [item for item in generated if item["scope"] == "WORKSPACE"]
        personal_generated = [item for item in generated if item["scope"] == "PERSONAL"]
        return {
            "workspaceTemplates": workspace_templates,
            "personalTemplates": personal_templates,
            "workspaceGenerated": workspace_generated,
            "personalGenerated": personal_generated,
            "canManageWorkspace": self._can_manage_workspace(user),
        }

    async def upload_template(
        self,
        user: CurrentUser,
        *,
        filename: str,
        data: bytes,
        scope: str,
        name: str | None = None,
        description: str | None = None,
        session: Any = None,
    ) -> dict[str, Any]:
        chosen_scope = (scope or "PERSONAL").strip().upper()
        if chosen_scope not in {"WORKSPACE", "PERSONAL"}:
            raise DocumentError("DOCUMENT_SCOPE_INVALID", "Choose Personal or Workspace.", 422)
        if chosen_scope == "WORKSPACE" and not self._can_manage_workspace(user):
            raise DocumentError(
                "DOCUMENT_SCOPE_FORBIDDEN",
                "Only an admin can share a template with the workspace.",
                403,
            )
        if len(data) > self.settings.max_upload_bytes:
            raise DocumentError("DOCUMENT_TOO_LARGE", "Templates must be 15 MB or smaller.", 413)
        fmt = format_from_filename(filename)
        schema = await anyio.to_thread.run_sync(
            partial(extract_template_schema, fmt, data, filename)
        )
        blueprint = schema.pop("layout_blueprint_html", None)
        stored_name = safe_filename_stem(Path(filename).stem or "template")
        try:
            destination = store_file(
                kind="templates",
                workspace_id=str(user.workspace_id),
                fmt=fmt,
                data=data,
            )
        except OSError:
            raise DocumentError(
                "DOCUMENT_STORAGE_FAILED", "The template could not be stored.", 500
            ) from None
        try:
            record = await self._repo.create_template(
                workspace_id=str(user.workspace_id),
                scope=chosen_scope,
                operator_id=str(user.user_id) if chosen_scope == "PERSONAL" else None,
                name=(name or stored_name).strip()[:200] or stored_name,
                description=(description or "").strip()[:2000] or None,
                fmt=fmt,
                storage_path=destination,
                original_filename=Path(filename or f"template.{EXTENSION_BY_FORMAT[fmt]}").name[:255],
                size_bytes=len(data),
                schema=schema,
                layout_blueprint_html=blueprint,
                created_by=str(user.user_id),
                **_session_kwargs(session),
            )
        except OSError:
            remove_stored_file(destination)
            raise DocumentError(
                "DOCUMENT_STORAGE_FAILED", "The template record could not be saved.", 500
            ) from None
        except Exception:
            remove_stored_file(destination)
            raise
        return {**record, "storagePath": destination}

    async def delete_template(
        self,
        template_id: str,
        user: CurrentUser,
        *,
        session: Any = None,
        remove_file: bool = True,
    ) -> dict[str, Any]:
        row = await self._accessible_template(template_id, user)
        if row.get("scope") == "WORKSPACE" and not self._can_manage_workspace(user):
            raise DocumentError(
                "DOCUMENT_SCOPE_FORBIDDEN",
                "Only an admin can delete a workspace template.",
                403,
            )
        if row.get("scope") == "PERSONAL" and str(row.get("operator_id")) != str(user.user_id):
            raise DocumentError("DOCUMENT_TEMPLATE_NOT_FOUND", "That template was not found.", 404)
        deleted = await self._repo.delete_template(
            template_id, **_session_kwargs(session)
        )
        if deleted is None:
            raise DocumentError("DOCUMENT_TEMPLATE_NOT_FOUND", "That template was not found.", 404)
        storage_path = str(row.get("storage_path") or "")
        if remove_file:
            remove_stored_file(storage_path)
        else:
            deleted = {**deleted, "storagePath": storage_path}
        return deleted

    def template_download(self, template_id: str, user: CurrentUser, row: dict[str, Any]) -> tuple[Path, str, str]:
        if not self._template_allowed(row, user):
            raise DocumentError("DOCUMENT_TEMPLATE_NOT_FOUND", "That template was not found.", 404)
        path = resolve_stored_path(str(row.get("storage_path") or ""))
        return path, str(row.get("original_filename") or path.name), MIME_BY_EXTENSION.get(
            str(row.get("format") or "").lower(), "application/octet-stream"
        )

    async def get_template_row(self, template_id: str, user: CurrentUser) -> dict[str, Any]:
        return await self._accessible_template(template_id, user)

    async def list_accessible_template_rows(
        self, user: CurrentUser
    ) -> list[dict[str, Any]]:
        """Accessible managed template rows, including Personal and Workspace.

        Matching keeps the same scope check as download/generation: another
        operator's Personal template is never returned.
        """
        items = await self._repo.list_templates(
            workspace_id=str(user.workspace_id), operator_id=str(user.user_id)
        )
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in items:
            template_id = str(
                item.get("id")
                or item.get("templateId")
                or item.get("template_id")
                or ""
            ).strip()
            if not template_id or template_id in seen:
                continue
            row = await self._repo.template_row(template_id)
            if row is None or not self._template_allowed(row, user):
                continue
            normalized = dict(row)
            if not normalized.get("template_id"):
                normalized["template_id"] = template_id
            if not normalized.get("name"):
                normalized["name"] = item.get("name")
            if not normalized.get("format"):
                normalized["format"] = item.get("format")
            rows.append(normalized)
            seen.add(template_id)
        return rows

    async def read_template_bytes(
        self, template_id: str, user: CurrentUser
    ) -> tuple[dict[str, Any], bytes]:
        """Read one accessible managed template without exposing its path."""
        row = await self._accessible_template(template_id, user)
        data = await _read_stored_bytes(
            str(row.get("storage_path") or ""), label="template"
        )
        return row, data

    async def preview_template(self, template_id: str, user: CurrentUser) -> dict[str, Any]:
        """Readable text of one uploaded template, with its placeholders visible."""
        row = await self._accessible_template(template_id, user)
        data = await _read_stored_bytes(
            str(row.get("storage_path") or ""), label="template"
        )
        result = await anyio.to_thread.run_sync(
            partial(preview_document, str(row.get("format") or ""), data)
        )
        return {
            "templateId": template_id,
            "name": row.get("name"),
            "format": row.get("format"),
            "scope": row.get("scope"),
            "sizeBytes": int(row.get("size_bytes") or 0),
            **result,
        }

    def generated_download(self, row: dict[str, Any], user: CurrentUser) -> tuple[Path, str, str]:
        if not self._generated_allowed(row, user):
            raise DocumentError("DOCUMENT_NOT_FOUND", "That document was not found.", 404)
        path = resolve_stored_path(str(row.get("storage_path") or ""))
        mime = str(row.get("mime_type") or "application/octet-stream")
        name = str(row.get("name") or path.name)
        extension = EXTENSION_BY_FORMAT.get(str(row.get("format") or "").upper(), path.suffix.lstrip("."))
        if not name.lower().endswith(f".{extension}"):
            name = f"{name}.{extension}"
        return path, name, mime

    async def get_generated_row(self, document_id: str, user: CurrentUser) -> dict[str, Any]:
        row = await self._repo.generated_row(document_id)
        if row is None or not self._generated_allowed(row, user):
            raise DocumentError("DOCUMENT_NOT_FOUND", "That document was not found.", 404)
        return row

    async def preview_generated(self, document_id: str, user: CurrentUser) -> dict[str, Any]:
        """Readable text of one generated document, for the library preview."""
        row = await self.get_generated_row(document_id, user)
        data = await _read_stored_bytes(
            str(row.get("storage_path") or ""), label="document"
        )
        result = await anyio.to_thread.run_sync(
            partial(preview_document, str(row.get("format") or ""), data)
        )
        return {
            "documentId": document_id,
            "name": row.get("name"),
            # Safe metadata for the DOCUMENT_PREVIEWED audit row (already on the row).
            "templateId": str(row["template_id"]) if row.get("template_id") else None,
            "scope": row.get("scope"),
            "sizeBytes": int(row.get("size_bytes") or 0),
            **result,
        }

    async def delete_generated(
        self,
        document_id: str,
        user: CurrentUser,
        *,
        session: Any = None,
        remove_file: bool = True,
    ) -> dict[str, Any]:
        """Remove one generated document: its row, its file, and nothing else."""
        row = await self.get_generated_row(document_id, user)
        deleted = await self._repo.delete_generated(
            document_id, **_session_kwargs(session)
        )
        if deleted is None:
            raise DocumentError("DOCUMENT_NOT_FOUND", "That document was not found.", 404)
        storage_path = str(row.get("storage_path") or "")
        if remove_file:
            remove_stored_file(storage_path)
        else:
            deleted = {**deleted, "storagePath": storage_path}
        return deleted

    # ------------------------------------------------------------------
    # Generation
    # ------------------------------------------------------------------

    def _context(self, state: dict[str, Any]) -> dict[str, Any]:
        prior: list[dict[str, Any]] = []
        for event in state.get("events") or []:
            result = dict(event.get("result") or {})
            item: dict[str, Any] = {
                "stepId": event.get("stepId"),
                "stepType": event.get("stepType"),
                "status": event.get("status"),
            }
            if isinstance(result.get("text"), str):
                item["text"] = result["text"][:8000]
            if isinstance(result.get("aiSummary"), str):
                item["text"] = result["aiSummary"][:8000]
            if isinstance(result.get("rows"), list):
                item["rows"] = result["rows"][:50]
            if isinstance(result.get("count"), int):
                item["count"] = result["count"]
            if item.get("text") or item.get("rows"):
                prior.append(item)
        return {"case": dict(state.get("input") or {}), "prior_steps": prior}

    async def _generate(
        self,
        *,
        user_id: str,
        workspace_id: str,
        scope: str,
        template_row: dict[str, Any],
        payload: dict[str, Any],
        name: str,
        workflow_instance_id: str | None,
        session: Any = None,
    ) -> dict[str, Any]:
        fmt = str(template_row.get("format") or "").upper()
        schema = _json(template_row.get("placeholders_json"), {})
        if isinstance(schema, list):
            schema = {"placeholders": schema, "loops": []}
        schema["format"] = fmt
        if template_row.get("layout_blueprint_html"):
            schema["layout_blueprint_html"] = template_row["layout_blueprint_html"]
        data = await _read_stored_bytes(
            str(template_row.get("storage_path") or ""), label="template"
        )

        folder = managed_root()
        temporary = folder / f".compile-{uuid4().hex}.{EXTENSION_BY_FORMAT.get(fmt, 'bin')}"
        try:
            compiled = await anyio.to_thread.run_sync(
                partial(
                    compile_document,
                    fmt=fmt,
                    template_data=data,
                    schema=schema,
                    payload=payload,
                    target=temporary,
                )
            )
            try:
                content = temporary.read_bytes()
            except OSError:
                raise DocumentError(
                    "DOCUMENT_STORAGE_FAILED", "The generated file could not be read.", 500
                ) from None
        finally:
            temporary.unlink(missing_ok=True)
        if compiled.format != fmt or compiled.mime_type != MIME_BY_FORMAT[fmt]:
            raise DocumentError(
                "DOCUMENT_FORMAT_MISMATCH",
                "The generated file does not match the requested format.",
                500,
            )

        storage_path = store_file(
            kind="generated",
            workspace_id=workspace_id,
            fmt=fmt,
            data=content,
        )
        try:
            record = await self._repo.create_generated(
                workspace_id=workspace_id,
                scope=scope,
                operator_id=user_id,
                template_id=(
                    str(template_row["template_id"])
                    if template_row.get("template_id")
                    else None
                ),
                workflow_instance_id=workflow_instance_id,
                name=name[:200],
                fmt=fmt,
                mime_type=MIME_BY_FORMAT[fmt],
                storage_path=storage_path,
                size_bytes=compiled.size,
                **_session_kwargs(session),
            )
        except Exception:
            remove_stored_file(storage_path)
            raise
        path = resolve_stored_path(storage_path)
        return {
            **record,
            "documentId": record["id"],
            "file": str(path),
            "fileName": name,
            "mimeType": MIME_BY_FORMAT[fmt],
            "bytes": compiled.size,
            "documentHash": compiled.document_hash,
            "placeholderCount": len(schema.get("placeholders") or []),
            "storagePath": storage_path,
        }

    async def test_generate(
        self,
        user: CurrentUser,
        *,
        template_id: str,
        values: dict[str, Any],
        name: str | None = None,
        session: Any = None,
    ) -> dict[str, Any]:
        row = await self._accessible_template(template_id, user)
        fmt = str(row.get("format") or "").upper()
        schema = _json(row.get("placeholders_json"), {})
        if isinstance(schema, list):
            schema = {"placeholders": schema, "loops": []}
        if not isinstance(values, dict):
            raise DocumentError("DOCUMENT_PAYLOAD_INVALID", "Provide values as a JSON object.")
        output_name = (
            safe_filename_stem(name, fallback=f"{row.get('name') or 'test'}-preview")
            + f".{EXTENSION_BY_FORMAT[fmt]}"
        )
        return await self._generate(
            user_id=str(user.user_id),
            workspace_id=str(user.workspace_id),
            scope="PERSONAL",
            template_row=row,
            payload=values,
            name=output_name,
            workflow_instance_id=None,
            session=session,
        )

    async def generate_for_workflow(
        self,
        *,
        template_id: str,
        state: dict[str, Any],
        output_scope: str,
        filename_pattern: str,
        instructions: str | None,
        fallback_name: str | None = None,
        requested_format: str | None = None,
    ) -> dict[str, Any]:
        user_id = str(state.get("operatorId") or "")
        if not user_id:
            raise DocumentError("DOCUMENT_OPERATOR_MISSING", "This step has no operator.", 422)
        workspace_id = str(self.settings.workspace_id)
        row = await self._repo.template_row(template_id)
        if row is None or str(row.get("workspace_id")) != workspace_id:
            raise DocumentError("DOCUMENT_TEMPLATE_NOT_FOUND", "That template was not found.", 404)
        if row.get("scope") == "PERSONAL" and str(row.get("operator_id") or "") != user_id:
            raise DocumentError("DOCUMENT_TEMPLATE_NOT_FOUND", "That template was not found.", 404)

        scope = (output_scope or "PERSONAL").strip().upper()
        if scope not in {"PERSONAL", "WORKSPACE"}:
            raise DocumentError("DOCUMENT_SCOPE_INVALID", "Choose Personal or Workspace.", 422)
        role = str(state.get("operatorRole") or "").upper()
        if scope == "WORKSPACE" and role != "ADMIN":
            raise DocumentError(
                "DOCUMENT_SCOPE_FORBIDDEN",
                "Only an admin can create workspace documents.",
                403,
            )

        fmt = str(row.get("format") or "").upper()
        requested = str(requested_format or "").strip().upper()
        if requested and requested != fmt:
            raise DocumentError(
                "DOCUMENT_FORMAT_CONFLICT",
                f"The selected template produces {fmt}, but the request asked for "
                f"{requested}. Choose a {requested} template or custom format.",
                422,
            )
        schema = _json(row.get("placeholders_json"), {})
        if isinstance(schema, list):
            schema = {"placeholders": schema, "loops": []}
        schema["format"] = fmt
        if row.get("layout_blueprint_html"):
            schema["layout_blueprint_html"] = row["layout_blueprint_html"]

        context = self._context(state)
        payload, used_ai, model = await synthesize_payload(
            self._llm, schema, context, instructions
        )
        # The reserved key names the file; it is removed here so no template
        # placeholder can render it and the payload digest stays clean.
        suggested = take_suggested_filename(payload)
        case_input = dict(state.get("input") or {})
        naming = naming_mode(filename_pattern)
        if naming == NAMING_PATTERN:
            name = render_filename(
                filename_pattern, fmt=fmt, payload=payload, case_input=case_input
            )
        else:
            name = auto_document_name(
                fmt=fmt,
                case_input=case_input,
                template_name=str(row.get("name") or fallback_name or "Document"),
                suggested=suggested,
            )
        document = await self._generate(
            user_id=user_id,
            workspace_id=workspace_id,
            scope=scope,
            template_row=row,
            payload=payload,
            name=name,
            workflow_instance_id=str(state.get("instanceId") or "") or None,
        )
        document.update(
            {
                "usedAi": used_ai,
                "model": model,
                "templateId": template_id,
                "namingMode": naming,
            }
        )
        if used_ai:
            # The run records AI_CONTENT_GENERATED from this hash and length.
            document["payloadHash"], document["payloadChars"] = _payload_digest(payload)
        return document

    async def _materialize_deferred_runtime(
        self, runtime: dict[str, Any]
    ) -> dict[str, Any]:
        """Read an attached template after Gate 1 and store its runtime copy."""
        from ..ai_intent.template_fill import (
            TemplateFillError,
            materialize_attached_template,
        )

        try:
            filled = await materialize_attached_template(runtime=runtime, llm=self._llm)
        except TemplateFillError as exc:
            raise DocumentError(exc.code, exc.message, 422) from None
        try:
            storage_path = await anyio.to_thread.run_sync(
                lambda: store_file(
                    kind="templates",
                    workspace_id=str(self.settings.workspace_id),
                    fmt=str(filled["format"]),
                    data=filled["data"],
                )
            )
        except DocumentError:
            raise
        except OSError:
            raise DocumentError(
                "DOCUMENT_STORAGE_FAILED", "The template could not be stored.", 500
            ) from None
        return {
            "format": filled["format"],
            "storagePath": storage_path,
            "originalFilename": filled["fileName"],
            "schema": filled["schema"],
            "payload": filled["payload"],
            "usedAi": bool(filled.get("usedAi")),
            "model": filled.get("model"),
            "purpose": filled.get("purpose") or "",
            "fileHash": filled.get("fileHash"),
            "extractedChars": filled.get("extractedChars"),
            "managedRuntimeCopy": True,
            "requestAttachment": True,
            "source": filled.get("source") or "ATTACHED_TEMPLATE",
            "sourceTemplateId": filled.get("sourceTemplateId"),
            "workflowTemplateId": filled.get("workflowTemplateId"),
        }

    async def generate_runtime_for_workflow(
        self,
        *,
        state: dict[str, Any],
        runtime: dict[str, Any],
        output_scope: str,
        filename_pattern: str,
        fallback_name: str | None,
        requested_format: str,
    ) -> dict[str, Any]:
        """Fill a template attached to this request, using its original bytes.

        An attached template stays in the opaque staging store until this
        method runs after Gate 1 approval. It is then read, analysed, copied to
        managed storage and filled only for this run. Referenced library
        templates arrive with their private runtime copy already prepared.
        """
        user_id = str(state.get("operatorId") or "")
        if not user_id:
            raise DocumentError("DOCUMENT_OPERATOR_MISSING", "This step has no operator.", 422)
        scope = (output_scope or "PERSONAL").strip().upper()
        if scope not in {"PERSONAL", "WORKSPACE"}:
            raise DocumentError("DOCUMENT_SCOPE_INVALID", "Choose Personal or Workspace.", 422)
        role = str(state.get("operatorRole") or "").upper()
        if scope == "WORKSPACE" and role != "ADMIN":
            raise DocumentError(
                "DOCUMENT_SCOPE_FORBIDDEN",
                "Only an admin can create workspace documents.",
                403,
            )
        fmt = str(runtime.get("format") or "").upper()
        if not fmt or fmt not in MIME_BY_FORMAT:
            raise DocumentError("UNSUPPORTED_DOCUMENT_FORMAT", "Unsupported template format.")
        if requested_format and requested_format != fmt:
            raise DocumentError(
                "DOCUMENT_FORMAT_CONFLICT",
                f"The request asked for {requested_format}, not {fmt}.",
                422,
            )
        if runtime.get("deferred"):
            runtime = await self._materialize_deferred_runtime(runtime)
            fmt = str(runtime.get("format") or "").upper()
        storage_path = str(runtime.get("storagePath") or "")
        managed_copy = bool(runtime.get("managedRuntimeCopy"))
        try:
            if fmt not in MIME_BY_FORMAT:
                raise DocumentError(
                    "UNSUPPORTED_DOCUMENT_FORMAT", "Unsupported template format."
                )
            schema = runtime.get("schema")
            payload = runtime.get("payload")
            if not isinstance(schema, dict) or not isinstance(payload, dict):
                raise DocumentError(
                    "DOCUMENT_TEMPLATE_INVALID",
                    "The attached template was not analysed for this run.",
                )
            if not storage_path:
                raise DocumentError(
                    "DOCUMENT_STORAGE_FAILED", "The template file is missing.", 500
                )
            template_row = {
                "template_id": None,
                "name": Path(str(runtime.get("originalFilename") or "template")).stem,
                "format": fmt,
                "placeholders_json": schema,
                "storage_path": storage_path,
            }
            original = Path(str(runtime.get("originalFilename") or "template")).stem
            name = auto_document_name(
                fmt=fmt,
                case_input=dict(state.get("input") or {}),
                template_name=original,
                suggested=str(runtime.get("suggestedFilename") or ""),
            )
            document = await self._generate(
                user_id=user_id,
                workspace_id=str(self.settings.workspace_id),
                scope=scope,
                template_row=template_row,
                payload=payload,
                name=name,
                workflow_instance_id=str(state.get("instanceId") or "") or None,
            )
            used_ai = bool(runtime.get("usedAi"))
            document.update(
                {
                    "usedAi": used_ai,
                    "model": runtime.get("model"),
                    "templateId": None,
                    "namingMode": "AUTO",
                    "attachedTemplate": True,
                    "attachedTemplateHash": (
                        runtime.get("fileHash")
                        if runtime.get("requestAttachment")
                        else None
                    ),
                    "attachedTemplateChars": (
                        int(runtime.get("extractedChars") or 0)
                        if runtime.get("requestAttachment")
                        else 0
                    ),
                }
            )
            if used_ai:
                document["payloadHash"], document["payloadChars"] = _payload_digest(payload)
            return document
        finally:
            # Remove the private runtime copy on success and on any failure.
            if managed_copy:
                remove_stored_file(storage_path)

    async def generate_custom_for_workflow(
        self,
        *,
        state: dict[str, Any],
        output_format: str,
        output_scope: str,
        filename_pattern: str,
        instructions: str | None,
        fallback_name: str | None = None,
    ) -> dict[str, Any]:
        user_id = str(state.get("operatorId") or "")
        if not user_id:
            raise DocumentError("DOCUMENT_OPERATOR_MISSING", "This step has no operator.", 422)
        scope = (output_scope or "PERSONAL").strip().upper()
        if scope not in {"PERSONAL", "WORKSPACE"}:
            raise DocumentError("DOCUMENT_SCOPE_INVALID", "Choose Personal or Workspace.", 422)
        role = str(state.get("operatorRole") or "").upper()
        if scope == "WORKSPACE" and role != "ADMIN":
            raise DocumentError(
                "DOCUMENT_SCOPE_FORBIDDEN",
                "Only an admin can create workspace documents.",
                403,
            )
        fmt = (output_format or "").strip().upper()
        if not fmt:
            raise DocumentError(
                "DOCUMENT_FORMAT_REQUIRED",
                "Choose DOCX, XLSX, PDF, JSON, HTML, CSV or PPTX.",
                422,
            )
        if fmt not in MIME_BY_FORMAT:
            raise DocumentError(
                "UNSUPPORTED_DOCUMENT_FORMAT",
                "Choose DOCX, XLSX, PDF, JSON, HTML, CSV or PPTX.",
            )
        case_input = dict(state.get("input") or {})
        requested_format = str(case_input.get("_document_format") or "").strip().upper()
        if requested_format and requested_format != fmt:
            raise DocumentError(
                "DOCUMENT_FORMAT_CONFLICT",
                f"The request asked for {requested_format}, not {fmt}.",
                422,
            )
        runtime = case_input.get("_runtime_template")
        if isinstance(runtime, dict):
            return await self.generate_runtime_for_workflow(
                state=state,
                runtime=runtime,
                output_scope=output_scope,
                filename_pattern=filename_pattern,
                fallback_name=fallback_name,
                requested_format=fmt,
            )
        document_payload = case_input.get("_document_payload")
        xlsx_payload = case_input.get("_xlsx_payload")
        if isinstance(document_payload, dict):
            structured = document_payload
        elif fmt == "XLSX" and isinstance(xlsx_payload, dict):
            # Backwards-compatible XLSX key used by the spreadsheet request
            # path.
            structured = xlsx_payload
        else:
            structured = None
        if structured is not None:
            # The request already carries grounded content; feed it straight to
            # the compiler for this format instead of asking a model to invent
            # content or substitute a different shape. Image requests are
            # resolved here, after Gate 1, and the original metadata-only
            # payload is never mutated with image bytes.
            payload = copy.deepcopy(structured)
            if fmt == "XLSX" and isinstance(payload.get("imageRequest"), dict):
                from . import image_source

                payload = await image_source.resolve_image_request(payload)
            used_ai = False
            model = None
        else:
            context = self._context(state)
            payload, used_ai, model = await synthesize_custom_payload(
                self._llm, fmt, context, instructions
            )
        suggested = take_suggested_filename(payload)
        naming = naming_mode(filename_pattern)
        if naming == NAMING_PATTERN:
            name = render_filename(
                filename_pattern, fmt=fmt, payload=payload, case_input=case_input
            )
        else:
            name = auto_document_name(
                fmt=fmt,
                case_input=case_input,
                template_name=str(fallback_name or "Document"),
                suggested=suggested,
            )
        expected_extension = "." + EXTENSION_BY_FORMAT[fmt]
        if not name.lower().endswith(expected_extension):
            raise DocumentError(
                "DOCUMENT_FORMAT_MISMATCH",
                f"The generated file name does not have the {expected_extension} extension.",
                500,
            )
        workspace_id = str(self.settings.workspace_id)
        folder = managed_root()
        temporary = folder / f".compile-{uuid4().hex}.{EXTENSION_BY_FORMAT[fmt]}"
        try:
            compiled = await anyio.to_thread.run_sync(
                partial(
                    compile_custom_document,
                    fmt=fmt,
                    payload=payload,
                    target=temporary,
                )
            )
            try:
                content = temporary.read_bytes()
            except OSError:
                raise DocumentError(
                    "DOCUMENT_STORAGE_FAILED", "The generated file could not be read.", 500
                ) from None
        finally:
            temporary.unlink(missing_ok=True)
        if compiled.format != fmt or compiled.mime_type != MIME_BY_FORMAT[fmt]:
            raise DocumentError(
                "DOCUMENT_FORMAT_MISMATCH",
                "The generated file does not match the requested format.",
                500,
            )
        storage_path = store_file(
            kind="generated",
            workspace_id=workspace_id,
            fmt=fmt,
            data=content,
        )
        try:
            record = await self._repo.create_generated(
                workspace_id=workspace_id,
                scope=scope,
                operator_id=user_id,
                template_id=None,
                workflow_instance_id=str(state.get("instanceId") or "") or None,
                name=name[:200],
                fmt=fmt,
                mime_type=MIME_BY_FORMAT[fmt],
                storage_path=storage_path,
                size_bytes=compiled.size,
            )
        except Exception:
            remove_stored_file(storage_path)
            raise
        path = resolve_stored_path(storage_path)
        document = {
            **record,
            "documentId": record["id"],
            "file": str(path),
            "fileName": name,
            "mimeType": MIME_BY_FORMAT[fmt],
            "bytes": compiled.size,
            "documentHash": compiled.document_hash,
            "placeholderCount": len(custom_schema(fmt).get("placeholders") or []),
            "storagePath": storage_path,
            "usedAi": used_ai,
            "model": model,
            "templateId": None,
            "namingMode": naming,
        }
        if used_ai:
            # The run records AI_CONTENT_GENERATED from this hash and length.
            document["payloadHash"], document["payloadChars"] = _payload_digest(payload)
        return document


__all__ = ["DocumentService", "MIME_BY_EXTENSION"]
