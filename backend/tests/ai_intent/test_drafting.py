"""CASE — AI template drafting (drafter + TemplateService.generate).

Ollama is always stubbed, and Audit is the real `AuditService` over
`InMemoryAuditRepository`, so every event these paths emit is validated against
`catalogue.py` for real. The draft database is a fake transaction + fake repo:
these tests are about the decision, not persistence.
"""

import asyncio
import json
import sys
import types
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest

from src.ai_intent.config import (
    DEFAULT_MAX_CONCURRENT_CALLS,
    DEFAULT_MAX_QUEUED_CALLS,
    DEFAULT_QUEUE_TIMEOUT_SECONDS,
    AiSettings,
    get_ai_settings,
)
from src.ai_intent.drafter import (
    CLARIFY_QUESTION,
    CLARIFY_QUESTION_MS,
    DEFAULT_DRAFT_TIMEOUT_SECONDS,
    draft_template,
    repair_draft,
)
from src.ai_intent.llm import LlmClient, LlmUnavailable
from src.ai_intent.matcher import classify_intent
from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.security.models import CurrentUser, Role
from src.standardization.utils import sha256_hex
from src.workflow.config import get_workflow_settings
from src.workflow.errors import WorkflowError
from src.workflow.instance_service import template_executable
from src.workflow.rules import validate_ai_draft, validate_business_rules
from src.workflow.schemas import NODE_BY_TYPE, WorkflowStep
from src.workflow.steps import execute_step
from src.workflow.template_service import TemplateService

WS = get_workflow_settings().workspace_id
PROMPT = "Draft a workflow that reviews a leave application, reads the attached letter and writes a reply."

DRAFT_STEPS = [
    {
        "id": "step-1",
        "name": "Check the request",
        "type": "review",
        "description": "An officer checks the details.",
        "config": {},
    },
    {
        "id": "step-2",
        "name": "Read the letter",
        "type": "intake",
        "description": "The applicant uploads the letter.",
        "config": {"acceptedFileTypes": ["pdf"]},
    },
    {
        "id": "step-3",
        "name": "Write the reply",
        "type": "document",
        "description": "Generate the decision letter.",
        "config": {"title": "Leave decision"},
    },
]

TEMPLATE_ROW = {
    "templateId": "tpl-1",
    "name": "Leave reply",
    "version": 1,
    "steps": DRAFT_STEPS,
    "origin": "AI_DRAFTED",
    "reviewStatus": "PENDING",
    "isActive": False,
    "templateHash": "b" * 64,
}


class _StubLlm:
    """Stands in for the shared Ollama client."""

    model_name = "qwen3.5:9b"

    def __init__(self, *, json_value=None, failing: bool = False) -> None:
        self._json = json_value
        self._failing = failing
        self.json_calls = 0

    async def generate_json(self, *args, **kwargs):
        self.json_calls += 1
        if self._failing:
            raise LlmUnavailable("OLLAMA_UNAVAILABLE")
        return self._json

    async def generate_text(self, *args, **kwargs):
        if self._failing:
            raise LlmUnavailable("OLLAMA_UNAVAILABLE")
        return "stub text"


class _FakeDb:
    """Only `transaction()` is used by TemplateService.generate."""

    @asynccontextmanager
    async def transaction(self):
        yield None


class _FakeTemplates:
    def __init__(self, row: dict | None = None) -> None:
        self.row = dict(row or TEMPLATE_ROW)
        self.created: list[dict] = []

    async def create(self, **kwargs):
        self.created.append(kwargs)
        return dict(self.row)


def _user() -> CurrentUser:
    return CurrentUser(
        user_id="u-1", role=Role.OPERATOR, workspace_id=WS, email="u@example.com", display_name="U"
    )


def _service(llm, *, audit=None, row: dict | None = None) -> tuple[TemplateService, _FakeTemplates]:
    templates = _FakeTemplates(row)
    return TemplateService(_FakeDb(), templates, llm, audit), templates


def _draft(steps: list[dict], name: str = "Leave reply") -> dict:
    return {"name": name, "steps": steps}


# ---------------------------------------------------------------------------
# Drafter: prompt contract and clarification
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_drafter_returns_a_clarifying_question_when_the_model_asks_one():
    draft, question = await draft_template(
        PROMPT,
        [{"type": "review", "title": "Review", "category": "manual", "description": "x"}],
        _StubLlm(json_value={"needsClarification": True, "question": "Who approves it?"}),
    )

    assert draft is None
    assert question == "Who approves it?"


