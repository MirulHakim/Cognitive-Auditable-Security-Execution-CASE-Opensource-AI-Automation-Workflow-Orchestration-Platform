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


# Ollama generation limits. `num_ctx` is the whole window (prompt and answer);
# `num_predict` caps the answer. 8192 keeps the matching prompt, the reserved
# answer and the KV cache within a small-GPU budget for a 9B model; a bigger
# window is available through OLLAMA_NUM_CTX when the hardware allows it.
DEFAULT_NUM_CTX = 8192
DEFAULT_NUM_PREDICT = 1024
MIN_NUM_CTX = 512
MAX_NUM_CTX_LIMIT = 131_072
MIN_NUM_PREDICT = 64
MAX_NUM_PREDICT_LIMIT = 32_768
# Tokens kept free for the chat template and the conservative estimate error.
CONTEXT_SAFETY_TOKENS = 256

# Shared model-call queue limits. One local model slot is used at a time; a
# bounded queue stops request wait from growing without limit or counting
# against each call's own timeout.
DEFAULT_MAX_CONCURRENT_CALLS = 1
DEFAULT_MAX_QUEUED_CALLS = 8
DEFAULT_QUEUE_TIMEOUT_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class AiSettings:
    base_url: str
    model: str
    temperature: float
    timeout_seconds: float
    ocr_enabled: bool
    max_text_chars: int
    # OCR image settings. They have defaults so an existing AiSettings(...)
    # construction keeps working; the shared client reads the environment.
    ocr_lang: str = "eng+msa"
    ocr_max_pixels: int = 40_000_000
    ocr_min_width: int = 0
    tesseract_cmd: str = ""
    # A scan that Tesseract cannot finish inside this bound is stopped and
    # reported, so one large image cannot hold a worker forever.
    ocr_timeout_seconds: float = 60.0
    # Empty keeps the system tessdata folder; a value selects the folder that
    # holds the downloaded language packs (see scripts/fetch_ocr_languages.py).
    tessdata_dir: str = ""
    # PDF OCR: an image-only page is rendered at this DPI and goes through the
    # image OCR path. The page cap applies to every PDF and keeps one file from
    # holding a worker for minutes; a larger PDF is refused, not cut.
    ocr_pdf_dpi: int = 200
    ocr_pdf_max_pages: int = 10
    # Sent as Ollama's `options.num_ctx` and `options.num_predict` on every
    # call. They have defaults so an existing AiSettings(...) keeps working.
    num_ctx: int = DEFAULT_NUM_CTX
    num_predict: int = DEFAULT_NUM_PREDICT
    # Generate with AI: a cold model must load before it can answer, so one
    # draft call (or its one repair call) gets a longer bound than a match.
    draft_timeout_seconds: float = 120.0
    # The shared model queue is separate from each call's timeout. Waiters are
    # bounded in number and time, so a busy service fails cleanly instead of
    # holding every request open for an unbounded period.
    max_concurrent_calls: int = DEFAULT_MAX_CONCURRENT_CALLS
    max_queued_calls: int = DEFAULT_MAX_QUEUED_CALLS
    queue_timeout_seconds: float = DEFAULT_QUEUE_TIMEOUT_SECONDS

    @property
    def prompt_token_budget(self) -> int:
        """Tokens a prompt may use, after the answer and the safety margin."""
        return max(0, self.num_ctx - self.num_predict - CONTEXT_SAFETY_TOKENS)


@lru_cache(maxsize=1)
def get_ai_settings() -> AiSettings:
    base_url = (os.getenv("OLLAMA_BASE_URL") or "http://127.0.0.1:11434").rstrip("/")
    num_ctx = _int(
        "OLLAMA_NUM_CTX", DEFAULT_NUM_CTX, low=MIN_NUM_CTX, high=MAX_NUM_CTX_LIMIT
    )
    num_predict = _int(
        "OLLAMA_NUM_PREDICT",
        DEFAULT_NUM_PREDICT,
        low=MIN_NUM_PREDICT,
        high=MAX_NUM_PREDICT_LIMIT,
    )
    # The answer may never take the room the prompt needs. The smallest window
    # (512) still leaves 256 here, above MIN_NUM_PREDICT.
    num_predict = min(num_predict, num_ctx - CONTEXT_SAFETY_TOKENS)
    return AiSettings(
        base_url=base_url,
        model=(os.getenv("OLLAMA_MODEL") or "qwen3.5:9b").strip(),
        temperature=_float("OLLAMA_TEMPERATURE", 0.2, low=0.0, high=2.0),
        timeout_seconds=_int("OLLAMA_TIMEOUT_MS", 60_000, low=1_000, high=600_000) / 1000,
        ocr_enabled=(os.getenv("CASE_OCR_ENABLED") or "true").strip().lower()
        in {"1", "true", "yes", "on"},
        max_text_chars=_int("CASE_MAX_EXTRACTED_CHARS", 40_000, low=1_000, high=200_000),
        # `msa` is Malay. Every requested pack must be installed; if any is
        # missing, OCR returns 503 instead of reading a partial language set.
        ocr_lang=(os.getenv("CASE_OCR_LANG") or "eng+msa").strip() or "eng+msa",
        # 40 MP is a large phone photo; anything bigger is refused before OCR.
        ocr_max_pixels=_int("CASE_OCR_MAX_PIXELS", 40_000_000, low=1_000, high=200_000_000),
        # 0 disables upscaling; a positive width is capped at 3x by the reader.
        ocr_min_width=_int("CASE_OCR_MIN_WIDTH", 0, low=0, high=20_000),
        tesseract_cmd=(os.getenv("CASE_TESSERACT_CMD") or "").strip(),
        ocr_timeout_seconds=_float("CASE_OCR_TIMEOUT_SECONDS", 60.0, low=5.0, high=600.0),
        tessdata_dir=(os.getenv("CASE_TESSDATA_DIR") or "").strip(),
        # 200 DPI keeps an A4 page near 4 MP, inside the default pixel guard.
        ocr_pdf_dpi=_int("CASE_OCR_PDF_DPI", 200, low=72, high=400),
        ocr_pdf_max_pages=_int("CASE_OCR_PDF_MAX_PAGES", 10, low=1, high=100),
        num_ctx=num_ctx,
        num_predict=num_predict,
        # Measured on qwen3.5:9b: a cold 7-step draft took 30.8 s, a warm one
        # about 20 s. 120 s covers a cold start with headroom; one draft or
        # repair call uses this bound instead of the 60 s matching timeout.
        # The 140 s cap keeps two calls plus validation inside the dashboard's
        # 300 s request budget.
        draft_timeout_seconds=_int(
            "OLLAMA_DRAFT_TIMEOUT_MS", 120_000, low=5_000, high=140_000
        )
        / 1000,
        max_concurrent_calls=_int(
            "OLLAMA_MAX_CONCURRENT", DEFAULT_MAX_CONCURRENT_CALLS, low=1, high=8
        ),
        max_queued_calls=_int(
            "OLLAMA_MAX_QUEUE", DEFAULT_MAX_QUEUED_CALLS, low=0, high=100
        ),
        queue_timeout_seconds=_int(
            "OLLAMA_QUEUE_TIMEOUT_MS",
            int(DEFAULT_QUEUE_TIMEOUT_SECONDS * 1000),
            low=1_000,
            high=300_000,
        )
        / 1000,
    )


__all__ = ["AiSettings", "get_ai_settings"]
