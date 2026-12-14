"""C4.4 — opt-in live Ollama evaluation for the matching path.

This is not a pytest test. It calls the real model, so it runs only when asked:

    cd backend
    ./.venv/Scripts/python.exe -B -m tests.ai_intent.c44_live_evaluation --split validation
    ./.venv/Scripts/python.exe -B -m tests.ai_intent.c44_live_evaluation --split holdout --out .c44/live_holdout.json

Rules:

* explicit ``AiSettings`` are used, so a workspace row cannot silently change the
  model during the run;
* every case is a real ``match_template`` call, through the production client;
* no request text, prompt or model answer is written to disk or to the summary;
* the holdout split is run once, after the thresholds are frozen;
* a failure is reported as a failure, never converted into a match.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from pathlib import Path
from typing import Any

from src.ai_intent import matcher
from src.ai_intent.config import AiSettings, get_ai_settings
from src.ai_intent.llm import LlmClient, LlmUnavailable

from . import c44_dataset as dataset
from . import c44_holdout_v2 as holdout_v2
from .c44_evaluation import Report, calibration_from_records, print_report

# The first holdout is kept for the historical record. A post-fix claim needs
# the fresh v2 set, which was frozen after the near-duplicate guard was written.
SPLITS = {**dataset.SPLITS, "holdout_v2": holdout_v2.HOLDOUT_CASES}


class RecordingLlm:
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


def settings_for_run(model: str | None, timeout: float) -> AiSettings:
    base = get_ai_settings()
    return AiSettings(
        base_url=base.base_url,
        model=model or base.model,
        temperature=0.0,
        timeout_seconds=timeout,
        ocr_enabled=False,
        max_text_chars=base.max_text_chars,
    )


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


async def run(
    split: str,
    *,
    limit: int | None,
    model: str | None,
    timeout: float,
) -> tuple[list[dict[str, Any]], Report, dict[str, Any]]:
    cases = SPLITS[split]
    if limit:
        cases = cases[:limit]
    client = RecordingLlm(LlmClient(settings_for_run(model, timeout)))
    records: list[dict[str, Any]] = []
    report = Report(name=f"live {split}")

    for case in cases:
        started = time.perf_counter()
        result = await matcher.match_template(case["request"], dataset.TEMPLATES, client)
        latency = time.perf_counter() - started
        predicted = result.template_id
        method = result.method
        record = {
            "id": case["id"],
            "language": case["language"],
            "expected": case["expected"],
            "expected_outcome": case["expected_outcome"],
            "predicted": predicted,
            "confidence": float(result.confidence),
            "method": method,
            "reason": result.reason_code,
            "latency_s": round(latency, 3),
            "model_error": client.last_error,
            "correct": predicted == case["expected"]
            if case["expected_outcome"] == "MATCH"
            else predicted is None,
        }
        records.append(record)
        report.overall.add(case, predicted, result.reason_code)
        report.by_language[case["language"]].add(case, predicted, result.reason_code)
        report.decisions.append((case, predicted, result.reason_code, method))
        if predicted != case["expected"]:
            report.misroutes.append((case["id"], predicted, case["expected"]))

    latencies = [r["latency_s"] for r in records]
    model_records = [
        {"confidence": r["confidence"], "correct": r["correct"], "method": r["method"]}
        for r in records
        if r["predicted"] is not None and r["method"] == matcher.LLM_METHOD
    ]
    summary = {
        "model": client.inner.model_name,
        "base_url": client.inner.settings.base_url,
        "timeout_s": client.inner.settings.timeout_seconds,
        "cases": len(records),
        "llm_decisions": sum(1 for r in records if r["method"] == matcher.LLM_METHOD),
        "token_fallbacks": sum(1 for r in records if r["method"] == matcher.TOKEN_METHOD),
        "model_errors": {
            code: sum(1 for r in records if r["model_error"] == code)
            for code in {r["model_error"] for r in records if r["model_error"]}
        },
        "latency_s": {
            "mean": round(statistics.fmean(latencies), 3) if latencies else 0.0,
            "p50": round(percentile(latencies, 0.50), 3),
            "p90": round(percentile(latencies, 0.90), 3),
            "p95": round(percentile(latencies, 0.95), 3),
            "max": round(max(latencies), 3) if latencies else 0.0,
        },
        "calibration_llm": calibration_from_records(model_records, method=matcher.LLM_METHOD),
    }
    return records, report, summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--split",
        choices=("dev", "validation", "holdout", "holdout_v2"),
        default="validation",
    )
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--model", default="")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    records, report, summary = asyncio.run(
        run(
            args.split,
            limit=args.limit or None,
            model=args.model or None,
            timeout=args.timeout,
        )
    )

    print("# C4.4 live Ollama evaluation\n")
    dataset_version = (
        holdout_v2.HOLDOUT_V2_VERSION if args.split == "holdout_v2" else dataset.DATASET_VERSION
    )
    print(f"- dataset: `{dataset_version}`")
    print(f"- split: `{args.split}`")
    print(f"- model: `{summary['model']}`")
    print(f"- base URL: {summary['base_url']}")
    print(f"- timeout: {summary['timeout_s']:.0f} s")
    print(f"- cases: {summary['cases']}")
    print(f"- LLM decisions: {summary['llm_decisions']}")
    print(f"- token fallbacks: {summary['token_fallbacks']}")
    print(f"- model errors: {summary['model_errors'] or 'none'}")
    print(
        "- latency: mean {mean}s, p50 {p50}s, p90 {p90}s, p95 {p95}s, max {max}s\n".format(
            **summary["latency_s"]
        )
    )
    print_report(report)

    calibration = summary["calibration_llm"]
    print("## LLM confidence calibration\n")
    print("| Confidence bin | Decisions | Mean confidence | Accuracy | Gap |")
    print("|---|---|---|---|---|")
    for bucket in calibration["bins"]:
        gap = abs(bucket["accuracy"] - bucket["confidence"]) if bucket["count"] else 0.0
        print(
            f"| [{bucket['low']:.2f}, {min(bucket['high'], 1.0):.2f}) | "
            f"{bucket['count']} | {bucket['confidence']:.3f} | "
            f"{bucket['accuracy']:.3f} | {gap:.3f} |"
        )
    print()
    print(f"- ECE: {calibration['ece']:.3f}")
    print(f"- Brier: {calibration['brier']:.3f}")
    print(f"- overconfident false positives: {len(calibration['overconfident_fp'])}")
    print(f"- underconfident correct: {len(calibration['underconfident_correct'])}")

    if args.out:
        path = Path(args.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"summary": summary, "records": records},
                indent=1,
            ),
            encoding="utf-8",
        )
        print(f"\n- records written: {path}")


if __name__ == "__main__":
    main()
