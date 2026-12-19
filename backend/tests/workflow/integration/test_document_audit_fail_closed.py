"""Document library writes must fail closed when their audit row cannot commit."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import docx
import pytest
from fastapi import UploadFile

from src.security.models import CurrentUser
from src.workflow.document_repo import DocumentRepo
from src.workflow.document_routes import (
    TestGenerateBody as GenerateBody,
    delete_generated_document,
    delete_template,
    test_generate as generate_document,
    upload_template,
)
from src.workflow.document_service import DocumentService
from tests.workflow.test_document_engine import managed  # noqa: F401  (fixture)

pytestmark = pytest.mark.integration


class _FailingAudit:
    async def log_event(self, **kwargs: Any) -> None:
        raise RuntimeError("audit unavailable")


class _RecordingAudit:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def log_event(self, **kwargs: Any) -> None:
        self.events.append(kwargs)


def _docx_template() -> bytes:
    document = docx.Document()
    document.add_paragraph("Customer: {{customer_name}}")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _context(service: DocumentService) -> Any:
    return SimpleNamespace(document_service=service)


async def _count(db, sql: str, params: tuple[Any, ...]) -> int:
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(sql, params)
            row = await cur.fetchone()
    return int(row[0]) if row else 0


@pytest.mark.anyio
async def test_upload_audit_failure_rolls_back_and_removes_the_file(
    db, managed: Path, user: CurrentUser
) -> None:
    service = DocumentService(DocumentRepo(db), None)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError):
        await upload_template(
            user=user,
            audit=_FailingAudit(),
            context=_context(service),
            file=UploadFile(
                filename="audit-fail.docx", file=io.BytesIO(_docx_template())
            ),
            scope="PERSONAL",
            name="audit-fail-upload",
            description=None,
            db=db,
        )

    assert (
        await _count(
            db,
            "SELECT count(*) FROM document_templates WHERE name = %s",
            ("audit-fail-upload",),
        )
        == 0
    )
    assert list(managed.rglob("*.docx")) == []


@pytest.mark.anyio
async def test_test_generate_audit_failure_rolls_back_and_removes_the_file(
    db, managed: Path, user: CurrentUser
) -> None:
    repo = DocumentRepo(db)
    service = DocumentService(repo, None)  # type: ignore[arg-type]
    template = await service.upload_template(
        user,
        filename="invoice.docx",
        data=_docx_template(),
        scope="PERSONAL",
        name="audit-fail-template",
    )
    template_id = str(template["id"])
    try:
        with pytest.raises(RuntimeError):
            await generate_document(
                GenerateBody(
                    templateId=template_id,
                    values={"customer_name": "ACME"},
                    name="audit-fail-generated",
                ),
                user=user,
                audit=_FailingAudit(),
                context=_context(service),
                db=db,
            )

        assert (
            await _count(
                db,
                "SELECT count(*) FROM generated_documents WHERE template_id = %s",
                (template_id,),
            )
            == 0
        )
        generated_dir = managed / "generated"
        assert not generated_dir.exists() or [
            path for path in generated_dir.rglob("*") if path.is_file()
        ] == []
    finally:
        await service.delete_template(template_id, user)


@pytest.mark.anyio
async def test_delete_generated_audit_failure_keeps_the_row_and_file(
    db, managed: Path, user: CurrentUser
) -> None:
    repo = DocumentRepo(db)
    service = DocumentService(repo, None)  # type: ignore[arg-type]
    template = await service.upload_template(
        user,
        filename="invoice.docx",
        data=_docx_template(),
        scope="PERSONAL",
        name="audit-delete-generated-template",
    )
    template_id = str(template["id"])
    generated = await service.test_generate(
        user,
        template_id=template_id,
        values={"customer_name": "ACME"},
        name="audit-delete-generated",
    )
    document_id = str(generated["id"])
    storage = str(generated["storagePath"])
    try:
        with pytest.raises(RuntimeError):
            await delete_generated_document(
                document_id,
                user,
                _FailingAudit(),
                _context(service),
                db,
            )

        assert (await repo.generated_row(document_id)) is not None
        assert (managed / storage).is_file()

        await delete_generated_document(
            document_id,
            user,
            _RecordingAudit(),
            _context(service),
            db,
        )
        assert (await repo.generated_row(document_id)) is None
        assert not (managed / storage).exists()
    finally:
        if (await repo.generated_row(document_id)) is not None:
            await service.delete_generated(document_id, user)
        if (await repo.template_row(template_id)) is not None:
            await service.delete_template(template_id, user)


@pytest.mark.anyio
async def test_delete_template_audit_failure_keeps_the_row_and_file(
    db, managed: Path, user: CurrentUser
) -> None:
    repo = DocumentRepo(db)
    service = DocumentService(repo, None)  # type: ignore[arg-type]
    template = await service.upload_template(
        user,
        filename="invoice.docx",
        data=_docx_template(),
        scope="PERSONAL",
        name="audit-delete-template",
    )
    template_id = str(template["id"])
    storage = str(template["storagePath"])
    try:
        with pytest.raises(RuntimeError):
            await delete_template(
                template_id,
                user,
                _FailingAudit(),
                _context(service),
                db,
            )

        assert (await repo.template_row(template_id)) is not None
        assert (managed / storage).is_file()

        await delete_template(
            template_id,
            user,
            _RecordingAudit(),
            _context(service),
            db,
        )
        assert (await repo.template_row(template_id)) is None
        assert not (managed / storage).exists()
    finally:
        if (await repo.template_row(template_id)) is not None:
            await service.delete_template(template_id, user)
