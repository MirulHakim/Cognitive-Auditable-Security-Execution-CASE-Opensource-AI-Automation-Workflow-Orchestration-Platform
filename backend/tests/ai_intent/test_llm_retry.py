"""C-SAM-05 B — one bounded retry for a transient Ollama failure.

The retry lives in the shared client, so matching and drafting inherit it. These
tests use a stub AsyncClient; no live model is called.
"""

from __future__ import annotations

import sys
import types

import pytest

from src.ai_intent import llm as llm_module
from src.ai_intent.llm import MAX_ATTEMPTS, LlmClient, LlmUnavailable


class _ResponseError(Exception):
    """Stand-in for ollama.ResponseError: it carries the HTTP status."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"status {status_code}")
        self.status_code = status_code


def _fake_ollama(chat) -> types.SimpleNamespace:
    class _FakeAsyncClient:
        def __init__(self, **kwargs) -> None:
            pass

        async def chat(self, **kwargs):
            return await chat()

    return types.SimpleNamespace(AsyncClient=_FakeAsyncClient)


@pytest.fixture(autouse=True)
def _no_delay(monkeypatch):
    monkeypatch.setattr(llm_module, "RETRY_DELAY_SECONDS", 0)


@pytest.mark.anyio
async def test_a_transient_connection_failure_is_retried_once(monkeypatch):
    calls = {"n": 0}

    async def chat():
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("connection refused while the model loads")
        return {"message": {"content": '{"ok": true}'}}

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    assert await LlmClient().generate_json("Give me an object") == {"ok": True}
    assert calls["n"] == 2


@pytest.mark.anyio
async def test_a_timeout_is_retried_once(monkeypatch):
    calls = {"n": 0}

    async def chat():
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("read timed out")
        return {"message": {"content": '{"ok": true}'}}

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    assert await LlmClient().generate_json("Give me an object") == {"ok": True}
    assert calls["n"] == 2


@pytest.mark.anyio
async def test_a_persistent_outage_stops_after_the_bound(monkeypatch):
    calls = {"n": 0}

    async def chat():
        calls["n"] += 1
        raise ConnectionError("still refused")

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_json("Give me an object")
    assert caught.value.reason_code == "OLLAMA_UNAVAILABLE"
    assert calls["n"] == MAX_ATTEMPTS


@pytest.mark.anyio
async def test_a_missing_model_is_not_retried(monkeypatch):
    calls = {"n": 0}

    async def chat():
        calls["n"] += 1
        raise _ResponseError(404)

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_json("Give me an object")
    assert caught.value.reason_code == "OLLAMA_UNAVAILABLE"
    assert calls["n"] == 1


@pytest.mark.anyio
async def test_a_gateway_error_is_retried(monkeypatch):
    calls = {"n": 0}

    async def chat():
        calls["n"] += 1
        if calls["n"] == 1:
            raise _ResponseError(503)
        return {"message": {"content": '{"ok": true}'}}

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    assert await LlmClient().generate_json("Give me an object") == {"ok": True}
    assert calls["n"] == 2


@pytest.mark.anyio
async def test_an_unknown_error_is_not_retried(monkeypatch):
    calls = {"n": 0}

    async def chat():
        calls["n"] += 1
        raise ValueError("unexpected payload")

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable):
        await LlmClient().generate_json("Give me an object")
    assert calls["n"] == 1


@pytest.mark.anyio
async def test_the_call_states_its_own_answer_bound(monkeypatch):
    recorded: dict = {}

    class _RecordingClient:
        def __init__(self, **kwargs) -> None:
            pass

        async def chat(self, **kwargs):
            recorded.update(kwargs)
            return {"message": {"content": '{"ok": true}'}}

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_RecordingClient)
    )

    assert await LlmClient().generate_json("Give me an object") == {"ok": True}
    assert recorded["options"]["num_predict"] == llm_module.MAX_OUTPUT_TOKENS
    # The server default context was smaller than the matching prompt, so the
    # answer was truncated; the client now states its own context size.
    assert recorded["options"]["num_ctx"] == llm_module.MAX_CONTEXT_TOKENS


@pytest.mark.anyio
async def test_the_matching_path_can_turn_the_retry_off(monkeypatch):
    calls = {"n": 0}

    async def chat():
        calls["n"] += 1
        raise ConnectionError("connection refused")

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_json("Pick a template", retry_transient=False)
    assert caught.value.reason_code == "OLLAMA_UNAVAILABLE"
    assert calls["n"] == 1


@pytest.mark.anyio
async def test_a_per_call_timeout_replaces_the_configured_bound(monkeypatch):
    recorded: dict = {}

    class _RecordingClient:
        def __init__(self, **kwargs) -> None:
            recorded.update(kwargs)

        async def chat(self, **kwargs):
            return {"message": {"content": '{"ok": true}'}}

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_RecordingClient)
    )

    client = LlmClient()
    assert await client.generate_json("Draft a workflow", timeout_seconds=120.0) == {
        "ok": True
    }
    # The call used its own bound, above the matching timeout.
    assert recorded["timeout"] == 120.0
    assert recorded["timeout"] > client.settings.timeout_seconds


@pytest.mark.anyio
async def test_a_timeout_under_a_caller_bound_is_not_retried(monkeypatch):
    calls = {"n": 0}

    async def chat():
        calls["n"] += 1
        raise TimeoutError("read timed out")

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_json("Draft a workflow", timeout_seconds=120.0)
    assert caught.value.reason_code == "OLLAMA_TIMEOUT"
    # A retry would double the long wait the caller allowed.
    assert calls["n"] == 1


def _object_response(content: str, done_reason: str | None = "stop"):
    """The shape the real ollama client returns: typed objects, not dicts."""
    return types.SimpleNamespace(
        message=types.SimpleNamespace(role="assistant", content=content),
        done_reason=done_reason,
    )


@pytest.mark.anyio
async def test_a_length_stopped_answer_is_unusable(monkeypatch):
    # C-SAM-07: the answer hit the output bound, so the JSON is cut short.
    async def chat():
        return {"message": {"content": '{"ok": tru'}, "done_reason": "length"}

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_json("Give me an object")
    assert caught.value.reason_code == "OLLAMA_TRUNCATED"


@pytest.mark.anyio
async def test_a_length_stop_is_unusable_even_when_the_json_parses(monkeypatch):
    calls = {"n": 0}

    async def chat():
        calls["n"] += 1
        return _object_response('{"ok": true}', done_reason="length")

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_json("Give me an object")
    assert caught.value.reason_code == "OLLAMA_TRUNCATED"
    # A retry would stop at the same bound, so the answer is not retried.
    assert calls["n"] == 1


@pytest.mark.anyio
async def test_a_finished_answer_is_accepted(monkeypatch):
    async def chat():
        return _object_response('{"ok": true}', done_reason="stop")

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    assert await LlmClient().generate_json("Give me an object") == {"ok": True}


@pytest.mark.anyio
async def test_an_answer_without_a_done_reason_is_accepted(monkeypatch):
    async def chat():
        return {"message": {"content": '{"ok": true}'}}

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    assert await LlmClient().generate_json("Give me an object") == {"ok": True}


@pytest.mark.anyio
async def test_a_truncated_text_answer_is_unusable(monkeypatch):
    async def chat():
        return _object_response("The workflow starts with", done_reason="length")

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_text("Describe the workflow")
    assert caught.value.reason_code == "OLLAMA_TRUNCATED"


@pytest.mark.anyio
async def test_an_empty_answer_is_not_retried(monkeypatch):
    calls = {"n": 0}

    async def chat():
        calls["n"] += 1
        return {"message": {"content": ""}}

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_json("Give me an object")
    assert caught.value.reason_code == "OLLAMA_EMPTY_RESPONSE"
    assert calls["n"] == 1
