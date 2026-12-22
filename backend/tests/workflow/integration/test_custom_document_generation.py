"""Phase 7 - live custom-format document generation through a run.

Real PostgreSQL, the real checkpointer, the real DOCX/XLSX compilers, the real
audit chain and the real document service. Only the model is a stub, because an
integration test must not need a model server.

Covered:

* a `CUSTOM_FORMAT` DOCX and XLSX step reach `COMPLETED` with a parseable file
  whose title, headers and rows hold the run's data (Phase 7 A/B),
* the run records `AI_CONTENT_GENERATED` after `GATE1_APPROVED` and before
  `DOCUMENT_GENERATED`, with a hash and a length but never the content,
* the stored file is the one the document service serves for download,
* an answer that copies the prompt's example is replaced by the grounded case
  data, and a stopped model degrades without a false AI status.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import docx
import pytest
from openpyxl import load_workbook

from src.ai_intent.llm import LlmUnavailable
from src.audit.catalogue import AuditAction, find_forbidden_keys
from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.standardization.utils import sha256_hex
from src.workflow.context import build_workflow_context
from src.workflow.documents import MIME_BY_FORMAT
from src.workflow.schemas import WorkflowStep

pytestmark = pytest.mark.integration

A = AuditAction
CASE = {"complainant": "A. Rahman", "issue": "blocked drain"}
DOCX_PAYLOAD = {
    "title": "Complaint report",
    "content": "A. Rahman reported a blocked drain.",
}
XLSX_PAYLOAD = {
    "title": "Complaint summary",
    "headers": ["Complainant", "Issue"],
    "rows": [["A. Rahman", "blocked drain"]],
}


class _JsonLlm:
    """Answers the document step with the JSON a test chose."""

    model_name = "stub-custom-model"

    def __init__(self, payload: Any = None, *, unavailable: bool = False) -> None:
        self.payload = payload
        self.unavailable = unavailable
        self.prompts: list[str] = []

    async def generate_json(self, prompt: str, **_kwargs: Any) -> Any:
        self.prompts.append(prompt)
        if self.unavailable:
            raise LlmUnavailable("OLLAMA_UNAVAILABLE")
        return self.payload

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        return "stub text"

    async def health(self) -> dict[str, Any]:
        return {"reachable": True, "models": [self.model_name]}


@pytest.fixture
def document_stack(db, checkpointer):
    """The app's own wiring, so the document library is available."""

    def make(llm: _JsonLlm):
        audit = AuditService(PostgresAuditRepository(db))
        return build_workflow_context(db, checkpointer, audit=audit, llm=llm)

    return make


def _custom_steps(fmt: str) -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="doc-1",
            name="Write the report",
            type="document",
            config={
                "templateId": "CUSTOM_FORMAT",
                "outputFormat": fmt,
                "outputScope": "PERSONAL",
                "filenamePattern": f"Phase7_custom_{fmt.lower()}",
                "instructions": "Summarise the complaint in plain language.",
            },
        ),
    ]


async def _run_to_document(document_stack, user, fmt: str, llm: _JsonLlm):
    """Start a run, approve Gate 1 and return it paused at Gate 2."""
    stack = document_stack(llm)
    created = await stack.template_service.create(f"Phase 7 custom {fmt}", _custom_steps(fmt), user)
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    started = await stack.instance_service.start(
        template_id=template["templateId"], case_input=dict(CASE), user=user
    )
    instance_id = started["instance"]["instanceId"]
    paused = await stack.instance_service.respond(
        instance_id, approved=True, comments="Run it.", user=user
    )
    return stack, instance_id, paused


async def _audit_rows(db, execution_id: str) -> list[tuple[str, Any]]:
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT action, details FROM audit_events "
                "WHERE execution_id = %s ORDER BY seq",
                (execution_id,),
            )
            return list(await cur.fetchall())


def _cleanup(path: Path | None) -> None:
    if path is not None and path.is_file():
        path.unlink()


