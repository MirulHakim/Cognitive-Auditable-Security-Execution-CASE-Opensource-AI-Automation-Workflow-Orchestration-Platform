"""CASE — DOCX and XLSX at a real intake pause (PostgreSQL).

The reader is proven on its own in `tests/ai_intent/test_ooxml_reader.py`. This
file proves the runtime contract: a paused run accepts a Word or Excel file,
stores the reading against the correct execution and intake step, hands the
text to the steps after it, and resumes from the checkpoint.

The design-time sample is proven dead here too: a template that carries one
still pauses for a real upload, and the sample never reaches the run.
"""

from __future__ import annotations

import io

import pytest

from src.standardization.utils import sha256_hex
from src.workflow.errors import WorkflowError
from src.workflow.schemas import WorkflowStep

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _steps(sample: dict | None = None) -> list[WorkflowStep]:
    config: dict = {
        "acceptedFileTypes": ["docx", "xlsx"],
        "instruction": "Summarise the letter.",
    }
    if sample is not None:
        config["sample"] = sample
    return [
        WorkflowStep(id="review-1", name="Review the case", type="review"),
        WorkflowStep(
            id="intake-1", name="Upload the letter", type="intake", config=config
        ),
        WorkflowStep(
            id="check-1",
            name="Check the reading",
            type="validation",
            config={"requiredFields": ["intake.intake-1"]},
        ),
        WorkflowStep(
            id="ai-1",
            name="Summarise the case",
            type="llm_agent",
            config={"instruction": "Summarise the case."},
        ),
        WorkflowStep(
            id="send-1",
            name="Send",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


def _docx() -> bytes:
    from docx import Document

    document = Document()
    document.add_heading("Aduan kerosakan", level=1)
    document.add_paragraph("Saya ingin membuat aduan tentang penghawa dingin.")
    document.add_paragraph("Please repair the unit on level 3.")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Item"
    table.cell(0, 1).text = "Jumlah"
    table.cell(1, 0).text = "Penapis"
    table.cell(1, 1).text = "2"
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _xlsx() -> bytes:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Aduan"
    sheet.append(["Nama", "Status"])
    sheet.append(["Ali", "Selesai"])
    second = workbook.create_sheet("Ringkasan")
    second.append(["Jumlah", 1])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


async def _approved(stack, user, name: str, sample: dict | None = None) -> dict:
    created = await stack.template_service.create(name, _steps(sample), user)
    return await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )


async def _paused_at_intake(stack, user, template: dict) -> str:
    detail = await stack.instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = detail["instance"]["instanceId"]
    await stack.instance_service.respond(
        instance_id, approved=True, comments="Run it.", user=user
    )
    return instance_id


@pytest.mark.anyio
async def test_a_docx_upload_is_read_and_the_run_resumes(custom_stack, user) -> None:
    stack = custom_stack(_NoopLlm())
    template = await _approved(stack, user, "Word intake case")
    instance_id = await _paused_at_intake(stack, user, template)

    paused = await stack.instance_service.detail(instance_id)
    assert paused["instance"]["status"] == "PAUSED"
    assert paused["pendingApproval"]["kind"] == "intake"
    assert paused["pendingApproval"]["step"]["id"] == "intake-1"
    # The template's own list is what the Runs window shows.
    assert paused["pendingApproval"]["acceptedFileTypes"] == ["docx", "xlsx"]

    data = _docx()
    resumed = await stack.instance_service.submit_intake(
        instance_id,
        file_name="aduan.docx",
        mime_type=DOCX_MIME,
        data=data,
        user=user,
    )

    assert resumed["instance"]["status"] == "PAUSED"
    assert resumed["pendingApproval"]["step"]["id"] == "gate_2"
    runs = {run["stepId"]: run for run in resumed["stepRuns"]}
    result = runs["intake-1"]["result"]
    assert runs["intake-1"]["status"] == "COMPLETED"
    assert result["method"] == "docx-text"
    assert result["fileName"] == "aduan.docx"
    assert result["fileHash"] == sha256_hex(data)
    assert result["chars"] > 0
    # Malay and English both survived, and the table kept its shape.
    assert "Aduan kerosakan" in result["text"]
    assert "penghawa dingin" in result["text"]
    assert "Please repair the unit" in result["text"]
    assert "| Penapis | 2 |" in result["text"]
    # The step after the pause only passes because the reading was passed on.
    assert runs["check-1"]["status"] == "COMPLETED"
    assert runs["check-1"]["result"]["checked"] == ["intake.intake-1"]


@pytest.mark.anyio
async def test_an_xlsx_upload_keeps_its_sheet_names(custom_stack, user) -> None:
    stack = custom_stack(_NoopLlm())
    template = await _approved(stack, user, "Excel intake case")
    instance_id = await _paused_at_intake(stack, user, template)

    data = _xlsx()
    resumed = await stack.instance_service.submit_intake(
        instance_id,
        file_name="senarai.xlsx",
        mime_type=XLSX_MIME,
        data=data,
        user=user,
    )

    runs = {run["stepId"]: run for run in resumed["stepRuns"]}
    result = runs["intake-1"]["result"]
    assert runs["intake-1"]["status"] == "COMPLETED"
    assert result["method"] == "xlsx-text"
    assert result["fileHash"] == sha256_hex(data)
    assert "## Sheet: Aduan" in result["text"]
    assert "## Sheet: Ringkasan" in result["text"]
    assert "| Ali | Selesai |" in result["text"]
    assert result["aiSummary"] == "stub text"


@pytest.mark.anyio
async def test_the_upload_is_associated_with_this_execution_only(
    custom_stack, user
) -> None:
    stack = custom_stack(_NoopLlm())
    # Two templates, because the start guard refuses a second active run of the
    # same template by the same operator.
    first_template = await _approved(stack, user, "First upload case")
    second_template = await _approved(stack, user, "Second upload case")
    first = await _paused_at_intake(stack, user, first_template)
    second = await _paused_at_intake(stack, user, second_template)

    await stack.instance_service.submit_intake(
        first,
        file_name="one.docx",
        mime_type=DOCX_MIME,
        data=_docx(),
        user=user,
    )

    still_paused = await stack.instance_service.detail(second)
    assert still_paused["instance"]["status"] == "PAUSED"
    assert still_paused["pendingApproval"]["kind"] == "intake"
    assert not [
        run for run in still_paused["stepRuns"] if run["stepId"] == "intake-1"
    ]


@pytest.mark.anyio
async def test_a_design_time_sample_is_never_run_input(custom_stack, user) -> None:
    stack = custom_stack(_NoopLlm())
    sample = {
        "id": "0123456789abcdef0123456789abcdef.docx",
        "name": "sample.docx",
        "mimeType": DOCX_MIME,
        "bytes": 2048,
    }
    template = await _approved(stack, user, "Sample must not run", sample)

    instance_id = await _paused_at_intake(stack, user, template)

    paused = await stack.instance_service.detail(instance_id)
    assert paused["instance"]["status"] == "PAUSED"
    assert paused["pendingApproval"]["kind"] == "intake"
    assert paused["pendingApproval"]["step"]["config"].get("sample") is not None
    assert not [
        run for run in paused["stepRuns"] if run["stepId"] == "intake-1"
    ]
    # The sample metadata is not offered as a payload either.
    assert "sample" not in paused["pendingApproval"]


@pytest.mark.anyio
async def test_a_corrupt_docx_leaves_the_run_paused(custom_stack, user) -> None:
    stack = custom_stack(_NoopLlm())
    template = await _approved(stack, user, "Corrupt upload case")
    instance_id = await _paused_at_intake(stack, user, template)

    with pytest.raises(WorkflowError) as failure:
        await stack.instance_service.submit_intake(
            instance_id,
            file_name="broken.docx",
            mime_type=DOCX_MIME,
            data=b"PK\x03\x04not-a-document",
            user=user,
        )

    assert failure.value.code == "DOCX_UNREADABLE"
    assert failure.value.status_code == 422
    still = await stack.instance_service.detail(instance_id)
    assert still["instance"]["status"] == "PAUSED"
    assert still["instance"]["currentStep"] == "intake-1"
    assert not [run for run in still["stepRuns"] if run["stepId"] == "intake-1"]


@pytest.mark.anyio
async def test_a_type_the_step_does_not_accept_is_refused(custom_stack, user) -> None:
    stack = custom_stack(_NoopLlm())
    template = await _approved(stack, user, "Filtered upload case")
    instance_id = await _paused_at_intake(stack, user, template)

    with pytest.raises(WorkflowError) as failure:
        await stack.instance_service.submit_intake(
            instance_id,
            file_name="scan.png",
            mime_type="image/png",
            data=b"not-really-a-png",
            user=user,
        )

    assert failure.value.code == "FILE_TYPE_NOT_ALLOWED"
    assert failure.value.status_code == 422


class _NoopLlm:
    """Deterministic model: it answers, but never invents case facts."""

    model_name = "stub-model"
    prompts: list[str] = []

    async def generate_text(self, prompt: str, **kwargs) -> str:
        type(self).prompts.append(prompt)
        return "stub text"

    async def generate_json(self, *args, **kwargs) -> dict:
        return {}

    async def health(self) -> dict:
        return {"reachable": True, "models": [self.model_name]}
