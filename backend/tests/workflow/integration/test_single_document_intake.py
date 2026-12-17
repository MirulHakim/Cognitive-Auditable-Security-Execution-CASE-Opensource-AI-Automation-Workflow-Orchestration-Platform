"""One document per workflow run, read at the real intake pause (PostgreSQL).

The route accepts a single multipart field named `file`. A successful upload
resumes the paused run only after the reader has validated and read the file.
The same run can be retried after a failure.
"""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any

import httpx
import psycopg
import pytest

from src.ai_intent import file_reader
from src.security.deps import get_current_user
from src.workflow.context import get_workflow_context
from src.workflow.errors import WorkflowError
from src.workflow.schemas import WorkflowStep

pytestmark = pytest.mark.anyio


class _Llm:
    model_name = "stub-model"

    def __init__(self) -> None:
        self.text_calls: list[str] = []

    async def generate_text(self, prompt: str, **kwargs: Any) -> str:
        self.text_calls.append(prompt)
        return "Stub reading."

    async def generate_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    async def health(self) -> dict[str, Any]:
        return {"reachable": True, "models": [self.model_name]}


def _steps(accepted: list[str] | None = None) -> list[WorkflowStep]:
    return [
        WorkflowStep(id="review-1", name="Review the case", type="review"),
        WorkflowStep(
            id="intake-1",
            name="Upload the document",
            type="intake",
            config={
                "acceptedFileTypes": accepted
                or ["pdf", "docx", "xlsx", "txt", "csv", "png"],
                "instruction": "",
            },
        ),
        WorkflowStep(
            id="ai-1",
            name="Summarise",
            type="llm_agent",
            config={"instruction": "Summarise the case."},
        ),
        WorkflowStep(
            id="check-1",
            name="Check the reading",
            type="validation",
            config={"requiredFields": ["intake.intake-1"]},
        ),
    ]


async def _paused(stack, user, *, accepted=None, name: str = "Single document case") -> str:
    created = await stack.template_service.create(name, _steps(accepted), user)
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    started = await stack.instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    await stack.instance_service.respond(
        instance_id, approved=True, comments="Run it.", user=user
    )
    return instance_id


def _result(detail: dict, step_id: str = "intake-1") -> dict:
    return next(run for run in detail["stepRuns"] if run["stepId"] == step_id)["result"]


def _pdf(text: str) -> bytes:
    import pymupdf

    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), text)
    data = document.tobytes()
    document.close()
    return data


def _docx(text: str) -> bytes:
    from docx import Document

    document = Document()
    document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _xlsx(text: str) -> bytes:
    from openpyxl import Workbook

    workbook = Workbook()
    workbook.active["A1"] = text
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _png() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (160, 80), "white").save(buffer, format="PNG")
    return buffer.getvalue()


FORMATS = [
    ("letter.pdf", "application/pdf", lambda: _pdf("Aduan paip bocor"), "Aduan paip bocor"),
    ("letter.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", lambda: _docx("Aduan paip bocor"), "Aduan paip bocor"),
    ("sheet.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", lambda: _xlsx("Aduan paip bocor"), "Aduan paip bocor"),
    ("notes.txt", "text/plain", lambda: b"Aduan paip bocor", "Aduan paip bocor"),
    ("rows.csv", "text/csv", lambda: b"id,item\n1,Pump\n", "| 1 | Pump |"),
]


async def test_one_text_file_resumes_the_run_and_reaches_the_ai(custom_stack, user) -> None:
    llm = _Llm()
    stack = custom_stack(llm)
    instance_id = await _paused(stack, user)

    resumed = await stack.instance_service.submit_intake(
        instance_id,
        file_name="aduan.txt",
        mime_type="text/plain",
        data=b"Paip bocor di blok B.",
        user=user,
    )

    result = _result(resumed)
    assert result["fileName"] == "aduan.txt"
    assert result["text"] == "Paip bocor di blok B."
    assert result["fileHash"]
    assert resumed["instance"]["status"] == "PAUSED"
    assert resumed["pendingApproval"]["step"]["id"] == "gate_2"
    check = next(run for run in resumed["stepRuns"] if run["stepId"] == "check-1")
    assert check["status"] == "COMPLETED"
    assert "Paip bocor di blok B." in "\n".join(llm.text_calls)


