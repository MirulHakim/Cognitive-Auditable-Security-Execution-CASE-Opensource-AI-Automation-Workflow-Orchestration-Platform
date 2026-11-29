"""CASE — AI intent configuration.

The Ollama endpoint is configuration, never a hardcoded host: the old Tailscale
address (100.99.95.105) is gone and the default is the local daemon.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache


def _float(name: str, default: float, *, low: float, high: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    return min(high, max(low, value))


def _int(name: str, default: int, *, low: int, high: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return min(high, max(low, value))


@dataclass(frozen=True, slots=True)
class AiSettings:
    base_url: str
    model: str
    temperature: float
    timeout_seconds: float
    ocr_enabled: bool
    max_text_chars: int


@lru_cache(maxsize=1)
def get_ai_settings() -> AiSettings:
    base_url = (os.getenv("OLLAMA_BASE_URL") or "http://127.0.0.1:11434").rstrip("/")
    return AiSettings(
        base_url=base_url,
        model=(os.getenv("OLLAMA_MODEL") or "qwen3.5:9b").strip(),
        temperature=_float("OLLAMA_TEMPERATURE", 0.2, low=0.0, high=2.0),
        timeout_seconds=_int("OLLAMA_TIMEOUT_MS", 60_000, low=1_000, high=600_000) / 1000,
        ocr_enabled=(os.getenv("CASE_OCR_ENABLED") or "true").strip().lower()
        in {"1", "true", "yes", "on"},
        max_text_chars=_int("CASE_MAX_EXTRACTED_CHARS", 40_000, low=1_000, high=200_000),
    )


__all__ = ["AiSettings", "get_ai_settings"]
