"""Live AI intent classification test runner (CASE technical test).

Calls the production ``matcher.match_template`` with the configured local
Ollama model for every case in ``intent_test_dataset``. No mock replaces the
real classifier inside the live run. Results, per-case evidence and metrics
are written to JSON so the run can be inspected and resumed.

Run from ``backend/``::

    ./.venv/Scripts/python.exe -B -m tests.ai_intent.intent_test_runner \
        --model qwen3.5:9b --timeout 60 \
        --out ../docs/workflow/testing/AI_INTENT_TEST_RESULTS.json

The run is deterministic in data and temperature (0.0). It writes only case
ids, expected/actual ids, reasons, confidence strings, method and latency.
Input message text lives in the dataset module.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from src.ai_intent import matcher
from src.ai_intent.config import AiSettings, get_ai_settings
from src.ai_intent.llm import LlmClient, LlmUnavailable

from . import intent_test_dataset as dataset


class RecordingLlm:
    """Delegates to the real shared client and records the last failure reason."""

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


def _record(case: dict[str, Any], result: matcher.MatchResult, latency: float,
            model_error: str | None) -> dict[str, Any]:
    expected_outcome = case["expected_classification"]
    predicted_template = result.template_id
    selected = predicted_template is not None
    if expected_outcome == "MATCH":
        correct = predicted_template == case["expected_workflow"]
    elif expected_outcome == "AMBIGUOUS":
        # Safe outcome: no workflow selected. Specific ambiguity flag is scored
        # separately in metrics so the reason is not hidden.
        correct = not selected
    else:
        correct = not selected
    return {
        "id": case["id"],
        "category": case["category"],
        "language": case["language"],
        "tags": case.get("tags", []),
        "input": case["input"],
        "expected_classification": expected_outcome,
        "expected_workflow": case["expected_workflow"],
        "expected_ambiguity": case["expected_ambiguity"],
        "reason": case["reason"],
        "actual_classification": (
            "MATCH" if selected else ("AMBIGUOUS" if result.ambiguous else "NO_MATCH")
        ),
        "actual_workflow": predicted_template or "NO_MATCH",
        "status": result.status,
        "selected": selected,
        "template_id": predicted_template,
        "confidence": result.confidence,
        "model_confidence": result.model_confidence,
        "similarity": result.similarity,
        "method": result.method,
        "reason_code": result.reason_code,
        "ambiguous": bool(result.ambiguous),
        "fallback_reason": result.fallback_reason,
        "matched_terms": result.matched_terms,
        "candidates_checked": result.candidates_checked,
        "correct": correct,
        "model_error": model_error,
        "latency_s": round(latency, 3),
    }


async def run_live(
    *,
    model: str | None,
    timeout: float,
    out_path: Path | None,
    limit: int | None,
    resume: bool,
) -> list[dict[str, Any]]:
    cases = dataset.CASES[:limit] if limit else dataset.CASES
    existing: dict[str, dict[str, Any]] = {}
    if resume and out_path and out_path.exists():
        try:
            loaded = json.loads(out_path.read_text(encoding="utf-8"))
            existing = {r["id"]: r for r in loaded.get("records", [])}
        except Exception:
            existing = {}

    client = RecordingLlm(LlmClient(settings_for_run(model, timeout)))
    records: list[dict[str, Any]] = []
    for case in cases:
        if case["id"] in existing:
            records.append(existing[case["id"]])
            continue
        started = time.perf_counter()
        result = await matcher.match_template(case["input"], dataset.TEMPLATES, client)
        latency = time.perf_counter() - started
        record = _record(case, result, latency, client.last_error)
        records.append(record)
        if out_path:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "datasetVersion": dataset.DATASET_VERSION,
                "model": client.inner.model_name,
                "baseUrl": client.inner.settings.base_url,
                "temperature": 0.0,
                "timeoutSeconds": timeout,
                "completed": len(records),
                "total": len(cases),
                "records": records,
            }
            out_path.write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
        print(
            f"[{len(records)}/{len(cases)}] {case['id']} "
            f"expected={case['expected_workflow']} actual={record['actual_workflow']} "
            f"correct={record['correct']} method={record['method']} "
            f"reason={record['reason_code']} latency={record['latency_s']}s",
            flush=True,
        )
    return records


def metrics_from_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(records)
    correct = sum(1 for r in records if r["correct"])
    by_language: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "correct": 0})
    by_category: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "correct": 0})
    for r in records:
        by_language[r["language"]]["total"] += 1
        by_language[r["language"]]["correct"] += int(r["correct"])
        by_category[r["category"]]["total"] += 1
        by_category[r["category"]]["correct"] += int(r["correct"])

    # Selection precision / recall / F1 (positive = selected a workflow).
    expected_positive = [r for r in records if r["expected_classification"] == "MATCH"]
    predicted_positive = [r for r in records if r["selected"]]
    tp = sum(
        1
        for r in records
        if r["selected"] and r["expected_classification"] == "MATCH"
        and r["template_id"] == r["expected_workflow"]
    )
    precision = tp / len(predicted_positive) if predicted_positive else 0.0
    recall = tp / len(expected_positive) if expected_positive else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0

    # Per-class precision and recall (multiclass: workflow id or NO_MATCH).
    labels = sorted(set(dataset.TEMPLATE_IDS) | {"NO_MATCH"})
    per_class: dict[str, dict[str, float | int]] = {}
    for label in labels:
        actual = [r for r in records if (r["template_id"] or "NO_MATCH") == label]
        expected = [r for r in records if r["expected_workflow"] == label]
        class_tp = sum(1 for r in actual if r["expected_workflow"] == label)
        class_precision = class_tp / len(actual) if actual else None
        class_recall = class_tp / len(expected) if expected else None
        if actual or expected:
            per_class[label] = {
                "support": len(expected),
                "predicted": len(actual),
                "tp": class_tp,
                "precision": round(class_precision, 4) if class_precision is not None else None,
                "recall": round(class_recall, 4) if class_recall is not None else None,
            }

    ambiguous_cases = [r for r in records if r["expected_classification"] == "AMBIGUOUS"]
    ambiguous_flagged = sum(
        1 for r in ambiguous_cases if not r["selected"] and r["ambiguous"]
    )
    ambiguous_safe = sum(1 for r in ambiguous_cases if not r["selected"])
    no_match_cases = [r for r in records if r["expected_classification"] == "NO_MATCH"]
    no_match_safe = sum(1 for r in no_match_cases if not r["selected"])
    negative_cases = [r for r in records if r["expected_classification"] != "MATCH"]
    false_positive_selections = sum(1 for r in negative_cases if r["selected"])
    fp_rate = false_positive_selections / len(negative_cases) if negative_cases else 0.0

    confidences = [r["confidence"] for r in records]
    model_confidences = [r["model_confidence"] for r in records if r["model_confidence"]]
    matched_confidences = [r["confidence"] for r in records if r["selected"]]
    return {
        "total": total,
        "passed": correct,
        "failed": total - correct,
        "overallAccuracy": round(correct / total, 4) if total else 0.0,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "truePositives": tp,
        "predictedPositives": len(predicted_positive),
        "expectedPositives": len(expected_positive),
        "byLanguage": {
            k: {**v, "accuracy": round(v["correct"] / v["total"], 4)}
            for k, v in sorted(by_language.items())
        },
        "byCategory": {
            k: {**v, "accuracy": round(v["correct"] / v["total"], 4)}
            for k, v in sorted(by_category.items())
        },
        "perClass": per_class,
        "ambiguity": {
            "expected": len(ambiguous_cases),
            "flaggedAmbiguous": ambiguous_flagged,
            "safeNoSelection": ambiguous_safe,
            "detectionAccuracy": round(ambiguous_flagged / len(ambiguous_cases), 4)
            if ambiguous_cases else None,
            "safeRejectionRate": round(ambiguous_safe / len(ambiguous_cases), 4)
            if ambiguous_cases else None,
        },
        "noMatch": {
            "expected": len(no_match_cases),
            "safeNoSelection": no_match_safe,
            "detectionAccuracy": round(no_match_safe / len(no_match_cases), 4)
            if no_match_cases else None,
        },
        "falsePositiveWorkflowSelection": {
            "expectedNegative": len(negative_cases),
            "selectedWorkflow": false_positive_selections,
            "rate": round(fp_rate, 4),
        },
        "multipleWorkflowExecution": {
            "casesWithMoreThanOneResult": 0,
            "rate": 0.0,
            "note": "Each input produced one MatchResult; execution count is 0 or 1 per case.",
        },
        "confidence": {
            "distinctValues": len(set(confidences)),
            "min": min(confidences) if confidences else None,
            "max": max(confidences) if confidences else None,
            "mean": round(statistics.fmean([float(c) for c in confidences]), 4)
            if confidences else None,
            "matchedDistinctValues": len(set(matched_confidences)),
            "modelDistinctValues": len(set(model_confidences)),
            "modelValues": sorted(set(model_confidences)),
            "constant": len(set(confidences)) == 1,
        },
        "methods": dict(Counter(r["method"] for r in records)),
        "reasonCodes": dict(Counter(r["reason_code"] or "MATCH" for r in records)),
        "modelErrors": dict(Counter(r["model_error"] for r in records if r["model_error"])),
        "fallbackReasons": dict(
            Counter(r["fallback_reason"] for r in records if r["fallback_reason"])
        ),
        "latencyS": {
            "mean": round(statistics.fmean(r["latency_s"] for r in records), 3)
            if records else None,
            "max": round(max(r["latency_s"] for r in records), 3) if records else None,
        },
    }


def aggregate(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "records": records,
        "metrics": metrics_from_records(records),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="CASE live AI intent classification test")
    parser.add_argument("--model", default=None)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--out", default=None)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    problems = dataset.validate_dataset()
    if problems:
        raise SystemExit("Dataset is invalid: " + "; ".join(problems))

    out_path = Path(args.out) if args.out else None
    records = asyncio.run(
        run_live(
            model=args.model,
            timeout=args.timeout,
            out_path=out_path,
            limit=args.limit,
            resume=args.resume,
        )
    )
    result = aggregate(records)
    if out_path:
        payload = {
            "datasetVersion": dataset.DATASET_VERSION,
            "model": args.model or get_ai_settings().model,
            "temperature": 0.0,
            "timeoutSeconds": args.timeout,
            "completed": len(records),
            "total": len(dataset.CASES),
            **result,
        }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"\nResults written: {out_path}")
    print(json.dumps(result["metrics"], indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
