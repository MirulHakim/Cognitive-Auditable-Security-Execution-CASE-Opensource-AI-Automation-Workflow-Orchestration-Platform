"""CASE — two File Intake steps in one run stay independent (PostgreSQL).

Each intake node has its own configuration, its own pause and its own step run.
An upload belongs to the step the run is paused at: a file the first step
refuses leaves the run there, and the second step still needs its own document.
The reading of the first step stays on its own run when the second resumes.
"""

from __future__ import annotations

import io

import pytest

from src.standardization.utils import sha256_hex
from src.workflow.errors import WorkflowError
from src.workflow.schemas import WorkflowStep

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="review-1", name="Review the case", type="review"),
        WorkflowStep(
            id="intake-1",
            name="Upload the letter",
            type="intake",
            config={"acceptedFileTypes": ["pdf"], "instruction": "Read the letter."},
        ),
        WorkflowStep(
            id="intake-2",
            name="Upload the form",
            type="intake",
            config={"acceptedFileTypes": ["docx"], "instruction": "Read the form."},
        ),
        WorkflowStep(
            id="check-1",
            name="Check both readings",
            type="validation",
            config={"requiredFields": ["intake.intake-1", "intake.intake-2"]},
        ),
    ]


def _letter_pdf() -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    pdf.drawString(72, 720, "The resident asks for a replacement bin at Jalan Ampang.")
    pdf.save()
    return buffer.getvalue()


def _form_docx() -> bytes:
    from docx import Document

    document = Document()
    document.add_heading("Borang aduan", level=1)
    document.add_paragraph("Nama: Ali bin Ahmad")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


class _NoopLlm:
    model_name = "stub-model"

    async def generate_text(self, prompt: str, **kwargs) -> str:
        return "stub text"

    async def generate_json(self, *args, **kwargs) -> dict:
        return {}

    async def health(self) -> dict:
        return {"reachable": True, "models": [self.model_name]}


@pytest.mark.anyio
async def test_each_intake_step_takes_its_own_document(custom_stack, user) -> None:
    stack = custom_stack(_NoopLlm())
    created = await stack.template_service.create("Two uploads case", _steps(), user)
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    detail = await stack.instance_service.start(
        template_id=template["templateId"], case_input={"complainant": "A"}, user=user
    )
    instance_id = detail["instance"]["instanceId"]
    await stack.instance_service.respond(
        instance_id, approved=True, comments="Run it.", user=user
    )

    first = await stack.instance_service.detail(instance_id)
    assert first["instance"]["status"] == "PAUSED"
    assert first["instance"]["currentStep"] == "intake-1"
    assert first["pendingApproval"]["kind"] == "intake"
    assert first["pendingApproval"]["step"]["id"] == "intake-1"
    assert first["pendingApproval"]["acceptedFileTypes"] == ["pdf"]
    # Step positions count both gates: gate 1, review-1, then intake-1.
    assert first["pendingApproval"]["stepNumber"] == 3
    assert first["pendingApproval"]["totalSteps"] == len(_steps()) + 2

    # The second step's format is refused here: an upload for one intake step
    # can never satisfy another one.
    with pytest.raises(WorkflowError) as failure:
        await stack.instance_service.submit_intake(
            instance_id,
            file_name="form.docx",
            mime_type=DOCX_MIME,
            data=_form_docx(),
            user=user,
        )
    assert failure.value.code == "FILE_TYPE_NOT_ALLOWED"
    refused = await stack.instance_service.detail(instance_id)
    assert refused["instance"]["status"] == "PAUSED"
    assert refused["instance"]["currentStep"] == "intake-1"

    pdf = _letter_pdf()
    second = await stack.instance_service.submit_intake(
        instance_id,
        file_name="letter.pdf",
        mime_type="application/pdf",
        data=pdf,
        user=user,
    )
    assert second["instance"]["status"] == "PAUSED"
    assert second["pendingApproval"]["kind"] == "intake"
    assert second["pendingApproval"]["step"]["id"] == "intake-2"
    assert second["pendingApproval"]["acceptedFileTypes"] == ["docx"]
    assert second["pendingApproval"]["instruction"] == "Read the form."
    assert second["pendingApproval"]["stepNumber"] == 4
    assert second["pendingApproval"]["totalSteps"] == len(_steps()) + 2
    runs = {run["stepId"]: run for run in second["stepRuns"]}
    assert runs["intake-1"]["result"]["fileHash"] == sha256_hex(pdf)
    assert runs["intake-1"]["result"]["fileName"] == "letter.pdf"
    assert runs["intake-1"]["result"]["method"].startswith("pdf")
    # The second pause is not satisfied by the first document.
    assert "intake-2" not in runs

    docx = _form_docx()
    final = await stack.instance_service.submit_intake(
        instance_id,
        file_name="form.docx",
        mime_type=DOCX_MIME,
        data=docx,
        user=user,
    )
    assert final["pendingApproval"]["step"]["id"] == "gate_2"
    # Gate 2 follows the last step, so it is the last position counted.
    assert final["pendingApproval"]["stepNumber"] == len(_steps()) + 2
    assert final["pendingApproval"]["totalSteps"] == len(_steps()) + 2
    runs = {run["stepId"]: run for run in final["stepRuns"]}
    assert runs["intake-1"]["result"]["fileHash"] == sha256_hex(pdf)
    assert runs["intake-2"]["result"]["fileHash"] == sha256_hex(docx)
    assert runs["intake-2"]["result"]["fileName"] == "form.docx"
    assert runs["intake-2"]["result"]["method"] == "docx-text"
    # Both readings reach the step after them.
    assert runs["check-1"]["result"]["checked"] == [
        "intake.intake-1",
        "intake.intake-2",
    ]
    # One step run per intake node: the refused upload left no record behind.
    assert [
        run["stepId"] for run in final["stepRuns"] if run["stepId"].startswith("intake")
    ] == ["intake-1", "intake-2"]
