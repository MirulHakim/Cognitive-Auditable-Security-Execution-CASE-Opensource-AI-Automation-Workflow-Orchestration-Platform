"""C4.3 — deterministic evaluation harness for matching and grounding.

Run from ``backend/``::

    ./.venv/Scripts/python.exe -m tests.ai_intent.c43_evaluation

The harness measures the real production code paths:

* ``include_purpose=True`` - C4.2 purpose-plus-step ranking;
* ``include_purpose=False`` - the same scorer with the purpose removed, which is
  the C4.1 step-only baseline.

It never calls a model. Confidence calibration is measured on the lexical
category only, because a live model is not part of a deterministic run.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from src.ai_intent import matcher
from src.ai_intent.drafter import grounded_purpose

from . import c43_dataset as dataset

LANGUAGES = ("ms", "en", "mixed")


@dataclass
class Metrics:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0
    # A template chosen when the correct answer is "no template". A wrong
    # template for a real case is a misroute, counted by precision/recall.
    unsafe_fp: int = 0
    ambiguous_total: int = 0
    ambiguous_correct: int = 0
    nomatch_total: int = 0
    nomatch_correct: int = 0
    total: int = 0

    def add(self, case: dict[str, Any], predicted: str | None, reason: str | None) -> None:
        self.total += 1
        expected = case["expected"]
        # A wrong template is a false positive for the template that was named,
        # and a false negative for the one that was expected.
        if predicted is not None and predicted == expected:
            self.tp += 1
        elif predicted is None and expected is None:
            self.tn += 1
        elif predicted is not None and expected is None:
            self.fp += 1
            self.unsafe_fp += 1
        elif predicted is not None and expected is not None:
            self.fp += 1
            self.fn += 1
        else:
            self.fn += 1

        if case["expected_outcome"] == "AMBIGUOUS":
            self.ambiguous_total += 1
            if predicted is None and reason == matcher.AMBIGUOUS_MATCH:
                self.ambiguous_correct += 1
        if case["expected_outcome"] == "NO_MATCH":
            self.nomatch_total += 1
            if predicted is None and reason != matcher.AMBIGUOUS_MATCH:
                self.nomatch_correct += 1

    @property
    def precision(self) -> float:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else 0.0

    @property
    def recall(self) -> float:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else 0.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return 2 * p * r / (p + r) if p + r else 0.0

    @property
    def false_positive_rate(self) -> float:
        return (
            self.unsafe_fp / (self.unsafe_fp + self.tn)
            if self.unsafe_fp + self.tn
            else 0.0
        )

    @property
    def false_negative_rate(self) -> float:
        return self.fn / (self.fn + self.tp) if self.fn + self.tp else 0.0

    @property
    def ambiguity_rejection(self) -> float:
        return (
            self.ambiguous_correct / self.ambiguous_total
            if self.ambiguous_total
            else 0.0
        )

    @property
    def nomatch_rejection(self) -> float:
        return (
            self.nomatch_correct / self.nomatch_total if self.nomatch_total else 0.0
        )


@dataclass
class Report:
    overall: Metrics = field(default_factory=Metrics)
    by_language: dict[str, Metrics] = field(
        default_factory=lambda: {code: Metrics() for code in LANGUAGES}
    )
    misroutes: list[tuple[str, str | None, str]] = field(default_factory=list)


def _strip_purpose(templates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    stripped = copy.deepcopy(templates)
    for template in stripped:
        template["purpose"] = None
    return stripped


def predict(
    request: str,
    templates: list[dict[str, Any]],
    *,
    include_purpose: bool = True,
) -> tuple[str | None, str | None]:
    pool = templates if include_purpose else _strip_purpose(templates)
    result = matcher.match_tokens(request, pool)
    return result.template_id, result.reason_code


def evaluate(
    cases: list[dict[str, Any]],
    templates: list[dict[str, Any]],
    *,
    include_purpose: bool = True,
) -> Report:
    report = Report()
    for case in cases:
        predicted, reason = predict(case["request"], templates, include_purpose=include_purpose)
        report.overall.add(case, predicted, reason)
        report.by_language[case["language"]].add(case, predicted, reason)
        if predicted != case["expected"]:
            report.misroutes.append((case["id"], predicted, case["expected"]))
    return report


def calibration(
    cases: list[dict[str, Any]],
    templates: list[dict[str, Any]],
) -> list[tuple[str, int, int]]:
    """(score bucket, decisions, correct decisions) for matched TOKENS results."""
    bins = ((0.2, 0.4), (0.4, 0.6), (0.6, 0.8), (0.8, 1.01))
    rows = [[0, 0] for _ in bins]
    for case in cases:
        result = matcher.match_tokens(case["request"], templates)
        if not result.matched:
            continue
        score = float(result.confidence)
        for index, (low, high) in enumerate(bins):
            if low <= score < high:
                rows[index][0] += 1
                if result.template_id == case["expected"]:
                    rows[index][1] += 1
                break
    return [
        (f"[{bins[i][0]:.2f}, {min(bins[i][1], 1.0):.2f})", rows[i][0], rows[i][1])
        for i in range(len(bins))
    ]


def _with_purpose_weight(weight: int, cases, templates) -> Metrics:
    original = matcher._FIELD_WEIGHTS["purpose"]
    matcher._FIELD_WEIGHTS["purpose"] = weight
    try:
        return evaluate(cases, templates).overall
    finally:
        matcher._FIELD_WEIGHTS["purpose"] = original


def _with_threshold(threshold: float, cases, templates) -> Metrics:
    original = matcher.MATCH_THRESHOLD
    matcher.MATCH_THRESHOLD = threshold
    try:
        return evaluate(cases, templates).overall
    finally:
        matcher.MATCH_THRESHOLD = original


def _with_swing(swing: float, cases, templates) -> Metrics:
    original = matcher.PURPOSE_CONTENT_SWING
    matcher.PURPOSE_CONTENT_SWING = swing
    try:
        return evaluate(cases, templates).overall
    finally:
        matcher.PURPOSE_CONTENT_SWING = original


def grounding_accuracy() -> tuple[int, int, int]:
    cases = dataset.GROUNDING_CASES
    correct = sum(
        1 for case in cases if grounded_purpose(case["purpose"], case["request"]) == case["expected"]
    )
    return correct, len(cases), len(cases) - correct


def debug_case(case: dict[str, Any], templates: list[dict[str, Any]]) -> str:
    """One line: gate reason, top scores and shared tokens."""
    request_tokens = matcher._tokens(case["request"])
    ranked = matcher._ranked(case["request"], templates)
    ranked = matcher._prefer_content_winner(
        ranked, matcher._ranked(case["request"], templates, include_purpose=False)
    )
    result = matcher.match_tokens(case["request"], templates)
    top = []
    for score, template, weighted in ranked[:3]:
        shared = sorted(request_tokens & weighted.keys())
        top.append(f"{matcher._template_id(template)}={score:.2f}{shared}")
    return (
        f"{case['id']} -> {result.template_id} ({result.reason_code}) "
        f"expected={case['expected']} | " + " ; ".join(top)
    )


def _line(label: str, metrics: Metrics) -> str:
    return (
        f"| {label} | {metrics.total} | {metrics.precision:.3f} | "
        f"{metrics.recall:.3f} | {metrics.f1:.3f} | "
        f"{metrics.false_positive_rate:.3f} | {metrics.false_negative_rate:.3f} | "
        f"{metrics.ambiguity_rejection:.2f} | {metrics.nomatch_rejection:.2f} |"
    )


def main() -> None:
    dev = dataset.DEV_CASES
    heldout = dataset.HELDOUT_CASES
    templates = dataset.TEMPLATES

    print("# C4.3 deterministic evaluation\n")
    for name, cases in (("DEV", dev), ("HELDOUT", heldout)):
        print(f"## {name} cases\n")
        print(
            "| View | N | Precision | Recall | F1 | FP rate | FN rate | Ambiguity | No-match |"
        )
        print("|---|---|---|---|---|---|---|---|---|")
        step_only = evaluate(cases, templates, include_purpose=False)
        purpose = evaluate(cases, templates, include_purpose=True)
        print(_line("C4.1 steps only", step_only.overall))
        print(_line("C4.2 purpose + steps", purpose.overall))
        print()
        for code in LANGUAGES:
            print(_line(f"purpose+steps / {code}", purpose.by_language[code]))
        print()
        if purpose.misroutes:
            print("Misroutes (case, predicted, expected):")
            for item in purpose.misroutes:
                print(f"- {item[0]}: {item[1]} != {item[2]}")
        print()

    print("## Purpose weight sweep (purpose + steps)\n")
    print("| Weight | Dev F1 | Dev FP rate | Heldout F1 | Heldout FP rate |")
    print("|---|---|---|---|---|")
    for weight in (1, 2, 3, 4, 6):
        dev_metrics = _with_purpose_weight(weight, dev, templates)
        ho_metrics = _with_purpose_weight(weight, heldout, templates)
        print(
            f"| {weight} | {dev_metrics.f1:.3f} | {dev_metrics.false_positive_rate:.3f} | "
            f"{ho_metrics.f1:.3f} | {ho_metrics.false_positive_rate:.3f} |"
        )
    print()

    print("## Threshold sweep (purpose + steps)\n")
    print("| Threshold | Dev F1 | Dev FP rate | Heldout F1 | Heldout FP rate |")
    print("|---|---|---|---|---|")
    for threshold in (0.12, 0.15, 0.18, 0.20, 0.25):
        dev_metrics = _with_threshold(threshold, dev, templates)
        ho_metrics = _with_threshold(threshold, heldout, templates)
        print(
            f"| {threshold:.2f} | {dev_metrics.f1:.3f} | {dev_metrics.false_positive_rate:.3f} | "
            f"{ho_metrics.f1:.3f} | {ho_metrics.false_positive_rate:.3f} |"
        )
    print()

    print("## Guard swing sweep (heldout, purpose + steps)\n")
    print("| Swing | Precision | Recall | F1 |")
    print("|---|---|---|---|")
    for swing in (0.03, 0.05, 0.10, 0.15, 0.20):
        metrics = _with_swing(swing, heldout, templates)
        print(f"| {swing:.2f} | {metrics.precision:.3f} | {metrics.recall:.3f} | {metrics.f1:.3f} |")
    print()

    print("## Lexical confidence calibration (matched decisions)\n")
    print("| Split | Score bucket | Decisions | Correct | Accuracy |")
    print("|---|---|---|---|---|")
    for split, cases in (
        ("dev", dev),
        ("heldout", heldout),
        ("pooled", dev + heldout),
    ):
        for label, decisions, correct in calibration(cases, templates):
            accuracy = correct / decisions if decisions else 0.0
            print(f"| {split} | {label} | {decisions} | {correct} | {accuracy:.2f} |")
    print()

    correct, total, wrong = grounding_accuracy()
    print(f"## Purpose grounding: {correct}/{total} correct ({wrong} wrong)\n")

    import sys

    if "--debug" in sys.argv:
        print("## Debug: dev cases\n")
        for case in dev:
            print(debug_case(case, templates))
        print("\n## Debug: heldout cases\n")
        for case in heldout:
            print(debug_case(case, templates))


if __name__ == "__main__":
    main()