@pytest.mark.parametrize(("name", "mime", "build", "marker"), FORMATS)
async def test_each_supported_format_uses_the_same_contract(
    custom_stack, user, name, mime, build, marker
) -> None:
    stack = custom_stack(_Llm())
    instance_id = await _paused(stack, user, name="Format case")

    resumed = await stack.instance_service.submit_intake(
        instance_id, file_name=name, mime_type=mime, data=build(), user=user
    )

    result = _result(resumed)
    assert result["fileName"] == name
    assert marker in result["text"]
    assert result["truncated"] is False


async def test_an_image_reports_ocr_metadata(custom_stack, user, monkeypatch) -> None:
    def fake_ocr(data: bytes) -> dict[str, Any]:
        return {
            "text": "Aduan kerosakan",
            "confidence": 91.5,
            "language": "eng+msa",
            "languagesRequested": "eng+msa",
            "languageFallback": False,
        }

    monkeypatch.setattr(file_reader, "_ocr_image", fake_ocr)
    stack = custom_stack(_Llm())
    instance_id = await _paused(stack, user, accepted=["png"])

    resumed = await stack.instance_service.submit_intake(
        instance_id,
        file_name="scan.png",
        mime_type="image/png",
        data=_png(),
        user=user,
    )

    result = _result(resumed)
    assert result["method"] == "ocr"
    assert result["text"] == "Aduan kerosakan"
    assert result["confidence"] == 91.5
    assert result["language"] == "eng+msa"
    assert result["languagesRequested"] == "eng+msa"
    assert result["languageFallback"] is False


async def test_a_bad_signature_keeps_the_run_paused(custom_stack, user) -> None:
    stack = custom_stack(_Llm())
    instance_id = await _paused(stack, user)

    with pytest.raises(WorkflowError) as failure:
        await stack.instance_service.submit_intake(
            instance_id,
            file_name="report.txt",
            mime_type="text/plain",
            data=b"\x00\x01binary",
            user=user,
        )

    assert failure.value.code == "FILE_SIGNATURE_MISMATCH"
    still = await stack.instance_service.detail(instance_id)
    assert still["instance"]["status"] == "PAUSED"
    assert still["instance"]["currentStep"] == "intake-1"
    assert not [run for run in still["stepRuns"] if run["stepId"] == "intake-1"]


async def test_an_unsupported_format_is_refused(custom_stack, user) -> None:
    stack = custom_stack(_Llm())
    instance_id = await _paused(stack, user)

    with pytest.raises(WorkflowError) as failure:
        await stack.instance_service.submit_intake(
            instance_id,
            file_name="program.exe",
            mime_type="application/octet-stream",
            data=b"MZ\x90\x00",
            user=user,
        )

    assert failure.value.code == "UNSUPPORTED_FILE_TYPE"
    assert failure.value.status_code == 422
    still = await stack.instance_service.detail(instance_id)
    assert still["instance"]["status"] == "PAUSED"


async def test_an_encrypted_ooxml_is_still_refused(custom_stack, user) -> None:
    stack = custom_stack(_Llm())
    instance_id = await _paused(stack, user)

    with pytest.raises(WorkflowError) as failure:
        await stack.instance_service.submit_intake(
            instance_id,
            file_name="secret.docx",
            mime_type=(
                "application/vnd.openxmlformats-officedocument."
                "wordprocessingml.document"
            ),
            data=b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600,
            user=user,
        )

    assert failure.value.code == "DOCX_ENCRYPTED"
    assert "password" in failure.value.message.lower()
    still = await stack.instance_service.detail(instance_id)
    assert still["instance"]["status"] == "PAUSED"


async def test_the_stored_preview_is_capped_at_four_thousand_characters(
    custom_stack, user
) -> None:
    stack = custom_stack(_Llm())
    instance_id = await _paused(stack, user)
    text = ("Aduan paip bocor. " * 600).strip()
    assert len(text) > 4_000

    resumed = await stack.instance_service.submit_intake(
        instance_id,
        file_name="long.txt",
        mime_type="text/plain",
        data=text.encode("utf-8"),
        user=user,
    )

    result = _result(resumed)
    assert len(result["text"]) == 4000
    assert result["chars"] == len(text)
    assert result["truncated"] is False


async def test_the_audit_event_records_one_attachment(
    custom_stack, user, pg_urls
) -> None:
    stack = custom_stack(_Llm())
    instance_id = await _paused(stack, user)

    await stack.instance_service.submit_intake(
        instance_id,
        file_name="one.txt",
        mime_type="text/plain",
        data=b"Only document.",
        user=user,
    )

    with psycopg.connect(pg_urls.app) as connection:
        rows = connection.execute(
            "SELECT details FROM audit_events WHERE execution_id = %s "
            "AND action = 'ATTACHMENT_EXTRACTED'",
            (instance_id,),
        ).fetchall()
    details = rows[0][0]
    assert details["attachment_count"] == 1
    assert len(details["file_hashes"]) == 1
    assert set(details) == {"attachment_count", "file_hashes", "extracted_chars"}


