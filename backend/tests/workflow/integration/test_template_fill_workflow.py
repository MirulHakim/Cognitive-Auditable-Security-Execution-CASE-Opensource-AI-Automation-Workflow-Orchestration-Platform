"""Attached template filling through the real PostgreSQL workflow stack.

Real PostgreSQL, real checkpointer, real TemplateService and InstanceService,
real DocumentService and DOCX compiler. Only the model and the inbound channel
are stubs. Covered:

* the attached template stays staged and unread until after Gate 1,
* Gate 1 approval fills the template and logs ATTACHMENT_EXTRACTED before
  AI_CONTENT_GENERATED and DOCUMENT_GENERATED,
* the private managed runtime template copy is removed after success and after
  a compile failure,
* a staged template file survives the failed step until terminal
  reconciliation commits, then is removed.
"""

from __future__ import annotations

import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import docx
import pytest
from docx.shared import Pt
from psycopg.rows import dict_row

from src.ai_intent import template_fill as template_fill_module
from src.ai_intent.request_flow import start_request
from src.audit.catalogue import AuditAction
from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.standardization.schemas import (
    AttachmentMeta,
    MessageSource,
    Sender,
    StandardMessage,
    VerificationMethod,
)
from src.standardization.utils import sha256_hex
from src.workflow import inbound_attachments as inbound_staging
from src.workflow.config import get_workflow_settings
from src.workflow.context import build_workflow_context
from src.workflow.document_engine import DocumentError

pytestmark = pytest.mark.integration

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
A = AuditAction


