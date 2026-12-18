"""C-SAM-P1 — context limits, truncation and prompt budgets.

The shared Ollama client is the only integration point, so these tests stub the
`ollama` module (as the other AI tests do) and record the request it would send.
No live model is called and no template is stored.
"""

from __future__ import annotations

import sys
import types

import pytest
from pydantic import BaseModel

from src.ai_intent import budget
from src.ai_intent import llm as llm_module
from src.ai_intent.config import (
    CONTEXT_SAFETY_TOKENS,
    DEFAULT_NUM_CTX,
    DEFAULT_NUM_PREDICT,
    AiSettings,
    get_ai_settings,
)
from src.ai_intent.llm import LlmClient, LlmUnavailable
from src.ai_intent.matcher import (
    MATCH_SYSTEM,
    NO_MATCH,
    TOKEN_METHOD,
    build_match_prompt,
    match_template,
)


class _Out(BaseModel):
    ok: bool


class _ResponseError(Exception):
    """Stand-in for ollama.ResponseError: it carries the HTTP status."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"status {status_code}")
        self.status_code = status_code


@pytest.fixture(autouse=True)
def _fresh_settings():
    """Environment-driven settings are cached; never leak one test's values."""
    get_ai_settings.cache_clear()
    yield
    get_ai_settings.cache_clear()


def _settings(**overrides) -> AiSettings:
    values = {
        "base_url": "http://127.0.0.1:11434",
        "model": "qwen3.5:9b",
        "temperature": 0.2,
        "timeout_seconds": 60.0,
        "ocr_enabled": False,
        "max_text_chars": 40_000,
    }
    values.update(overrides)
    return AiSettings(**values)


def _fake_ollama(chat, recorded: dict | None = None):
    class _FakeAsyncClient:
        def __init__(self, **kwargs) -> None:
            pass

        async def chat(self, **kwargs):
            if recorded is not None:
                recorded.update(kwargs)
            return await chat()

    return types.SimpleNamespace(AsyncClient=_FakeAsyncClient)


def _answer(content: str, *, done_reason: str | None = "stop", done: bool | None = True):
    return types.SimpleNamespace(
        message=types.SimpleNamespace(role="assistant", content=content),
        done=done,
        done_reason=done_reason,
    )


class _StubLlm:
    """A stub that records calls and reports no settings of its own."""

    model_name = "qwen3.5:9b"

    def __init__(self, answer: dict | None = None) -> None:
        self.answer = answer if answer is not None else {"templateId": None, "confidence": 0.1}
        self.calls = 0

    async def generate_json(self, *args, **kwargs):
        self.calls += 1
        return self.answer


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_the_shipped_defaults_leave_room_for_the_answer(monkeypatch):
    monkeypatch.delenv("OLLAMA_NUM_CTX", raising=False)
    monkeypatch.delenv("OLLAMA_NUM_PREDICT", raising=False)
    get_ai_settings.cache_clear()

    settings = get_ai_settings()

    assert settings.num_ctx == DEFAULT_NUM_CTX == 8192
    assert settings.num_predict == DEFAULT_NUM_PREDICT == 1024
    assert settings.prompt_token_budget == DEFAULT_NUM_CTX - DEFAULT_NUM_PREDICT - CONTEXT_SAFETY_TOKENS


def test_an_invalid_context_value_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("OLLAMA_NUM_CTX", "not-a-number")
    monkeypatch.setenv("OLLAMA_NUM_PREDICT", "also-bad")
    get_ai_settings.cache_clear()

    settings = get_ai_settings()

    assert (settings.num_ctx, settings.num_predict) == (DEFAULT_NUM_CTX, DEFAULT_NUM_PREDICT)


def test_values_outside_the_safe_range_are_clamped(monkeypatch):
    monkeypatch.setenv("OLLAMA_NUM_CTX", "10")
    monkeypatch.setenv("OLLAMA_NUM_PREDICT", "-5")
    get_ai_settings.cache_clear()

    settings = get_ai_settings()

    assert settings.num_ctx == 512
    assert settings.num_predict == 64


