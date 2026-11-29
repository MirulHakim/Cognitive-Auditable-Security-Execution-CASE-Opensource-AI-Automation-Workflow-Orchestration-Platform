"""CASE — one shared Ollama client.

Every AI call in the unified backend goes through this module, so the endpoint
and model are configured once. A failure is raised as `LlmUnavailable` with a
stable reason code; callers decide whether to degrade or return 503.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .config import AiSettings, get_ai_settings

logger = logging.getLogger(__name__)


class LlmUnavailable(Exception):
    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


class LlmClient:
    def __init__(self, settings: AiSettings | None = None) -> None:
        self.settings = settings or get_ai_settings()

    @property
    def model_name(self) -> str:
        return self.settings.model

    async def health(self) -> dict[str, Any]:
        """Cheap reachability probe for the editor; never raises."""
        try:
            import httpx

            async with httpx.AsyncClient(timeout=3.0) as client:
                response = await client.get(f"{self.settings.base_url}/api/tags")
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
        model: str | None = None,
    ) -> str:
        try:
            from ollama import AsyncClient
        except Exception:  # pragma: no cover - dependency is pinned
            raise LlmUnavailable("OLLAMA_SDK_MISSING") from None

        options: dict[str, Any] = {
            "temperature": self.settings.temperature if temperature is None else temperature
        }
        try:
            client = AsyncClient(host=self.settings.base_url, timeout=self.settings.timeout_seconds)
            response = await client.chat(
                model=model or self.settings.model,
                messages=messages,
                options=options,
                format="json" if json_mode else None,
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


_default_client: LlmClient | None = None


def get_llm_client() -> LlmClient:
    global _default_client
    if _default_client is None:
        _default_client = LlmClient()
    return _default_client


__all__ = ["LlmClient", "LlmUnavailable", "get_llm_client"]