@pytest.mark.anyio
async def test_concurrent_generate_requests_do_not_count_queue_wait_against_timeout(
    monkeypatch,
):
    """A queued Generate call gets its full timeout once it reaches Ollama.

    The fake Ollama server has one slot. It treats a call that arrives while
    another call is active as one that waited in the queue past its timeout.
    Without the draft queue, the later calls hit that timeout; with the queue,
    they wait before their timeout starts and all complete.
    """
    state = {"active": 0, "max_active": 0}
    answer = json.dumps(_draft(AI_STEP_DRAFT["steps"]))

    class _OneSlotOllama:
        def __init__(self, **kwargs) -> None:
            self.timeout = kwargs.get("timeout")

        async def chat(self, **kwargs):
            if state["active"]:
                raise TimeoutError("call waited in the queue past its timeout")
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            try:
                await asyncio.sleep(0.02)
                return {
                    "message": {"content": answer},
                    "done": True,
                    "done_reason": "stop",
                }
            finally:
                state["active"] -= 1

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_OneSlotOllama)
    )
    llm = LlmClient(
        AiSettings(
            base_url="http://ollama.test",
            model="test-model",
            temperature=0.0,
            timeout_seconds=5.0,
            ocr_enabled=False,
            max_text_chars=1000,
            draft_timeout_seconds=0.5,
            max_concurrent_calls=1,
            max_queued_calls=2,
            queue_timeout_seconds=1.0,
        )
    )
    templates = _FakeTemplates()
    service = TemplateService(_FakeDb(), templates, llm)

    results = await asyncio.gather(
        *(service.generate(PROMPT, _user()) for _ in range(3)),
        return_exceptions=True,
    )

    assert all(isinstance(result, dict) and "template" in result for result in results), results
    assert len(templates.created) == 3
    assert state["max_active"] == 1


@pytest.mark.anyio
async def test_generate_queue_wait_is_bounded_and_reports_busy(monkeypatch):
    """A queued call cannot wait forever for another request's slot."""
    entered = asyncio.Event()
    release = asyncio.Event()
    answer = json.dumps(_draft(AI_STEP_DRAFT["steps"]))

    class _BlockingOllama:
        def __init__(self, **kwargs) -> None:
            pass

        async def chat(self, **kwargs):
            entered.set()
            await release.wait()
            return {
                "message": {"content": answer},
                "done": True,
                "done_reason": "stop",
            }

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_BlockingOllama)
    )
    llm = LlmClient(
        AiSettings(
            base_url="http://ollama.test",
            model="test-model",
            temperature=0.0,
            timeout_seconds=5.0,
            ocr_enabled=False,
            max_text_chars=1000,
            draft_timeout_seconds=5.0,
            max_concurrent_calls=1,
            max_queued_calls=1,
            queue_timeout_seconds=0.05,
        )
    )
    templates = _FakeTemplates()
    service = TemplateService(_FakeDb(), templates, llm)

    first = asyncio.create_task(service.generate(PROMPT, _user()))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        with pytest.raises(WorkflowError) as refused:
            await service.generate(PROMPT, _user())
        assert refused.value.details["reason"] == "OLLAMA_BUSY"
        assert "busy" in refused.value.message.lower()
        assert templates.created == []
    finally:
        release.set()
        result = await first

    assert result["template"]["origin"] == "AI_DRAFTED"
    assert len(templates.created) == 1


@pytest.mark.anyio
async def test_generate_queue_full_fails_immediately_with_busy(monkeypatch):
    """A request is refused at once when the active slot and queue are full."""
    entered = asyncio.Event()
    release = asyncio.Event()
    answer = json.dumps(_draft(AI_STEP_DRAFT["steps"]))

    class _BlockingOllama:
        def __init__(self, **kwargs) -> None:
            pass

        async def chat(self, **kwargs):
            entered.set()
            await release.wait()
            return {
                "message": {"content": answer},
                "done": True,
                "done_reason": "stop",
            }

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_BlockingOllama)
    )
    llm = LlmClient(
        AiSettings(
            base_url="http://ollama.test",
            model="test-model",
            temperature=0.0,
            timeout_seconds=5.0,
            ocr_enabled=False,
            max_text_chars=1000,
            draft_timeout_seconds=5.0,
            max_concurrent_calls=1,
            max_queued_calls=1,
            queue_timeout_seconds=30.0,
        )
    )
    templates = _FakeTemplates()
    service = TemplateService(_FakeDb(), templates, llm)

    active = asyncio.create_task(service.generate(PROMPT, _user()))
    queued = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        queued = asyncio.create_task(service.generate(PROMPT, _user()))
        await asyncio.sleep(0)
        assert not queued.done()

        with pytest.raises(WorkflowError) as refused:
            await asyncio.wait_for(service.generate(PROMPT, _user()), timeout=0.5)

        assert refused.value.details["reason"] == "OLLAMA_BUSY"
        assert "busy" in refused.value.message.lower()
        assert templates.created == []
        assert not active.done()
        assert not queued.done()
    finally:
        release.set()
        await active
        if queued is not None:
            await queued

    assert len(templates.created) == 2