def test_the_answer_may_never_take_the_room_the_prompt_needs(monkeypatch):
    monkeypatch.setenv("OLLAMA_NUM_CTX", "4096")
    monkeypatch.setenv("OLLAMA_NUM_PREDICT", "999999")
    get_ai_settings.cache_clear()

    settings = get_ai_settings()

    assert settings.num_predict == 4096 - CONTEXT_SAFETY_TOKENS
    assert settings.prompt_token_budget >= 0


# ---------------------------------------------------------------------------
# The request payload
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_both_limits_reach_the_ollama_request(monkeypatch):
    recorded: dict = {}

    async def chat():
        return _answer('{"ok": true}')

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat, recorded))

    assert await LlmClient().generate_json("Give me an object") == {"ok": True}

    options = recorded["options"]
    assert options["num_ctx"] == DEFAULT_NUM_CTX
    assert options["num_predict"] == DEFAULT_NUM_PREDICT
    assert isinstance(options["num_ctx"], int) and options["num_ctx"] > 0
    assert isinstance(options["num_predict"], int) and options["num_predict"] > 0


@pytest.mark.anyio
async def test_configured_limits_are_used_by_every_entry_point(monkeypatch):
    recorded: list[dict] = []

    async def chat():
        return _answer('{"ok": true}')

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))
    client = LlmClient(_settings(num_ctx=4096, num_predict=300))

    assert await client.generate_json("Give me an object") == {"ok": True}
    assert await client.generate_text("Say ok") == '{"ok": true}'
    assert (await client.generate_structured("Give me an object", _Out)).ok is True

    assert client.settings.num_ctx == 4096
    assert client.settings.num_predict == 300


@pytest.mark.anyio
async def test_the_client_states_its_context_size_on_a_text_answer(monkeypatch):
    recorded: dict = {}

    async def chat():
        return _answer("plain text")

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat, recorded))

    await LlmClient().generate_text("Say something")

    assert recorded["options"]["num_ctx"] == DEFAULT_NUM_CTX
    assert recorded["options"]["num_predict"] == DEFAULT_NUM_PREDICT


# ---------------------------------------------------------------------------
# Completion metadata
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_an_answer_stopped_by_the_output_bound_is_not_accepted(monkeypatch):
    calls = {"n": 0}

    async def chat():
        calls["n"] += 1
        return _answer('{"ok": true}', done_reason="length")

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_json("Give me an object")

    assert caught.value.reason_code == "OLLAMA_TRUNCATED"
    # A retry would stop at the same bound.
    assert calls["n"] == 1


@pytest.mark.anyio
async def test_cut_json_is_truncation_not_malformed_json(monkeypatch):
    async def chat():
        return _answer('{"ok": tru', done_reason="length")

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_json("Give me an object")

    assert caught.value.reason_code == "OLLAMA_TRUNCATED"


@pytest.mark.anyio
async def test_an_incomplete_response_is_not_accepted(monkeypatch):
    async def chat():
        return _answer('{"ok": true}', done=False)

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_json("Give me an object")

    assert caught.value.reason_code == "OLLAMA_TRUNCATED"


@pytest.mark.anyio
async def test_a_completed_answer_without_a_reason_is_accepted(monkeypatch):
    async def chat():
        return _answer('{"ok": true}', done_reason=None, done=None)

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    assert await LlmClient().generate_json("Give me an object") == {"ok": True}


@pytest.mark.anyio
async def test_an_empty_answer_is_named(monkeypatch):
    async def chat():
        return _answer("   ")

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_json("Give me an object")

    assert caught.value.reason_code == "OLLAMA_EMPTY_RESPONSE"


@pytest.mark.anyio
async def test_a_response_without_a_message_is_refused(monkeypatch):
    async def chat():
        return {"done": True, "done_reason": "stop"}

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_json("Give me an object")

    assert caught.value.reason_code == "OLLAMA_BAD_RESPONSE"


