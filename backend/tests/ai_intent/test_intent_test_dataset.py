"""Dataset-integrity tests for the CASE intent classification test suite."""

from __future__ import annotations

from . import intent_test_dataset as dataset


def test_intent_test_dataset_is_deterministic_and_complete() -> None:
    problems = dataset.validate_dataset()
    assert problems == []
    assert len(dataset.CASES) >= 100
    assert len({case["id"] for case in dataset.CASES}) == len(dataset.CASES)
    assert len({case["input"].strip().casefold() for case in dataset.CASES}) == len(dataset.CASES)


def test_intent_test_dataset_covers_required_scope() -> None:
    categories = {case["category"] for case in dataset.CASES}
    for required in "ABCDEFGHIJKM":
        assert required in categories, required
    # Ambiguity is explicitly marked on expected-ambiguous cases only.
    assert any(case["expected_ambiguity"] == "REQUIRED" for case in dataset.CASES)
    assert any(case["expected_classification"] == "NO_MATCH" for case in dataset.CASES)
    assert any(case["expected_classification"] == "MATCH" for case in dataset.CASES)
    assert any(case["tags"] and "injection" in case["tags"] for case in dataset.CASES)