@pytest.mark.anyio
async def test_full_draft_queue_rejects_next_call_without_affecting_active_draft(
    monkeypatch,
):
    """A full queue rejects a new call at once and leaves the active draft intact."""
    entered = asyncio.Event()
    release = asyncio.Event()
    answer = json.dumps(_draft(AI_STEP_DRAFT["steps"]))
    calls = {"count": 0}

    class _BlockingOllama:
        def __init__(self, **kwargs) -> None:
            pass

        async def chat(self, **kwargs):
            calls["count"] += 1
            entered.set()
            await release.wait()
            return {
                "message": {"content": answer},
                "done": True,
                "done_reason": "stop",
            }

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_BlockingOllama)
    )
    llm = LlmClient(
        AiSettings(
            base_url="http://ollama.test",
            model="test-model",
            temperature=0.0,
            timeout_seconds=5.0,
            ocr_enabled=False,
            max_text_chars=1000,
            draft_timeout_seconds=5.0,
            max_concurrent_calls=1,
            max_queued_calls=2,
            queue_timeout_seconds=30.0,
        )
    )
    templates = _FakeTemplates()
    service = TemplateService(_FakeDb(), templates, llm)

    active = asyncio.create_task(service.generate(PROMPT, _user()))
    waiters = []
    try:
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        for _ in range(2):
            waiters.append(asyncio.create_task(service.generate(PROMPT, _user())))
            await asyncio.sleep(0)
        assert all(not waiter.done() for waiter in waiters)

        with pytest.raises(WorkflowError) as refused:
            await asyncio.wait_for(service.generate(PROMPT, _user()), timeout=0.5)

        assert refused.value.details["reason"] == "OLLAMA_BUSY"
        assert "busy" in refused.value.message.lower()
        assert calls["count"] == 1
        assert templates.created == []
        assert not active.done()
        assert all(not waiter.done() for waiter in waiters)
    finally:
        release.set()
        active_result = await active
        waiter_results = await asyncio.gather(*waiters)

    assert active_result["template"]["origin"] == "AI_DRAFTED"
    assert all("template" in result for result in waiter_results)
    assert calls["count"] == 3
    assert len(templates.created) == 3


@pytest.mark.anyio
async def test_matching_calls_share_the_model_queue_with_generate(monkeypatch):
    """Matching uses the same queue, so it cannot overlap a draft call."""
    state = {"active": 0, "max_active": 0}
    draft_answer = json.dumps(_draft(AI_STEP_DRAFT["steps"]))

    class _SharedQueueOllama:
        def __init__(self, **kwargs) -> None:
            pass

        async def chat(self, messages=None, **kwargs):
            if state["active"]:
                raise TimeoutError("call overlapped another model call")
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            try:
                await asyncio.sleep(0.02)
                prompt = messages[-1]["content"]
                if "Name the kind of request" in prompt:
                    content = json.dumps(
                        {"intentLabel": "leave application", "confidence": 0.9}
                    )
                else:
                    content = draft_answer
                return {
                    "message": {"content": content},
                    "done": True,
                    "done_reason": "stop",
                }
            finally:
                state["active"] -= 1

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_SharedQueueOllama)
    )
    llm = LlmClient(
        AiSettings(
            base_url="http://ollama.test",
            model="test-model",
            temperature=0.0,
            timeout_seconds=5.0,
            ocr_enabled=False,
            max_text_chars=1000,
            draft_timeout_seconds=0.5,
            max_concurrent_calls=1,
            max_queued_calls=2,
            queue_timeout_seconds=1.0,
        )
    )
    templates = _FakeTemplates()
    service = TemplateService(_FakeDb(), templates, llm)

    draft_result, (label, _confidence) = await asyncio.gather(
        service.generate(PROMPT, _user()),
        classify_intent("Apply for annual leave", llm),
    )

    assert "template" in draft_result
    assert label == "leave application"
    assert len(templates.created) == 1
    assert state["max_active"] == 1


@pytest.mark.anyio
async def test_cancelled_generate_calls_release_the_model_queue(monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    answer = json.dumps(_draft(AI_STEP_DRAFT["steps"]))

    class _BlockingOllama:
        def __init__(self, **kwargs) -> None:
            pass

        async def chat(self, **kwargs):
            entered.set()
            await release.wait()
            return {
                "message": {"content": answer},
                "done": True,
                "done_reason": "stop",
            }

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_BlockingOllama)
    )
    llm = LlmClient(
        AiSettings(
            base_url="http://ollama.test",
            model="test-model",
            temperature=0.0,
            timeout_seconds=5.0,
            ocr_enabled=False,
            max_text_chars=1000,
            draft_timeout_seconds=5.0,
            max_concurrent_calls=1,
            max_queued_calls=1,
            queue_timeout_seconds=5.0,
        )
    )
    templates = _FakeTemplates()
    service = TemplateService(_FakeDb(), templates, llm)

    active = asyncio.create_task(service.generate(PROMPT, _user()))
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    queued = asyncio.create_task(service.generate(PROMPT, _user()))
    await asyncio.sleep(0)
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued
    active.cancel()
    with pytest.raises(asyncio.CancelledError):
        await active

    release.set()
    result = await asyncio.wait_for(service.generate(PROMPT, _user()), timeout=1.0)
    assert result["template"]["origin"] == "AI_DRAFTED"
    assert len(templates.created) == 1