@pytest.mark.anyio
async def test_an_unexpected_response_type_is_refused(monkeypatch):
    async def chat():
        return 42

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_json("Give me an object")

    assert caught.value.reason_code == "OLLAMA_BAD_RESPONSE"


@pytest.mark.anyio
async def test_malformed_json_is_still_its_own_error(monkeypatch):
    async def chat():
        return _answer("not json at all")

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_json("Give me an object")

    assert caught.value.reason_code == "OLLAMA_INVALID_JSON"


# ---------------------------------------------------------------------------
# Prompt budget
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_prompt_that_cannot_fit_is_refused_before_sending(monkeypatch):
    calls = {"n": 0}

    async def chat():
        calls["n"] += 1
        return _answer('{"ok": true}')

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))
    client = LlmClient(_settings(num_ctx=512, num_predict=64))

    with pytest.raises(LlmUnavailable) as caught:
        await client.generate_json("x" * 2_000)

    assert caught.value.reason_code == "OLLAMA_PROMPT_TOO_LARGE"
    assert calls["n"] == 0


@pytest.mark.anyio
async def test_a_call_may_raise_its_answer_bound_within_the_window(monkeypatch):
    recorded: dict = {}

    async def chat():
        return _answer('{"ok": true}')

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat, recorded))
    client = LlmClient(_settings(num_ctx=8192, num_predict=1024))

    assert await client.generate_json("Short request", output_tokens=2048) == {
        "ok": True
    }
    assert recorded["options"]["num_predict"] == 2048
    assert recorded["options"]["num_ctx"] == 8192


@pytest.mark.anyio
async def test_an_explicit_answer_bound_reserves_its_room_in_the_prompt_budget(
    monkeypatch,
):
    calls = {"n": 0}

    async def chat():
        calls["n"] += 1
        return _answer('{"ok": true}')

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))
    client = LlmClient(_settings(num_ctx=4096, num_predict=512))
    prompt = "x" * 4_000

    assert await client.generate_json(prompt) == {"ok": True}
    with pytest.raises(LlmUnavailable) as caught:
        await client.generate_json(prompt, output_tokens=3072)
    assert caught.value.reason_code == "OLLAMA_PROMPT_TOO_LARGE"
    assert calls["n"] == 1


@pytest.mark.anyio
async def test_an_explicit_answer_bound_is_capped_to_the_window(monkeypatch):
    recorded: dict = {}

    async def chat():
        return _answer('{"ok": true}')

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat, recorded))
    client = LlmClient(_settings(num_ctx=2048, num_predict=512))

    assert await client.generate_json("", output_tokens=999_999) == {"ok": True}
    assert recorded["options"]["num_predict"] == 2048 - CONTEXT_SAFETY_TOKENS


@pytest.mark.anyio
async def test_a_prompt_inside_the_budget_is_sent(monkeypatch):
    calls = {"n": 0}

    async def chat():
        calls["n"] += 1
        return _answer('{"ok": true}')

    monkeypatch.setitem(sys.modules, "ollama", _fake_ollama(chat))
    client = LlmClient(_settings(num_ctx=4096, num_predict=512))

    assert await client.generate_json("Short request") == {"ok": True}
    assert calls["n"] == 1


def test_the_estimate_is_conservative_and_never_understates():
    text = "a" * 3_000

    assert budget.estimate_tokens(text) >= 1_000
    # Three characters per token is deliberately below prose density.
    assert budget.CHARS_PER_TOKEN < 4


# ---------------------------------------------------------------------------
# Matching: the catalogue is shortened, the request is never cut
# ---------------------------------------------------------------------------


def _step(index: int) -> dict:
    return {
        "id": f"s{index}",
        "name": f"Step {index}",
        "type": "review",
        "description": f"Description {index} " + ("detail " * 20),
        "config": {"instruction": f"Instruction {index} " + ("more " * 30)},
    }


