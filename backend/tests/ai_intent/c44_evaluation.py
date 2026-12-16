"""C4.4 — evaluation harness for the frozen three-split dataset.

Run from ``backend/``::

    ./.venv/Scripts/python.exe -m tests.ai_intent.c44_evaluation
    ./.venv/Scripts/python.exe -m tests.ai_intent.c44_evaluation --split holdout

Rules:

* tuning may read ``dev`` and ``validation`` only;
* ``holdout`` is reported once, after the thresholds and labels are frozen;
* the harness never calls a model, so the model path needs the separate live
  runner (``c44_live_evaluation.py``).

The harness measures the real production functions: ``matcher.match_tokens`` for
the deterministic path and ``matcher.match_template`` for the model path in the
live runner. It never re-implements the scorer.
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass, field
from typing import Any, Iterable

from src.ai_intent import matcher

from . import c44_dataset as dataset

LANGUAGES = ("ms", "en", "mixed")
OUTCOMES = ("MATCH", "NO_MATCH", "AMBIGUOUS", "CLARIFY")
# Lexical confidence starts at 0.15, so the first bin starts there.
CONFIDENCE_BINS = ((0.15, 0.30), (0.30, 0.50), (0.50, 0.70), (0.70, 0.90), (0.90, 1.01))


@dataclass
class Metrics:
    total: int = 0
    match_total: int = 0
    matched_correct: int = 0
    misrouted: int = 0
    rejected_match: int = 0
    negative_total: int = 0
    unsafe_fp: int = 0
    no_match_total: int = 0
    no_match_correct: int = 0
    ambiguous_total: int = 0
    ambiguous_correct: int = 0
    clarify_total: int = 0
    clarify_correct: int = 0
    selected: int = 0

    def add(self, case: dict[str, Any], predicted: str | None, reason: str | None) -> None:
        expected = case["expected"]
        outcome = case["expected_outcome"]
        self.total += 1
        if predicted is not None:
            self.selected += 1
        if outcome == "MATCH":
            self.match_total += 1
            if predicted == expected:
                self.matched_correct += 1
            elif predicted is None:
                self.rejected_match += 1
            else:
                self.misrouted += 1
            return

        self.negative_total += 1
        if predicted is not None:
            self.unsafe_fp += 1
        if outcome == "NO_MATCH":
            self.no_match_total += 1
            if predicted is None:
                self.no_match_correct += 1
        elif outcome == "AMBIGUOUS":
            self.ambiguous_total += 1
            if predicted is None and reason == matcher.AMBIGUOUS_MATCH:
                self.ambiguous_correct += 1
        elif outcome == "CLARIFY":
            self.clarify_total += 1
            if predicted is None:
                self.clarify_correct += 1

    @property
    def correct(self) -> int:
        return (
            self.matched_correct
            + self.no_match_correct
            + self.ambiguous_correct
            + self.clarify_correct
        )

    @property
    def accuracy(self) -> float:
        return self.correct / self.total if self.total else 0.0

    @property
    def precision(self) -> float:
        chosen = self.matched_correct + self.misrouted + self.unsafe_fp
        return self.matched_correct / chosen if chosen else 0.0

    @property
    def recall(self) -> float:
        return self.matched_correct / self.match_total if self.match_total else 0.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return 2 * p * r / (p + r) if p + r else 0.0

    @property
    def false_positive_rate(self) -> float:
        return self.unsafe_fp / self.negative_total if self.negative_total else 0.0

    @property
    def false_negative_rate(self) -> float:
        return self.rejected_match / self.match_total if self.match_total else 0.0

    @property
    def coverage(self) -> float:
        return self.selected / self.total if self.total else 0.0

    @property
    def no_match_rate(self) -> float:
        return self.no_match_correct / self.no_match_total if self.no_match_total else 0.0

    @property
    def ambiguity_rate(self) -> float:
        return self.ambiguous_correct / self.ambiguous_total if self.ambiguous_total else 0.0

    @property
    def clarification_rate(self) -> float:
        return self.clarify_correct / self.clarify_total if self.clarify_total else 0.0


@dataclass
class TemplateScore:
    template_id: str
    expected: int = 0
    correct: int = 0
    selected: int = 0
    wrong: int = 0

    @property
    def recall(self) -> float:
        return self.correct / self.expected if self.expected else 0.0

    @property
    def precision(self) -> float:
        return self.correct / self.selected if self.selected else 0.0


@dataclass
class Report:
    name: str
    overall: Metrics = field(default_factory=Metrics)
    by_language: dict[str, Metrics] = field(
        default_factory=lambda: {code: Metrics() for code in LANGUAGES}
    )
    per_template: dict[str, TemplateScore] = field(default_factory=dict)
    misroutes: list[tuple[str, str | None, str | None]] = field(default_factory=list)
    decisions: list[tuple[dict[str, Any], str | None, str | None, str]] = field(
        default_factory=list
    )


def predict(request: str, templates: Iterable[dict[str, Any]]) -> tuple[str | None, str | None]:
    result = matcher.match_tokens(request, list(templates))
    return result.template_id, result.reason_code


def evaluate(
    cases: list[dict[str, Any]],
    templates: list[dict[str, Any]],
    *,
    name: str = "split",
) -> Report:
    report = Report(name=name)
    for case in cases:
        predicted, reason = predict(case["request"], templates)
        report.overall.add(case, predicted, reason)
        report.by_language[case["language"]].add(case, predicted, reason)
        report.decisions.append((case, predicted, reason, "TOKENS"))
        expected = case["expected"]
        score = report.per_template.setdefault(
            expected or "(none)", TemplateScore(expected or "(none)")
        )
        if expected:
            score.expected += 1
        if predicted:
            selected = report.per_template.setdefault(predicted, TemplateScore(predicted))
            selected.selected += 1
            if expected and predicted == expected:
                score.correct += 1
            else:
                selected.wrong += 1
        if predicted != expected:
            report.misroutes.append((case["id"], predicted, expected))
    return report


def calibration_rows(
    decisions: list[tuple[dict[str, Any], str | None, str | None, str]],
    *,
    method: str | None = None,
) -> list[dict[str, Any]]:
    """Reliability bins over decisions that selected a template.

    ``score`` is the confidence the production code reported. For TOKENS it is
    the lexical F1; for LLM it is the model's own estimate. The two are never
    pooled in one calibration claim.
    """
    rows = [
        {"low": low, "high": high, "count": 0, "correct": 0, "confidence": 0.0}
        for low, high in CONFIDENCE_BINS
    ]
    for case, predicted, _reason, used in decisions:
        if predicted is None or (method is not None and used != method):
            continue
        # Re-run to read the reported confidence; the decision list does not
        # carry it, so callers may pass a prepared record instead.
        continue
    return rows


def calibration_from_records(
    records: list[dict[str, Any]],
    *,
    method: str | None = None,
) -> dict[str, Any]:
    """Calibration from prepared records.

    Each record needs: ``confidence`` (0..1), ``correct`` (bool), and optionally
    ``method``. Records come from this harness (TOKENS) or the live runner (LLM).
    """
    selected = [r for r in records if method is None or r.get("method") == method]
    bins = [
        {"low": low, "high": high, "count": 0, "correct": 0, "sum": 0.0}
        for low, high in CONFIDENCE_BINS
    ]
    brier = 0.0
    for record in selected:
        confidence = min(1.0, max(0.0, float(record["confidence"])))
        correct = bool(record["correct"])
        brier += (confidence - (1.0 if correct else 0.0)) ** 2
        for bucket in bins:
            if bucket["low"] <= confidence < bucket["high"]:
                bucket["count"] += 1
                bucket["correct"] += int(correct)
                bucket["sum"] += confidence
                break
    total = len(selected)
    ece = 0.0
    for bucket in bins:
        if bucket["count"]:
            accuracy = bucket["correct"] / bucket["count"]
            mean_confidence = bucket["sum"] / bucket["count"]
            ece += bucket["count"] / total * abs(accuracy - mean_confidence) if total else 0.0
    return {
        "n": total,
        "bins": [
            {
                "low": bucket["low"],
                "high": bucket["high"],
                "count": bucket["count"],
                "accuracy": (bucket["correct"] / bucket["count"]) if bucket["count"] else 0.0,
                "confidence": (bucket["sum"] / bucket["count"]) if bucket["count"] else 0.0,
            }
            for bucket in bins
        ],
        "ece": ece,
        "brier": (brier / total) if total else 0.0,
        "overconfident_fp": [
            r for r in selected
            if not r["correct"] and float(r["confidence"]) >= 0.50
        ],
        "underconfident_correct": [
            r for r in selected
            if r["correct"] and float(r["confidence"]) < 0.30
        ],
    }


def lexical_records(cases: list[dict[str, Any]], templates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for case in cases:
        result = matcher.match_tokens(case["request"], list(templates))
        if not result.matched:
            continue
        records.append(
            {
                "id": case["id"],
                "confidence": float(result.confidence),
                "correct": result.template_id == case["expected"],
                "method": "TOKENS",
            }
        )
    return records


def confusion(report: Report) -> dict[str, dict[str, int]]:
    """Expected outcome -> how the matcher decided."""
    matrix = {
        "MATCH": {"correct_template": 0, "wrong_template": 0, "rejected": 0},
        "NO_MATCH": {"selected_template": 0, "rejected": 0},
        "AMBIGUOUS": {"selected_template": 0, "rejected_as_ambiguous": 0, "rejected_other": 0},
        "CLARIFY": {"selected_template": 0, "rejected": 0},
    }
    for case, predicted, reason, _used in report.decisions:
        outcome = case["expected_outcome"]
        if outcome == "MATCH":
            if predicted == case["expected"]:
                matrix["MATCH"]["correct_template"] += 1
            elif predicted is None:
                matrix["MATCH"]["rejected"] += 1
            else:
                matrix["MATCH"]["wrong_template"] += 1
        elif outcome == "NO_MATCH":
            key = "rejected" if predicted is None else "selected_template"
            matrix["NO_MATCH"][key] += 1
        elif outcome == "AMBIGUOUS":
            if predicted is not None:
                matrix["AMBIGUOUS"]["selected_template"] += 1
            elif reason == matcher.AMBIGUOUS_MATCH:
                matrix["AMBIGUOUS"]["rejected_as_ambiguous"] += 1
            else:
                matrix["AMBIGUOUS"]["rejected_other"] += 1
        else:
            key = "rejected" if predicted is None else "selected_template"
            matrix["CLARIFY"][key] += 1
    return matrix


def _line(label: str, m: Metrics) -> str:
    return (
        f"| {label} | {m.total} | {m.accuracy:.3f} | {m.precision:.3f} | "
        f"{m.recall:.3f} | {m.f1:.3f} | {m.false_positive_rate:.3f} | "
        f"{m.false_negative_rate:.3f} | {m.coverage:.3f} | "
        f"{m.no_match_rate:.2f} | {m.ambiguity_rate:.2f} | {m.clarification_rate:.2f} |"
    )


HEADER = (
    "| Split | N | Accuracy | Precision | Recall | F1 | FP rate | FN rate | "
    "Coverage | No-match | Ambiguity | Clarify |"
)
RULE = "|---|---|---|---|---|---|---|---|---|---|---|---|"


def print_report(report: Report) -> None:
    print(f"## {report.name}\n")
    print(HEADER)
    print(RULE)
    print(_line("overall", report.overall))
    for code in LANGUAGES:
        print(_line(code, report.by_language[code]))
    print()

    print("### Confusion (expected outcome -> decision)\n")
    print("| Expected | correct template | wrong template | rejected (right reason) | rejected (other) |")
    print("|---|---|---|---|---|")
    matrix = confusion(report)
    print(
        f"| MATCH | {matrix['MATCH']['correct_template']} | "
        f"{matrix['MATCH']['wrong_template']} | — | {matrix['MATCH']['rejected']} |"
    )
    print(
        f"| NO_MATCH | — | {matrix['NO_MATCH']['selected_template']} | "
        f"{matrix['NO_MATCH']['rejected']} | — |"
    )
    print(
        f"| AMBIGUOUS | — | {matrix['AMBIGUOUS']['selected_template']} | "
        f"{matrix['AMBIGUOUS']['rejected_as_ambiguous']} | "
        f"{matrix['AMBIGUOUS']['rejected_other']} |"
    )
    print(
        f"| CLARIFY | — | {matrix['CLARIFY']['selected_template']} | "
        f"{matrix['CLARIFY']['rejected']} | — |"
    )
    print()

    print("### Per-template\n")
    print("| Template | Expected | Correct | Selected | Wrong | Precision | Recall |")
    print("|---|---|---|---|---|---|---|")
    for template_id, score in sorted(report.per_template.items()):
        if template_id == "(none)":
            continue
        print(
            f"| {template_id} | {score.expected} | {score.correct} | "
            f"{score.selected} | {score.wrong} | {score.precision:.2f} | {score.recall:.2f} |"
        )
    print()

    if report.misroutes:
        print("### Misroutes\n")
        for case_id, predicted, expected in report.misroutes:
            print(f"- {case_id}: predicted {predicted}, expected {expected}")
        print()


def threshold_sweep(cases: list[dict[str, Any]], templates: list[dict[str, Any]]) -> None:
    print("## Threshold sweep (validation only)\n")
    print("| Threshold | Accuracy | Precision | Recall | F1 | FP rate | FN rate |")
    print("|---|---|---|---|---|---|---|")
    original = matcher.MATCH_THRESHOLD
    try:
        for threshold in (0.10, 0.12, 0.15, 0.18, 0.20, 0.25):
            matcher.MATCH_THRESHOLD = threshold
            metrics = evaluate(cases, templates).overall
            print(
                f"| {threshold:.2f} | {metrics.accuracy:.3f} | {metrics.precision:.3f} | "
                f"{metrics.recall:.3f} | {metrics.f1:.3f} | "
                f"{metrics.false_positive_rate:.3f} | {metrics.false_negative_rate:.3f} |"
            )
    finally:
        matcher.MATCH_THRESHOLD = original
    print()


def print_calibration(records: list[dict[str, Any]], label: str) -> None:
    result = calibration_from_records(records)
    print(f"## Calibration — {label} ({result['n']} selected decisions)\n")
    print("| Confidence bin | Decisions | Mean confidence | Accuracy | Gap |")
    print("|---|---|---|---|---|")
    for bucket in result["bins"]:
        gap = abs(bucket["accuracy"] - bucket["confidence"]) if bucket["count"] else 0.0
        print(
            f"| [{bucket['low']:.2f}, {min(bucket['high'], 1.0):.2f}) | "
            f"{bucket['count']} | {bucket['confidence']:.3f} | "
            f"{bucket['accuracy']:.3f} | {gap:.3f} |"
        )
    print()
    print(f"- ECE: **{result['ece']:.3f}**")
    print(f"- Brier: **{result['brier']:.3f}**")
    print(f"- Overconfident false positives (confidence >= 0.50): {len(result['overconfident_fp'])}")
    print(f"- Underconfident correct matches (confidence < 0.30): {len(result['underconfident_correct'])}")
    print()


def main() -> None:
    templates = dataset.TEMPLATES
    split = "all"
    if "--split" in sys.argv:
        split = sys.argv[sys.argv.index("--split") + 1]

    print("# C4.4 deterministic evaluation\n")
    print(f"- dataset: `{dataset.DATASET_VERSION}` (authored {dataset.AUTHORED_ON})")
    print(f"- templates: {len(templates)}")
    print(f"- cases: {len(dataset.ALL_CASES)}\n")

    if split in ("all", "dev"):
        report = evaluate(dataset.DEV_CASES, templates, name="dev (43 match / 11 no-match / 4 ambiguous / 4 clarify)")
        print_report(report)
    if split in ("all", "validation"):
        report = evaluate(dataset.VALIDATION_CASES, templates, name="validation")
        print_report(report)
        threshold_sweep(dataset.VALIDATION_CASES, templates)
        print_calibration(
            lexical_records(dataset.DEV_CASES + dataset.VALIDATION_CASES, templates),
            "lexical score, dev + validation",
        )
    if split in ("all", "holdout"):
        report = evaluate(dataset.HOLDOUT_CASES, templates, name="holdout (reported once)")
        print_report(report)
        print_calibration(lexical_records(dataset.HOLDOUT_CASES, templates), "lexical score, holdout")


if __name__ == "__main__":
    main()
