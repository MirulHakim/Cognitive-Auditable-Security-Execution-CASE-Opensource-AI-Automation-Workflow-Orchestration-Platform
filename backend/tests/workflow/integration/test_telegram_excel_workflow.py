"""Full Telegram Excel workflow integration (mocked Telegram provider).

Runs the real PostgreSQL-backed template service, instance service, LangGraph
engine, custom XLSX compiler/storage and delivery outbox.  The model is a stub
for template selection and the Telegram provider is a recording delivery
service; no real Telegram network call is made.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pymupdf
import pytest
from docx import Document
from openpyxl import Workbook, load_workbook
from PIL import Image
from pptx import Presentation

from src.ai_intent import file_reader
from src.ai_intent.document_request import (
    AMBIGUOUS_FORMAT_MESSAGE,
    UNSUPPORTED_FORMAT_MESSAGE,
)
from src.ai_intent.request_flow import start_request
from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.ingress.dispatcher import IngressDispatcher
from src.integrations import DeliveryError, DeliveryService
from src.security.models import CurrentUser
from src.security.whitelist import IngressGate, WhitelistStore, identifier_hash
from src.standardization.utils import sha256_hex
from src.workflow import image_source
from src.workflow import inbound_attachments as inbound_staging
from src.workflow.config import get_workflow_settings
from src.workflow.delivery_outbox import DeliveryOutbox
from src.workflow.document_engine import (
    EXTENSION_BY_FORMAT,
    MIME_BY_FORMAT,
    DocumentError,
    resolve_stored_path,
)
from src.workflow.document_repo import DocumentRepo
from src.workflow.document_service import DocumentService
from src.workflow.engine import WorkflowEngine
from src.workflow.errors import WorkflowError
from src.workflow.instance_repo import InstanceRepo
from src.workflow.instance_service import InstanceService
from src.workflow.template_repo import TemplateRepo
from src.workflow.template_service import TemplateService

pytestmark = pytest.mark.integration

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class _SelectorLlm:
    model_name = "stub-telegram-excel"

    async def generate_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"templateId": None, "confidence": "0.10"}

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        return "stub text"

    async def health(self) -> dict[str, Any]:
        return {"reachable": True, "models": [self.model_name]}


SOURCE_PDF_TEXT = (
    "IndAss Ethics: academic integrity and assessment rules for industrial training."
)


def _pdf_source_bytes(text: str = SOURCE_PDF_TEXT) -> bytes:
    document = pymupdf.open()
    try:
        page = document.new_page()
        page.insert_text((72, 72), text)
        return document.tobytes()
    finally:
        document.close()


class _SourceSummaryLlm:
    """Selection returns no match; document synthesis summarises the source text."""

    model_name = "stub-telegram-source-summary"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def generate_json(self, prompt: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        if "Pick the one template" in prompt or "Name the kind of request" in prompt:
            return {"templateId": None, "confidence": "0.10"}
        if "academic integrity" in prompt.lower():
            summary = (
                "IndAss Ethics covers academic integrity and assessment rules "
                "for industrial training."
            )
        else:
            summary = "The source document was not available."
        return {
            "title": "IndAss Ethics Summary",
            "subtitle": "Summary of the uploaded PDF",
            "content": [
                {"type": "heading", "level": 2, "text": "Summary"},
                {"type": "paragraph", "text": summary},
            ],
            "_suggested_filename": "indass_ethics_summary",
        }

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        return "summary"

    async def health(self) -> dict[str, Any]:
        return {"reachable": True, "models": [self.model_name]}


class _RecordingDelivery:
    configured = True

    def __init__(self, error: DeliveryError | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error = error

    async def validate_telegram_destination(
        self, *, operator_id: str, destination: str, destination_type: str
    ) -> dict[str, Any]:
        return {"id": destination, "type": "private", "username": None}

    async def deliver(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error


@pytest.fixture(autouse=True)
async def _fresh_candidates(fresh_candidates: None) -> None:
    """Deactivate approved templates left active by earlier test files.

    The session database is shared.  A large active catalogue makes the
    matcher fall back to its keyword path, which can select an unrelated
    template instead of drafting a PENDING template for these requests.
    """
    return None


@pytest.fixture(autouse=True)
def _offline_telegram(monkeypatch):
    async def fake_validate(self, *, operator_id, destination, destination_type):
        return {"id": destination, "type": "private", "username": None}

    monkeypatch.setattr(DeliveryService, "validate_telegram_destination", fake_validate)


def _telegram_update(
    text: str,
    *,
    update_id: int,
    user_id: int = 777001,
    document: dict[str, Any] | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "message_id": update_id,
        "date": int(datetime.now(timezone.utc).timestamp()),
        "chat": {"id": user_id, "type": "private"},
        "from": {"id": user_id, "username": "samorynn", "first_name": "Sam"},
    }
    if document is not None:
        message["document"] = document
        message["caption"] = text
    else:
        message["text"] = text
    return {"update_id": update_id, "message": message}


async def _add_telegram_whitelist(db, user: CurrentUser, identifier: str) -> None:
    workspace_id = str(get_workflow_settings().workspace_id)
    async with db.transaction() as tx:
        await tx.execute(
            "INSERT INTO ingress_whitelist_entries "
            "  (workspace_id, scope, operator_id, channel, match_type, "
            "   identifier_value, identifier_hash, label, created_by) "
            "VALUES (%s, 'PERSONAL', %s, 'TELEGRAM', 'EXACT', %s, %s, %s, %s)",
            (
                workspace_id,
                user.user_id,
                identifier,
                identifier_hash("TELEGRAM", identifier),
                "Telegram Excel test",
                user.user_id,
            ),
        )


async def _remove_telegram_whitelist(db, identifier: str) -> None:
    workspace_id = str(get_workflow_settings().workspace_id)
    async with db.transaction() as tx:
        await tx.execute(
            "DELETE FROM ingress_whitelist_entries "
            "WHERE workspace_id = %s AND channel = 'TELEGRAM' "
            "  AND identifier_value = %s",
            (workspace_id, identifier),
        )


@pytest.mark.anyio
def _source_attachment(kind: str) -> tuple[str, str, bytes, str, list[str], list[list[Any]]]:
    if kind == "csv":
        return (
            "sales.csv",
            "text/csv",
            b"Name,Age\nAli,30\nSiti,25\n",
            "sales",
            ["Name", "Age"],
            [["Ali", 30], ["Siti", 25]],
        )
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Sales Data"
    sheet.append(["Product", "Amount"])
    sheet.append(["Widget", 100])
    sheet.append(["Gadget", 200])
    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()
    return (
        "sales.xlsx",
        XLSX_MIME,
        buffer.getvalue(),
        "Sales Data",
        ["Product", "Amount"],
        [["Widget", 100], ["Gadget", 200]],
    )


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["csv", "xlsx"])
async def test_telegram_excel_uses_attached_source_after_gate1_and_gate2(
    db, checkpointer, user, tmp_path, monkeypatch, kind
) -> None:
    sender = "777002"
    await _remove_telegram_whitelist(db, sender)
    await _add_telegram_whitelist(db, user, sender)
    root = tmp_path / "inbound"
    root.mkdir()
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: root)
    filename, mime_type, content, sheet_name, headers, rows = _source_attachment(kind)
    fetch_calls: list[tuple[str, str]] = []

    async def fake_fetch(token: str, file_id: str) -> bytes:
        fetch_calls.append((token, file_id))
        return content

    monkeypatch.setattr("src.ingress.sources.fetch_telegram_file", fake_fetch)
    read_calls: list[dict[str, Any]] = []
    real_read_upload = file_reader.read_upload

    def spy_read_upload(**kwargs: Any) -> dict[str, Any]:
        read_calls.append(kwargs)
        return real_read_upload(**kwargs)

    monkeypatch.setattr("src.workflow.engine.read_upload", spy_read_upload)
    generated_path: Path | None = None
    try:
        llm = _SelectorLlm()
        audit = AuditService(PostgresAuditRepository(db))
        templates = TemplateRepo(db)
        instances = InstanceRepo(db)
        document_service = DocumentService(DocumentRepo(db), llm, audit)
        delivery = _RecordingDelivery()
        outbox = DeliveryOutbox(db, delivery)
        whitelist = WhitelistStore(db)
        engine = WorkflowEngine(
            checkpointer=checkpointer,
            llm=llm,
            vault=None,
            document_service=document_service,
            delivery=delivery,
            outbox=outbox,
            whitelist=whitelist,
        )
        template_service = TemplateService(db, templates, llm, audit)
        instance_service = InstanceService(
            db,
            templates,
            instances,
            engine,
            llm,
            vault=object(),
            audit=audit,
        )
        dispatcher = IngressDispatcher(
            workspace_id=str(get_workflow_settings().workspace_id),
            gate=IngressGate(
                whitelist,
                audit=audit,
                workspace_id=str(get_workflow_settings().workspace_id),
            ),
            templates=lambda _operator: template_service.list({"is_active": "true"}),
            start_workflow=instance_service.start,
            start_request=lambda **kwargs: start_request(
                templates=template_service,
                instances=instance_service,
                request_llm=llm,
                **kwargs,
            ),
            existing_workflow=instance_service.detail,
            audit=audit,
        )
        operator = {
            "operator_id": user.user_id,
            "display_name": user.display_name,
            "email": user.email,
            "role": "operator",
        }
        raw = _telegram_update(
            "Convert the attached file to an Excel workbook",
            update_id=10,
            user_id=int(sender),
            document={
                "file_id": "source-file-1",
                "file_name": filename,
                "mime_type": mime_type,
                "file_size": len(content),
            },
        )

        started = await dispatcher.handle(
            channel="TELEGRAM",
            raw=raw,
            operator=operator,
            templates=[],
            telegram_token="123:secret-token",
        )
        assert started.reason is None
        assert started.triggered
        instance_id = started.executions[0]
        run = await instance_service.detail(instance_id, user=user)
        assert run["instance"]["status"] == "PAUSED"
        assert run["pendingApproval"]["step"]["id"] == "gate_1"
        template = await template_service.get(run["instance"]["templateId"])
        assert template["reviewStatus"] == "PENDING"
        assert [step["type"] for step in template["steps"]] == [
            "trigger_telegram",
            "intake",
            "document",
            "telegram",
        ]
        assert fetch_calls == [("123:secret-token", "source-file-1")]
        assert read_calls == []
        staged_files = list(root.iterdir())
        assert len(staged_files) == 1

        paused_gate2 = await instance_service.respond(
            instance_id, approved=True, comments="Read the source.", user=user
        )
        assert paused_gate2["instance"]["status"] == "PAUSED"
        assert paused_gate2["pendingApproval"]["step"]["id"] == "gate_2"
        assert len(read_calls) == 1
        assert read_calls[0]["include_spreadsheet"] is True
        assert read_calls[0]["accepted"] == ["csv", "xlsx"]
        assert list(root.iterdir()) == []
        assert delivery.calls == []

        document_run = next(
            item for item in paused_gate2["stepRuns"] if item["stepId"] == "doc-1"
        )
        assert document_run["status"] == "COMPLETED"
        generated_path = Path(document_run["result"]["file"])
        assert generated_path.is_file()
        workbook = load_workbook(generated_path)
        try:
            assert workbook.sheetnames == [sheet_name]
            sheet = workbook[sheet_name]
            assert sheet.cell(row=1, column=1).value == sheet_name
            assert [sheet.cell(row=2, column=i + 1).value for i in range(len(headers))] == headers
            for row_index, expected in enumerate(rows, start=3):
                assert [
                    sheet.cell(row=row_index, column=i + 1).value
                    for i in range(len(expected))
                ] == expected
        finally:
            workbook.close()

        delivered = await instance_service.respond(
            instance_id, approved=True, comments="Send it.", user=user
        )
        assert delivered["instance"]["status"] == "COMPLETED"
        assert delivered["instance"]["finalStatus"] == "DELIVERED"
        assert len(delivery.calls) == 1
        call = delivery.calls[0]
        assert call["provider"] == "telegram"
        assert call["recipient"] == sender
        name, delivered_mime, data = call["attachments"][0]
        assert name.endswith(".xlsx")
        assert delivered_mime == XLSX_MIME
        assert data == generated_path.read_bytes()
    finally:
        await _remove_telegram_whitelist(db, sender)
        if generated_path is not None and generated_path.is_file():
            generated_path.unlink()


@pytest.mark.anyio
async def test_telegram_excel_clarifies_generates_xlsx_and_delivers_document(
    db, checkpointer, user
) -> None:
    sender = "777001"
    await _remove_telegram_whitelist(db, sender)
    await _add_telegram_whitelist(db, user, sender)
    generated_path: Path | None = None
    try:
        llm = _SelectorLlm()
        audit = AuditService(PostgresAuditRepository(db))
        templates = TemplateRepo(db)
        instances = InstanceRepo(db)
        document_service = DocumentService(DocumentRepo(db), llm, audit)
        delivery = _RecordingDelivery()
        outbox = DeliveryOutbox(db, delivery)
        whitelist = WhitelistStore(db)
        engine = WorkflowEngine(
            checkpointer=checkpointer,
            llm=llm,
            vault=None,
            document_service=document_service,
            delivery=delivery,
            outbox=outbox,
            whitelist=whitelist,
        )
        template_service = TemplateService(db, templates, llm, audit)
        instance_service = InstanceService(
            db,
            templates,
            instances,
            engine,
            llm,
            vault=object(),
            audit=audit,
        )
        dispatcher = IngressDispatcher(
            workspace_id=str(get_workflow_settings().workspace_id),
            gate=IngressGate(whitelist, audit=audit, workspace_id=str(get_workflow_settings().workspace_id)),
            templates=lambda _operator: template_service.list({"is_active": "true"}),
            start_workflow=instance_service.start,
            start_request=lambda **kwargs: start_request(
                templates=template_service,
                instances=instance_service,
                request_llm=llm,
                **kwargs,
            ),
            existing_workflow=instance_service.detail,
            audit=audit,
        )
        operator = {
            "operator_id": user.user_id,
            "display_name": user.display_name,
            "email": user.email,
            "role": "operator",
        }

        first = await dispatcher.handle(
            channel="TELEGRAM",
            raw=_telegram_update("Create an Excel sheet", update_id=1),
            operator=operator,
            templates=[],
        )
        assert first.reason == "CLARIFICATION"
        assert first.clarification and "columns" in first.clarification.lower()
        assert first.triggered == []

        second = await dispatcher.handle(
            channel="TELEGRAM",
            raw=_telegram_update(
                "Columns: Name, Age. Rows: Ali, 30; Siti, 25",
                update_id=2,
            ),
            operator=operator,
            templates=[],
        )
        assert second.reason is None
        assert second.triggered
        instance_id = second.executions[0]
        run = await instance_service.detail(instance_id, user=user)
        assert run["instance"]["status"] == "PAUSED"
        template_id = run["instance"]["templateId"]
        template = await template_service.get(template_id)
        assert template["reviewStatus"] == "PENDING"
        assert template["isActive"] is False

        paused_gate2 = await instance_service.respond(
            instance_id, approved=True, comments="Run the draft.", user=user
        )
        assert paused_gate2["instance"]["status"] == "PAUSED"
        assert paused_gate2["pendingApproval"]["step"]["id"] == "gate_2"
        assert delivery.calls == []

        document_run = next(
            item for item in paused_gate2["stepRuns"] if item["stepId"] == "doc-1"
        )
        assert document_run["status"] == "COMPLETED"
        generated_path = Path(document_run["result"]["file"])
        assert generated_path.is_file()
        assert generated_path.suffix == ".xlsx"
        workbook = load_workbook(generated_path)
        try:
            assert workbook.sheetnames == ["Sheet1"]
            sheet = workbook["Sheet1"]
            assert [sheet.cell(row=2, column=i).value for i in (1, 2)] == ["Name", "Age"]
            assert [sheet.cell(row=3, column=i).value for i in (1, 2)] == ["Ali", 30]
            assert [sheet.cell(row=4, column=i).value for i in (1, 2)] == ["Siti", 25]
        finally:
            workbook.close()

        preview = paused_gate2["pendingApproval"]["deliveries"][0]
        assert preview["allowed"] is True
        assert preview["recipient"] == sender
        assert preview["workflowDeliverables"] == [document_run["result"]["fileName"]]

        delivered = await instance_service.respond(
            instance_id, approved=True, comments="Send it.", user=user
        )
        assert delivered["instance"]["status"] == "COMPLETED"
        assert delivered["instance"]["finalStatus"] == "DELIVERED"
        assert len(delivery.calls) == 1
        call = delivery.calls[0]
        assert call["provider"] == "telegram"
        assert call["recipient"] == sender
        assert call["body"] == "Your Excel workbook is attached."
        name, mime_type, data = call["attachments"][0]
        assert name.endswith(".xlsx")
        assert mime_type == XLSX_MIME
        assert data == generated_path.read_bytes()
        ledger = await outbox.get(instance_id, "send-1")
        assert ledger is not None and ledger["status"] == "DELIVERED"
        # The delivery result records the generated file reference through the
        # same document step result; confirm its hash matches the stored bytes.
        assert document_run["result"]["documentHash"] == sha256_hex(data)
    finally:
        await _remove_telegram_whitelist(db, sender)
        if generated_path is not None and generated_path.is_file():
            generated_path.unlink()


def _cat_image_block(index: int) -> dict[str, Any]:
    image = Image.new("RGB", (120, 120), ((index * 50) % 255, 80, 140))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return {
        "data": base64.b64encode(buffer.getvalue()).decode("ascii"),
        "mimeType": "image/png",
        "width": 140,
        "height": 140,
        "alt": f"Cat photo {index + 1}",
        "source": "Wikimedia Commons",
        "sourceUrl": f"https://commons.wikimedia.org/wiki/File:Cat_{index + 1}.jpg",
        "license": "CC BY-SA 4.0",
        "licenseUrl": "https://creativecommons.org/licenses/by-sa/4.0/",
        "author": "Example Photographer",
        "description": f"A domestic cat photograph {index + 1}.",
    }


@pytest.mark.anyio
async def test_telegram_cat_image_request_approval_generates_and_delivers_xlsx(
    db, checkpointer, user, monkeypatch
) -> None:
    """Tests A-D and G: pending approval, resume, workbook inspection, delivery."""
    sender = "777003"
    await _remove_telegram_whitelist(db, sender)
    await _add_telegram_whitelist(db, user, sender)
    generated_path: Path | None = None
    try:
        llm = _SelectorLlm()
        audit = AuditService(PostgresAuditRepository(db))
        templates = TemplateRepo(db)
        instances = InstanceRepo(db)
        document_service = DocumentService(DocumentRepo(db), llm, audit)
        delivery = _RecordingDelivery()
        outbox = DeliveryOutbox(db, delivery)
        whitelist = WhitelistStore(db)
        engine = WorkflowEngine(
            checkpointer=checkpointer,
            llm=llm,
            vault=None,
            document_service=document_service,
            delivery=delivery,
            outbox=outbox,
            whitelist=whitelist,
        )
        template_service = TemplateService(db, templates, llm, audit)
        instance_service = InstanceService(
            db,
            templates,
            instances,
            engine,
            llm,
            vault=object(),
            audit=audit,
        )
        dispatcher = IngressDispatcher(
            workspace_id=str(get_workflow_settings().workspace_id),
            gate=IngressGate(
                whitelist,
                audit=audit,
                workspace_id=str(get_workflow_settings().workspace_id),
            ),
            templates=lambda _operator: template_service.list({"is_active": "true"}),
            start_workflow=instance_service.start,
            start_request=lambda **kwargs: start_request(
                templates=template_service,
                instances=instance_service,
                request_llm=llm,
                **kwargs,
            ),
            existing_workflow=instance_service.detail,
            audit=audit,
        )
        operator = {
            "operator_id": user.user_id,
            "display_name": user.display_name,
            "email": user.email,
            "role": "operator",
        }

        async def fake_fetch_images(request: dict[str, Any]) -> list[dict[str, Any]]:
            assert request["query"] == "cat"
            return [_cat_image_block(index) for index in range(3)]

        monkeypatch.setattr(image_source, "fetch_images_for_request", fake_fetch_images)

        started = await dispatcher.handle(
            channel="TELEGRAM",
            raw=_telegram_update(
                "Generate an Excel sheet containing images of cats.",
                update_id=20,
                user_id=int(sender),
            ),
            operator=operator,
            templates=[],
            telegram_token="123:secret-token",
        )
        assert started.reason is None
        assert started.triggered
        instance_id = started.executions[0]
        run = await instance_service.detail(instance_id, user=user)
        assert run["instance"]["status"] == "PAUSED"
        assert run["pendingApproval"]["step"]["id"] == "gate_1"
        assert delivery.calls == []
        assert not any(item["stepType"] == "document" for item in run["stepRuns"])

        paused_gate2 = await instance_service.respond(
            instance_id, approved=True, comments="Generate the workbook.", user=user
        )
        assert paused_gate2["instance"]["instanceId"] == instance_id
        assert paused_gate2["instance"]["status"] == "PAUSED"
        assert paused_gate2["pendingApproval"]["step"]["id"] == "gate_2"
        assert delivery.calls == []
        document_run = next(
            item for item in paused_gate2["stepRuns"] if item["stepId"] == "doc-1"
        )
        assert document_run["status"] == "COMPLETED"
        generated_path = Path(document_run["result"]["file"])
        assert generated_path.is_file()
        assert document_run["result"]["fileName"] == "cat_images.xlsx"
        assert document_run["result"]["mimeType"] == XLSX_MIME

        workbook = load_workbook(generated_path)
        try:
            assert workbook.sheetnames == ["Cat Images"]
            sheet = workbook["Cat Images"]
            assert len(sheet._images) == 3
            anchors = [
                (image.anchor._from.col, image.anchor._from.row)
                for image in sheet._images
            ]
            assert anchors == [(0, 2), (0, 3), (0, 4)]
            assert "Cat image 1" in str(sheet["B3"].value)
            assert sheet["C3"].value == "Wikimedia Commons"
            assert "CC BY-SA 4.0" in str(sheet["D3"].value)
            assert sheet.row_dimensions[3].height >= 100
            assert sheet.column_dimensions["A"].width >= 20
        finally:
            workbook.close()
        with zipfile.ZipFile(generated_path) as archive:
            names = archive.namelist()
            assert len([name for name in names if name.startswith("xl/media/")]) == 3
            rels = [
                name
                for name in names
                if name.startswith("xl/drawings/_rels/") and name.endswith(".rels")
            ]
            assert rels
            assert any(b"relationships/image" in archive.read(name) for name in rels)

        delivered = await instance_service.respond(
            instance_id, approved=True, comments="Send it.", user=user
        )
        assert delivered["instance"]["status"] == "COMPLETED"
        assert delivered["instance"]["finalStatus"] == "DELIVERED"
        assert len(delivery.calls) == 1
        call = delivery.calls[0]
        assert call["provider"] == "telegram"
        assert call["recipient"] == sender
        assert call["body"] == "Your cat images workbook is attached."
        name, mime_type, data = call["attachments"][0]
        assert name == "cat_images.xlsx"
        assert mime_type == XLSX_MIME
        assert data == generated_path.read_bytes()
        ledger = await outbox.get(instance_id, "send-1")
        assert ledger is not None and ledger["status"] == "DELIVERED"

        with pytest.raises(WorkflowError) as duplicate:
            await instance_service.respond(
                instance_id, approved=True, comments="Again", user=user
            )
        assert duplicate.value.status_code == 409
        assert len(delivery.calls) == 1
    finally:
        await _remove_telegram_whitelist(db, sender)
        if generated_path is not None and generated_path.is_file():
            generated_path.unlink()


# ---------------------------------------------------------------------------
# PDF, DOCX, CSV, PPTX, HTML and JSON through the full workflow
# ---------------------------------------------------------------------------

FORMAT_CASES = [
    (
        "PDF",
        "777101",
        "Generate a PDF.",
        "About quarterly expenses with totals and a summary table.",
    ),
    (
        "DOCX",
        "777102",
        "Create a Word document.",
        "Title: Meeting notes. Discuss the budget, risks and next steps.",
    ),
    (
        "CSV",
        "777103",
        "Generate a CSV.",
        "Columns: Name, Age and rows: Ali, 30; Siti, 25",
    ),
    (
        "PPTX",
        "777104",
        "Make a PowerPoint presentation.",
        "Three slides containing Overview, Details and Next steps.",
    ),
    (
        "HTML",
        "777105",
        "Create an HTML document.",
        "Title: Safety guide. Headings, paragraphs and a table about office safety.",
    ),
    (
        "JSON",
        "777106",
        "Put these details into a JSON file.",
        'Data: {"customer": {"name": "A. Rahman"}, "orders": [{"id": 1}]}',
    ),
]


def _document_stack(db, checkpointer, user, llm, delivery):
    audit = AuditService(PostgresAuditRepository(db))
    templates = TemplateRepo(db)
    instances = InstanceRepo(db)
    document_service = DocumentService(DocumentRepo(db), llm, audit)
    outbox = DeliveryOutbox(db, delivery)
    whitelist = WhitelistStore(db)
    engine = WorkflowEngine(
        checkpointer=checkpointer,
        llm=llm,
        vault=None,
        document_service=document_service,
        delivery=delivery,
        outbox=outbox,
        whitelist=whitelist,
    )
    template_service = TemplateService(db, templates, llm, audit)
    instance_service = InstanceService(
        db,
        templates,
        instances,
        engine,
        llm,
        vault=object(),
        audit=audit,
    )
    dispatcher = IngressDispatcher(
        workspace_id=str(get_workflow_settings().workspace_id),
        gate=IngressGate(
            whitelist,
            audit=audit,
            workspace_id=str(get_workflow_settings().workspace_id),
        ),
        templates=lambda _operator: template_service.list({"is_active": "true"}),
        start_workflow=instance_service.start,
        start_request=lambda **kwargs: start_request(
            templates=template_service,
            instances=instance_service,
            request_llm=llm,
            **kwargs,
        ),
        existing_workflow=instance_service.detail,
        audit=audit,
    )
    operator = {
        "operator_id": user.user_id,
        "display_name": user.display_name,
        "email": user.email,
        "role": "operator",
    }
    return SimpleNamespace(
        dispatcher=dispatcher,
        instance_service=instance_service,
        template_service=template_service,
        outbox=outbox,
        delivery=delivery,
        operator=operator,
    )


async def _clarify_and_start(
    stack,
    user: CurrentUser,
    *,
    fmt: str,
    initial: str,
    followup: str,
    sender: str,
) -> str:
    base_update = int(sender) % 10000
    first = await stack.dispatcher.handle(
        channel="TELEGRAM",
        raw=_telegram_update(initial, update_id=base_update, user_id=int(sender)),
        operator=stack.operator,
        templates=[],
    )
    assert first.reason == "CLARIFICATION"
    assert first.triggered == []
    assert first.executions == []
    assert first.clarification
    assert stack.delivery.calls == []

    second = await stack.dispatcher.handle(
        channel="TELEGRAM",
        raw=_telegram_update(
            followup, update_id=base_update + 1, user_id=int(sender)
        ),
        operator=stack.operator,
        templates=[],
    )
    assert second.reason is None
    assert second.triggered
    assert len(second.executions) == 1
    instance_id = second.executions[0]
    run = await stack.instance_service.detail(instance_id, user=user)
    assert run["instance"]["status"] == "PAUSED"
    assert run["pendingApproval"]["step"]["id"] == "gate_1"
    assert run["instance"]["input"]["_document_format"] == fmt

    template = await stack.template_service.get(run["instance"]["templateId"])
    assert template["reviewStatus"] == "PENDING"
    assert template["isActive"] is False
    document_steps = [step for step in template["steps"] if step["type"] == "document"]
    assert len(document_steps) == 1
    assert document_steps[0]["config"]["outputFormat"] == fmt
    telegram_steps = [step for step in template["steps"] if step["type"] == "telegram"]
    assert telegram_steps and telegram_steps[0]["config"]["attachGenerated"] is True
    return instance_id


def _assert_inspected_document(fmt: str, path: Path) -> None:
    assert path.suffix.lower() == "." + EXTENSION_BY_FORMAT[fmt].lower()
    data = path.read_bytes()
    assert data
    if fmt == "PDF":
        assert data.startswith(b"%PDF-")
        document = pymupdf.open(stream=data, filetype="pdf")
        try:
            assert document.page_count >= 1
            text = "\n".join(page.get_text() for page in document)
        finally:
            document.close()
        assert "Quarterly Expenses" in text
        assert "Summary" in text
    elif fmt == "DOCX":
        document = Document(str(path))
        texts = [p.text for p in document.paragraphs if p.text.strip()]
        assert any("Meeting notes" in text for text in texts)
        assert any("Summary" in text for text in texts)
    elif fmt == "CSV":
        with path.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))
        assert rows[0] == ["Name", "Age"]
        assert rows[1] == ["Ali", "30"]
        assert rows[2] == ["Siti", "25"]
    elif fmt == "PPTX":
        presentation = Presentation(str(path))
        assert len(presentation.slides) == 3
        text = "\n".join(
            shape.text_frame.text
            for slide in presentation.slides
            for shape in slide.shapes
            if shape.has_text_frame and shape.text_frame.text.strip()
        )
        assert "PowerPoint Presentation" in text
        assert "Overview" in text
    elif fmt == "HTML":
        markup = path.read_text(encoding="utf-8")
        assert markup.lower().startswith("<!doctype html>")
        assert "Safety guide" in markup
        assert "<table>" in markup
    elif fmt == "JSON":
        value = json.loads(path.read_text(encoding="utf-8"))
        assert value["title"] == "JSON Document"
        assert value["content"]["customer"]["name"] == "A. Rahman"
        assert value["content"]["orders"][0]["id"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fmt", "sender", "initial", "followup"),
    FORMAT_CASES,
    ids=[case[0] for case in FORMAT_CASES],
)
async def test_telegram_format_request_clarifies_generates_and_delivers(
    db, checkpointer, user, fmt, sender, initial, followup
) -> None:
    await _remove_telegram_whitelist(db, sender)
    await _add_telegram_whitelist(db, user, sender)
    generated_path: Path | None = None
    try:
        llm = _SelectorLlm()
        delivery = _RecordingDelivery()
        stack = _document_stack(db, checkpointer, user, llm, delivery)
        instance_id = await _clarify_and_start(
            stack,
            user,
            fmt=fmt,
            initial=initial,
            followup=followup,
            sender=sender,
        )

        paused_gate2 = await stack.instance_service.respond(
            instance_id, approved=True, comments="Generate the file.", user=user
        )
        assert paused_gate2["instance"]["status"] == "PAUSED"
        assert paused_gate2["pendingApproval"]["step"]["id"] == "gate_2"
        assert delivery.calls == []

        document_run = next(
            item for item in paused_gate2["stepRuns"] if item["stepId"] == "doc-1"
        )
        assert document_run["status"] == "COMPLETED"
        result = document_run["result"]
        assert result["format"] == fmt
        assert result["mimeType"] == MIME_BY_FORMAT[fmt]
        generated_path = Path(result["file"])
        assert generated_path.is_file()
        assert result["fileName"].lower().endswith(
            "." + EXTENSION_BY_FORMAT[fmt].lower()
        )
        assert result["documentHash"] == sha256_hex(generated_path.read_bytes())
        _assert_inspected_document(fmt, generated_path)

        preview = paused_gate2["pendingApproval"]["deliveries"][0]
        assert preview["allowed"] is True
        assert preview["recipient"] == sender
        assert preview["workflowDeliverables"] == [result["fileName"]]

        delivered = await stack.instance_service.respond(
            instance_id, approved=True, comments="Send the file.", user=user
        )
        assert delivered["instance"]["status"] == "COMPLETED"
        assert delivered["instance"]["finalStatus"] == "DELIVERED"
        assert len(delivery.calls) == 1
        call = delivery.calls[0]
        assert call["provider"] == "telegram"
        assert call["recipient"] == sender
        name, mime_type, data = call["attachments"][0]
        assert name.endswith("." + EXTENSION_BY_FORMAT[fmt].lower())
        assert mime_type == MIME_BY_FORMAT[fmt].split(";", 1)[0].strip()
        assert data == generated_path.read_bytes()
        ledger = await stack.outbox.get(instance_id, "send-1")
        assert ledger is not None and ledger["status"] == "DELIVERED"
    finally:
        await _remove_telegram_whitelist(db, sender)
        if generated_path is not None and generated_path.is_file():
            generated_path.unlink()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fmt", "sender", "initial", "followup"),
    FORMAT_CASES,
    ids=[case[0] for case in FORMAT_CASES],
)
async def test_telegram_format_gate1_rejection_prevents_generation(
    db, checkpointer, user, monkeypatch, fmt, sender, initial, followup
) -> None:
    await _remove_telegram_whitelist(db, sender)
    await _add_telegram_whitelist(db, user, sender)
    try:
        compiled: list[dict[str, Any]] = []

        def should_not_compile(**kwargs: Any):
            compiled.append(kwargs)
            raise AssertionError("Rejected request must not invoke a generator")

        monkeypatch.setattr(
            "src.workflow.document_service.compile_custom_document",
            should_not_compile,
        )
        llm = _SelectorLlm()
        delivery = _RecordingDelivery()
        stack = _document_stack(db, checkpointer, user, llm, delivery)
        instance_id = await _clarify_and_start(
            stack,
            user,
            fmt=fmt,
            initial=initial,
            followup=followup,
            sender=sender,
        )

        rejected = await stack.instance_service.respond(
            instance_id, approved=False, comments="Do not generate.", user=user
        )
        assert rejected["instance"]["status"] == "REJECTED"
        assert rejected["instance"]["finalStatus"] == "REJECTED_GATE1"
        assert compiled == []
        assert delivery.calls == []
        assert await stack.outbox.get(instance_id, "send-1") is None
        assert not any(
            run.get("stepType") == "document" for run in rejected["stepRuns"]
        )
    finally:
        await _remove_telegram_whitelist(db, sender)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fmt", "sender", "initial", "followup"),
    FORMAT_CASES,
    ids=[case[0] for case in FORMAT_CASES],
)
async def test_telegram_format_generator_failure_fails_without_delivery(
    db, checkpointer, user, monkeypatch, fmt, sender, initial, followup
) -> None:
    await _remove_telegram_whitelist(db, sender)
    await _add_telegram_whitelist(db, user, sender)
    try:
        def generator_boom(*args: Any, **kwargs: Any):
            raise DocumentError(
                "DOCUMENT_GENERATION_FAILED", "Simulated generator failure."
            )

        monkeypatch.setattr(
            "src.workflow.document_service.compile_custom_document",
            generator_boom,
        )
        llm = _SelectorLlm()
        delivery = _RecordingDelivery()
        stack = _document_stack(db, checkpointer, user, llm, delivery)
        instance_id = await _clarify_and_start(
            stack,
            user,
            fmt=fmt,
            initial=initial,
            followup=followup,
            sender=sender,
        )

        failed = await stack.instance_service.respond(
            instance_id, approved=True, comments="Generate the file.", user=user
        )
        assert failed["instance"]["status"] == "FAILED"
        assert failed["instance"]["finalStatus"] == "FAILED"
        assert failed["instance"]["failureCode"] == "DOCUMENT_GENERATION_FAILED"
        runs = {run["stepId"]: run for run in failed["stepRuns"]}
        assert runs["doc-1"]["status"] == "FAILED"
        assert runs["doc-1"]["result"]["reason"] == "DOCUMENT_GENERATION_FAILED"
        assert "send-1" not in runs
        assert delivery.calls == []
        assert await stack.outbox.get(instance_id, "send-1") is None
    finally:
        await _remove_telegram_whitelist(db, sender)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fmt", "sender", "initial", "followup"),
    FORMAT_CASES,
    ids=[case[0] for case in FORMAT_CASES],
)
async def test_telegram_format_storage_failure_fails_without_delivery(
    db, checkpointer, user, monkeypatch, fmt, sender, initial, followup
) -> None:
    await _remove_telegram_whitelist(db, sender)
    await _add_telegram_whitelist(db, user, sender)
    try:
        def storage_boom(*args: Any, **kwargs: Any):
            raise DocumentError(
                "DOCUMENT_STORAGE_FAILED", "Simulated storage failure."
            )

        monkeypatch.setattr("src.workflow.document_service.store_file", storage_boom)
        llm = _SelectorLlm()
        delivery = _RecordingDelivery()
        stack = _document_stack(db, checkpointer, user, llm, delivery)
        instance_id = await _clarify_and_start(
            stack,
            user,
            fmt=fmt,
            initial=initial,
            followup=followup,
            sender=sender,
        )

        failed = await stack.instance_service.respond(
            instance_id, approved=True, comments="Generate the file.", user=user
        )
        assert failed["instance"]["status"] == "FAILED"
        assert failed["instance"]["finalStatus"] == "FAILED"
        assert failed["instance"]["failureCode"] == "DOCUMENT_STORAGE_FAILED"
        runs = {run["stepId"]: run for run in failed["stepRuns"]}
        assert runs["doc-1"]["status"] == "FAILED"
        assert runs["doc-1"]["result"]["reason"] == "DOCUMENT_STORAGE_FAILED"
        assert "send-1" not in runs
        assert delivery.calls == []
        assert await stack.outbox.get(instance_id, "send-1") is None
    finally:
        await _remove_telegram_whitelist(db, sender)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fmt", "sender", "initial", "followup"),
    FORMAT_CASES,
    ids=[case[0] for case in FORMAT_CASES],
)
async def test_telegram_format_delivery_failure_never_reports_delivered(
    db, checkpointer, user, fmt, sender, initial, followup
) -> None:
    await _remove_telegram_whitelist(db, sender)
    await _add_telegram_whitelist(db, user, sender)
    generated_path: Path | None = None
    try:
        llm = _SelectorLlm()
        delivery = _RecordingDelivery(
            DeliveryError(
                "TELEGRAM_DELIVERY_FAILED",
                "Telegram did not accept the message.",
                retryable=False,
            )
        )
        stack = _document_stack(db, checkpointer, user, llm, delivery)
        instance_id = await _clarify_and_start(
            stack,
            user,
            fmt=fmt,
            initial=initial,
            followup=followup,
            sender=sender,
        )

        paused_gate2 = await stack.instance_service.respond(
            instance_id, approved=True, comments="Generate the file.", user=user
        )
        assert paused_gate2["pendingApproval"]["step"]["id"] == "gate_2"
        document_run = next(
            item for item in paused_gate2["stepRuns"] if item["stepId"] == "doc-1"
        )
        generated_path = Path(document_run["result"]["file"])
        assert generated_path.is_file()
        _assert_inspected_document(fmt, generated_path)

        failed = await stack.instance_service.respond(
            instance_id, approved=True, comments="Send the file.", user=user
        )
        assert failed["instance"]["status"] == "FAILED"
        assert failed["instance"]["finalStatus"] == "FAILED"
        assert failed["instance"]["failureCode"] == "TELEGRAM_DELIVERY_FAILED"
        send_run = next(
            run for run in failed["stepRuns"] if run["stepId"] == "send-1"
        )
        assert send_run["status"] == "FAILED"
        assert send_run["result"]["reason"] == "TELEGRAM_DELIVERY_FAILED"
        assert len(delivery.calls) == 1
        call = delivery.calls[0]
        name, mime_type, data = call["attachments"][0]
        assert name.endswith("." + EXTENSION_BY_FORMAT[fmt].lower())
        assert mime_type == MIME_BY_FORMAT[fmt].split(";", 1)[0].strip()
        assert data == generated_path.read_bytes()
        ledger = await stack.outbox.get(instance_id, "send-1")
        assert ledger is not None
        assert ledger["status"] == "FAILED"
        assert ledger["last_error"] == "TELEGRAM_DELIVERY_FAILED"
    finally:
        await _remove_telegram_whitelist(db, sender)
        if generated_path is not None and generated_path.is_file():
            generated_path.unlink()


async def _prepare_pdf_source(monkeypatch, tmp_path: Path) -> bytes:
    root = tmp_path / "inbound-source"
    root.mkdir()
    monkeypatch.setattr(inbound_staging, "inbound_root", lambda: root)
    content = _pdf_source_bytes()

    async def fake_fetch(token: str, file_id: str) -> bytes:
        return content

    monkeypatch.setattr("src.ingress.sources.fetch_telegram_file", fake_fetch)
    return content


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("instruction", "sender"),
    [
        ("summarise this for me into pdf", "777211"),
        ("Summarise this for me into PDF", "777212"),
    ],
)
async def test_telegram_pdf_upload_summary_into_pdf_generates_and_delivers(
    db, checkpointer, user, tmp_path, monkeypatch, instruction, sender
) -> None:
    await _remove_telegram_whitelist(db, sender)
    await _add_telegram_whitelist(db, user, sender)
    content = await _prepare_pdf_source(monkeypatch, tmp_path)
    replies: list[dict[str, Any]] = []

    async def fake_send_telegram(**kwargs: Any) -> None:
        replies.append(kwargs)

    monkeypatch.setattr(
        "src.integrations.telegram.send_telegram", fake_send_telegram
    )
    generated_path: Path | None = None
    try:
        llm = _SourceSummaryLlm()
        delivery = _RecordingDelivery()
        stack = _document_stack(db, checkpointer, user, llm, delivery)
        base = int(sender) % 10000
        uploaded = await stack.dispatcher.handle(
            channel="TELEGRAM",
            raw=_telegram_update(
                "",
                update_id=base,
                user_id=int(sender),
                document={
                    "file_id": "indass-file-1",
                    "file_name": "IndAss Ethics.pdf",
                    "mime_type": "application/pdf",
                    "file_size": len(content),
                },
            ),
            operator=stack.operator,
            templates=[],
            telegram_token="123:secret-token",
        )
        assert uploaded.reason == "CLARIFICATION"
        assert uploaded.triggered == []
        assert uploaded.clarification
        assert "Excel" not in uploaded.clarification
        assert "attached file" in uploaded.clarification.lower()
        assert len(replies) == 1
        assert replies[0]["text"] == uploaded.clarification
        assert replies[0]["chat_id"] == sender

        started = await stack.dispatcher.handle(
            channel="TELEGRAM",
            raw=_telegram_update(
                instruction, update_id=base + 1, user_id=int(sender)
            ),
            operator=stack.operator,
            templates=[],
        )
        assert started.reason is None
        assert started.triggered
        assert started.clarification is None
        assert len(started.executions) == 1
        instance_id = started.executions[0]
        run = await stack.instance_service.detail(instance_id, user=user)
        assert run["instance"]["status"] == "PAUSED"
        assert run["pendingApproval"]["step"]["id"] == "gate_1"
        assert run["instance"]["input"]["_document_format"] == "PDF"
        assert "_document_payload" not in run["instance"]["input"]
        template = await stack.template_service.get(run["instance"]["templateId"])
        assert [step["type"] for step in template["steps"]] == [
            "trigger_telegram",
            "intake",
            "document",
            "telegram",
        ]
        assert template["reviewStatus"] == "PENDING"
        assert template["isActive"] is False
        assert delivery.calls == []

        paused_gate2 = await stack.instance_service.respond(
            instance_id, approved=True, comments="Read the source PDF.", user=user
        )
        assert paused_gate2["instance"]["status"] == "PAUSED"
        assert paused_gate2["pendingApproval"]["step"]["id"] == "gate_2"
        assert delivery.calls == []
        runs = {item["stepId"]: item for item in paused_gate2["stepRuns"]}
        assert runs["intake-1"]["status"] == "COMPLETED"
        assert runs["doc-1"]["status"] == "COMPLETED"
        result = runs["doc-1"]["result"]
        assert result["format"] == "PDF"
        assert result["mimeType"] == MIME_BY_FORMAT["PDF"].split(";", 1)[0].strip()
        assert result["fileName"].lower().endswith(".pdf")
        generated_path = Path(result["file"])
        assert generated_path.is_file()
        generated_bytes = generated_path.read_bytes()
        assert generated_bytes.startswith(b"%PDF-")
        assert result["documentHash"] == sha256_hex(generated_bytes)
        assert resolve_stored_path(result["storagePath"]).is_file()
        document = pymupdf.open(stream=generated_bytes, filetype="pdf")
        try:
            text = "\n".join(page.get_text() for page in document)
        finally:
            document.close()
        assert "IndAss Ethics Summary" in text
        assert "academic integrity" in text
        assert any("academic integrity" in prompt.lower() for prompt in llm.prompts)

        delivered = await stack.instance_service.respond(
            instance_id, approved=True, comments="Send the PDF.", user=user
        )
        assert delivered["instance"]["status"] == "COMPLETED"
        assert delivered["instance"]["finalStatus"] == "DELIVERED"
        assert len(delivery.calls) == 1
        call = delivery.calls[0]
        assert call["provider"] == "telegram"
        assert call["recipient"] == sender
        name, mime_type, data = call["attachments"][0]
        assert name.lower().endswith(".pdf")
        assert mime_type == "application/pdf"
        assert data == generated_bytes
        ledger = await stack.outbox.get(instance_id, "send-1")
        assert ledger is not None and ledger["status"] == "DELIVERED"
    finally:
        await _remove_telegram_whitelist(db, sender)
        if generated_path is not None and generated_path.is_file():
            generated_path.unlink()


@pytest.mark.anyio
async def test_telegram_format_conflict_odf_and_pdf_answers_resolve(
    db, checkpointer, user
) -> None:
    sender = "777213"
    await _remove_telegram_whitelist(db, sender)
    await _add_telegram_whitelist(db, user, sender)
    generated_path: Path | None = None
    try:
        llm = _SelectorLlm()
        delivery = _RecordingDelivery()
        stack = _document_stack(db, checkpointer, user, llm, delivery)
        first = await stack.dispatcher.handle(
            channel="TELEGRAM",
            raw=_telegram_update(
                "Create a PDF and DOCX report about expenses",
                update_id=1,
                user_id=int(sender),
            ),
            operator=stack.operator,
            templates=[],
        )
        assert first.reason == "CLARIFICATION"
        assert first.clarification == AMBIGUOUS_FORMAT_MESSAGE
        assert first.triggered == []

        unsupported = await stack.dispatcher.handle(
            channel="TELEGRAM",
            raw=_telegram_update("odf", update_id=2, user_id=int(sender)),
            operator=stack.operator,
            templates=[],
        )
        assert unsupported.reason == "CLARIFICATION"
        assert unsupported.clarification == UNSUPPORTED_FORMAT_MESSAGE
        assert unsupported.triggered == []
        pending_key = (
            str(get_workflow_settings().workspace_id),
            user.user_id,
            "TELEGRAM",
            sender,
        )
        stored = stack.dispatcher._pending.get(pending_key)
        assert stored is not None
        assert stored.question == AMBIGUOUS_FORMAT_MESSAGE

        resolved = await stack.dispatcher.handle(
            channel="TELEGRAM",
            raw=_telegram_update("pdf", update_id=3, user_id=int(sender)),
            operator=stack.operator,
            templates=[],
            claim_id="claim-conflict-resolve-1",
        )
        assert resolved.reason is None
        assert resolved.triggered
        assert resolved.clarification is None
        assert len(resolved.executions) == 1
        instance_id = resolved.executions[0]
        assert stack.dispatcher._pending.get(pending_key) is None
        run = await stack.instance_service.detail(instance_id, user=user)
        assert run["instance"]["input"]["_document_format"] == "PDF"
        template = await stack.template_service.get(run["instance"]["templateId"])
        doc_step = next(step for step in template["steps"] if step["type"] == "document")
        assert doc_step["config"]["outputFormat"] == "PDF"

        replayed = await stack.dispatcher.handle(
            channel="TELEGRAM",
            raw=_telegram_update("pdf", update_id=3, user_id=int(sender)),
            operator=stack.operator,
            templates=[],
            claim_id="claim-conflict-resolve-1",
        )
        assert replayed.executions == [instance_id]
        assert replayed.clarification is None

        paused_gate2 = await stack.instance_service.respond(
            instance_id, approved=True, comments="Generate the PDF.", user=user
        )
        document_run = next(
            item for item in paused_gate2["stepRuns"] if item["stepId"] == "doc-1"
        )
        generated_path = Path(document_run["result"]["file"])
        assert generated_path.is_file()
        assert document_run["result"]["format"] == "PDF"
    finally:
        await _remove_telegram_whitelist(db, sender)
        if generated_path is not None and generated_path.is_file():
            generated_path.unlink()


@pytest.mark.anyio
async def test_telegram_new_pdf_request_does_not_inherit_pending_excel_clarification(
    db, checkpointer, user, tmp_path, monkeypatch
) -> None:
    sender = "777214"
    await _remove_telegram_whitelist(db, sender)
    await _add_telegram_whitelist(db, user, sender)
    content = await _prepare_pdf_source(monkeypatch, tmp_path)

    async def fake_send_telegram(**kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        "src.integrations.telegram.send_telegram", fake_send_telegram
    )
    generated_path: Path | None = None
    try:
        llm = _SourceSummaryLlm()
        delivery = _RecordingDelivery()
        stack = _document_stack(db, checkpointer, user, llm, delivery)
        excel = await stack.dispatcher.handle(
            channel="TELEGRAM",
            raw=_telegram_update(
                "Create an Excel sheet", update_id=1, user_id=int(sender)
            ),
            operator=stack.operator,
            templates=[],
        )
        assert excel.reason == "CLARIFICATION"
        assert excel.clarification and "columns" in excel.clarification.lower()

        pdf = await stack.dispatcher.handle(
            channel="TELEGRAM",
            raw=_telegram_update(
                "summarise this for me into pdf",
                update_id=2,
                user_id=int(sender),
                document={
                    "file_id": "indass-file-2",
                    "file_name": "IndAss Ethics.pdf",
                    "mime_type": "application/pdf",
                    "file_size": len(content),
                },
            ),
            operator=stack.operator,
            templates=[],
            telegram_token="123:secret-token",
        )
        assert pdf.reason is None
        assert pdf.triggered
        assert pdf.clarification is None
        assert len(pdf.executions) == 1
        instance_id = pdf.executions[0]
        run = await stack.instance_service.detail(instance_id, user=user)
        assert run["instance"]["input"]["_document_format"] == "PDF"
        template = await stack.template_service.get(run["instance"]["templateId"])
        assert [step["type"] for step in template["steps"]] == [
            "trigger_telegram",
            "intake",
            "document",
            "telegram",
        ]
        pending_key = (
            str(get_workflow_settings().workspace_id),
            user.user_id,
            "TELEGRAM",
            sender,
        )
        assert stack.dispatcher._pending.get(pending_key) is None

        paused_gate2 = await stack.instance_service.respond(
            instance_id, approved=True, comments="Read the uploaded PDF.", user=user
        )
        document_run = next(
            item for item in paused_gate2["stepRuns"] if item["stepId"] == "doc-1"
        )
        generated_path = Path(document_run["result"]["file"])
        assert document_run["result"]["format"] == "PDF"
        document = pymupdf.open(stream=generated_path.read_bytes(), filetype="pdf")
        try:
            text = "\n".join(page.get_text() for page in document)
        finally:
            document.close()
        assert "academic integrity" in text
    finally:
        await _remove_telegram_whitelist(db, sender)
        if generated_path is not None and generated_path.is_file():
            generated_path.unlink()


@pytest.mark.anyio
async def test_telegram_consecutive_pdf_docx_xlsx_requests_stay_independent(
    db, checkpointer, user
) -> None:
    sender = "777215"
    await _remove_telegram_whitelist(db, sender)
    await _add_telegram_whitelist(db, user, sender)
    try:
        llm = _SelectorLlm()
        delivery = _RecordingDelivery()
        stack = _document_stack(db, checkpointer, user, llm, delivery)
        requests = [
            ("Create a PDF report about expenses and totals", "PDF"),
            ("Create a Word document about safety and training", "DOCX"),
            (
                "Create an Excel workbook containing columns Name, Age "
                "and rows: Ali, 30",
                "XLSX",
            ),
        ]
        executions: list[str] = []
        for index, (text, fmt) in enumerate(requests, start=1):
            outcome = await stack.dispatcher.handle(
                channel="TELEGRAM",
                raw=_telegram_update(
                    text, update_id=index, user_id=int(sender)
                ),
                operator=stack.operator,
                templates=[],
            )
            assert outcome.reason is None, text
            assert outcome.triggered, text
            assert outcome.clarification is None, text
            assert len(outcome.executions) == 1, text
            instance_id = outcome.executions[0]
            executions.append(instance_id)
            run = await stack.instance_service.detail(instance_id, user=user)
            assert run["instance"]["input"]["_document_format"] == fmt, text
            template = await stack.template_service.get(
                run["instance"]["templateId"]
            )
            doc_step = next(
                step for step in template["steps"] if step["type"] == "document"
            )
            assert doc_step["config"]["outputFormat"] == fmt, text
        assert len(set(executions)) == 3
    finally:
        await _remove_telegram_whitelist(db, sender)