def test_the_queue_settings_read_environment_and_clamp_bad_values(monkeypatch):
    get_ai_settings.cache_clear()
    try:
        for name in (
            "OLLAMA_MAX_CONCURRENT",
            "OLLAMA_MAX_QUEUE",
            "OLLAMA_QUEUE_TIMEOUT_MS",
        ):
            monkeypatch.delenv(name, raising=False)
        defaults = get_ai_settings()
        assert defaults.max_concurrent_calls == DEFAULT_MAX_CONCURRENT_CALLS
        assert defaults.max_queued_calls == DEFAULT_MAX_QUEUED_CALLS
        assert defaults.queue_timeout_seconds == DEFAULT_QUEUE_TIMEOUT_SECONDS

        monkeypatch.setenv("OLLAMA_MAX_CONCURRENT", "2")
        monkeypatch.setenv("OLLAMA_MAX_QUEUE", "0")
        monkeypatch.setenv("OLLAMA_QUEUE_TIMEOUT_MS", "1500")
        get_ai_settings.cache_clear()
        configured = get_ai_settings()
        assert configured.max_concurrent_calls == 2
        assert configured.max_queued_calls == 0
        assert configured.queue_timeout_seconds == 1.5

        monkeypatch.setenv("OLLAMA_MAX_CONCURRENT", "0")
        monkeypatch.setenv("OLLAMA_MAX_QUEUE", "-5")
        monkeypatch.setenv("OLLAMA_QUEUE_TIMEOUT_MS", "10")
        get_ai_settings.cache_clear()
        clamped = get_ai_settings()
        assert clamped.max_concurrent_calls == DEFAULT_MAX_CONCURRENT_CALLS
        assert clamped.max_queued_calls == 0
        assert clamped.queue_timeout_seconds == 1.0

        monkeypatch.setenv("OLLAMA_MAX_CONCURRENT", "bad")
        monkeypatch.setenv("OLLAMA_MAX_QUEUE", "bad")
        monkeypatch.setenv("OLLAMA_QUEUE_TIMEOUT_MS", "bad")
        get_ai_settings.cache_clear()
        fallback = get_ai_settings()
        assert fallback.max_concurrent_calls == DEFAULT_MAX_CONCURRENT_CALLS
        assert fallback.max_queued_calls == DEFAULT_MAX_QUEUED_CALLS
        assert fallback.queue_timeout_seconds == DEFAULT_QUEUE_TIMEOUT_SECONDS
    finally:
        get_ai_settings.cache_clear()


@pytest.mark.anyio
async def test_the_model_queue_allows_configured_concurrency_and_queues_the_rest(monkeypatch):
    state = {"active": 0, "max_active": 0, "calls": 0}

    class _ConcurrencyOllama:
        def __init__(self, **kwargs) -> None:
            pass

        async def chat(self, **kwargs):
            state["calls"] += 1
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            try:
                await asyncio.sleep(0.03)
                return {
                    "message": {"content": '{"ok": true}'},
                    "done": True,
                    "done_reason": "stop",
                }
            finally:
                state["active"] -= 1

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_ConcurrencyOllama)
    )
    llm = LlmClient(
        AiSettings(
            base_url="http://ollama.test",
            model="test-model",
            temperature=0.0,
            timeout_seconds=5.0,
            ocr_enabled=False,
            max_text_chars=1000,
            max_concurrent_calls=2,
            max_queued_calls=2,
            queue_timeout_seconds=1.0,
        )
    )

    results = await asyncio.gather(
        *(llm.generate_json(f"call {index}") for index in range(4))
    )

    assert results == [{"ok": True}] * 4
    assert state["calls"] == 4
    assert state["max_active"] == 2


