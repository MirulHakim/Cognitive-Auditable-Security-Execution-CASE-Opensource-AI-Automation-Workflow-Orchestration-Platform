"""Priority — PNG/JPG intake through OCR, extraction, validation and the report.

Real PostgreSQL, real checkpointer, real `read_upload`, real `extract_request`
grounding, real document builder. The Tesseract engine and Ollama are doubled:
an integration test must not require a model server (and the OCR binary may be
absent on a developer machine).

The double for OCR returns three lines of "maintenance" text; the Ollama double
returns facts that are present in that text, so the case exercises the real
grounding rule rather than bypassing it.
"""

from __future__ import annotations

import io
import sys
from pathlib import Path
from typing import Any

import pytest

from src.ai_intent import file_reader
from src.ai_intent.untrusted import DELIMITER_OPEN, UNTRUSTED_DATA_SYSTEM
from src.workflow.config import get_workflow_settings
from src.workflow.schemas import WorkflowStep

pytestmark = pytest.mark.integration

DOCUMENTS_ROOT = get_workflow_settings().documents_root
OCR_TEXT = "Maintenance request\nEquipment: Air conditioner\nLocation: Level 3"


class _FakeTesseract:
    class Output:
        DICT = "dict"

    class TesseractNotFoundError(Exception):
        pass

    class TesseractError(Exception):
        pass

    def image_to_data(
        self, image: Any, lang: str = "eng", output_type: Any = None, **kwargs: Any
    ) -> dict:
        text: list[str] = []
        conf: list[int] = []
        lines: list[int] = []
        for index, line in enumerate(OCR_TEXT.splitlines()):
            for word in line.split():
                text.append(word)
                conf.append(92)
                lines.append(index)
        return {
            "text": text,
            "conf": conf,
            "block_num": [1] * len(text),
            "par_num": [1] * len(text),
            "line_num": lines,
        }


class _Settings:
    ocr_enabled = True
    ocr_lang = "eng"
    ocr_max_pixels = 40_000_000
    ocr_min_width = 0
    max_text_chars = 40_000


class _FlowLlm:
    """Ollama double: a grounded extraction plus readable text everywhere else."""

    model_name = "stub-model"

    def __init__(self) -> None:
        self.text_calls: list[dict[str, Any]] = []
        self.json_calls: list[dict[str, Any]] = []

    async def generate_text(self, prompt: str, **kwargs: Any) -> str:
        self.text_calls.append({"prompt": prompt, **kwargs})
        return "Summary of the uploaded maintenance request."

    async def generate_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.json_calls.append({"prompt": prompt, **kwargs})
        return {
            "language": "en",
            "intent": "maintenance request",
            "caseType": "maintenance",
            "urgency": "NORMAL",
            "facts": [
                {"field": "equipment", "value": "Air conditioner"},
                {"field": "location", "value": "Level 3"},
            ],
            "assumptions": [],
            "missingFields": [],
            "clarificationQuestion": None,
        }

    async def health(self) -> dict[str, Any]:
        return {"reachable": True, "models": [self.model_name]}


def _install_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_reader, "get_ai_settings", lambda: _Settings())
    monkeypatch.setitem(sys.modules, "pytesseract", _FakeTesseract())


def _png(size: tuple[int, int] = (120, 60)) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, "white").save(buffer, format="PNG")
    return buffer.getvalue()


