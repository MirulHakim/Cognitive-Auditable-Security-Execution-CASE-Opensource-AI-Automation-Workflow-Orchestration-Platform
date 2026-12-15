"""C5 — opt-in live Ollama run for confidence calibration.

This is not a pytest test. Run it from ``backend/`` when a model is available::

    ./.venv/Scripts/python.exe -B -m tests.ai_intent.confidence_live_evaluation

It calls the real production ``match_template`` for every case in the frozen
labelled set. No request text, prompt or model answer is written to disk; the
printed summary holds counts and scores only. A failure is reported as a
failure and is never converted into a match.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from typing import Any

from src.ai_intent import matcher
from src.ai_intent.config import AiSettings, get_ai_settings
from src.ai_intent.llm import LlmClient, LlmUnavailable

from . import confidence_dataset as dataset
from .confidence_evaluation import (
    calibration,
    calibration_by_language,
    decision_record,
    is_correct,
    spread,
    tokens_records,
)


class _RecordingLlm:
    """Delegates to the shared client and remembers the last failure reason."""

    def __init__(self, inner: LlmClient) -> None:
        self.inner = inner
        self.last_error: str | None = None

    async def generate_json(self, *args: Any, **kwargs: Any) -> Any:
        self.last_error = None
        try:
            return await self.inner.generate_json(*args, **kwargs)
        except LlmUnavailable as exc:
            self.last_error = exc.reason_code
            raise


def _settings_for_run(model: str | None, timeout: float) -> AiSettings:
    base = get_ai_settings()
    return AiSettings(
        base_url=base.base_url,
        model=model or base.model,
        temperature=0.0,
        timeout_seconds=timeout,
        ocr_enabled=False,
        max_text_chars=base.max_text_chars,
    )


async def run(
    *,
    model: str | None = None,
    timeout: float = 60.0,
    limit: int | None = None,
) -> dict[str, Any]:
    cases = dataset.CASES[:limit] if limit else dataset.CASES
    client = _RecordingLlm(LlmClient(_settings_for_run(model, timeout)))

    records: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    latencies: list[float] = []

    for case in cases:
        started = time.perf_counter()
        result = await matcher.match_template(case["request"], dataset.TEMPLATES, client)
        latencies.append(time.perf_counter() - started)
        correct = is_correct(case, result)
        decisions.append(
            {
                "id": case["id"],
                "outcome": case["expected_outcome"],
                "correct": correct,
                "selected": result.template_id is not None,
                "method": result.method,
                "reason": result.reason_code,
                "modelError": client.last_error,
            }
        )
        record = decision_record(case, result)
        if record is not None:
            records.append(record)

    llm_records = [r for r in records if r["method"] == matcher.LLM_METHOD]
    token_records = [r for r in records if r["method"] == matcher.TOKEN_METHOD]
    outcomes: dict[str, dict[str, int]] = {}
    for decision in decisions:
        bucket = outcomes.setdefault(
            decision["outcome"], {"total": 0, "correct": 0, "selected": 0}
        )
        bucket["total"] += 1
        bucket["correct"] += int(decision["correct"])
        bucket["selected"] += int(decision["selected"])

    keyword_records = tokens_records(cases)
    return {
        "datasetVersion": dataset.DATASET_VERSION,
        "model": client.inner.model_name,
        "timeoutS": timeout,
        "cases": len(cases),
        "correct": sum(1 for d in decisions if d["correct"]),
        "accuracy": (
            round(sum(1 for d in decisions if d["correct"]) / len(decisions), 3)
            if decisions
            else None
        ),
        "outcomes": outcomes,
        "llmDecisions": sum(1 for d in decisions if d["method"] == matcher.LLM_METHOD),
        "tokenFallbacks": sum(
            1 for d in decisions if d["method"] == matcher.TOKEN_METHOD
        ),
        "modelErrors": {
            code: sum(1 for d in decisions if d["modelError"] == code)
            for code in sorted(
                {d["modelError"] for d in decisions if d["modelError"]}
            )
        },
        "misroutes": [
            {"id": d["id"], "outcome": d["outcome"], "reason": d["reason"]}
            for d in decisions
            if not d["correct"]
        ],
        "latencyS": {
            "mean": round(statistics.fmean(latencies), 3) if latencies else None,
            "max": round(max(latencies), 3) if latencies else None,
        },
        "modelConfidenceValues": sorted(
            {r["modelConfidence"] for r in llm_records if r["modelConfidence"] is not None}
        ),
        "evidence": {
            "calibration": calibration(llm_records),
            "spread": spread(llm_records),
            "byLanguage": calibration_by_language(llm_records),
        },
        "keywordReference": {
            "calibration": calibration(keyword_records),
            "spread": spread(keyword_records),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="C5 live confidence evaluation")
    parser.add_argument("--model", default=None)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    summary = asyncio.run(
        run(model=args.model, timeout=args.timeout, limit=args.limit)
    )
    text = json.dumps(summary, indent=2, sort_keys=False)
    print(text)
    if args.out:
        from pathlib import Path

        Path(args.out).write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
