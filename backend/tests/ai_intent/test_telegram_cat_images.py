"""Cat-image Excel request lifecycle tests (mocked image source and Telegram).

These tests cover the deterministic request path, image validation, XLSX image
embedding, workbook inspection, Telegram document delivery and failure cases.
Provider network calls are mocked; no real Telegram delivery is claimed here.
"""

from __future__ import annotations

import base64
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.memory import MemorySaver
from openpyxl import load_workbook
from PIL import Image

from src.ai_intent.spreadsheet import (
    build_spreadsheet_draft,
    parse_spreadsheet_request,
)
from src.integrations import DeliveryError
from src.integrations.telegram import send_telegram
from src.workflow import image_source
from src.workflow.document_engine import (
    DocumentError,
    compile_custom_document,
    validate_xlsx_workbook,
)
from src.workflow.document_formats import validate_image_bytes
from src.workflow.document_service import DocumentService
from src.workflow.engine import WorkflowEngine
from src.workflow.outbound import (
    build_delivery_snapshot,
    deliver_terminal,
    resolve_plan,
)
from src.workflow.rules import validate_ai_draft, validate_business_rules
from src.workflow.schemas import CreateTemplateRequest

pytestmark = pytest.mark.anyio

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
OPERATOR_ID = "11111111-1111-4111-8111-111111111111"
CAT_REQUEST = "Generate an Excel sheet containing images of cats."