def _steps(required: list[str]) -> list[WorkflowStep]:
    return [
        WorkflowStep(id="review-1", name="Review the case", type="review"),
        WorkflowStep(
            id="intake-1",
            name="Upload the document",
            type="intake",
            config={
                "acceptedFileTypes": ["png", "jpg", "jpeg"],
                "instruction": "Summarise the uploaded document.",
            },
        ),
        WorkflowStep(
            id="check-1",
            name="Validate Details",
            type="validation",
            config={"requiredFields": required},
        ),
        WorkflowStep(
            id="ai-1",
            name="AI Summary",
            type="llm_agent",
            config={"instruction": "Summarise the case."},
        ),
        WorkflowStep(
            id="doc-1",
            name="Generate Report",
            type="document",
            config={"title": "Maintenance report", "templateFormat": "HTML"},
        ),
        WorkflowStep(
            id="send-1",
            name="Send",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


async def _template(stack, user, required: list[str]) -> dict:
    created = await stack.template_service.create(
        "Maintenance OCR case", _steps(required), user
    )
    return await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )


@pytest.mark.anyio
async def test_a_png_reaches_validation_and_the_report_is_generated(
    custom_stack, user, audit_actions, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = _FlowLlm()
    stack = custom_stack(llm)
    template = await _template(stack, user, ["equipment", "location"])
    started = await stack.instance_service.start(
        template_id=template["templateId"], case_input={}, user=user
    )
    instance_id = started["instance"]["instanceId"]
    await stack.instance_service.respond(
        instance_id, approved=True, comments="Run it.", user=user
    )

    _install_ocr(monkeypatch)
    path: Path | None = None
    try:
        detail = await stack.instance_service.submit_intake(
            instance_id,
            file_name="photo.png",
            mime_type="image/png",
            data=_png(),
            user=user,
        )

        runs = {run["stepId"]: run for run in detail["stepRuns"]}
        # The grounded facts became real case fields: the validation step found
        # both of them, and the later AI step was prompted with their values.
        assert runs["check-1"]["result"]["checked"] == ["equipment", "location"]
        assert any(
            "Air conditioner" in call["prompt"] and "Level 3" in call["prompt"]
            for call in llm.text_calls
        )
        assert runs["check-1"]["status"] == "COMPLETED"
        assert runs["ai-1"]["status"] == "COMPLETED"
        assert runs["doc-1"]["status"] == "COMPLETED"
        assert runs["intake-1"]["result"]["factCount"] == 2
        assert runs["intake-1"]["result"]["extractionStatus"] == "EXTRACTED"

        # The run stops at Gate 2: a person still approves the result.
        assert detail["instance"]["status"] == "PAUSED"
        assert detail["pendingApproval"]["step"]["id"] == "gate_2"
        path = Path(runs["doc-1"]["result"]["file"])
        assert path.is_file()

        # Both document-aware AI calls were told the text is untrusted.
        assert llm.text_calls[0]["system"] == UNTRUSTED_DATA_SYSTEM
        assert DELIMITER_OPEN in llm.text_calls[0]["prompt"]
        # Extraction ran on the OCR text itself (its own system prompt already
        # declares the request untrusted), proving OCR reached the extractor.
        assert llm.json_calls and "Air conditioner" in llm.json_calls[0]["prompt"]

        actions = await audit_actions(instance_id)
        assert "ATTACHMENT_EXTRACTED" in actions
        assert "DOCUMENT_GENERATED" in actions
        # Nothing was delivered while Gate 2 was still waiting for a person.
        assert "JOB_DELIVERED" not in actions

        final = await stack.instance_service.respond(
            instance_id, approved=True, comments="Send it.", user=user
        )
        assert final["instance"]["finalStatus"] == "DELIVERED"
        actions = await audit_actions(instance_id)
        assert actions.index("DOCUMENT_GENERATED") < actions.index("JOB_DELIVERED")
    finally:
        if path is not None and path.is_file():
            path.unlink()


@pytest.mark.anyio
async def test_a_missing_essential_field_fails_before_the_report(
    custom_stack, user, audit_actions, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = _FlowLlm()
    stack = custom_stack(llm)
    # `case_id` is not in the document, so it can never be grounded.
    template = await _template(stack, user, ["equipment", "case_id"])
    started = await stack.instance_service.start(
        template_id=template["templateId"], case_input={}, user=user
    )
    instance_id = started["instance"]["instanceId"]
    await stack.instance_service.respond(
        instance_id, approved=True, comments="Run it.", user=user
    )

    _install_ocr(monkeypatch)
    detail = await stack.instance_service.submit_intake(
        instance_id,
        file_name="photo.png",
        mime_type="image/png",
        data=_png(),
        user=user,
    )

    assert detail["instance"]["status"] == "FAILED"
    assert detail["instance"]["failureCode"] == "VALIDATION_FAILED"

    runs = {run["stepId"]: run for run in detail["stepRuns"]}
    failure = runs["check-1"]["result"]
    assert failure["reason"] == "VALIDATION_FAILED"
    assert failure["missing_fields"] == ["case_id"]
    assert "case_id" in failure["message"]

    # The run never produced a document and never delivered one.
    assert "doc-1" not in runs
    assert "send-1" not in runs
    actions = await audit_actions(instance_id)
    assert "DOCUMENT_GENERATED" not in actions
    assert "JOB_DELIVERED" not in actions


@pytest.mark.anyio
async def test_a_run_started_with_empty_input_still_fails_validation(
    custom_stack, user
) -> None:
    """The original `validationFailed` condition, pinned as a regression test."""
    steps = [
        WorkflowStep(id="review-1", name="Review", type="review"),
        WorkflowStep(
            id="check-1",
            name="Validate Details",
            type="validation",
            config={"requiredFields": ["equipment"]},
        ),
        WorkflowStep(
            id="send-1",
            name="Send",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]
    stack = custom_stack(_FlowLlm())
    created = await stack.template_service.create("Empty input case", steps, user)
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    started = await stack.instance_service.start(
        template_id=template["templateId"], case_input={}, user=user
    )
    instance_id = started["instance"]["instanceId"]

    detail = await stack.instance_service.respond(
        instance_id, approved=True, comments="Run it.", user=user
    )

    assert detail["instance"]["status"] == "FAILED"
    runs = {run["stepId"]: run for run in detail["stepRuns"]}
    assert runs["check-1"]["result"]["missing_fields"] == ["equipment"]