@pytest.mark.anyio
async def test_a_zero_queue_limit_rejects_the_next_call_immediately(monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = {"count": 0}

    class _BlockingOllama:
        def __init__(self, **kwargs) -> None:
            pass

        async def chat(self, **kwargs):
            calls["count"] += 1
            entered.set()
            await release.wait()
            return {
                "message": {"content": '{"ok": true}'},
                "done": True,
                "done_reason": "stop",
            }

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_BlockingOllama)
    )
    llm = LlmClient(
        AiSettings(
            base_url="http://ollama.test",
            model="test-model",
            temperature=0.0,
            timeout_seconds=5.0,
            ocr_enabled=False,
            max_text_chars=1000,
            max_concurrent_calls=1,
            max_queued_calls=0,
            queue_timeout_seconds=30.0,
        )
    )

    first = asyncio.create_task(llm.generate_json("first"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        with pytest.raises(LlmUnavailable) as caught:
            await asyncio.wait_for(llm.generate_json("second"), timeout=0.5)
        assert caught.value.reason_code == "OLLAMA_BUSY"
        assert calls["count"] == 1
    finally:
        release.set()
        assert await first == {"ok": True}


@pytest.mark.anyio
async def test_a_timed_out_queue_waiter_gets_busy_and_is_removed(monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = {"count": 0}

    class _BlockingOllama:
        def __init__(self, **kwargs) -> None:
            pass

        async def chat(self, **kwargs):
            calls["count"] += 1
            entered.set()
            await release.wait()
            return {
                "message": {"content": '{"ok": true}'},
                "done": True,
                "done_reason": "stop",
            }

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_BlockingOllama)
    )
    llm = LlmClient(
        AiSettings(
            base_url="http://ollama.test",
            model="test-model",
            temperature=0.0,
            timeout_seconds=5.0,
            ocr_enabled=False,
            max_text_chars=1000,
            max_concurrent_calls=1,
            max_queued_calls=1,
            queue_timeout_seconds=0.05,
        )
    )

    first = asyncio.create_task(llm.generate_json("first"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        with pytest.raises(LlmUnavailable) as caught:
            await llm.generate_json("second")
        assert caught.value.reason_code == "OLLAMA_BUSY"
        assert calls["count"] == 1
    finally:
        release.set()
        assert await first == {"ok": True}

    result = await asyncio.wait_for(llm.generate_json("third"), timeout=1.0)
    assert result == {"ok": True}
    assert calls["count"] == 2


@pytest.mark.anyio
async def test_the_call_timeout_starts_after_queue_wait(monkeypatch):
    recorded_timeouts: list[float] = []

    class _TimingOllama:
        def __init__(self, **kwargs) -> None:
            self.timeout = kwargs.get("timeout")

        async def chat(self, messages=None, **kwargs):
            recorded_timeouts.append(self.timeout)
            prompt = messages[-1]["content"]
            work = 0.08 if prompt == "first" else 0.02
            await asyncio.wait_for(asyncio.sleep(work), timeout=self.timeout)
            return {
                "message": {"content": '{"ok": true}'},
                "done": True,
                "done_reason": "stop",
            }

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_TimingOllama)
    )
    llm = LlmClient(
        AiSettings(
            base_url="http://ollama.test",
            model="test-model",
            temperature=0.0,
            timeout_seconds=5.0,
            ocr_enabled=False,
            max_text_chars=1000,
            max_concurrent_calls=1,
            max_queued_calls=1,
            queue_timeout_seconds=1.0,
        )
    )

    first, second = await asyncio.gather(
        llm.generate_json("first", timeout_seconds=0.2),
        llm.generate_json("second", timeout_seconds=0.05),
    )

    assert first == {"ok": True}
    assert second == {"ok": True}
    assert recorded_timeouts == [0.2, 0.05]


@pytest.mark.anyio
async def test_a_call_timeout_maps_to_timeout_and_releases_the_queue_slot(monkeypatch):
    calls = {"count": 0}

    class _TimeoutOllama:
        def __init__(self, **kwargs) -> None:
            self.timeout = kwargs.get("timeout")

        async def chat(self, messages=None, **kwargs):
            calls["count"] += 1
            prompt = messages[-1]["content"]
            work = 0.05 if prompt == "slow" else 0.01
            await asyncio.wait_for(asyncio.sleep(work), timeout=self.timeout)
            return {
                "message": {"content": '{"ok": true}'},
                "done": True,
                "done_reason": "stop",
            }

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_TimeoutOllama)
    )
    llm = LlmClient(
        AiSettings(
            base_url="http://ollama.test",
            model="test-model",
            temperature=0.0,
            timeout_seconds=5.0,
            ocr_enabled=False,
            max_text_chars=1000,
            max_concurrent_calls=1,
            max_queued_calls=0,
            queue_timeout_seconds=1.0,
        )
    )

    with pytest.raises(LlmUnavailable) as caught:
        await llm.generate_json("slow", timeout_seconds=0.01, retry_transient=False)
    assert caught.value.reason_code == "OLLAMA_TIMEOUT"

    result = await asyncio.wait_for(llm.generate_json("fast"), timeout=1.0)
    assert result == {"ok": True}
    assert calls["count"] == 2


@pytest.mark.anyio
async def test_drafting_uses_the_longer_draft_timeout_and_its_repair_does_too():
    class _Recording(_StubLlm):
        def __init__(self, settings=None) -> None:
            super().__init__(
                json_value={"needsClarification": True, "question": "Who approves it?"}
            )
            self.seen: list[dict] = []
            if settings is not None:
                self.settings = settings

        async def generate_json(self, *args, **kwargs):
            self.seen.append(kwargs)
            return await super().generate_json(*args, **kwargs)

    catalogue = [
        {"type": "review", "title": "Review", "category": "manual", "description": "x"}
    ]

    # A cold draft needs more than the 60 s matching bound.
    plain = _Recording()
    await draft_template(PROMPT, catalogue, plain)
    await repair_draft(PROMPT, {"name": "x", "steps": []}, [], plain)
    assert [call["timeout_seconds"] for call in plain.seen] == [
        DEFAULT_DRAFT_TIMEOUT_SECONDS,
        DEFAULT_DRAFT_TIMEOUT_SECONDS,
    ]
    assert DEFAULT_DRAFT_TIMEOUT_SECONDS > 60.0

    # A configured draft timeout on the client's settings wins.
    configured = _Recording(settings=types.SimpleNamespace(draft_timeout_seconds=150.0))
    await draft_template(PROMPT, catalogue, configured)
    assert configured.seen[0]["timeout_seconds"] == 150.0


@pytest.mark.anyio
async def test_drafter_prompt_offers_no_approval_step_and_bans_one_explicitly():
    from src.ai_intent.drafter import build_prompt

    prompt = build_prompt(PROMPT, [{"type": "review", "title": "Review", "category": "manual", "description": "x"}])

    assert "never add an approval" in prompt.lower()
    assert '"type": "approval"' not in prompt
    # Every step must carry the settings the engine will execute (fix A).
    assert '"config"' in prompt
    assert "instruction" in prompt.lower()
    assert "never invent" in prompt.lower()


# ---------------------------------------------------------------------------
# Successful drafting
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_draft_is_created_as_pending_inactive_and_ai_drafted():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    service, templates = _service(_StubLlm(json_value=_draft(DRAFT_STEPS)), audit=audit)

    result = await service.generate(PROMPT, _user())

    assert result["template"]["origin"] == "AI_DRAFTED"
    assert result["template"]["reviewStatus"] == "PENDING"
    assert result["template"]["isActive"] is False

    (created,) = templates.created
    assert created["origin"] == "AI_DRAFTED"
    assert created["review_status"] == "PENDING"
    assert created["created_by"] == "u-1"
    # The repo always inserts inactive rows; generate must not ask for anything else.
    assert "is_active" not in created

    # D2: a PENDING draft may run once for its request, never for general reuse.
    assert template_executable(result["template"], run_once=False) is False
    assert template_executable(result["template"], run_once=True) is True