def _png_bytes(index: int, size: tuple[int, int] = (120, 120)) -> bytes:
    image = Image.new("RGB", size, ((index * 50) % 255, 80, 140))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _image_block(index: int) -> dict[str, Any]:
    return {
        "data": base64.b64encode(_png_bytes(index)).decode("ascii"),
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


async def _fake_fetch_images(request: dict[str, Any]) -> list[dict[str, Any]]:
    assert request["query"] == "cat"
    return [_image_block(index) for index in range(3)]


class _StreamResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = dict(headers or {})
        self._chunks = list(chunks or [])
        self.chunks_read = 0

    async def __aenter__(self) -> "_StreamResponse":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            self.chunks_read += 1
            yield chunk

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _StreamClient:
    def __init__(
        self, responses: list[_StreamResponse], options: dict[str, Any]
    ) -> None:
        self._responses = list(responses)
        self._options = options
        self.calls: list[tuple[str, str]] = []

    async def __aenter__(self) -> "_StreamClient":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    def stream(self, method: str, url: str, **kwargs: Any) -> _StreamResponse:
        self.calls.append((method, url))
        return self._responses.pop(0)


class _Repo:
    def __init__(self) -> None:
        self.generated: dict[str, dict[str, Any]] = {}

    async def create_generated(self, **kwargs: Any) -> dict[str, Any]:
        document_id = f"doc-{len(self.generated) + 1}"
        record = {
            "id": document_id,
            "scope": kwargs["scope"],
            "name": kwargs["name"],
            "format": kwargs["fmt"],
            "mimeType": kwargs["mime_type"],
            "sizeBytes": kwargs["size_bytes"],
            "templateId": kwargs["template_id"],
            "workflowInstanceId": kwargs["workflow_instance_id"],
            "kind": "generated",
        }
        self.generated[document_id] = {
            **record,
            "workspace_id": kwargs["workspace_id"],
            "operator_id": kwargs["operator_id"],
            "storage_path": kwargs["storage_path"],
        }
        return record


class _NoLlm:
    model_name = "should-not-be-called"

    async def generate_json(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("deterministic image workbook must not call the LLM")

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        raise AssertionError("deterministic image workbook must not call the LLM")


@pytest.fixture
def managed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = (tmp_path / "managed").resolve()
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("src.workflow.document_engine.managed_root", lambda: root)
    monkeypatch.setattr("src.workflow.document_service.managed_root", lambda: root)
    return root


# ---------------------------------------------------------------------------
# Test A: approval pending / request recognition
# ---------------------------------------------------------------------------


def test_cat_request_is_recognized_and_draft_waits_for_approval() -> None:
    parsed = parse_spreadsheet_request(CAT_REQUEST)
    assert parsed.intent is True
    assert parsed.complete is True
    assert parsed.payload is not None
    assert parsed.payload["imageRequest"] == {
        "query": "cat",
        "subject": "cats",
        "count": 4,
        "label": "Cat",
    }
    sheet = parsed.payload["sheets"][0]
    assert sheet["name"] == "Cat Images"
    assert "images" not in sheet
    assert "base64" not in json.dumps(parsed.payload).lower()

    draft = build_spreadsheet_draft(parsed, source="TELEGRAM")
    request = CreateTemplateRequest.model_validate(draft)
    assert validate_ai_draft(request.name, request.steps, CAT_REQUEST) == []
    assert validate_business_rules(request.name, request.steps) == []
    assert [step.type for step in request.steps] == [
        "trigger_telegram",
        "document",
        "telegram",
    ]
    document = request.steps[1]
    assert document.config["templateId"] == "CUSTOM_FORMAT"
    assert document.config["outputFormat"] == "XLSX"
    assert "images of cats" in document.config["instructions"]
    telegram = request.steps[2]
    assert telegram.config["telegramChatId"] == "{{sender}}"
    assert telegram.config["attachGenerated"] is True
    assert "cat images workbook" in telegram.config["telegramMessage"].lower()


# ---------------------------------------------------------------------------
# Test B/C: approval accepted, workbook generated and inspected
# ---------------------------------------------------------------------------


async def test_resolved_cat_request_compiles_workbook_with_embedded_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed = parse_spreadsheet_request(CAT_REQUEST)
    assert parsed.payload is not None
    monkeypatch.setattr(image_source, "fetch_images_for_request", _fake_fetch_images)

    resolved = await image_source.resolve_image_request(parsed.payload)
    assert "imageRequest" not in resolved
    assert len(resolved["sheets"][0]["images"]) == 3
    # The checkpoint payload stays metadata-only.
    assert parsed.payload["imageRequest"]["query"] == "cat"
    assert "images" not in parsed.payload["sheets"][0]

    target = tmp_path / "cat_images.xlsx"
    compiled = compile_custom_document(fmt="XLSX", payload=resolved, target=target)
    assert compiled.mime_type == XLSX_MIME
    assert target.is_file()

    workbook = load_workbook(target)
    try:
        assert workbook.sheetnames == ["Cat Images"]
        sheet = workbook["Cat Images"]
        assert sheet["A1"].value == "Cat Images"
        assert [sheet.cell(row=2, column=i).value for i in range(1, 5)] == [
            "Image",
            "Description",
            "Source",
            "License",
        ]
        assert len(sheet._images) == 3
        anchors = [
            (image.anchor._from.col, image.anchor._from.row)
            for image in sheet._images
        ]
        assert anchors == [(0, 2), (0, 3), (0, 4)]
        assert "Cat image 1" in str(sheet["B3"].value)
        assert sheet["C3"].value == "Wikimedia Commons"
        assert "CC BY-SA 4.0" in str(sheet["D3"].value)
        assert "Example Photographer" in str(sheet["D3"].value)
        assert sheet.row_dimensions[3].height >= 100
        assert sheet.column_dimensions["A"].width >= 20
    finally:
        workbook.close()

    with zipfile.ZipFile(target) as archive:
        names = archive.namelist()
        media = [name for name in names if name.startswith("xl/media/")]
        assert len(media) == 3
        rels = [
            name
            for name in names
            if name.startswith("xl/drawings/_rels/") and name.endswith(".rels")
        ]
        assert rels
        assert any(b"relationships/image" in archive.read(name) for name in rels)

    validate_xlsx_workbook(target.read_bytes(), expected_images=3)
    with pytest.raises(DocumentError) as error:
        validate_xlsx_workbook(target.read_bytes(), expected_images=4)
    assert error.value.code == "XLSX_INVALID"


async def test_document_service_resolves_cat_images_and_names_file(
    managed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed = parse_spreadsheet_request(CAT_REQUEST)
    assert parsed.payload is not None
    monkeypatch.setattr(image_source, "fetch_images_for_request", _fake_fetch_images)
    service = DocumentService(_Repo(), _NoLlm())  # type: ignore[arg-type]
    state = {
        "instanceId": "instance-cat-1",
        "operatorId": OPERATOR_ID,
        "operatorRole": "OPERATOR",
        "input": {
            "subject": "Cat images",
            "message": CAT_REQUEST,
            "source": "TELEGRAM",
            "sender": "tg:777001",
            "_xlsx_payload": parsed.payload,
        },
        "events": [],
    }
    document = await service.generate_custom_for_workflow(
        state=state,
        output_format="XLSX",
        output_scope="PERSONAL",
        filename_pattern="",
        instructions=None,
        fallback_name="Cat images",
    )
    path = Path(document["file"])
    assert path.is_file()
    assert document["fileName"] == "cat_images.xlsx"
    assert document["mimeType"] == XLSX_MIME
    assert document["usedAi"] is False
    assert state["input"]["_xlsx_payload"] is parsed.payload
    assert "images" not in parsed.payload["sheets"][0]
    workbook = load_workbook(path)
    try:
        assert len(workbook["Cat Images"]._images) == 3
    finally:
        workbook.close()


# ---------------------------------------------------------------------------
# Test D: Telegram document delivery
# ---------------------------------------------------------------------------


class _RecordingDelivery:
    configured = True

    def __init__(self, error: DeliveryError | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error = error

    async def deliver(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error


class _Outbox:
    def __init__(self) -> None:
        self.delivered: list[tuple[str, str, int]] = []
        self.failed: list[tuple[str, str, int, str]] = []
        self.uncertain: list[tuple[str, str, int, str]] = []
        self.retryable: list[tuple[str, str, int, str]] = []

    async def prepare(self, **kwargs: Any) -> dict[str, Any]:
        return {
            "delivery_id": "delivery-1",
            "status": "PENDING",
            "attempts": 0,
            "max_attempts": 3,
        }

    async def claim(self, instance_id: str, step_id: str) -> dict[str, Any]:
        return {
            "delivery_id": "delivery-1",
            "status": "ATTEMPTING",
            "attempts": 1,
            "max_attempts": 3,
        }

    async def mark_delivered(
        self, instance_id: str, step_id: str, attempts: int
    ) -> dict[str, Any]:
        self.delivered.append((instance_id, step_id, attempts))
        return {
            "delivery_id": "delivery-1",
            "status": "DELIVERED",
            "attempts": attempts,
        }

    async def mark_failed(
        self, instance_id: str, step_id: str, attempts: int, code: str
    ) -> dict[str, Any]:
        self.failed.append((instance_id, step_id, attempts, code))
        return {
            "delivery_id": "delivery-1",
            "status": "FAILED",
            "attempts": attempts,
        }

    async def mark_uncertain(
        self, instance_id: str, step_id: str, attempts: int, code: str
    ) -> None:
        self.uncertain.append((instance_id, step_id, attempts, code))

    async def mark_retryable(
        self, instance_id: str, step_id: str, attempts: int, code: str
    ) -> None:
        self.retryable.append((instance_id, step_id, attempts, code))

    async def get(self, instance_id: str, step_id: str) -> dict[str, Any] | None:
        return None


async def _authorise(_reviewer: str, _channel: str, _recipient: str) -> bool:
    return True


def _telegram_step() -> dict[str, Any]:
    return {
        "id": "send-1",
        "type": "telegram",
        "config": {
            "recipientMode": "manual",
            "telegramChatId": "{{sender}}",
            "telegramMessage": "Your cat images workbook is attached.",
            "attachments": [],
            "attachGenerated": True,
        },
    }


async def test_cat_workbook_reaches_telegram_document_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed = parse_spreadsheet_request(CAT_REQUEST)
    assert parsed.payload is not None
    monkeypatch.setattr(image_source, "fetch_images_for_request", _fake_fetch_images)
    resolved = await image_source.resolve_image_request(parsed.payload)
    path = tmp_path / "cat_images.xlsx"
    compile_custom_document(fmt="XLSX", payload=resolved, target=path)
    monkeypatch.setattr("src.workflow.outbound.resolve_document", lambda _recorded: path)

    step = _telegram_step()
    state = {
        "instanceId": "exec-cat-1",
        "operatorId": OPERATOR_ID,
        "input": {"sender": "tg:777001", "source": "TELEGRAM"},
        "events": [
            {
                "stepId": "doc-1",
                "stepType": "document",
                "status": "COMPLETED",
                "result": {
                    "file": str(path),
                    "fileName": "cat_images.xlsx",
                    "documentId": "11111111-1111-4111-8111-111111111111",
                },
            }
        ],
    }
    plan = resolve_plan(
        step,
        case_input=state["input"],
        ai_text="",
        prior_events=state["events"],
    )
    assert plan.recipient == "777001"
    assert plan.body == "Your cat images workbook is attached."
    assert len(plan.deliverables) == 1
    assert plan.deliverables[0][1] == "cat_images.xlsx"
    assert plan.deliverables[0][2] == XLSX_MIME

    snapshot = build_delivery_snapshot(
        plan, instance_id=state["instanceId"], step_id="send-1"
    )
    delivery = _RecordingDelivery()
    outbox = _Outbox()
    result = await deliver_terminal(
        step,
        state=state,
        delivery=delivery,
        outbox=outbox,
        approved_snapshot=snapshot,
        approved_by="u-approver",
        authorise_recipient=_authorise,
    )
    assert result["delivered"] is True
    assert outbox.delivered == [("exec-cat-1", "send-1", 1)]
    assert outbox.failed == []
    assert len(delivery.calls) == 1
    call = delivery.calls[0]
    assert call["provider"] == "telegram"
    assert call["recipient"] == "777001"
    name, mime_type, data = call["attachments"][0]
    assert name == "cat_images.xlsx"
    assert mime_type == XLSX_MIME
    assert data == path.read_bytes()


# ---------------------------------------------------------------------------
# Test E: approval rejection
# ---------------------------------------------------------------------------


async def test_gate1_rejection_does_not_generate_or_deliver_cat_workbook() -> None:
    parsed = parse_spreadsheet_request(CAT_REQUEST)
    draft = build_spreadsheet_draft(parsed, source="TELEGRAM")
    steps = draft["steps"]
    document_calls: list[dict[str, Any]] = []

    class _DocumentService:
        async def generate_custom_for_workflow(self, **kwargs: Any) -> dict[str, Any]:
            document_calls.append(kwargs)
            raise AssertionError("rejected request must not generate a workbook")

    class _Delivery:
        configured = True

        async def deliver(self, **kwargs: Any) -> None:
            raise AssertionError("rejected request must not deliver")

    engine = WorkflowEngine(
        checkpointer=MemorySaver(),
        llm=_NoLlm(),  # type: ignore[arg-type]
        vault=None,
        document_service=_DocumentService(),  # type: ignore[arg-type]
        delivery=_Delivery(),  # type: ignore[arg-type]
    )
    state = {
        "instanceId": "run-cat-reject",
        "operatorId": OPERATOR_ID,
        "templateName": draft["name"],
        "input": {
            "sender": "tg:777001",
            "source": "TELEGRAM",
            "_xlsx_payload": parsed.payload,
        },
        "steps": steps,
        "cursor": 0,
        "outcome": "RUNNING",
        "finalStatus": None,
        "failureCode": None,
        "events": [],
    }
    started = await engine.start(state)
    assert engine.interrupt_of(started)["gate"] == 1
    result = await engine.resume(
        "run-cat-reject",
        {"approved": False, "by": "u-approver", "comments": "No"},
    )
    assert result["finalStatus"] == "REJECTED_GATE1"
    assert document_calls == []
    assert {event["stepType"] for event in result["events"]} == {"gate_1"}


# ---------------------------------------------------------------------------
# Test F: failure and retry cases
# ---------------------------------------------------------------------------


def test_unresolved_image_request_fails_instead_of_text_only_workbook(
    tmp_path: Path,
) -> None:
    parsed = parse_spreadsheet_request(CAT_REQUEST)
    assert parsed.payload is not None
    target = tmp_path / "unresolved.xlsx"
    with pytest.raises(DocumentError) as error:
        compile_custom_document(fmt="XLSX", payload=parsed.payload, target=target)
    assert error.value.code == "DOCUMENT_IMAGE_SOURCE_REQUIRED"
    assert not target.exists()


def test_invalid_image_bytes_are_rejected() -> None:
    with pytest.raises(DocumentError) as error:
        validate_image_bytes(b"not an image", context="cat image")
    assert error.value.code == "DOCUMENT_IMAGE_INVALID"
    with pytest.raises(DocumentError) as mismatch:
        validate_image_bytes(_png_bytes(0), mime="image/jpeg", context="cat image")
    assert mismatch.value.code == "DOCUMENT_IMAGE_INVALID"


async def test_image_source_unavailable_and_invalid_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_candidates(query: str, limit: int) -> list[dict[str, str]]:
        return []

    monkeypatch.setattr(image_source, "search_image_candidates", no_candidates)
    with pytest.raises(DocumentError) as unavailable:
        await image_source.fetch_images_for_request({"query": "cat", "count": 4})
    assert unavailable.value.code == "IMAGE_SOURCE_UNAVAILABLE"

    async def one_candidate(query: str, limit: int) -> list[dict[str, str]]:
        return [
            {
                "url": "https://upload.wikimedia.org/example.jpg",
                "mime": "image/jpeg",
                "title": "Cat.jpg",
                "descriptionurl": "https://commons.wikimedia.org/wiki/File:Cat.jpg",
                "license": "CC BY-SA 4.0",
                "licenseUrl": "",
                "author": "Example",
                "description": "Cat",
            }
        ]

    async def invalid_bytes(url: str) -> bytes:
        return b"not an image"

    monkeypatch.setattr(image_source, "search_image_candidates", one_candidate)
    monkeypatch.setattr(image_source, "fetch_image_bytes", invalid_bytes)
    with pytest.raises(DocumentError) as invalid:
        await image_source.fetch_images_for_request({"query": "cat", "count": 4})
    assert invalid.value.code == "DOCUMENT_IMAGE_INVALID"

    async def unavailable_bytes(url: str) -> bytes:
        raise DocumentError("IMAGE_SOURCE_UNAVAILABLE", "offline", 503)

    monkeypatch.setattr(image_source, "fetch_image_bytes", unavailable_bytes)
    with pytest.raises(DocumentError) as offline:
        await image_source.fetch_images_for_request({"query": "cat", "count": 4})
    assert offline.value.code == "IMAGE_SOURCE_UNAVAILABLE"


async def test_fetch_images_uses_wikimedia_license_metadata_and_validates_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    png_one = _png_bytes(0)
    png_two = _png_bytes(1)
    calls: list[tuple[str, dict[str, Any]]] = []

    class _Response:
        def __init__(self, payload: dict[str, Any] | None = None, content: bytes = b"") -> None:
            self._payload = payload
            self.content = content
            self.headers = {"content-type": "image/png"}
            self.status_code = 200

        async def __aenter__(self) -> "_Response":
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

        async def aiter_bytes(self):
            yield self.content

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._payload or {}

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

        def stream(self, method: str, url: str, **kwargs: Any) -> _Response:
            calls.append((url, kwargs))
            return _Response(
                content=png_one if url.endswith("cat-one.jpg") else png_two
            )

        async def get(self, url: str, **kwargs: Any) -> _Response:
            calls.append((url, kwargs))
            if url == image_source.WIKIMEDIA_API:
                return _Response(
                    {
                        "query": {
                            "pages": [
                                {
                                    "title": "File:Cat one.jpg",
                                    "imageinfo": [
                                        {
                                            "mime": "image/png",
                                            "thumburl": "https://upload.wikimedia.org/cat-one.jpg",
                                            "descriptionurl": "https://commons.wikimedia.org/wiki/File:Cat_one.jpg",
                                            "extmetadata": {
                                                "LicenseShortName": {"value": "CC BY-SA 4.0"},
                                                "Artist": {"value": "<a href='#'>Photographer</a>"},
                                                "ImageDescription": {"value": "A cat on a sofa"},
                                            },
                                        }
                                    ],
                                },
                                {
                                    "title": "File:No license.jpg",
                                    "imageinfo": [
                                        {
                                            "mime": "image/jpeg",
                                            "thumburl": "https://upload.wikimedia.org/no-license.jpg",
                                            "extmetadata": {},
                                        }
                                    ],
                                },
                                {
                                    "title": "File:Cat two.png",
                                    "imageinfo": [
                                        {
                                            "mime": "image/png",
                                            "thumburl": "https://upload.wikimedia.org/cat-two.png",
                                            "descriptionurl": "https://commons.wikimedia.org/wiki/File:Cat_two.png",
                                            "extmetadata": {
                                                "LicenseShortName": {"value": "CC0"},
                                                "Artist": {"value": "Second Photographer"},
                                            },
                                        }
                                    ],
                                },
                            ]
                        }
                    }
                )
            return _Response(
                content=png_one if url.endswith("cat-one.jpg") else png_two
            )

    monkeypatch.setattr(image_source.httpx, "AsyncClient", _Client)
    images = await image_source.fetch_images_for_request({"query": "cat", "count": 2})
    assert len(images) == 2
    assert [image["license"] for image in images] == ["CC BY-SA 4.0", "CC0"]
    assert images[0]["author"] == "Photographer"
    assert images[0]["description"] == "A cat on a sofa"
    assert images[0]["source"] == "Wikimedia Commons"
    assert calls[0][0] == image_source.WIKIMEDIA_API
    assert calls[0][1]["params"]["gsrsearch"] == "filetype:bitmap cat"
    assert all(call[0].startswith("https://upload.wikimedia.org/") for call in calls[1:])


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example/cat.png",
        "http://upload.wikimedia.org/cat.png",
        "https://upload.wikimedia.org.evil.example/cat.png",
        "https://upload.wikimedia.org:444/cat.png",
    ],
)
async def test_fetch_image_rejects_redirects_outside_approved_hosts(
    target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    options: dict[str, Any] = {}
    client = _StreamClient(
        [_StreamResponse(status_code=302, headers={"location": target})], options
    )

    def _factory(**kwargs: Any) -> _StreamClient:
        options.update(kwargs)
        return client

    monkeypatch.setattr(image_source.httpx, "AsyncClient", _factory)

    with pytest.raises(DocumentError) as error:
        await image_source.fetch_image_bytes(
            "https://upload.wikimedia.org/start.png"
        )

    assert error.value.code == "DOCUMENT_IMAGE_INVALID"
    assert client.calls == [
        ("GET", "https://upload.wikimedia.org/start.png")
    ]
    assert options["follow_redirects"] is False


async def test_fetch_image_follows_redirect_only_to_approved_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    options: dict[str, Any] = {}
    client = _StreamClient(
        [
            _StreamResponse(
                status_code=302,
                headers={"Location": "https://commons.wikimedia.org/final.png"},
            ),
            _StreamResponse(
                headers={"Content-Type": "image/png"}, chunks=[b"PNGDATA"]
            ),
        ],
        options,
    )

    def _factory(**kwargs: Any) -> _StreamClient:
        options.update(kwargs)
        return client

    monkeypatch.setattr(image_source.httpx, "AsyncClient", _factory)

    data = await image_source.fetch_image_bytes(
        "https://upload.wikimedia.org/start.png"
    )

    assert data == b"PNGDATA"
    assert client.calls == [
        ("GET", "https://upload.wikimedia.org/start.png"),
        ("GET", "https://commons.wikimedia.org/final.png"),
    ]
    assert options["follow_redirects"] is False


async def test_fetch_image_rejects_oversized_content_length_without_reading_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    options: dict[str, Any] = {}
    response = _StreamResponse(
        headers={
            "content-type": "image/png",
            "content-length": str(image_source.MAX_IMAGE_BYTES + 1),
        },
        chunks=[b"body must not be read"],
    )
    client = _StreamClient([response], options)

    def _factory(**kwargs: Any) -> _StreamClient:
        options.update(kwargs)
        return client

    monkeypatch.setattr(image_source.httpx, "AsyncClient", _factory)

    with pytest.raises(DocumentError) as error:
        await image_source.fetch_image_bytes(
            "https://upload.wikimedia.org/cat.png"
        )

    assert error.value.code == "DOCUMENT_IMAGE_TOO_LARGE"
    assert error.value.status_code == 413
    assert response.chunks_read == 0


async def test_fetch_image_stops_streaming_when_body_exceeds_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    options: dict[str, Any] = {}
    chunk = b"x" * (1024 * 1024)
    response = _StreamResponse(
        headers={"content-type": "image/png"},
        chunks=[chunk] * 20,
    )
    client = _StreamClient([response], options)

    def _factory(**kwargs: Any) -> _StreamClient:
        options.update(kwargs)
        return client

    monkeypatch.setattr(image_source.httpx, "AsyncClient", _factory)

    with pytest.raises(DocumentError) as error:
        await image_source.fetch_image_bytes(
            "https://upload.wikimedia.org/cat.png"
        )

    assert error.value.code == "DOCUMENT_IMAGE_TOO_LARGE"
    assert error.value.status_code == 413
    # Five chunks are exactly the 5 MB limit; the sixth chunk is rejected.
    assert response.chunks_read == 6


async def test_send_telegram_uses_send_document_with_cat_filename_and_mime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posts: list[tuple[str, dict[str, Any]]] = []

    class _Response:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"ok": True}

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

        async def post(self, url: str, **kwargs: Any) -> _Response:
            posts.append((url, kwargs))
            return _Response()

    monkeypatch.setattr("src.integrations.telegram.httpx.AsyncClient", _Client)
    data = b"PK\x03\x04cat-xlsx-bytes"
    await send_telegram(
        secret="123:token",
        chat_id="777001",
        text="Your cat images workbook is attached.",
        attachments=[("cat_images.xlsx", XLSX_MIME, data)],
    )
    assert len(posts) == 1
    url, kwargs = posts[0]
    assert url.endswith("/sendDocument")
    assert kwargs["data"] == {
        "chat_id": "777001",
        "caption": "Your cat images workbook is attached.",
    }
    assert kwargs["files"]["document"] == ("cat_images.xlsx", data, XLSX_MIME)


async def test_document_service_reports_image_source_failure(
    managed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed = parse_spreadsheet_request(CAT_REQUEST)
    assert parsed.payload is not None

    async def fail(request: dict[str, Any]) -> list[dict[str, Any]]:
        raise DocumentError("IMAGE_SOURCE_UNAVAILABLE", "offline", 503)

    monkeypatch.setattr(image_source, "fetch_images_for_request", fail)
    repo = _Repo()
    service = DocumentService(repo, _NoLlm())  # type: ignore[arg-type]
    state = {
        "instanceId": "instance-cat-fail",
        "operatorId": OPERATOR_ID,
        "operatorRole": "OPERATOR",
        "input": {"_xlsx_payload": parsed.payload},
        "events": [],
    }
    with pytest.raises(DocumentError) as error:
        await service.generate_custom_for_workflow(
            state=state,
            output_format="XLSX",
            output_scope="PERSONAL",
            filename_pattern="",
            instructions=None,
            fallback_name="Cat images",
        )
    assert error.value.code == "IMAGE_SOURCE_UNAVAILABLE"
    assert repo.generated == {}


async def test_engine_marks_image_source_failure_as_failed(
    managed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed = parse_spreadsheet_request(CAT_REQUEST)
    assert parsed.payload is not None

    async def fail(request: dict[str, Any]) -> list[dict[str, Any]]:
        raise DocumentError("IMAGE_SOURCE_UNAVAILABLE", "offline", 503)

    monkeypatch.setattr(image_source, "fetch_images_for_request", fail)
    draft = build_spreadsheet_draft(parsed, source="TELEGRAM")
    service = DocumentService(_Repo(), _NoLlm())  # type: ignore[arg-type]
    delivery = _RecordingDelivery()
    engine = WorkflowEngine(
        checkpointer=MemorySaver(),
        llm=_NoLlm(),  # type: ignore[arg-type]
        vault=None,
        document_service=service,
        delivery=delivery,
    )
    state = {
        "instanceId": "run-cat-source-fail",
        "operatorId": OPERATOR_ID,
        "templateName": draft["name"],
        "input": {
            "sender": "tg:777001",
            "source": "TELEGRAM",
            "_xlsx_payload": parsed.payload,
        },
        "steps": draft["steps"],
        "cursor": 0,
        "outcome": "RUNNING",
        "finalStatus": None,
        "failureCode": None,
        "events": [],
    }
    await engine.start(state)
    result = await engine.resume(
        "run-cat-source-fail",
        {"approved": True, "by": "u-approver", "comments": "Generate"},
    )
    assert result["finalStatus"] == "FAILED"
    assert result["failureCode"] == "IMAGE_SOURCE_UNAVAILABLE"
    assert delivery.calls == []


async def test_delivery_failure_preserves_workbook_and_retry_sends_same_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed = parse_spreadsheet_request(CAT_REQUEST)
    assert parsed.payload is not None
    monkeypatch.setattr(image_source, "fetch_images_for_request", _fake_fetch_images)
    resolved = await image_source.resolve_image_request(parsed.payload)
    path = tmp_path / "cat_images.xlsx"
    compile_custom_document(fmt="XLSX", payload=resolved, target=path)
    original = path.read_bytes()
    monkeypatch.setattr("src.workflow.outbound.resolve_document", lambda _recorded: path)
    step = _telegram_step()
    state = {
        "instanceId": "exec-cat-retry",
        "operatorId": OPERATOR_ID,
        "input": {"sender": "tg:777001", "source": "TELEGRAM"},
        "events": [
            {
                "stepId": "doc-1",
                "stepType": "document",
                "status": "COMPLETED",
                "result": {
                    "file": str(path),
                    "fileName": "cat_images.xlsx",
                    "documentId": "11111111-1111-4111-8111-111111111111",
                },
            }
        ],
    }
    plan = resolve_plan(
        step, case_input=state["input"], ai_text="", prior_events=state["events"]
    )
    snapshot = build_delivery_snapshot(
        plan, instance_id=state["instanceId"], step_id="send-1"
    )
    failing = _RecordingDelivery(
        DeliveryError("TELEGRAM_DELIVERY_FAILED", "Telegram refused the upload.")
    )
    failed_outbox = _Outbox()
    with pytest.raises(DeliveryError) as error:
        await deliver_terminal(
            step,
            state=state,
            delivery=failing,
            outbox=failed_outbox,
            approved_snapshot=snapshot,
            approved_by="u-approver",
            authorise_recipient=_authorise,
        )
    assert error.value.code == "TELEGRAM_DELIVERY_FAILED"
    assert failed_outbox.delivered == []
    assert failed_outbox.failed == [
        ("exec-cat-retry", "send-1", 1, "TELEGRAM_DELIVERY_FAILED")
    ]
    assert path.is_file()
    assert path.read_bytes() == original

    retry_delivery = _RecordingDelivery()
    retry_outbox = _Outbox()
    result = await deliver_terminal(
        step,
        state=state,
        delivery=retry_delivery,
        outbox=retry_outbox,
        approved_snapshot=snapshot,
        approved_by="u-approver",
        authorise_recipient=_authorise,
    )
    assert result["delivered"] is True
    assert retry_outbox.delivered == [("exec-cat-retry", "send-1", 1)]
    name, mime_type, data = retry_delivery.calls[0]["attachments"][0]
    assert name == "cat_images.xlsx"
    assert mime_type == XLSX_MIME
    assert data == original