@pytest.fixture
async def intake_client(stack, user):
    """The real app with identity and the workflow context injected."""
    import server

    application = server.app
    application.dependency_overrides[get_current_user] = lambda: user
    application.dependency_overrides[get_workflow_context] = lambda: SimpleNamespace(
        instance_service=stack.instance_service
    )
    transport = httpx.ASGITransport(app=application)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as session:
            yield session
    finally:
        application.dependency_overrides.clear()


async def test_a_full_fifteen_megabyte_file_passes_over_http(
    stack, user, intake_client
) -> None:
    """The multipart layer must not cap the file below the 15 MB route limit."""
    from src.workflow.routes import MAX_INTAKE_BYTES

    instance_id = await _paused(stack, user, accepted=["txt"], name="HTTP 15 MB")
    data = b"x" * MAX_INTAKE_BYTES

    response = await intake_client.post(
        f"/api/instances/{instance_id}/intake",
        files=[("file", ("large.txt", data, "text/plain"))],
    )

    assert response.status_code == 200, response.text
    result = _result(response.json())
    assert result["bytes"] == MAX_INTAKE_BYTES
    # The text budget still applies after the file passes the size check.
    assert result["truncated"] is True
    assert result["totalChars"] == MAX_INTAKE_BYTES


async def test_one_byte_over_the_limit_is_refused_over_http(
    stack, user, intake_client
) -> None:
    from src.workflow.routes import MAX_INTAKE_BYTES

    instance_id = await _paused(stack, user, accepted=["txt"], name="HTTP over 15 MB")
    data = b"x" * (MAX_INTAKE_BYTES + 1)

    response = await intake_client.post(
        f"/api/instances/{instance_id}/intake",
        files=[("file", ("large.txt", data, "text/plain"))],
    )

    assert response.status_code == 413, response.text
    assert response.json()["error"]["code"] == "FILE_TOO_LARGE"
    still = await stack.instance_service.detail(instance_id)
    assert still["instance"]["status"] == "PAUSED"


async def test_the_http_route_refuses_a_disallowed_extension_with_an_allowed_mime(
    stack, user, intake_client
) -> None:
    """The name decides the format, so `scan.exe` cannot pass as a PDF."""
    instance_id = await _paused(stack, user, name="HTTP bad extension")

    response = await intake_client.post(
        f"/api/instances/{instance_id}/intake",
        files=[("file", ("scan.exe", b"%PDF-1.4\nreal enough", "application/pdf"))],
    )

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "UNSUPPORTED_FILE_TYPE"
    still = await stack.instance_service.detail(instance_id)
    assert still["instance"]["status"] == "PAUSED"


async def test_the_http_route_takes_one_file_and_rejects_zero_or_two(
    stack, user, intake_client
) -> None:
    accepted = await _paused(stack, user, name="HTTP one file")

    ok = await intake_client.post(
        f"/api/instances/{accepted}/intake",
        files=[("file", ("only.txt", b"Only.", "text/plain"))],
    )
    assert ok.status_code == 200, ok.text
    assert _result(ok.json())["fileName"] == "only.txt"

    empty_id = await _paused(stack, user, name="HTTP no file")
    empty = await intake_client.post(f"/api/instances/{empty_id}/intake")
    assert empty.status_code == 422
    assert empty.json()["error"]["code"] == "INTAKE_NO_FILE"

    two_id = await _paused(stack, user, name="HTTP two files")
    two = await intake_client.post(
        f"/api/instances/{two_id}/intake",
        files=[
            ("file", ("one.txt", b"1", "text/plain")),
            ("file", ("two.txt", b"2", "text/plain")),
        ],
    )
    assert two.status_code == 422
    assert two.json()["error"]["code"] == "INTAKE_MULTIPLE_FILES"
    still = await stack.instance_service.detail(two_id)
    assert still["instance"]["status"] == "PAUSED"
    assert not [run for run in still["stepRuns"] if run["stepId"] == "intake-1"]

    legacy_id = await _paused(stack, user, name="HTTP legacy field")
    legacy = await intake_client.post(
        f"/api/instances/{legacy_id}/intake",
        files=[("files", ("one.txt", b"1", "text/plain"))],
    )
    assert legacy.status_code == 422
    assert legacy.json()["error"]["code"] == "INTAKE_MULTIPLE_FILES"