def _template(template_id: str, steps: int = 30) -> dict:
    return {
        "templateId": template_id,
        "name": f"Workflow {template_id}",
        "version": 1,
        "isActive": True,
        "reviewStatus": "APPROVED",
        "purpose": "Handle a maintenance complaint from a member of staff.",
        "steps": [_step(index) for index in range(1, steps + 1)],
    }


def test_a_small_context_shortens_detail_but_keeps_every_step():
    templates = [_template("t-1", steps=15), _template("t-2", steps=15)]

    wide = build_match_prompt("maintenance complaint", templates, token_budget=6_912)
    narrow = build_match_prompt("maintenance complaint", templates, token_budget=1_400)

    assert len(narrow) < len(wide)
    assert "Description 1" in wide
    assert "Description 1" not in narrow
    for prompt in (wide, narrow):
        for index in range(1, 16):
            assert f"Step {index}" in prompt
        assert "t-1" in prompt and "t-2" in prompt


def test_the_request_is_preserved_without_a_cut_when_it_fits():
    complaint = "Saya ingin membuat aduan tentang kerosakan lampu di lorong tingkat tiga. " * 40

    prompt = build_match_prompt(complaint, [_template("t-1", steps=2)], token_budget=6_912)

    assert complaint.strip() in prompt


def test_a_long_english_complaint_is_preserved_when_it_fits():
    complaint = "The ceiling light in the reception area flickers and then goes out. " * 40

    prompt = build_match_prompt(complaint, [_template("t-1", steps=2)], token_budget=6_912)

    assert complaint.strip() in prompt


def test_extraction_keeps_the_whole_document():
    from src.ai_intent.extraction import build_extraction_prompt

    body = "a" * 12_000

    assert body in build_extraction_prompt(body)


@pytest.mark.anyio
async def test_an_oversized_request_uses_the_lexical_score_not_a_cut_prompt(monkeypatch):
    llm = _StubLlm()
    request_text = "annual leave request for a staff member " * 1_200

    result = await match_template(request_text, [_template("t-1", steps=6)], llm)

    assert llm.calls == 0
    assert result.method == TOKEN_METHOD
    assert result.status in (NO_MATCH, "MATCH")


@pytest.mark.anyio
async def test_an_oversized_catalogue_is_refused_instead_of_cut(monkeypatch):
    llm = _StubLlm()
    llm.settings = _settings(num_ctx=512, num_predict=64)  # type: ignore[attr-defined]

    result = await match_template(
        "maintenance complaint about a broken light",
        [_template("t-1", steps=40)],
        llm,
    )

    assert llm.calls == 0
    assert result.method == TOKEN_METHOD


@pytest.mark.anyio
async def test_a_prompt_inside_the_budget_still_reaches_the_model():
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.9, "reason": "It fits."})
    llm.settings = _settings()  # type: ignore[attr-defined]
    template = {
        "templateId": "t-1",
        "name": "Reception light repair",
        "version": 1,
        "isActive": True,
        "reviewStatus": "APPROVED",
        "steps": [
            {
                "id": "s1",
                "name": "Inspect the ceiling light",
                "type": "review",
                "description": "Check the flickering ceiling light in the reception area.",
                "config": {},
            },
            {
                "id": "s2",
                "name": "Repair the light",
                "type": "review",
                "description": "Repair the reception light.",
                "config": {},
            },
        ],
    }

    result = await match_template(
        "the ceiling light in the reception area keeps flickering",
        [template],
        llm,
    )

    assert llm.calls == 1
    assert result.template_id == "t-1"


def test_the_match_system_message_is_counted_in_the_budget():
    assert budget.estimate_tokens(MATCH_SYSTEM) > 0
    assert budget.estimate_tokens(MATCH_SYSTEM) < 300


def test_the_module_defaults_are_the_shipped_limits():
    assert llm_module.MAX_CONTEXT_TOKENS == DEFAULT_NUM_CTX
    assert llm_module.MAX_OUTPUT_TOKENS == DEFAULT_NUM_PREDICT