@pytest.mark.anyio
async def test_a_custom_docx_run_generates_a_report_and_records_the_ai(
    document_stack, db, user
) -> None:
    stack, instance_id, paused = await _run_to_document(
        document_stack, user, "DOCX", _JsonLlm(DOCX_PAYLOAD)
    )
    path: Path | None = None
    try:
        run = next(item for item in paused["stepRuns"] if item["stepId"] == "doc-1")
        result = run["result"]
        assert run["status"] == "COMPLETED"
        assert result["usedAi"] is True
        assert result["model"] == "stub-custom-model"

        path = Path(result["file"])
        assert path.is_file()
        assert path.suffix == ".docx"
        assert result["bytes"] == path.stat().st_size
        assert result["documentHash"] == sha256_hex(path.read_bytes())

        document = docx.Document(str(path))
        texts = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
        assert texts[0] == DOCX_PAYLOAD["title"]
        assert DOCX_PAYLOAD["content"] in texts

        rows = await _audit_rows(db, instance_id)
        actions = [row[0] for row in rows]
        details = next(row[1] for row in rows if row[0] == A.AI_CONTENT_GENERATED.value)
        answer = json.dumps(DOCX_PAYLOAD, ensure_ascii=False, sort_keys=True, default=str)
        assert actions.count(A.DOCUMENT_GENERATED.value) == 1
        assert actions.index(A.GATE1_APPROVED.value) < actions.index(
            A.AI_CONTENT_GENERATED.value
        )
        assert actions.index(A.AI_CONTENT_GENERATED.value) < actions.index(
            A.DOCUMENT_GENERATED.value
        )
        assert details["output_hash"] == sha256_hex(answer)
        assert details["output_chars"] == len(answer)
        assert details["model"] == "stub-custom-model"
        assert find_forbidden_keys(details) == []
        everything = json.dumps([row[1] for row in rows], default=str)
        assert CASE["complainant"] not in everything
        assert CASE["issue"] not in everything
        assert DOCX_PAYLOAD["content"] not in everything

        # The audit row names the mode, never the file: a file name can hold a
        # request subject, so it must not reach the trail.
        generated = next(row[1] for row in rows if row[0] == A.DOCUMENT_GENERATED.value)
        assert generated["naming_mode"] == "PATTERN"
        assert result["fileName"] not in json.dumps(generated)

        stored, name, media_type = await stack.instance_service.document(instance_id, "doc-1")
        assert stored.resolve() == path.resolve()
        assert name == path.name
        assert media_type == MIME_BY_FORMAT["DOCX"]
    finally:
        _cleanup(path)


@pytest.mark.anyio
async def test_a_custom_xlsx_run_generates_a_workbook_and_records_the_ai(
    document_stack, db, user
) -> None:
    stack, instance_id, paused = await _run_to_document(
        document_stack, user, "XLSX", _JsonLlm(XLSX_PAYLOAD)
    )
    path: Path | None = None
    try:
        run = next(item for item in paused["stepRuns"] if item["stepId"] == "doc-1")
        result = run["result"]
        assert run["status"] == "COMPLETED"
        assert result["usedAi"] is True
        assert result["model"] == "stub-custom-model"

        path = Path(result["file"])
        assert path.is_file()
        assert path.suffix == ".xlsx"
        assert result["bytes"] == path.stat().st_size

        workbook = load_workbook(path)
        sheet = workbook.active
        assert sheet.cell(row=1, column=1).value == XLSX_PAYLOAD["title"]
        assert sheet.cell(row=2, column=1).value == "Complainant"
        assert sheet.cell(row=2, column=2).value == "Issue"
        assert sheet.cell(row=3, column=1).value == CASE["complainant"]
        assert sheet.cell(row=3, column=2).value == CASE["issue"]

        rows = await _audit_rows(db, instance_id)
        actions = [row[0] for row in rows]
        assert actions.count(A.AI_CONTENT_GENERATED.value) == 1
        assert actions.count(A.DOCUMENT_GENERATED.value) == 1
        assert actions.index(A.GATE1_APPROVED.value) < actions.index(
            A.AI_CONTENT_GENERATED.value
        )

        stored, name, media_type = await stack.instance_service.document(instance_id, "doc-1")
        assert stored.resolve() == path.resolve()
        assert name == path.name
        assert media_type == MIME_BY_FORMAT["XLSX"]
    finally:
        _cleanup(path)


