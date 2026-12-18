"""CASE — one shared Ollama client.

Every AI call in the unified backend goes through this module, so the endpoint,
model and generation limits are configured once. A failure is raised as
`LlmUnavailable` with a stable reason code; callers decide whether to degrade or
return 503.

The request states its own context window (`num_ctx`) and answer bound
(`num_predict`). Ollama's server default window was smaller than the matching
prompt, so a long catalogue could cut the answer short. The client also refuses
a prompt that its conservative estimate says cannot fit, before anything is
sent, and it never accepts an answer that Ollama reports as stopped by the
output bound (`done_reason="length"`), even when that answer happens to parse.

The document generators ask for a Pydantic-shaped answer through
`generate_structured`, which sends the schema as Ollama's JSON format. They use
this same client, so they have no endpoint, model or key of their own.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import weakref
from collections import deque
from typing import Any, TypeVar

from pydantic import BaseModel

from .budget import estimate_messages_tokens, prompt_fits
from .config import (
    CONTEXT_SAFETY_TOKENS,
    DEFAULT_MAX_CONCURRENT_CALLS,
    DEFAULT_MAX_QUEUED_CALLS,
    DEFAULT_NUM_CTX,
    DEFAULT_NUM_PREDICT,
    DEFAULT_QUEUE_TIMEOUT_SECONDS,
    MAX_NUM_PREDICT_LIMIT,
    MIN_NUM_PREDICT,
    AiSettings,
    get_ai_settings,
)
from ..security.workspace import get_runtime

logger = logging.getLogger(__name__)

_ModelT = TypeVar("_ModelT", bound=BaseModel)

# Shipped defaults, kept here under these names for callers that need to show
# them. The effective values come from AiSettings (OLLAMA_NUM_CTX and
# OLLAMA_NUM_PREDICT) and are read on every call.
MAX_CONTEXT_TOKENS = DEFAULT_NUM_CTX
MAX_OUTPUT_TOKENS = DEFAULT_NUM_PREDICT

# One bounded retry for a transient failure. A permanent error (bad model,
# bad request) and a truncated answer are never retried: the same request would
# fail the same way, and a second generation cannot fix an output bound.
MAX_ATTEMPTS = 2
RETRY_DELAY_SECONDS = 0.5
TRANSIENT_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


def _loads(raw: str) -> Any:
    """Parse the model's JSON, tolerating prose wrapped around one object."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(raw[start : end + 1])
            except json.JSONDecodeError:
                pass
        raise LlmUnavailable("OLLAMA_INVALID_JSON") from None