@pytest.mark.anyio
async def test_ai_template_drafted_event_matches_the_catalogue_contract():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    service, templates = _service(_StubLlm(json_value=_draft(DRAFT_STEPS)), audit=audit)

    await service.generate(PROMPT, _user())

    events = await repository.list_events(WS)
    assert [event.action for event in events] == [
        "TEMPLATE_REQUESTED",
        "TEMPLATE_CREATED",
        "AI_TEMPLATE_DRAFTED",
    ]
    drafted = events[-1]
    assert set(drafted.details) == {"template_id", "template_version", "template_hash", "prompt_hash"}
    assert drafted.details["template_id"] == "tpl-1"
    assert drafted.details["template_version"] == 1
    assert drafted.details["template_hash"] == templates.created[0]["template_hash"]
    assert drafted.details["prompt_hash"] == sha256_hex(PROMPT)
    assert drafted.actor_id == "qwen3.5:9b"
    assert drafted.actor_role.value == "AI"
    assert "SYSTEM" in str(drafted.source)

    # Neither the prompt nor the drafted steps may leak into the audit trail.
    for event in events:
        rendered = str(event.details)
        assert PROMPT not in rendered
        assert "An officer checks the details." not in rendered


@pytest.mark.anyio
async def test_requested_draft_carries_the_request_execution_id():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    service, _ = _service(_StubLlm(json_value=_draft(DRAFT_STEPS)), audit=audit)
    run_id = str(uuid4())

    await service.generate(PROMPT, _user(), execution_id=run_id)

    events = await repository.list_events(WS)
    assert [event.action for event in events] == [
        "TEMPLATE_REQUESTED",
        "TEMPLATE_CREATED",
        "AI_TEMPLATE_DRAFTED",
    ]
    assert all(event.execution_id == run_id for event in events)


@pytest.mark.anyio
async def test_draft_outside_a_request_has_no_execution_id():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    service, _ = _service(_StubLlm(json_value=_draft(DRAFT_STEPS)), audit=audit)

    await service.generate(PROMPT, _user())

    events = await repository.list_events(WS)
    assert all(event.execution_id is None for event in events)


@pytest.mark.anyio
async def test_invalid_execution_id_is_refused_before_any_work():
    service, templates = _service(_StubLlm(json_value=_draft(DRAFT_STEPS)))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user(), execution_id="not-a-uuid")

    assert refused.value.status_code == 422
    assert templates.created == []


# ---------------------------------------------------------------------------
# Clarification from the model / from a prompt that is too short
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_model_clarification_creates_nothing_but_records_the_request():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    llm = _StubLlm(json_value={"needsClarification": True, "question": "Who approves it?"})
    service, templates = _service(llm, audit=audit)

    result = await service.generate(PROMPT, _user())

    assert result == {"needsClarification": True, "question": "Who approves it?"}
    assert templates.created == []
    assert [event.action for event in await repository.list_events(WS)] == ["TEMPLATE_REQUESTED"]


@pytest.mark.anyio
async def test_a_too_short_prompt_asks_for_detail_without_calling_the_model():
    repository = InMemoryAuditRepository()
    llm = _StubLlm(json_value=_draft(DRAFT_STEPS))
    service, templates = _service(llm, audit=AuditService(repository))

    result = await service.generate("help", _user())

    assert result == {"needsClarification": True, "question": CLARIFY_QUESTION}
    assert templates.created == []
    assert llm.json_calls == 0
    assert list(await repository.list_events(WS)) == []


# ---------------------------------------------------------------------------
# Invalid generated structures and rule violations
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_steps_that_are_not_a_list_are_rejected():
    service, templates = _service(_StubLlm(json_value={"name": "Bad", "steps": "not-a-list"}))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 422
    assert refused.value.code == "UNPROCESSABLE"
    assert templates.created == []


@pytest.mark.anyio
async def test_a_draft_with_no_steps_is_rejected():
    service, templates = _service(_StubLlm(json_value={"name": "Empty", "steps": []}))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 422
    assert templates.created == []


@pytest.mark.anyio
async def test_a_draft_that_breaks_a_workflow_rule_is_rejected_with_the_violation():
    # Gmail before the document: a send must close the flow.
    steps = [
        {"id": "s1", "name": "Send it", "type": "gmail", "description": "", "config": {}},
        {
            "id": "s2",
            "name": "Generate the letter",
            "type": "document",
            "description": "",
            "config": {"title": "Letter"},
        },
    ]
    service, templates = _service(_StubLlm(json_value=_draft(steps)))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 422
    rules = {issue["rule"] for issue in refused.value.details["businessRules"]}
    assert "terminal-last" in rules
    assert templates.created == []


@pytest.mark.anyio
async def test_a_generated_approval_step_is_refused():
    steps = [
        {"id": "s1", "name": "Review", "type": "review", "description": "", "config": {}},
        {"id": "s2", "name": "Approve", "type": "approval", "description": "", "config": {}},
    ]
    repository = InMemoryAuditRepository()
    service, templates = _service(_StubLlm(json_value=_draft(steps)), audit=AuditService(repository))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 422
    assert templates.created == []


