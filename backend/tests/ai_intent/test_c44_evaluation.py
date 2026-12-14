"""C4.4 — invariant tests for the three-split dataset and the harness."""

from __future__ import annotations

from collections import Counter

import pytest

from src.ai_intent import matcher

from . import c43_dataset, c44_dataset, c44_evaluation


def test_dataset_has_three_splits_of_equal_size() -> None:
    assert len(c44_dataset.DEV_CASES) == 62
    assert len(c44_dataset.VALIDATION_CASES) == 62
    assert len(c44_dataset.HOLDOUT_CASES) == 62
    assert len(c44_dataset.ALL_CASES) == 186


def test_every_split_covers_all_languages_and_outcomes() -> None:
    for name, cases in c44_dataset.SPLITS.items():
        languages = Counter(c["language"] for c in cases)
        assert set(languages) == {"ms", "en", "mixed"}, name
        assert min(languages.values()) >= 12, name
        outcomes = Counter(c["expected_outcome"] for c in cases)
        assert outcomes["MATCH"] == 42 or outcomes["MATCH"] == 43, name
        assert outcomes["NO_MATCH"] == 11 or outcomes["NO_MATCH"] == 12, name
        assert outcomes["AMBIGUOUS"] == 4, name
        assert outcomes["CLARIFY"] == 4, name


def test_ids_and_requests_are_unique_across_the_whole_dataset() -> None:
    ids = [c["id"] for c in c44_dataset.ALL_CASES]
    requests = [c["request"].strip().lower() for c in c44_dataset.ALL_CASES]
    assert len(ids) == len(set(ids))
    assert len(requests) == len(set(requests))


def test_no_request_is_copied_from_c43() -> None:
    old = {c["request"].strip().lower() for c in c43_dataset.ALL_CASES}
    copied = [c["id"] for c in c44_dataset.ALL_CASES if c["request"].strip().lower() in old]
    assert copied == []


def test_holdout_requests_do_not_appear_in_dev_or_validation() -> None:
    seen = {
        c["request"].strip().lower()
        for c in c44_dataset.DEV_CASES + c44_dataset.VALIDATION_CASES
    }
    leaked = [c["id"] for c in c44_dataset.HOLDOUT_CASES if c["request"].strip().lower() in seen]
    assert leaked == []


def test_labels_name_a_real_template_or_an_explicit_rejection() -> None:
    ids = {t["templateId"] for t in c44_dataset.TEMPLATES}
    for case in c44_dataset.ALL_CASES:
        if case["expected_outcome"] == "MATCH":
            assert case["expected"] in ids, case["id"]
        else:
            assert case["expected"] is None, case["id"]


def test_split_field_matches_the_list_it_lives_in() -> None:
    for name, cases in c44_dataset.SPLITS.items():
        assert all(c["split"] == name for c in cases)


def test_thresholds_are_not_changed_by_the_evaluation_module() -> None:
    assert matcher.MATCH_THRESHOLD == 0.15
    assert matcher.MODEL_CONFIDENCE_THRESHOLD == 0.20
    assert matcher.MIN_SHARED_TOKENS == 2


def test_validation_sweep_restores_the_threshold() -> None:
    original = matcher.MATCH_THRESHOLD
    c44_evaluation.threshold_sweep(
        c44_dataset.VALIDATION_CASES[:5], c44_dataset.TEMPLATES
    )
    assert matcher.MATCH_THRESHOLD == original


def test_evaluate_twice_gives_identical_counts() -> None:
    first = c44_evaluation.evaluate(c44_dataset.DEV_CASES, c44_dataset.TEMPLATES)
    second = c44_evaluation.evaluate(c44_dataset.DEV_CASES, c44_dataset.TEMPLATES)
    assert first.overall.total == second.overall.total
    assert first.overall.matched_correct == second.overall.matched_correct
    assert first.misroutes == second.misroutes


def test_confusion_matrix_counts_add_up_to_the_split_size() -> None:
    report = c44_evaluation.evaluate(c44_dataset.VALIDATION_CASES, c44_dataset.TEMPLATES)
    matrix = c44_evaluation.confusion(report)
    total = sum(sum(row.values()) for row in matrix.values())
    assert total == len(c44_dataset.VALIDATION_CASES)
    assert matrix["MATCH"]["correct_template"] + matrix["MATCH"]["wrong_template"] + matrix["MATCH"]["rejected"] == 42


def test_calibration_bins_cover_every_selected_decision() -> None:
    records = c44_evaluation.lexical_records(
        c44_dataset.DEV_CASES, c44_dataset.TEMPLATES
    )
    result = c44_evaluation.calibration_from_records(records)
    assert sum(b["count"] for b in result["bins"]) == len(records)
    assert 0.0 <= result["ece"] <= 1.0
    assert 0.0 <= result["brier"] <= 1.0


def test_language_metrics_use_only_their_own_cases() -> None:
    report = c44_evaluation.evaluate(c44_dataset.DEV_CASES, c44_dataset.TEMPLATES)
    assert sum(m.total for m in report.by_language.values()) == report.overall.total


def test_every_expected_template_appears_in_the_per_template_table() -> None:
    report = c44_evaluation.evaluate(c44_dataset.ALL_CASES, c44_dataset.TEMPLATES)
    expected = {c["expected"] for c in c44_dataset.ALL_CASES if c["expected"]}
    assert expected <= set(report.per_template)
