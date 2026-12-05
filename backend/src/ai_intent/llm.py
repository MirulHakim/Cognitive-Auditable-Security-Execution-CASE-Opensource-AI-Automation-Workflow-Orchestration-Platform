"""CASE — one shared Ollama client.

Every AI call in the unified backend goes through this module, so the endpoint
and model are configured once. A failure is raised as `LlmUnavailable` with a
stable reason code; callers decide whether to degrade or return 503.

The document generators ask for a Pydantic-shaped answer through
`generate_structured`, which sends the schema as Ollama's JSON format. They use
this same client, so they have no endpoint, model or key of their own.
"""

from __future__ import annotations

import json
import logging
from typing import Any, TypeVar

from pydantic import BaseModel

from .config import AiSettings, get_ai_settings
from ..security.workspace import get_runtime

logger = logging.getLogger(__name__)

_ModelT = TypeVar("_ModelT", bound=BaseModel)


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


class LlmUnavailable(Exception):
    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


class LlmClient:
    def __init__(self, settings: AiSettings | None = None) -> None:
        # An explicitly passed settings object is an override (tests, tools);
        # the shared client created by get_llm_client() follows Workspace
        # Settings, so a change in the setup wizard applies without a restart.
        self._explicit = settings is not None
        self.settings = settings or get_ai_settings()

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

    async def _chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float | None = None,
        json_mode: bool = False,
        format_schema: dict[str, Any] | None = None,
        model: str | None = None,
    ) -> str:
        try:
            from ollama import AsyncClient
        except Exception:  # pragma: no cover - dependency is pinned
            raise LlmUnavailable("OLLAMA_SDK_MISSING") from None

        options: dict[str, Any] = {
            "temperature": self.settings.temperature if temperature is None else temperature
        }
        base_url, runtime_model, token = self._target()
        try:
            client = AsyncClient(
                host=base_url,
                timeout=self.settings.timeout_seconds,
                headers=self._auth_headers(token),
            )
            response = await client.chat(
                model=model or runtime_model,
                messages=messages,
                options=options,
                format=format_schema or ("json" if json_mode else None),
                # A thinking model (qwen3.5:9b) can spend the whole request budget
                # reasoning and answer with empty content: extraction measured
                # 14k reasoning characters and 0 content after 92s, against 5s
                # and valid JSON with thinking off. Non-thinking models ignore it.
                think=False,
            )
            message = response.get("message") if isinstance(response, dict) else response.message
            content = message.get("content") if isinstance(message, dict) else message.content
        except Exception as exc:
            name = type(exc).__name__.lower()
            reason = "OLLAMA_TIMEOUT" if "timeout" in name else "OLLAMA_UNAVAILABLE"
            logger.warning("llm.call_failed reason=%s", reason)
            raise LlmUnavailable(reason) from None
        if not isinstance(content, str) or not content.strip():
            raise LlmUnavailable("OLLAMA_EMPTY_RESPONSE")
        return content.strip()

    async def generate_text(
        self,
        prompt: str,
        *,
        system: str | None = None,
        temperature: float | None = None,
        model: str | None = None,
    ) -> str:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        return await self._chat(messages, temperature=temperature, model=model)

    async def generate_json(
        self,
        prompt: str,
        *,
        system: str | None = None,
        temperature: float | None = None,
        model: str | None = None,
    ) -> Any:
        raw = await self._chat(
            ([{"role": "system", "content": system}] if system else [])
            + [{"role": "user", "content": prompt}],
            temperature=temperature,
            json_mode=True,
            model=model,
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
        )
        return schema.model_validate(_loads(raw))


_default_client: LlmClient | None = None


def get_llm_client() -> LlmClient:
    global _default_client
    if _default_client is None:
        _default_client = LlmClient()
    return _default_client


__all__ = ["LlmClient", "LlmUnavailable", "get_llm_client"]
