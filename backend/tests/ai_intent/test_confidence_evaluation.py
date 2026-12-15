"""C5 — invariant tests for the labelled confidence set and calibration harness."""

from __future__ import annotations

from collections import Counter
from types import SimpleNamespace

from src.ai_intent import matcher

from . import c43_dataset, c44_dataset, confidence_dataset, confidence_evaluation


def test_the_label_set_has_the_planned_size_and_labels() -> None:
    assert len(confidence_dataset.CASES) == 104
    outcomes = Counter(c["expected_outcome"] for c in confidence_dataset.CASES)
    assert outcomes == {"MATCH": 84, "NO_MATCH": 12, "AMBIGUOUS": 4, "CLARIFY": 4}
    assert all(c["split"] == "calibration" for c in confidence_dataset.CASES)


def test_every_language_and_matchable_template_is_covered() -> None:
    languages = Counter(c["language"] for c in confidence_dataset.CASES)
    assert set(languages) == {"ms", "en", "mixed"}
    assert min(languages.values()) >= 12

    per_template = Counter(
        c["expected"] for c in confidence_dataset.CASES if c["expected_outcome"] == "MATCH"
    )
    assert len(per_template) == 12
    assert min(per_template.values()) >= 4
    # The identical travel rows must never be labelled as a single match.
    assert "travel_a" not in per_template and "travel_b" not in per_template


def test_ids_and_requests_are_unique() -> None:
    ids = [c["id"] for c in confidence_dataset.CASES]
    requests = [c["request"].strip().lower() for c in confidence_dataset.CASES]
    assert len(ids) == len(set(ids))
    assert len(requests) == len(set(requests))


def test_no_request_is_copied_from_c43_or_c44() -> None:
    old = {
        c["request"].strip().lower()
        for c in list(c43_dataset.ALL_CASES) + list(c44_dataset.ALL_CASES)
    }
    copied = [
        c["id"] for c in confidence_dataset.CASES if c["request"].strip().lower() in old
    ]
    assert copied == []


def test_labels_name_a_real_template_or_an_explicit_rejection() -> None:
    ids = {t["templateId"] for t in confidence_dataset.TEMPLATES}
    for case in confidence_dataset.CASES:
        if case["expected_outcome"] == "MATCH":
            assert case["expected"] in ids, case["id"]
        else:
            assert case["expected"] is None, case["id"]


def test_the_evaluation_never_moves_a_threshold() -> None:
    assert matcher.MATCH_THRESHOLD == 0.15
    assert matcher.MODEL_CONFIDENCE_THRESHOLD == 0.20
    assert matcher.MIN_SHARED_TOKENS == 2
    assert matcher.AMBIGUITY_MARGIN == 0.03


def test_confidence_bins_cover_the_whole_zero_to_one_range() -> None:
    bins = confidence_evaluation.BINS
    assert bins[0][0] == 0.0
    assert bins[-1][1] == 1.0
    for (low, high), (next_low, _next_high) in zip(bins, bins[1:]):
        assert high == next_low
        assert high > low


def test_ece_and_brier_on_a_known_small_example() -> None:
    records = [
        {"confidence": 0.9, "correct": True},
        {"confidence": 0.3, "correct": False},
    ]

    result = confidence_evaluation.calibration(records)

    assert result["records"] == 2
    # Bin 0.8-1.0: |1.0 - 0.9| * 0.5 = 0.05; bin 0.2-0.4: |0.0 - 0.3| * 0.5 = 0.15
    assert result["ece"] == 0.2
    # Brier: ((0.9 - 1)^2 + (0.3 - 0)^2) / 2 = (0.01 + 0.09) / 2 = 0.05
    assert result["brier"] == 0.05
    counts = {round(b["low"], 1): b["count"] for b in result["bins"]}
    assert counts == {0.0: 0, 0.2: 1, 0.4: 0, 0.6: 0, 0.8: 1}


def test_calibration_of_an_empty_list_is_empty_not_an_error() -> None:
    result = confidence_evaluation.calibration([])

    assert result["records"] == 0
    assert result["ece"] is None
    assert result["brier"] is None
    assert all(b["count"] == 0 for b in result["bins"])


def test_score_spread_reports_the_range_and_distinct_values() -> None:
    result = confidence_evaluation.spread(
        [{"confidence": 0.9}, {"confidence": "0.90"}, {"confidence": 0.5}]
    )

    assert result["distinct"] == 2
    assert result["min"] == 0.5
    assert result["max"] == 0.9
    assert result["histogram"] == {"0.50": 1, "0.90": 2}


def test_keyword_records_cover_every_selection_and_are_deterministic() -> None:
    first = confidence_evaluation.tokens_records(confidence_dataset.CASES)
    second = confidence_evaluation.tokens_records(confidence_dataset.CASES)

    assert first == second
    assert first, "the keyword path should select at least one template"
    assert all(r["method"] == "TOKENS" for r in first)
    assert all(r["scoreMargin"] is None for r in first)
    result = confidence_evaluation.calibration(first)
    assert sum(b["count"] for b in result["bins"]) == len(first)
    assert 0.0 <= result["ece"] <= 1.0
    assert 0.0 <= result["brier"] <= 1.0


def test_correctness_follows_the_expected_outcome() -> None:
    case_match = {"expected": "leave", "expected_outcome": "MATCH"}
    case_ambiguous = {"expected": None, "expected_outcome": "AMBIGUOUS"}
    case_negative = {"expected": None, "expected_outcome": "NO_MATCH"}

    assert confidence_evaluation.is_correct(
        case_match, SimpleNamespace(template_id="leave", reason_code=None)
    )
    assert not confidence_evaluation.is_correct(
        case_match, SimpleNamespace(template_id="invoice", reason_code=None)
    )
    assert confidence_evaluation.is_correct(
        case_ambiguous,
        SimpleNamespace(template_id=None, reason_code=matcher.AMBIGUOUS_MATCH),
    )
    assert not confidence_evaluation.is_correct(
        case_ambiguous,
        SimpleNamespace(template_id=None, reason_code="NO_CONFIDENT_MATCH"),
    )
    assert confidence_evaluation.is_correct(
        case_negative, SimpleNamespace(template_id=None, reason_code="NO_CONFIDENT_MATCH")
    )


def test_a_rejection_is_not_scored_for_calibration() -> None:
    case = {"id": "x", "language": "en", "expected": None, "expected_outcome": "NO_MATCH"}
    result = SimpleNamespace(
        matched=False,
        template_id=None,
        reason_code="NO_CONFIDENT_MATCH",
        method="LLM",
        confidence="0.10",
        model_confidence="0.10",
        similarity=None,
        matched_terms=None,
        score_margin=None,
    )

    assert confidence_evaluation.decision_record(case, result) is None
