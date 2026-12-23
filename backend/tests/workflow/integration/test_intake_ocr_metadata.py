"""CASE — OCR metadata, failure and retry at a real intake pause (PostgreSQL).

The Tesseract engine and the model are doubled: this file proves what the
workflow does with a reading (what is stored on the step run, what the AI
receives, what a failure does to the run), not the OCR model's accuracy. Real
recognition is covered by `tests/ai_intent/test_ocr_engine.py`.
"""

from __future__ import annotations

import io
import sys
from typing import Any

import psycopg
import pytest

from src.ai_intent import file_reader
from src.workflow.errors import WorkflowError
from src.workflow.schemas import WorkflowStep

OCR_TEXT = "Aduan kerosakan\nEquipment: Air conditioner\nLocation: Level 3"


class _Engine:
    class Output:
        DICT = "dict"

    class TesseractNotFoundError(Exception):
        pass

    class TesseractError(Exception):
        pass

    def __init__(self, conf: float = 92.0) -> None:
        self.conf = conf
        self.error: Exception | None = None

    def image_to_data(
        self, image: Any, lang: str = "eng", output_type: Any = None, **kwargs: Any
    ) -> dict:
        if self.error is not None:
            raise self.error
        text: list[str] = []
        scores: list[float] = []
        lines: list[int] = []
        for index, line in enumerate(OCR_TEXT.splitlines()):
            for word in line.split():
                text.append(word)
                scores.append(self.conf)
                lines.append(index)
        return {
            "text": text,
            "conf": scores,
            "block_num": [1] * len(text),
            "par_num": [1] * len(text),
            "line_num": lines,
        }


class _Settings:
    ocr_enabled = True
    ocr_lang = "eng+msa"
    ocr_max_pixels = 40_000_000
    ocr_min_width = 0
    ocr_timeout_seconds = 60.0
    tessdata_dir = ""
    max_text_chars = 40_000


class _Llm:
    model_name = "stub-model"

    def __init__(self) -> None:
        self.text_calls: list[dict[str, Any]] = []

    async def generate_text(self, prompt: str, **kwargs: Any) -> str:
        self.text_calls.append({"prompt": prompt, **kwargs})
        return "Summary of the maintenance request."

    async def generate_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    async def health(self) -> dict[str, Any]:
        return {"reachable": True, "models": [self.model_name]}


def _png() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (160, 80), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def _steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="intake-1",
            name="Upload the scan",
            type="intake",
            config={
                "acceptedFileTypes": ["png"],
                "instruction": "Summarise the request.",
            },
        ),
        WorkflowStep(
            id="ai-1",
            name="Summarise",
            type="llm_agent",
            config={"instruction": "Summarise the case."},
        ),
    ]


def _text_steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="intake-1",
            name="Upload the notes",
            type="intake",
            config={"acceptedFileTypes": ["txt", "csv"], "instruction": ""},
        ),
        WorkflowStep(
            id="ai-1",
            name="Summarise",
            type="llm_agent",
            config={"instruction": "Summarise the case."},
        ),
    ]


async def _paused(stack, user, steps=None, name: str = "OCR metadata case") -> str:
    created = await stack.template_service.create(name, steps or _steps(), user)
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
    return instance_id


@pytest.mark.anyio
async def test_a_text_file_is_read_at_the_intake_pause(custom_stack, user, engine) -> None:
    """Workstream A: `.txt` reaches the workflow through the same intake route."""
    llm = _Llm()
    stack = custom_stack(llm)
    instance_id = await _paused(
        stack, user, steps=_text_steps(), name="Text intake case"
    )

    resumed = await stack.instance_service.submit_intake(
        instance_id,
        file_name="aduan.txt",
        mime_type="text/plain",
        data="Paip bocor di blok B. Please repair it.".encode("utf-8"),
        user=user,
    )

    result = next(
        run for run in resumed["stepRuns"] if run["stepId"] == "intake-1"
    )["result"]
    assert result["method"] == "text"
    assert result["text"] == "Paip bocor di blok B. Please repair it."
    assert result["truncated"] is False
    assert "Paip bocor" in "\n".join(call["prompt"] for call in llm.text_calls)


@pytest.mark.anyio
async def test_a_csv_file_keeps_its_rows_and_columns(custom_stack, user, engine) -> None:
    stack = custom_stack(_Llm())
    instance_id = await _paused(
        stack, user, steps=_text_steps(), name="CSV intake case"
    )

    resumed = await stack.instance_service.submit_intake(
        instance_id,
        file_name="aset.csv",
        mime_type="text/csv",
        data=b"id,item\n1,Pump\n2,Valve\n",
        user=user,
    )

    result = next(
        run for run in resumed["stepRuns"] if run["stepId"] == "intake-1"
    )["result"]
    assert result["method"] == "csv-text"
    assert result["text"].splitlines() == ["| id | item |", "| 1 | Pump |", "| 2 | Valve |"]


