"""C5 — calibration harness for the evidence-based matching confidence.

The harness measures the real production functions: ``matcher.match_tokens``
for the keyword path here, and ``matcher.match_template`` in the live runner
(``confidence_live_evaluation.py``). It never re-implements the scorer and
never changes a threshold.

Bins cover the whole 0..1 range in steps of 0.2, because the evidence score can
fall anywhere in that range (unlike the old lexical score, which started at the
0.15 match threshold).
"""

from __future__ import annotations

from typing import Any

from src.ai_intent import matcher

from . import confidence_dataset as dataset

BINS = ((0.0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.8), (0.8, 1.0))


def _bin_index(confidence: float) -> int:
    for index, (low, high) in enumerate(BINS):
        if low <= confidence < high:
            return index
    return len(BINS) - 1  # confidence == 1.0 lands in the last bin


def is_correct(case: dict[str, Any], result: Any) -> bool:
    """Whether the matcher decision matches the frozen label."""
    predicted = result.template_id
    outcome = case["expected_outcome"]
    if outcome == "MATCH":
        return predicted == case["expected"]
    if outcome == "AMBIGUOUS":
        return predicted is None and result.reason_code == matcher.AMBIGUOUS_MATCH
    return predicted is None


def decision_record(case: dict[str, Any], result: Any) -> dict[str, Any] | None:
    """One record for a template selection; rejections are not scored for calibration."""
    if not result.matched:
        return None
    return {
        "id": case["id"],
        "language": case["language"],
        "expectedOutcome": case["expected_outcome"],
        "predicted": result.template_id,
        "correct": is_correct(case, result),
        "method": result.method,
        "confidence": float(result.confidence),
        "modelConfidence": (
            float(result.model_confidence)
            if result.model_confidence is not None
            else None
        ),
        "lexicalSimilarity": (
            float(result.similarity) if result.similarity is not None else None
        ),
        "matchedTerms": result.matched_terms,
        "scoreMargin": (
            float(result.score_margin) if result.score_margin is not None else None
        ),
    }


def calibration(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Reliability bins, ECE and Brier score for ``confidence`` vs ``correct``."""
    total = len(records)
    counts = [0] * len(BINS)
    hits = [0] * len(BINS)
    sums = [0.0] * len(BINS)
    brier_total = 0.0
    correct_total = 0
    for record in records:
        confidence = max(0.0, min(1.0, float(record["confidence"])))
        correct = bool(record["correct"])
        index = _bin_index(confidence)
        counts[index] += 1
        hits[index] += int(correct)
        sums[index] += confidence
        brier_total += (confidence - (1.0 if correct else 0.0)) ** 2
        correct_total += int(correct)

    bins: list[dict[str, Any]] = []
    ece = 0.0
    for index, (low, high) in enumerate(BINS):
        count = counts[index]
        if count == 0:
            bins.append(
                {
                    "low": low,
                    "high": high,
                    "count": 0,
                    "meanConfidence": None,
                    "accuracy": None,
                }
            )
            continue
        mean = sums[index] / count
        accuracy = hits[index] / count
        ece += count / total * abs(accuracy - mean)
        bins.append(
            {
                "low": low,
                "high": high,
                "count": count,
                "meanConfidence": round(mean, 3),
                "accuracy": round(accuracy, 3),
            }
        )
    return {
        "records": total,
        "correct": correct_total,
        "accuracy": round(correct_total / total, 3) if total else None,
        "ece": round(ece, 4) if total else None,
        "brier": round(brier_total / total, 4) if total else None,
        "bins": bins,
    }


def spread(records: list[dict[str, Any]]) -> dict[str, Any]:
    """How much the reported confidence varies (rounded to the 2 decimals shown)."""
    values = [round(float(r["confidence"]), 2) for r in records]
    if not values:
        return {"distinct": 0, "min": None, "max": None, "histogram": {}}
    histogram: dict[str, int] = {}
    for value in values:
        key = f"{value:.2f}"
        histogram[key] = histogram.get(key, 0) + 1
    return {
        "distinct": len(set(values)),
        "min": min(values),
        "max": max(values),
        "histogram": dict(sorted(histogram.items())),
    }


def tokens_records(
    cases: list[dict[str, Any]], templates: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Keyword-path records over the same labelled cases, for reference."""
    rows = dataset.TEMPLATES if templates is None else templates
    records: list[dict[str, Any]] = []
    for case in cases:
        result = matcher.match_tokens(case["request"], rows)
        record = decision_record(case, result)
        if record is not None:
            records.append(record)
    return records


def calibration_by_language(records: list[dict[str, Any]]) -> dict[str, Any]:
    languages = sorted({record["language"] for record in records})
    return {
        language: calibration([r for r in records if r["language"] == language])
        for language in languages
    }
