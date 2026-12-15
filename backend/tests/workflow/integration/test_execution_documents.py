"""Priority 3B–3D — step order, document intake and document generation.

Real PostgreSQL, real checkpointer, real document builders, real pypdf reader.
Only Ollama is a stub: an integration test must not need a model server.

Covered:

* the automatic steps run in template order and the document step is prompted
  with the previous AI step's answer (3B),
* a successful document is stored, hashed, audited and downloadable (3D),
* a paused intake reads a real PDF, hands it to the following steps and
  resumes, while an unsupported upload is refused and the run stays paused
  (3C).
"""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.audit.catalogue import AuditAction
from src.standardization.utils import sha256_hex
from src.workflow.config import get_workflow_settings
from src.workflow.documents import MIME_BY_FORMAT, resolve_document
from src.workflow.errors import WorkflowError
from src.workflow.routes import download_document
from src.workflow.schemas import WorkflowStep

pytestmark = pytest.mark.integration

A = AuditAction
DOCUMENTS_ROOT = get_workflow_settings().documents_root
AI_TEXT = "First answer: the drain is blocked."
DOCUMENT_TEXT = "The drain beside the road is blocked."


class _EchoLlm:
    """Answers the AI step, then shows the document step received it."""

    model_name = "echo-model"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def generate_text(self, prompt: str, **kwargs) -> str:
        self.prompts.append(prompt)
        if "Previous AI analysis" in prompt:
            return DOCUMENT_TEXT
        return AI_TEXT

    async def generate_json(self, *args, **kwargs) -> dict:
        return {}

    async def health(self) -> dict:
        return {"reachable": True, "models": [self.model_name]}