class _FillLlm:
    model_name = "stub-template-fill"

    async def generate_json(
        self, prompt: str, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        if "Placeholder fields (JSON)" not in prompt:
            return {"templateId": None, "confidence": "0.10"}
        values: dict[str, str] = {}
        if "Programme name: First Aid Awareness Programme" in prompt:
            values["program_name"] = "First Aid Awareness Programme"
        if "Date: 20 January 2027" in prompt:
            values["program_date"] = "20 January 2027"
        if "Venue: Kolej Empat Belas" in prompt:
            values["program_venue"] = "Kolej Empat Belas"
        if "Director: Aina" in prompt:
            values["director_name"] = "Aina"
        return {
            "purpose": "Programme letter",
            "fields": [
                {"key": "program_name", "label": "Program name", "required": True},
                {"key": "program_date", "label": "Date", "required": True},
                {"key": "program_venue", "label": "Venue", "required": True},
                {"key": "director_name", "label": "Programme director", "required": True},
            ],
            "values": values,
            "missing": [],
        }

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        return "stub text"

    async def health(self) -> dict[str, Any]:
        return {"reachable": True, "models": [self.model_name]}


def _fill_docx() -> bytes:
    document = docx.Document()
    title = document.add_paragraph()
    run = title.add_run("PROGRAMME LETTER")
    run.bold = True
    run.font.size = Pt(16)
    document.add_paragraph("Programme: {{program_name}}")
    document.add_paragraph("Date: ${program_date}")
    document.add_paragraph("Venue: [PROGRAM VENUE]")
    document.add_paragraph("Director: {{director_name}}")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _message(data: bytes) -> StandardMessage:
    return StandardMessage(
        workspace_id=str(get_workflow_settings().workspace_id),
        source=MessageSource.GMAIL,
        source_message_id=f"fill-{uuid4().hex}",
        sender=Sender(
            id="a@example.com",
            display_name="Requester",
            verified=True,
            verification_method=VerificationMethod.WHITELIST_DKIM_SPF,
        ),
        received_at=datetime.now(timezone.utc),
        subject="Fill attached template",
        body_text=(
            "Please fill in this attached template. "
            "Programme name: First Aid Awareness Programme. "
            "Date: 20 January 2027. Venue: Kolej Empat Belas. "
            "Programme director: Aina."
        ),
        attachments=[
            AttachmentMeta(
                filename="programme.docx",
                mime_type=DOCX_MIME,
                size_bytes=len(data),
            )
        ],
        raw_hash=sha256_hex(f"raw-{uuid4().hex}"),
    )


def _referenced_message(template_name: str) -> StandardMessage:
    return StandardMessage(
        workspace_id=str(get_workflow_settings().workspace_id),
        source=MessageSource.GMAIL,
        source_message_id=f"ref-fill-{uuid4().hex}",
        sender=Sender(
            id="a@example.com",
            display_name="Requester",
            verified=True,
            verification_method=VerificationMethod.WHITELIST_DKIM_SPF,
        ),
        received_at=datetime.now(timezone.utc),
        subject="Fill referenced template",
        body_text=(
            f"Please fill in the {template_name} template. "
            "Programme name: First Aid Awareness Programme. "
            "Date: 20 January 2027. Venue: Kolej Empat Belas. "
            "Programme director: Aina."
        ),
        attachments=[],
        raw_hash=sha256_hex(f"raw-{uuid4().hex}"),
    )


async def _start_referenced_fill(
    stack, user, llm
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    template_name = f"Programme Letter {uuid4().hex[:8]}"
    uploaded = await stack.document_service.upload_template(
        user,
        filename="programme.docx",
        data=_fill_docx(),
        scope="PERSONAL",
        name=template_name,
    )
    source_row = await stack.document_service.get_template_row(uploaded["id"], user)
    started = await start_request(
        templates=stack.template_service,
        instances=stack.instance_service,
        documents=stack.document_service,
        message=_referenced_message(template_name),
        user=user,
        execution_id=str(uuid4()),
        request_llm=llm,
        attachments=[],
    )
    assert started["status"] == "STARTED"
    assert started["fillMode"] == "REFERENCED_TEMPLATE"
    instance_id = started["instance"]["instance"]["instanceId"]
    detail = await stack.instance_service.detail(instance_id, user=user)
    return instance_id, detail["instance"]["input"]["_runtime_template"], source_row


async def _audit_rows(db, execution_id: str) -> list[dict[str, Any]]:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT action, details FROM audit_events "
                "WHERE execution_id = %s ORDER BY seq",
                (execution_id,),
            )
            return list(await cur.fetchall())


def _files(root: Path) -> list[Path]:
    return sorted(path.resolve() for path in root.rglob("*") if path.is_file())


def _cleanup(managed: Path, inbound: Path) -> None:
    for path in list(managed.rglob("*")):
        if path.is_file():
            path.unlink(missing_ok=True)
    for path in list(inbound.rglob("*")):
        if path.is_file():
            path.unlink(missing_ok=True)


@pytest.fixture
def document_stack(db, checkpointer):
    """The app's real wiring, with the document service in the engine."""

    def make(llm: _FillLlm):
        audit = AuditService(PostgresAuditRepository(db))
        return build_workflow_context(db, checkpointer, audit=audit, llm=llm)

    return make


@pytest.mark.anyio
async def test_attached_template_fill_is_deferred_audited_after_gate1_and_cleaned(
    document_stack, db, user, tmp_path, monkeypatch
) -> None:
    managed = (tmp_path / "managed").resolve()
    managed.mkdir()
    inbound = (tmp_path / "inbound").resolve()
    inbound.mkdir()
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: managed)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: managed)
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: inbound)

    data = _fill_docx()
    ref = inbound_staging.stage_inbound_attachment(
        file_name="programme.docx", mime_type=DOCX_MIME, data=data
    )
    load_calls: list[dict[str, Any]] = []
    real_load = template_fill_module.load_staged_attachment

    def spy_load(staged_ref: dict[str, Any]) -> bytes:
        load_calls.append(dict(staged_ref))
        return real_load(staged_ref)

    monkeypatch.setattr(template_fill_module, "load_staged_attachment", spy_load)
    llm = _FillLlm()
    stack = document_stack(llm)
    run_id = str(uuid4())
    try:
        started = await start_request(
            templates=stack.template_service,
            instances=stack.instance_service,
            message=_message(data),
            user=user,
            execution_id=run_id,
            request_llm=llm,
            attachments=[ref],
        )
        assert started["status"] == "STARTED"
        assert started["fillMode"] == "ATTACHED_TEMPLATE"
        instance_id = started["instance"]["instance"]["instanceId"]
        assert instance_id == run_id

        before = await stack.instance_service.detail(instance_id, user=user)
        assert before["instance"]["status"] == "PAUSED"
        assert before["pendingApproval"]["step"]["id"] == "gate_1"
        runtime = before["instance"]["input"]["_runtime_template"]
        assert runtime["deferred"] is True
        assert runtime["stagingRef"]["stagingId"] == ref["stagingId"]
        assert "schema" not in runtime
        assert "payload" not in runtime
        assert "storagePath" not in runtime
        assert load_calls == []
        assert _files(managed) == []
        assert (inbound / ref["stagingId"]).is_file()

        pre_actions = [
            row["action"] for row in await _audit_rows(db, run_id)
        ]
        for forbidden in (
            A.GATE1_APPROVED.value,
            A.ATTACHMENT_EXTRACTED.value,
            A.AI_CONTENT_GENERATED.value,
            A.DOCUMENT_GENERATED.value,
        ):
            assert forbidden not in pre_actions
        template = await stack.template_service.get(
            before["instance"]["templateId"]
        )
        assert template["reviewStatus"] == "PENDING"
        assert template["isActive"] is False

        paused = await stack.instance_service.respond(
            instance_id, approved=True, comments="Run it.", user=user
        )
        assert paused["instance"]["status"] == "PAUSED"
        assert paused["pendingApproval"]["step"]["id"] == "gate_2"
        assert load_calls == [ref]
        assert list(inbound.iterdir()) == []

        document_run = next(
            item for item in paused["stepRuns"] if item["stepId"] == "doc-1"
        )
        assert document_run["status"] == "COMPLETED"
        result = document_run["result"]
        generated_path = Path(result["file"])
        assert generated_path.is_file()
        assert _files(managed) == [generated_path.resolve()]
        assert [
            path
            for path in (managed / "templates").rglob("*")
            if path.is_file()
        ] == []
        assert result["attachedTemplate"] is True
        assert result["attachedTemplateHash"] == sha256_hex(data)
        assert result["attachedTemplateChars"] > 0
        assert result["usedAi"] is True
        assert result["model"] == llm.model_name
        assert result["documentHash"] == sha256_hex(generated_path.read_bytes())

        generated_doc = docx.Document(str(generated_path))
        text = "\n".join(paragraph.text for paragraph in generated_doc.paragraphs)
        for expected in (
            "Programme: First Aid Awareness Programme",
            "Date: 20 January 2027",
            "Venue: Kolej Empat Belas",
            "Director: Aina",
        ):
            assert expected in text
        assert "{{" not in text and "${" not in text and "[PROGRAM" not in text
        assert generated_doc.paragraphs[0].runs[0].bold is True

        rows = await _audit_rows(db, run_id)
        actions = [row["action"] for row in rows]
        assert actions.count(A.ATTACHMENT_EXTRACTED.value) == 1
        assert actions.count(A.AI_CONTENT_GENERATED.value) == 1
        assert actions.count(A.DOCUMENT_GENERATED.value) == 1
        assert (
            actions.index(A.GATE1_APPROVED.value)
            < actions.index(A.ATTACHMENT_EXTRACTED.value)
            < actions.index(A.AI_CONTENT_GENERATED.value)
            < actions.index(A.DOCUMENT_GENERATED.value)
        )

        attachment = next(
            row for row in rows if row["action"] == A.ATTACHMENT_EXTRACTED.value
        )
        attachment_details = attachment["details"]
        assert set(attachment_details) == {
            "attachment_count",
            "file_hashes",
            "extracted_chars",
        }
        assert attachment_details["attachment_count"] == 1
        assert attachment_details["file_hashes"] == [sha256_hex(data)]
        assert attachment_details["extracted_chars"] > 0

        ai_event = next(
            row for row in rows if row["action"] == A.AI_CONTENT_GENERATED.value
        )
        assert ai_event["details"]["output_hash"] == result["payloadHash"]
        assert ai_event["details"]["output_chars"] == result["payloadChars"]
        assert ai_event["details"]["model"] == llm.model_name

        document_event = next(
            row for row in rows if row["action"] == A.DOCUMENT_GENERATED.value
        )
        assert document_event["details"]["document_hash"] == result["documentHash"]
        assert document_event["details"]["format"] == "DOCX"

        audit_text = json.dumps([row["details"] for row in rows], default=str)
        for secret in (
            "programme.docx",
            "First Aid Awareness Programme",
            "20 January 2027",
            "Kolej Empat Belas",
            "Aina",
        ):
            assert secret not in audit_text
    finally:
        _cleanup(managed, inbound)