@pytest.mark.anyio
async def test_an_answer_that_copies_the_example_compiles_the_case_data(
    document_stack, db, user
) -> None:
    echoed = {"title": "T", "headers": ["Column"], "rows": [["value"]]}
    stack, instance_id, paused = await _run_to_document(
        document_stack, user, "XLSX", _JsonLlm(echoed)
    )
    path: Path | None = None
    try:
        run = next(item for item in paused["stepRuns"] if item["stepId"] == "doc-1")
        result = run["result"]
        assert run["status"] == "COMPLETED"
        # The model copied the prompt's example, so the deterministic table of
        # the run's own facts was compiled: that answer is not AI content.
        assert result["usedAi"] is False
        assert result["model"] is None

        path = Path(result["file"])
        sheet = load_workbook(path).active
        # PostgreSQL returns JSONB keys in its own order, so match by header.
        headers = [sheet.cell(row=2, column=column).value for column in (1, 2)]
        values = [sheet.cell(row=3, column=column).value for column in (1, 2)]
        assert set(headers) == set(CASE)
        assert dict(zip(headers, values)) == dict(CASE)
        assert "Column" not in headers

        actions = [row[0] for row in await _audit_rows(db, instance_id)]
        assert actions.count(A.DOCUMENT_GENERATED.value) == 1
        assert A.AI_CONTENT_GENERATED.value not in actions
    finally:
        _cleanup(path)


@pytest.mark.anyio
async def test_a_stopped_model_generates_the_document_without_a_false_ai_status(
    document_stack, db, user
) -> None:
    stack, instance_id, paused = await _run_to_document(
        document_stack, user, "DOCX", _JsonLlm(unavailable=True)
    )
    path: Path | None = None
    try:
        run = next(item for item in paused["stepRuns"] if item["stepId"] == "doc-1")
        result = run["result"]
        assert run["status"] == "COMPLETED"
        # The step reports no AI content (usedAi false, no model) instead of a
        # false success; the deterministic document is compiled anyway.
        assert result["usedAi"] is False
        assert result["model"] is None

        path = Path(result["file"])
        assert docx.Document(str(path)).paragraphs[0].text.strip()

        actions = [row[0] for row in await _audit_rows(db, instance_id)]
        assert actions.count(A.DOCUMENT_GENERATED.value) == 1
        assert A.AI_CONTENT_GENERATED.value not in actions
    finally:
        _cleanup(path)


def _auto_steps(fmt: str) -> list[WorkflowStep]:
    """A Document node with no pattern, so the file name comes from the request."""
    return [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="doc-1",
            name="Write the report",
            type="document",
            config={
                "templateId": "CUSTOM_FORMAT",
                "outputFormat": fmt,
                "outputScope": "PERSONAL",
                "instructions": "Summarise the complaint in plain language.",
            },
        ),
    ]


@pytest.mark.anyio
async def test_auto_naming_uses_the_request_and_keeps_the_name_out_of_audit(
    document_stack, db, user
) -> None:
    payload = {**DOCX_PAYLOAD, "_suggested_filename": "Complaint Summary Bukit Jalil"}
    stack = document_stack(_JsonLlm(payload))
    created = await stack.template_service.create("Phase 7 auto name", _auto_steps("DOCX"), user)
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    started = await stack.instance_service.start(
        template_id=template["templateId"], case_input=dict(CASE), user=user
    )
    instance_id = started["instance"]["instanceId"]
    paused = await stack.instance_service.respond(
        instance_id, approved=True, comments="Run it.", user=user
    )
    path: Path | None = None
    try:
        run = next(item for item in paused["stepRuns"] if item["stepId"] == "doc-1")
        result = run["result"]
        assert run["status"] == "COMPLETED"
        assert result["fileName"] == "Complaint_Summary_Bukit_Jalil.docx"
        assert result["namingMode"] == "AUTO"
        path = Path(result["file"])
        assert path.is_file()

        rows = await _audit_rows(db, instance_id)
        generated = next(row[1] for row in rows if row[0] == A.DOCUMENT_GENERATED.value)
        assert generated["naming_mode"] == "AUTO"
        everything = json.dumps([row[1] for row in rows], default=str)
        assert "Complaint_Summary" not in everything
        assert "Bukit Jalil" not in everything
        assert CASE["complainant"] not in everything
    finally:
        _cleanup(path)