def _field(value: Any, name: str) -> Any:
    """Read a field from a dict (tests) or a typed ollama response."""
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _is_transient(exc: Exception) -> bool:
    """A failure that a single retry may clear; everything else is permanent."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status in TRANSIENT_STATUS or status >= 500
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    name = type(exc).__name__.lower()
    return "timeout" in name or "connect" in name


class LlmUnavailable(Exception):
    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


def _queue_settings(settings: Any) -> tuple[int, int, float]:
    max_concurrent = getattr(
        settings, "max_concurrent_calls", DEFAULT_MAX_CONCURRENT_CALLS
    )
    max_queue = getattr(settings, "max_queued_calls", DEFAULT_MAX_QUEUED_CALLS)
    wait_seconds = getattr(
        settings, "queue_timeout_seconds", DEFAULT_QUEUE_TIMEOUT_SECONDS
    )
    if isinstance(max_concurrent, bool) or not isinstance(max_concurrent, int) or max_concurrent < 1:
        max_concurrent = DEFAULT_MAX_CONCURRENT_CALLS
    if isinstance(max_queue, bool) or not isinstance(max_queue, int) or max_queue < 0:
        max_queue = DEFAULT_MAX_QUEUED_CALLS
    if (
        isinstance(wait_seconds, bool)
        or not isinstance(wait_seconds, (int, float))
        or not math.isfinite(wait_seconds)
        or wait_seconds <= 0
    ):
        wait_seconds = DEFAULT_QUEUE_TIMEOUT_SECONDS
    return max_concurrent, max_queue, float(wait_seconds)


class _ModelQueue:
    """Bounded FIFO queue for model calls on one event loop.

    The caller's timeout starts only after a slot is granted, so queue wait is
    not charged to another request's model timeout. Waiters that exceed the
    queue limit or wait bound get OLLAMA_BUSY.
    """

    def __init__(self, max_concurrent: int) -> None:
        self._max_concurrent = max_concurrent
        self._active = 0
        self._waiters: deque[asyncio.Future[None]] = deque()

    async def acquire(self, max_queue: int, wait_seconds: float) -> None:
        if self._active < self._max_concurrent and not self._waiters:
            self._active += 1
            return
        if len(self._waiters) >= max_queue:
            raise LlmUnavailable("OLLAMA_BUSY")
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[None] = loop.create_future()
        self._waiters.append(waiter)
        try:
            await asyncio.wait_for(waiter, timeout=wait_seconds)
        except BaseException as exc:
            if waiter.done() and not waiter.cancelled() and waiter.exception() is None:
                self.release()
            else:
                try:
                    self._waiters.remove(waiter)
                except ValueError:
                    pass
            if isinstance(exc, asyncio.TimeoutError):
                raise LlmUnavailable("OLLAMA_BUSY") from None
            raise

    def release(self) -> None:
        if self._active <= 0:
            return
        self._active -= 1
        while self._waiters:
            waiter = self._waiters.popleft()
            if waiter.done():
                continue
            self._active += 1
            waiter.set_result(None)
            return


class LlmClient:
    def __init__(self, settings: AiSettings | None = None) -> None:
        # An explicitly passed settings object is an override (tests, tools);
        # the shared client created by get_llm_client() follows Workspace
        # Settings, so a change in the setup wizard applies without a restart.
        self._explicit = settings is not None
        self.settings = settings or get_ai_settings()
        # Asyncio futures belong to one loop, so each client keeps one queue
        # per loop. Production has one shared client on one server loop.
        self._queues: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, _ModelQueue
        ] = weakref.WeakKeyDictionary()

    def _target(self) -> tuple[str, str, str | None]:
        if self._explicit:
            return self.settings.base_url, self.settings.model, None
        runtime = get_runtime()
        return (
            (runtime.ollama_base_url or self.settings.base_url).rstrip("/"),
            runtime.ollama_model or self.settings.model,
            runtime.ollama_api_key,
        )

    @property
    def model_name(self) -> str:
        return self._target()[1]

    @staticmethod
    def _auth_headers(token: str | None) -> dict[str, str]:
        return {"authorization": f"Bearer {token}"} if token else {}

    async def health(self) -> dict[str, Any]:
        """Cheap reachability probe for the editor; never raises."""
        try:
            import httpx

            base_url, _model, token = self._target()
            async with httpx.AsyncClient(timeout=3.0) as client:
                response = await client.get(
                    f"{base_url}/api/tags", headers=self._auth_headers(token)
                )
                response.raise_for_status()
                payload = response.json()
            models = [item.get("name") for item in payload.get("models", []) if isinstance(item, dict)]
            return {"reachable": True, "models": models}
        except Exception:
            return {"reachable": False, "models": []}

    @staticmethod
    def _content(response: Any) -> str:
        """Read one completed answer, or name why it cannot be used.

        `done_reason="length"` means the model stopped at `num_predict`, not that
        it finished. Such an answer is refused even when it is valid JSON: a
        cut-short object may parse and still be missing steps or fields.
        """
        if response is None:
            raise LlmUnavailable("OLLAMA_BAD_RESPONSE")
        done_reason = _field(response, "done_reason")
        if isinstance(done_reason, str) and done_reason.strip().lower() == "length":
            logger.warning("llm.truncated reason=length")
            raise LlmUnavailable("OLLAMA_TRUNCATED")
        if _field(response, "done") is False:
            # A non-streaming call should return `done: true`; an explicit false
            # means the answer is incomplete, not a finished one.
            logger.warning("llm.truncated reason=not_done")
            raise LlmUnavailable("OLLAMA_TRUNCATED")
        message = _field(response, "message")
        if message is None:
            raise LlmUnavailable("OLLAMA_BAD_RESPONSE")
        content = _field(message, "content")
        if not isinstance(content, str):
            raise LlmUnavailable("OLLAMA_BAD_RESPONSE")
        if not content.strip():
            raise LlmUnavailable("OLLAMA_EMPTY_RESPONSE")
        return content.strip()

    def _model_queue(self) -> tuple[_ModelQueue, int, float]:
        max_concurrent, max_queue, wait_seconds = _queue_settings(self.settings)
        loop = asyncio.get_running_loop()
        queue = self._queues.get(loop)
        if queue is None:
            queue = _ModelQueue(max_concurrent)
            self._queues[loop] = queue
        return queue, max_queue, wait_seconds

    async def _chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float | None = None,
        json_mode: bool = False,
        format_schema: dict[str, Any] | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        retry_transient: bool = True,
        output_tokens: int | None = None,
    ) -> str:
        try:
            from ollama import AsyncClient
        except Exception:  # pragma: no cover - dependency is pinned
            raise LlmUnavailable("OLLAMA_SDK_MISSING") from None

        num_ctx = max(1, int(self.settings.num_ctx))
        effective_predict = int(self.settings.num_predict)
        if output_tokens is not None:
            try:
                requested = int(output_tokens)
            except (TypeError, ValueError):
                requested = None
            if requested is not None and requested > 0:
                effective_predict = requested
        effective_predict = max(
            MIN_NUM_PREDICT, min(effective_predict, MAX_NUM_PREDICT_LIMIT)
        )
        effective_predict = min(
            effective_predict, max(MIN_NUM_PREDICT, num_ctx - CONTEXT_SAFETY_TOKENS)
        )
        # The prompt budget uses the answer bound of this call, so a caller that
        # asks for a larger answer also leaves that room inside the window.
        budget = max(0, num_ctx - effective_predict - CONTEXT_SAFETY_TOKENS)
        if not prompt_fits(messages, budget):
            # Refuse before sending: a cut prompt would silently lose the tail of
            # the request or the catalogue. Report sizes only, never content.
            logger.warning(
                "llm.prompt_too_large estimated_tokens=%d budget=%d",
                estimate_messages_tokens(messages),
                budget,
            )
            raise LlmUnavailable("OLLAMA_PROMPT_TOO_LARGE")

        options: dict[str, Any] = {
            "temperature": self.settings.temperature if temperature is None else temperature,
            "num_ctx": num_ctx,
            "num_predict": effective_predict,
        }
        # A caller may set its own bound for this call (a cold draft needs more
        # than the matching timeout). A timeout under that explicit bound is not
        # retried, because a retry would double the wait the caller allowed.
        timeout = (
            max(0.001, float(timeout_seconds))
            if timeout_seconds is not None
            else self.settings.timeout_seconds
        )
        base_url, runtime_model, token = self._target()
        queue, max_queue, queue_timeout = self._model_queue()
        await queue.acquire(max_queue, queue_timeout)
        try:
            attempts = MAX_ATTEMPTS if retry_transient else 1
            response: Any = None
            for attempt in range(1, attempts + 1):
                try:
                    client = AsyncClient(
                        host=base_url,
                        timeout=timeout,
                        headers=self._auth_headers(token),
                    )
                    response = await client.chat(
                        model=model or runtime_model,
                        messages=messages,
                        options=options,
                        format=format_schema or ("json" if json_mode else None),
                        # A thinking model (qwen3.5:9b) can spend the whole request
                        # budget reasoning and answer with empty content: extraction
                        # measured 14k reasoning characters and 0 content after 92s,
                        # against 5s and valid JSON with thinking off. Non-thinking
                        # models ignore it.
                        think=False,
                    )
                    break
                except Exception as exc:
                    name = type(exc).__name__.lower()
                    reason = "OLLAMA_TIMEOUT" if "timeout" in name else "OLLAMA_UNAVAILABLE"
                    timed_out_at_caller_bound = (
                        reason == "OLLAMA_TIMEOUT" and timeout_seconds is not None
                    )
                    if (
                        attempt < attempts
                        and _is_transient(exc)
                        and not timed_out_at_caller_bound
                    ):
                        logger.info("llm.retry attempt=%d reason=%s", attempt, reason)
                        if RETRY_DELAY_SECONDS:
                            await asyncio.sleep(RETRY_DELAY_SECONDS)
                        continue
                    logger.warning("llm.call_failed reason=%s", reason)
                    raise LlmUnavailable(reason) from None
            return self._content(response)
        finally:
            queue.release()

    async def generate_text(
        self,
        prompt: str,
        *,
        system: str | None = None,
        temperature: float | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        retry_transient: bool = True,
        output_tokens: int | None = None,
    ) -> str:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        return await self._chat(
            messages,
            temperature=temperature,
            model=model,
            timeout_seconds=timeout_seconds,
            retry_transient=retry_transient,
            output_tokens=output_tokens,
        )

    async def generate_json(
        self,
        prompt: str,
        *,
        system: str | None = None,
        temperature: float | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        retry_transient: bool = True,
        output_tokens: int | None = None,
    ) -> Any:
        raw = await self._chat(
            ([{"role": "system", "content": system}] if system else [])
            + [{"role": "user", "content": prompt}],
            temperature=temperature,
            json_mode=True,
            model=model,
            timeout_seconds=timeout_seconds,
            retry_transient=retry_transient,
            output_tokens=output_tokens,
        )
        return _loads(raw)

    async def generate_structured(
        self,
        prompt: str,
        schema: type[_ModelT],
        *,
        system: str | None = None,
        temperature: float | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        retry_transient: bool = True,
        output_tokens: int | None = None,
    ) -> _ModelT:
        """Ask for one object shaped by a Pydantic schema (document generators).

        Only Ollama's `format` differs from `generate_json`: it carries the
        schema, so the model is constrained to the fields the builder needs. An
        unreachable model raises `LlmUnavailable`; an answer that does not fit
        the schema raises the validation error, which the caller reports.
        """
        raw = await self._chat(
            ([{"role": "system", "content": system}] if system else [])
            + [{"role": "user", "content": prompt}],
            temperature=temperature,
            format_schema=schema.model_json_schema(),
            model=model,
            timeout_seconds=timeout_seconds,
            retry_transient=retry_transient,
            output_tokens=output_tokens,
        )
        return schema.model_validate(_loads(raw))


_default_client: LlmClient | None = None


def get_llm_client() -> LlmClient:
    global _default_client
    if _default_client is None:
        _default_client = LlmClient()
    return _default_client


__all__ = [
    "LlmClient",
    "LlmUnavailable",
    "get_llm_client",
    "MAX_ATTEMPTS",
    "MAX_CONTEXT_TOKENS",
    "MAX_OUTPUT_TOKENS",
    "RETRY_DELAY_SECONDS",
]