def test_approval_is_not_a_catalogue_node_and_the_rule_names_it():
    assert "approval" not in NODE_BY_TYPE

    issues = validate_business_rules(
        "Gate in a template",
        [{"id": "s1", "name": "Approve", "type": "approval", "description": ""}],
    )

    assert any(issue["rule"] == "gate-step-forbidden" for issue in issues)


def test_a_step_type_outside_the_catalogue_is_a_rule_violation():
    issues = validate_business_rules(
        "Unknown node",
        [{"id": "s1", "name": "Do it", "type": "review", "description": ""},
         {"id": "s2", "name": "Mystery", "type": "not_a_node", "description": ""}],
    )

    assert any(issue["rule"] == "unknown-node" for issue in issues)


@pytest.mark.anyio
async def test_ollama_unavailable_is_an_upstream_error_not_a_bad_draft():
    service, templates = _service(_StubLlm(failing=True))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 502
    assert refused.value.code == "UPSTREAM_UNAVAILABLE"
    assert refused.value.details["reason"] == "OLLAMA_UNAVAILABLE"
    # The user is told what to do, not only that generation failed.
    assert "Start Ollama" in refused.value.message
    assert templates.created == []


def test_each_generation_failure_names_the_next_step():
    from src.workflow.template_service import _generation_failure_message

    assert "Start Ollama" in _generation_failure_message("OLLAMA_UNAVAILABLE")
    assert "too long" in _generation_failure_message("OLLAMA_TIMEOUT")
    assert "cut short" in _generation_failure_message("OLLAMA_TRUNCATED")
    assert "too long" in _generation_failure_message("OLLAMA_PROMPT_TOO_LARGE")
    assert "could not be read" in _generation_failure_message("OLLAMA_INVALID_JSON")
    assert "try again" in _generation_failure_message("A_NEW_CODE").lower()


@pytest.mark.anyio
async def test_a_short_malay_prompt_asks_in_malay_without_calling_the_model():
    llm = _StubLlm(json_value=_draft(DRAFT_STEPS))
    service, templates = _service(llm)

    result = await service.generate("cuti", _user())

    assert result == {"needsClarification": True, "question": CLARIFY_QUESTION_MS}
    assert templates.created == []
    assert llm.json_calls == 0


@pytest.mark.anyio
async def test_the_saved_steps_are_exactly_what_the_model_returned():
    service, templates = _service(_StubLlm(json_value=_draft(DRAFT_STEPS)))

    await service.generate(PROMPT, _user())

    saved = templates.created[0]["steps"]
    assert len(saved) == len(DRAFT_STEPS)
    assert [(step["name"], step["type"]) for step in saved] == [
        (step["name"], step["type"]) for step in DRAFT_STEPS
    ]
    # No gate or extra step is ever appended on the way in.
    assert all(step["type"] not in {"approval", "gate_1", "gate_2"} for step in saved)


@pytest.mark.anyio
async def test_an_invalid_node_configuration_is_rejected():
    steps = [
        {"id": "s1", "name": "Review the request", "type": "review", "description": "", "config": {}},
        {
            "id": "s2",
            "name": "Notify the officer",
            "type": "notification",
            "description": "",
            "config": {"channel": "fax"},
        },
    ]
    service, templates = _service(_StubLlm(json_value=_draft(steps)))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 422
    rules = {issue["rule"] for issue in refused.value.details["businessRules"]}
    assert "notification-channel" in rules
    assert templates.created == []


def test_a_catalogue_step_type_survives_schema_validation():
    steps = [WorkflowStep.model_validate(step) for step in DRAFT_STEPS]

    assert [step.type for step in steps] == ["review", "intake", "document"]
    assert validate_business_rules("Leave reply", steps) == []


# ---------------------------------------------------------------------------
# Phase 5 fix A: generated steps must carry the settings execution will read
# ---------------------------------------------------------------------------

AI_STEP_DRAFT = {
    "name": "Leave reply",
    "steps": [
        {
            "id": "step-1",
            "name": "Check the request",
            "type": "review",
            "description": "An officer checks the request.",
            "config": {},
        },
        {
            "id": "step-2",
            "name": "Summarise the request",
            "type": "llm_agent",
            "description": "The AI summarises the request.",
            "config": {
                "instruction": (
                    "Summarise the leave request and list what an approver must check."
                ),
                "dataSource": "case_input",
            },
        },
        {
            "id": "step-3",
            "name": "Write the reply",
            "type": "document",
            "description": "Generate the reply letter.",
            "config": {"title": "Leave decision", "outputFormat": "PDF"},
        },
    ],
}

NO_INSTRUCTION_DRAFT = {
    "name": "Leave reply",
    "steps": [
        AI_STEP_DRAFT["steps"][0],
        {
            "id": "step-2",
            "name": "Summarise the request",
            "type": "llm_agent",
            "description": "The AI summarises the request.",
            "config": {"dataSource": "case_input"},
        },
    ],
}


class _SequencedLlm(_StubLlm):
    """Answers with each queued JSON value in turn (draft, then repair)."""

    def __init__(self, answers: list[dict]) -> None:
        super().__init__(json_value=None)
        self._answers = list(answers)

    async def generate_json(self, *args, **kwargs):
        self.json_calls += 1
        return self._answers.pop(0) if self._answers else None