@pytest.mark.anyio
async def test_referenced_runtime_copy_is_removed_on_gate1_rejection(
    document_stack, user, tmp_path, monkeypatch
) -> None:
    managed = (tmp_path / "managed").resolve()
    managed.mkdir()
    inbound = (tmp_path / "inbound").resolve()
    inbound.mkdir()
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: managed)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: managed)
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: inbound)
    llm = _FillLlm()
    stack = document_stack(llm)
    try:
        instance_id, runtime, source_row = await _start_referenced_fill(
            stack, user, llm
        )
        runtime_path = managed / runtime["storagePath"]
        source_path = managed / source_row["storage_path"]
        assert runtime["managedRuntimeCopy"] is True
        assert runtime_path != source_path
        assert runtime_path.is_file()
        assert source_path.is_file()

        rejected = await stack.instance_service.respond(
            instance_id, approved=False, comments="Not this plan.", user=user
        )
        assert rejected["instance"]["status"] == "REJECTED"
        assert rejected["instance"]["finalStatus"] == "REJECTED_GATE1"
        assert not runtime_path.exists()
        assert source_path.is_file()
    finally:
        _cleanup(managed, inbound)


@pytest.mark.anyio
async def test_referenced_runtime_copy_is_removed_on_cancel(
    document_stack, user, tmp_path, monkeypatch
) -> None:
    managed = (tmp_path / "managed").resolve()
    managed.mkdir()
    inbound = (tmp_path / "inbound").resolve()
    inbound.mkdir()
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: managed)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: managed)
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: inbound)
    llm = _FillLlm()
    stack = document_stack(llm)
    try:
        instance_id, runtime, source_row = await _start_referenced_fill(
            stack, user, llm
        )
        runtime_path = managed / runtime["storagePath"]
        source_path = managed / source_row["storage_path"]
        assert runtime["managedRuntimeCopy"] is True
        assert runtime_path != source_path
        assert runtime_path.is_file()
        assert source_path.is_file()

        cancelled = await stack.instance_service.cancel(instance_id, user)
        assert cancelled["instance"]["status"] == "CANCELLED"
        assert cancelled["instance"]["finalStatus"] == "CANCELLED"
        assert not runtime_path.exists()
        assert source_path.is_file()
    finally:
        _cleanup(managed, inbound)


