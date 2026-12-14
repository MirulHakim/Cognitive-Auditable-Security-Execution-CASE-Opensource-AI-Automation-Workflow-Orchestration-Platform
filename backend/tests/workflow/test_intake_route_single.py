"""The intake route accepts exactly one multipart field named `file`.

These tests call the route function directly with a stand-in request, so they
check the HTTP boundary without a database, a workflow or a parser. The service
below records the one file that would have been read.
"""

from __future__ import annotations

import io

import pytest
from starlette.datastructures import UploadFile

from src.workflow.errors import WorkflowError
from src.workflow.routes import MAX_INTAKE_BYTES, submit_intake


class _Upload(UploadFile):
    """The real part type, so the route's file-part check is exercised."""

    def __init__(
        self,
        filename: str,
        data: bytes,
        content_type: str = "text/plain",
    ) -> None:
        super().__init__(
            file=io.BytesIO(data),
            size=len(data),
            filename=filename,
            headers={"content-type": content_type},
        )


class _Form:
    def __init__(self, items: dict[str, list[_Upload]]) -> None:
        self._items = items

    def getlist(self, key: str) -> list[_Upload]:
        return self._items.get(key, [])


class _Request:
    def __init__(self, items: dict[str, list[_Upload]]) -> None:
        self._form = _Form(items)

    async def form(self) -> _Form:
        return self._form


class _Service:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, bytes]] = []

    async def submit_intake(
        self, instance_id, *, file_name, mime_type, data, user
    ):
        self.calls.append((instance_id, file_name, mime_type, data))
        return {"instance": {"instanceId": instance_id}}


class _Context:
    def __init__(self) -> None:
        self.instance_service = _Service()


async def _call(context: _Context, fields: dict[str, list[_Upload]]) -> dict:
    return await submit_intake(
        "i-1",
        _Request(fields),
        object(),  # the caller is only forwarded to the service
        context,
    )


@pytest.mark.anyio
async def test_no_file_is_refused_with_a_clear_error() -> None:
    context = _Context()

    with pytest.raises(WorkflowError) as failure:
        await _call(context, {})

    assert failure.value.status_code == 422
    assert failure.value.code == "INTAKE_NO_FILE"
    assert failure.value.message == "Choose one file to upload."
    assert context.instance_service.calls == []


@pytest.mark.anyio
async def test_a_plain_field_is_refused_as_a_missing_file() -> None:
    # `file` must be a file part; a text value would otherwise fail on
    # attributes the route expects and become a 500.
    context = _Context()

    with pytest.raises(WorkflowError) as failure:
        await _call(context, {"file": ["just text"]})

    assert failure.value.status_code == 422
    assert failure.value.code == "INTAKE_NO_FILE"
    assert context.instance_service.calls == []


@pytest.mark.anyio
async def test_two_files_are_refused_before_any_read() -> None:
    context = _Context()

    with pytest.raises(WorkflowError) as failure:
        await _call(
            context,
            {"file": [_Upload("one.txt", b"1"), _Upload("two.txt", b"2")]},
        )

    assert failure.value.status_code == 422
    assert failure.value.code == "INTAKE_MULTIPLE_FILES"
    assert context.instance_service.calls == []


@pytest.mark.anyio
async def test_the_retired_files_array_is_refused() -> None:
    context = _Context()

    with pytest.raises(WorkflowError) as failure:
        await _call(context, {"files": [_Upload("one.txt", b"1")]})

    assert failure.value.code == "INTAKE_MULTIPLE_FILES"
    assert "files" in failure.value.message
    assert context.instance_service.calls == []


@pytest.mark.anyio
async def test_one_oversized_file_is_refused_before_reading_it() -> None:
    context = _Context()

    with pytest.raises(WorkflowError) as failure:
        await _call(
            context,
            {"file": [_Upload("big.txt", b"x" * (MAX_INTAKE_BYTES + 1))]},
        )

    assert failure.value.code == "FILE_TOO_LARGE"
    assert failure.value.status_code == 413
    assert context.instance_service.calls == []


@pytest.mark.anyio
async def test_one_file_reaches_the_single_file_service_interface() -> None:
    context = _Context()

    await _call(context, {"file": [_Upload("letter.txt", b"hello")]})

    assert context.instance_service.calls == [
        ("i-1", "letter.txt", "text/plain", b"hello")
    ]


@pytest.mark.anyio
async def test_the_file_limit_is_exactly_fifteen_megabytes() -> None:
    context = _Context()

    await _call(
        context,
        {"file": [_Upload("edge.txt", b"x" * MAX_INTAKE_BYTES)]},
    )

    assert len(context.instance_service.calls[0][3]) == MAX_INTAKE_BYTES