@pytest.mark.anyio
async def test_a_generated_draft_is_stored_with_executable_step_configs():
    service, templates = _service(_StubLlm(json_value=AI_STEP_DRAFT))

    result = await service.generate(PROMPT, _user())

    saved = templates.created[0]["steps"]
    assert [step["type"] for step in saved] == ["review", "llm_agent", "document"]
    ai_config = saved[1]["config"]
    assert ai_config["instruction"] == AI_STEP_DRAFT["steps"][1]["config"]["instruction"]
    # The model's own settings are stored: nothing is filled in on its behalf.
    assert set(ai_config) == {"instruction", "dataSource"}
    assert saved[2]["config"] == {"title": "Leave decision", "outputFormat": "PDF"}

    steps = [WorkflowStep.model_validate(step) for step in saved]
    assert validate_ai_draft(result["template"]["name"], steps, PROMPT) == []
    assert validate_business_rules(result["template"]["name"], steps) == []


@pytest.mark.anyio
async def test_the_saved_ai_step_runs_without_llm_instruction_missing():
    service, templates = _service(_StubLlm(json_value=AI_STEP_DRAFT))
    await service.generate(PROMPT, _user())

    saved = [WorkflowStep.model_validate(step) for step in templates.created[0]["steps"]]
    state = {
        "instanceId": "i-1",
        "steps": [step.model_dump() for step in saved],
        "cursor": 1,
        "input": {"subject": "Annual leave"},
        "events": [],
    }

    event = await execute_step(saved[1].model_dump(), state, llm=_StubLlm(json_value=None))

    assert event["status"] == "COMPLETED"
    assert event["result"]["usedAi"] is True


@pytest.mark.anyio
async def test_an_ai_step_left_without_an_instruction_is_rejected():
    service, templates = _service(_StubLlm(json_value=NO_INSTRUCTION_DRAFT))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 422
    rules = {issue["rule"] for issue in refused.value.details["businessRules"]}
    assert "llm-instruction" in rules
    assert templates.created == []


@pytest.mark.anyio
async def test_a_repair_timeout_is_reported_as_an_upstream_error():
    class _RepairTimesOut(_StubLlm):
        async def generate_json(self, *args, **kwargs):
            self.json_calls += 1
            if self.json_calls == 1:
                return NO_INSTRUCTION_DRAFT
            raise LlmUnavailable("OLLAMA_TIMEOUT")

    service, templates = _service(_RepairTimesOut())

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 502
    assert refused.value.code == "UPSTREAM_UNAVAILABLE"
    assert refused.value.details["reason"] == "OLLAMA_TIMEOUT"
    assert "too long" in refused.value.message
    assert templates.created == []


@pytest.mark.anyio
async def test_the_model_may_complete_its_own_incomplete_draft_once():
    llm = _SequencedLlm([NO_INSTRUCTION_DRAFT, AI_STEP_DRAFT])
    service, templates = _service(llm)

    result = await service.generate(PROMPT, _user())

    assert llm.json_calls == 2
    assert templates.created != []
    assert templates.created[0]["steps"][1]["config"]["instruction"] == (
        AI_STEP_DRAFT["steps"][1]["config"]["instruction"]
    )
    assert result["template"]["reviewStatus"] == "PENDING"
    assert result["template"]["isActive"] is False


@pytest.mark.parametrize(
    ("step", "rule"),
    [
        (
            {
                "id": "step-2",
                "name": "Send the reply",
                "type": "gmail",
                "description": "Send the letter.",
                "config": {
                    "recipientMode": "manual",
                    "emailRecipient": "supplier@example.com",
                },
            },
            "recipient-invented",
        ),
        (
            {
                "id": "step-2",
                "name": "Write the letter",
                "type": "document",
                "description": "Generate the letter.",
                "config": {"title": "Letter", "templateId": "tpl-from-somewhere"},
            },
            "document-template",
        ),
        (
            {
                "id": "step-2",
                "name": "Send to the website",
                "type": "http_request",
                "description": "Send the case out.",
                "config": {"endpoint": "https://api.example.com/v1/orders"},
            },
            "http-endpoint",
        ),
    ],
)
@pytest.mark.anyio
async def test_an_invented_operational_value_is_rejected(step, rule):
    steps = [AI_STEP_DRAFT["steps"][0], step]
    service, templates = _service(_StubLlm(json_value=_draft(steps)))

    with pytest.raises(WorkflowError) as refused:
        await service.generate(PROMPT, _user())

    assert refused.value.status_code == 422
    rules = {issue["rule"] for issue in refused.value.details["businessRules"]}
    assert rule in rules
    assert templates.created == []


@pytest.mark.anyio
async def test_an_ai_draft_is_never_approved_or_activated_by_the_model():
    service, templates = _service(_StubLlm(json_value=AI_STEP_DRAFT))

    result = await service.generate(PROMPT, _user())

    assert result["template"]["origin"] == "AI_DRAFTED"
    assert result["template"]["reviewStatus"] == "PENDING"
    assert result["template"]["isActive"] is False
    assert templates.created[0]["review_status"] == "PENDING"
    assert "is_active" not in templates.created[0]