@pytest.mark.anyio
async def test_referenced_runtime_copy_is_removed_when_engine_fails(
    document_stack, user, tmp_path, monkeypatch
) -> None:
    managed = (tmp_path / "managed").resolve()
    managed.mkdir()
    inbound = (tmp_path / "inbound").resolve()
    inbound.mkdir()
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: managed)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: managed)
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: inbound)
    llm = _FillLlm()
    stack = document_stack(llm)

    async def fail_resume(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("engine failed")

    monkeypatch.setattr(stack.instance_service._engine, "resume", fail_resume)
    try:
        instance_id, runtime, source_row = await _start_referenced_fill(
            stack, user, llm
        )
        runtime_path = managed / runtime["storagePath"]
        source_path = managed / source_row["storage_path"]
        assert runtime_path.is_file()
        assert source_path.is_file()

        failed = await stack.instance_service.respond(
            instance_id, approved=True, comments="Run it.", user=user
        )
        assert failed["instance"]["status"] == "FAILED"
        assert failed["instance"]["failureCode"] == "ENGINE_RESUME_FAILED"
        assert not runtime_path.exists()
        assert source_path.is_file()
    finally:
        _cleanup(managed, inbound)


@pytest.mark.anyio
async def test_runtime_template_copy_is_removed_when_compilation_fails(
    document_stack, db, user, tmp_path, monkeypatch
) -> None:
    managed = (tmp_path / "managed").resolve()
    managed.mkdir()
    inbound = (tmp_path / "inbound").resolve()
    inbound.mkdir()
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: managed)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: managed)
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: inbound)

    data = _fill_docx()
    ref = inbound_staging.stage_inbound_attachment(
        file_name="programme.docx", mime_type=DOCX_MIME, data=data
    )
    load_calls: list[dict[str, Any]] = []
    real_load = template_fill_module.load_staged_attachment

    def spy_load(staged_ref: dict[str, Any]) -> bytes:
        load_calls.append(dict(staged_ref))
        return real_load(staged_ref)

    monkeypatch.setattr(template_fill_module, "load_staged_attachment", spy_load)

    def fail_compile(**kwargs: Any) -> Any:
        raise DocumentError(
            "DOCUMENT_RENDER_FAILED", "The template could not be rendered.", 500
        )

    monkeypatch.setattr(
        "src.workflow.document_service.compile_document", fail_compile
    )
    llm = _FillLlm()
    stack = document_stack(llm)
    reconcile_saw_staged: list[tuple[bool, str | None]] = []
    real_reconcile = stack.instance_service._reconcile

    async def spy_reconcile(
        instance_id: str,
        result: dict[str, Any] | None,
        user: Any,
        existing: set[tuple[str, str]],
        token: Any = None,
    ) -> dict[str, Any]:
        reconcile_saw_staged.append(
            (
                (inbound / ref["stagingId"]).is_file(),
                (result or {}).get("finalStatus"),
            )
        )
        return await real_reconcile(instance_id, result, user, existing, token)

    monkeypatch.setattr(stack.instance_service, "_reconcile", spy_reconcile)
    run_id = str(uuid4())
    try:
        started = await start_request(
            templates=stack.template_service,
            instances=stack.instance_service,
            message=_message(data),
            user=user,
            execution_id=run_id,
            request_llm=llm,
            attachments=[ref],
        )
        assert started["status"] == "STARTED"
        assert load_calls == []
        assert _files(managed) == []

        failed = await stack.instance_service.respond(
            run_id, approved=True, comments="Run it.", user=user
        )
        assert failed["instance"]["status"] == "FAILED"
        assert failed["instance"]["failureCode"] == "DOCUMENT_RENDER_FAILED"
        assert load_calls == [ref]
        assert (True, "FAILED") in reconcile_saw_staged
        assert all(existed for existed, _ in reconcile_saw_staged)
        assert list(inbound.iterdir()) == []
        assert _files(managed) == []
        document_run = next(
            item for item in failed["stepRuns"] if item["stepId"] == "doc-1"
        )
        assert document_run["status"] == "FAILED"

        actions = [row["action"] for row in await _audit_rows(db, run_id)]
        assert A.EXECUTION_FAILED.value in actions
        assert A.DOCUMENT_GENERATED.value not in actions
        assert A.AI_CONTENT_GENERATED.value not in actions
        assert A.ATTACHMENT_EXTRACTED.value not in actions
    finally:
        _cleanup(managed, inbound)