@pytest.mark.anyio
async def test_a_file_with_the_wrong_bytes_is_refused_and_the_run_stays_paused(
    custom_stack, user, engine
) -> None:
    stack = custom_stack(_Llm())
    instance_id = await _paused(
        stack, user, steps=_text_steps(), name="Signature intake case"
    )

    with pytest.raises(WorkflowError) as failure:
        await stack.instance_service.submit_intake(
            instance_id,
            file_name="report.txt",
            mime_type="text/plain",
            data=b"\x00\x01binary",
            user=user,
        )
    assert failure.value.code == "FILE_SIGNATURE_MISMATCH"
    assert failure.value.status_code == 422

    still = await stack.instance_service.detail(instance_id)
    assert still["instance"]["status"] == "PAUSED"
    assert still["instance"]["currentStep"] == "intake-1"


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> _Engine:
    stub = _Engine()
    monkeypatch.setattr(file_reader, "get_ai_settings", lambda: _Settings())
    monkeypatch.setitem(sys.modules, "pytesseract", stub)
    return stub


@pytest.mark.anyio
async def test_the_step_result_keeps_the_ocr_metadata(custom_stack, user, engine) -> None:
    stack = custom_stack(_Llm())
    instance_id = await _paused(stack, user)

    resumed = await stack.instance_service.submit_intake(
        instance_id, file_name="scan.png", mime_type="image/png", data=_png(), user=user
    )

    runs = {run["stepId"]: run for run in resumed["stepRuns"]}
    result = runs["intake-1"]["result"]
    assert result["method"] == "ocr"
    assert result["confidence"] == 92.0
    assert result["lowConfidence"] is False
    assert result["truncated"] is False
    assert result["chars"] == len(result["text"])
    assert result["totalChars"] == result["chars"]
    assert result["language"] == "eng+msa"
    assert result["languagesRequested"] == "eng+msa"
    assert result["languageFallback"] is False
    assert "Aduan kerosakan" in result["text"]
    assert runs["ai-1"]["status"] == "COMPLETED"


@pytest.mark.anyio
async def test_the_ai_receives_the_ocr_text(custom_stack, user, engine) -> None:
    llm = _Llm()
    stack = custom_stack(llm)
    instance_id = await _paused(stack, user)

    await stack.instance_service.submit_intake(
        instance_id, file_name="scan.png", mime_type="image/png", data=_png(), user=user
    )

    prompts = "\n".join(call["prompt"] for call in llm.text_calls)
    assert "Aduan kerosakan" in prompts
    assert "Equipment: Air conditioner" in prompts
    # Confidence is for the operator: the model never sees a score.
    assert "confidence" not in prompts.lower()


@pytest.mark.anyio
async def test_the_audit_event_keeps_hash_and_count_only(
    custom_stack, user, engine, pg_urls
) -> None:
    stack = custom_stack(_Llm())
    instance_id = await _paused(stack, user)

    await stack.instance_service.submit_intake(
        instance_id, file_name="scan.png", mime_type="image/png", data=_png(), user=user
    )

    with psycopg.connect(pg_urls.app) as connection:
        rows = connection.execute(
            "SELECT details FROM audit_events WHERE execution_id = %s "
            "AND action = 'ATTACHMENT_EXTRACTED'",
            (instance_id,),
        ).fetchall()

    assert rows, "the attachment event was not recorded"
    details = rows[0][0]
    assert set(details) == {"attachment_count", "file_hashes", "extracted_chars"}
    assert "confidence" not in details
    assert "lowConfidence" not in details


@pytest.mark.anyio
async def test_a_timeout_keeps_the_run_paused_and_a_retry_succeeds(
    custom_stack, user, engine
) -> None:
    stack = custom_stack(_Llm())
    instance_id = await _paused(stack, user)

    engine.error = RuntimeError("Tesseract process timeout")
    with pytest.raises(WorkflowError) as failure:
        await stack.instance_service.submit_intake(
            instance_id, file_name="scan.png", mime_type="image/png", data=_png(), user=user
        )
    assert failure.value.code == "OCR_TIMEOUT"
    assert failure.value.status_code == 503

    still = await stack.instance_service.detail(instance_id)
    assert still["instance"]["status"] == "PAUSED"
    assert still["instance"]["currentStep"] == "intake-1"
    assert not [run for run in still["stepRuns"] if run["stepId"] == "intake-1"]

    # The engine recovers, and the same run accepts the file on the second try.
    engine.error = None
    resumed = await stack.instance_service.submit_intake(
        instance_id, file_name="scan.png", mime_type="image/png", data=_png(), user=user
    )
    runs = {run["stepId"]: run for run in resumed["stepRuns"]}
    assert runs["intake-1"]["status"] == "COMPLETED"
    assert runs["intake-1"]["result"]["method"] == "ocr"


@pytest.mark.anyio
async def test_ocr_disabled_is_reported_without_running_the_file(
    custom_stack, user, engine, monkeypatch
) -> None:
    stack = custom_stack(_Llm())
    instance_id = await _paused(stack, user)

    class _Off(_Settings):
        ocr_enabled = False

    monkeypatch.setattr(file_reader, "get_ai_settings", lambda: _Off())
    with pytest.raises(WorkflowError) as failure:
        await stack.instance_service.submit_intake(
            instance_id, file_name="scan.png", mime_type="image/png", data=_png(), user=user
        )

    assert failure.value.code == "OCR_DISABLED"
    assert failure.value.status_code == 503
    still = await stack.instance_service.detail(instance_id)
    assert still["instance"]["status"] == "PAUSED"