def _document_steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="review-1", name="Review the case", type="review"),
        WorkflowStep(
            id="ai-1",
            name="Summarise",
            type="llm_agent",
            config={"instruction": "Summarise the case."},
        ),
        WorkflowStep(
            id="doc-1",
            name="Write the report",
            type="document",
            config={"title": "Road damage report", "templateFormat": "HTML"},
        ),
        WorkflowStep(
            id="send-1",
            name="Send",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


def _intake_steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="review-1", name="Review the case", type="review"),
        WorkflowStep(
            id="intake-1",
            name="Upload the letter",
            type="intake",
            config={
                "acceptedFileTypes": ["pdf"],
                "instruction": "Summarise the letter.",
            },
        ),
        WorkflowStep(
            id="check-1",
            name="Check the summary",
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


def _letter_pdf() -> bytes:
    """A real one-page PDF with a text layer, as an intake upload would be."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    pdf.drawString(72, 720, "The resident asks for a replacement bin at Jalan Ampang.")
    pdf.save()
    return buffer.getvalue()


async def _approved(stack, user, name: str, steps: list[WorkflowStep]) -> dict:
    created = await stack.template_service.create(name, steps, user)
    return await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )


async def _started(stack, user, template: dict) -> str:
    detail = await stack.instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    return detail["instance"]["instanceId"]


@pytest.mark.anyio
async def test_steps_run_in_order_and_the_document_step_uses_the_ai_text(
    custom_stack, user, audit_actions
) -> None:
    stack = custom_stack(_EchoLlm())
    template = await _approved(stack, user, "Road damage report case", _document_steps())
    instance_id = await _started(stack, user, template)
    path: Path | None = None
    try:
        paused = await stack.instance_service.respond(
            instance_id, approved=True, comments="Run it.", user=user
        )
        # The document step runs before Gate 2, which still needs a person.
        assert paused["instance"]["status"] == "PAUSED"
        assert paused["pendingApproval"]["step"]["id"] == "gate_2"

        run = next(item for item in paused["stepRuns"] if item["stepId"] == "doc-1")
        recorded = run["result"].get("file")
        path = Path(recorded) if recorded else None

        detail = await stack.instance_service.respond(
            instance_id, approved=True, comments="Send it.", user=user
        )

        assert detail["instance"]["status"] == "COMPLETED"
        assert detail["instance"]["finalStatus"] == "DELIVERED"

        runs = {run["stepId"]: run for run in detail["stepRuns"]}
        ordered = [
            run["stepId"]
            for run in detail["stepRuns"]
            if not run["stepId"].startswith("gate_")
        ]
        assert ordered == ["review-1", "ai-1", "doc-1", "send-1"]
        assert runs["ai-1"]["result"]["text"] == AI_TEXT
        # The document step was prompted with the AI step's own answer.
        assert AI_TEXT in stack.llm.prompts[-1]
        assert runs["doc-1"]["status"] == "COMPLETED"

        result = runs["doc-1"]["result"]
        path = Path(result["file"])
        assert path.is_file()
        assert path.parent == (DOCUMENTS_ROOT / "html").resolve()
        assert result["format"] == "HTML"
        assert result["mimeType"] == MIME_BY_FORMAT["HTML"]
        assert result["bytes"] == path.stat().st_size
        assert result["documentHash"] == sha256_hex(path.read_bytes())
        assert result["bodyHash"] == sha256_hex(DOCUMENT_TEXT)
        assert DOCUMENT_TEXT in path.read_text(encoding="utf-8")

        # The same file the step stored is the one the download route serves.
        media_path, file_name, media_type = await stack.instance_service.document(
            instance_id, "doc-1"
        )
        assert media_path.resolve() == path.resolve()
        assert file_name == path.name
        assert media_type == MIME_BY_FORMAT["HTML"]
        assert resolve_document(result["file"]) is not None

        # The run view's Open and Download both use this route, so it is the one
        # place that records the read. Safe metadata only: never the file name.
        class _Recorder:
            def __init__(self) -> None:
                self.events: list[dict] = []

            async def log_event(self, **kwargs):
                self.events.append(kwargs)

        recorder = _Recorder()
        served = await download_document(
            instance_id,
            "doc-1",
            user=user,
            audit=recorder,
            context=SimpleNamespace(instance_service=stack.instance_service),
        )
        assert served.status_code == 200
        download = next(
            event
            for event in recorder.events
            if event["action"] == A.DOCUMENT_DOWNLOADED.value
        )
        expected_id = result.get("documentId") or f"{instance_id}:doc-1"
        assert download["target"] == f"generated_document:{expected_id}"
        assert download["details"]["format"] == "HTML"
        assert download["details"]["size_bytes"] == path.stat().st_size
        assert path.name not in str(download["details"])
        assert DOCUMENT_TEXT not in str(download["details"])

        actions = await audit_actions(instance_id)
        assert actions.count(A.DOCUMENT_GENERATED.value) == 1
        assert actions.index(A.AI_CONTENT_GENERATED.value) < actions.index(
            A.DOCUMENT_GENERATED.value
        )
        assert actions.index(A.DOCUMENT_GENERATED.value) < actions.index(
            A.JOB_DELIVERED.value
        )
        assert runs["send-1"]["result"]["delivered"] is False
        assert runs["send-1"]["result"]["mode"] == "simulated"
    finally:
        if path is not None and path.is_file():
            path.unlink()


@pytest.mark.anyio
async def test_intake_reads_a_real_pdf_and_passes_it_to_the_next_steps(
    custom_stack, user, audit_actions
) -> None:
    stack = custom_stack(_EchoLlm())
    template = await _approved(stack, user, "Intake document case", _intake_steps())
    instance_id = await _started(stack, user, template)
    await stack.instance_service.respond(
        instance_id, approved=True, comments="Run it.", user=user
    )

    paused = await stack.instance_service.detail(instance_id)
    assert paused["instance"]["status"] == "PAUSED"
    assert paused["instance"]["currentStep"] == "intake-1"
    assert paused["pendingApproval"]["kind"] == "intake"
    assert paused["pendingApproval"]["step"]["id"] == "intake-1"

    data = _letter_pdf()
    resumed = await stack.instance_service.submit_intake(
        instance_id,
        file_name="letter.pdf",
        mime_type="application/pdf",
        data=data,
        user=user,
    )

    assert resumed["instance"]["status"] == "PAUSED"
    assert resumed["pendingApproval"]["step"]["id"] == "gate_2"
    runs = {run["stepId"]: run for run in resumed["stepRuns"]}
    assert runs["intake-1"]["status"] == "COMPLETED"
    assert runs["intake-1"]["result"]["method"].startswith("pdf")
    assert runs["intake-1"]["result"]["fileHash"] == sha256_hex(data)
    # The validation step requires the intake's field, so it only passes
    # because the reading was passed on to the steps after the upload.
    assert runs["check-1"]["status"] == "COMPLETED"
    assert runs["check-1"]["result"]["checked"] == ["intake.intake-1"]
    assert runs["ai-1"]["status"] == "COMPLETED"
    # The reading itself stays in the graph state and the step event; the
    # instance row still carries the input it was started with.
    assert resumed["instance"]["input"] == {"complainant": "A"}
    assert runs["intake-1"]["result"]["aiSummary"] == AI_TEXT

    actions = await audit_actions(instance_id)
    assert A.ATTACHMENT_EXTRACTED.value in actions
    assert actions.index(A.ATTACHMENT_EXTRACTED.value) < actions.index(
        A.AI_CONTENT_GENERATED.value
    )
    # One AI summary from the intake and one from the AI step.
    assert actions.count(A.AI_CONTENT_GENERATED.value) == 2
    assert A.DOCUMENT_GENERATED.value not in actions

    delivered = await stack.instance_service.respond(
        instance_id, approved=True, comments="Send it.", user=user
    )
    assert delivered["instance"]["status"] == "COMPLETED"
    assert delivered["instance"]["finalStatus"] == "DELIVERED"
    assert (await audit_actions(instance_id)).count(A.JOB_DELIVERED.value) == 1


@pytest.mark.anyio
async def test_intake_refuses_an_unsupported_file_and_keeps_the_run_paused(
    custom_stack, user, audit_actions
) -> None:
    stack = custom_stack(_EchoLlm())
    template = await _approved(stack, user, "Unsupported intake case", _intake_steps())
    instance_id = await _started(stack, user, template)
    await stack.instance_service.respond(
        instance_id, approved=True, comments="Run it.", user=user
    )

    with pytest.raises(WorkflowError) as failure:
        await stack.instance_service.submit_intake(
            instance_id,
            file_name="payload.exe",
            mime_type="application/octet-stream",
            data=b"MZ",
            user=user,
        )

    assert failure.value.status_code == 422
    assert failure.value.details["code"] == "UNSUPPORTED_FILE_TYPE"

    # Word is a supported type now, but this step still lists only PDF, so the
    # step's own filter refuses it before the reader runs.
    with pytest.raises(WorkflowError) as filtered:
        await stack.instance_service.submit_intake(
            instance_id,
            file_name="letter.docx",
            mime_type=(
                "application/vnd.openxmlformats-officedocument."
                "wordprocessingml.document"
            ),
            data=b"not a pdf",
            user=user,
        )

    assert filtered.value.status_code == 422
    assert filtered.value.details["code"] == "FILE_TYPE_NOT_ALLOWED"

    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "PAUSED"
    assert detail["instance"]["currentStep"] == "intake-1"
    # Gate 1 and the review before the upload are recorded; no step read a file.
    assert [run["stepId"] for run in detail["stepRuns"]] == ["gate_1", "review-1"]
    actions = await audit_actions(instance_id)
    assert A.ATTACHMENT_EXTRACTED.value not in actions
    assert A.AI_CONTENT_GENERATED.value not in actions

    # A refused upload does not wedge the run: a supported one still resumes it.
    resumed = await stack.instance_service.submit_intake(
        instance_id,
        file_name="letter.pdf",
        mime_type="application/pdf",
        data=_letter_pdf(),
        user=user,
    )
    assert resumed["pendingApproval"]["step"]["id"] == "gate_2"
