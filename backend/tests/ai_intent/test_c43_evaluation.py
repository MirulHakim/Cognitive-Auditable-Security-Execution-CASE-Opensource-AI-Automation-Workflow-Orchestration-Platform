"""C4.3 — dataset invariants and measured quality floors.

The thresholds here are floors, not the exact numbers in the report. A future
change that lowers held-out quality below the floor must fail this test.
"""

from __future__ import annotations

from . import c43_dataset as dataset
from .c43_evaluation import calibration, evaluate, grounding_accuracy


def test_every_case_has_one_explicit_expected_result():
    template_ids = {item["templateId"] for item in dataset.TEMPLATES}
    seen: set[str] = set()

    for case in dataset.ALL_CASES:
        assert case["id"] not in seen
        seen.add(case["id"])
        assert case["language"] in {"ms", "en", "mixed"}
        assert case["split"] in {"dev", "heldout"}
        if case["expected"] is not None:
            assert case["expected"] in template_ids
            assert case["expected_outcome"] == "MATCH"
        else:
            assert case["expected_outcome"] in {"NO_MATCH", "AMBIGUOUS"}


def test_development_and_heldout_cases_are_disjoint():
    dev = {case["id"] for case in dataset.DEV_CASES}
    heldout = {case["id"] for case in dataset.HELDOUT_CASES}

    assert dev.isdisjoint(heldout)
    assert len(dataset.DEV_CASES) >= 30
    assert len(dataset.HELDOUT_CASES) >= 20


def test_development_set_quality_floor():
    report = evaluate(dataset.DEV_CASES, dataset.TEMPLATES)

    assert report.overall.precision >= 0.95
    assert report.overall.recall >= 0.85
    assert report.overall.f1 >= 0.90
    assert report.overall.false_positive_rate == 0.0


def test_heldout_set_quality_floor():
    report = evaluate(dataset.HELDOUT_CASES, dataset.TEMPLATES)

    assert report.overall.precision >= 0.90
    assert report.overall.recall >= 0.80
    assert report.overall.f1 >= 0.85
    assert report.overall.false_positive_rate == 0.0
    assert report.overall.ambiguity_rejection == 1.0
    assert report.overall.nomatch_rejection == 1.0


def test_purpose_aware_ranking_is_not_worse_than_step_only():
    """The C4.2 purpose view must earn its place on both splits."""
    for cases in (dataset.DEV_CASES, dataset.HELDOUT_CASES):
        step_only = evaluate(cases, dataset.TEMPLATES, include_purpose=False)
        purpose = evaluate(cases, dataset.TEMPLATES, include_purpose=True)

        assert purpose.overall.f1 >= step_only.overall.f1


def test_concept_grounding_keeps_all_hand_written_cases():
    assert grounding_accuracy() == (len(dataset.GROUNDING_CASES), len(dataset.GROUNDING_CASES), 0)


def test_calibration_buckets_are_complete():
    rows = calibration(dataset.HELDOUT_CASES, dataset.TEMPLATES)

    assert sum(decisions for _label, decisions, _correct in rows) > 0
    for _label, decisions, correct in rows:
        assert 0 <= correct <= decisions
