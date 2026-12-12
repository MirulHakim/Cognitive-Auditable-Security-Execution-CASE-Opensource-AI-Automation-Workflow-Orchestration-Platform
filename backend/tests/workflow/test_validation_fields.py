"""CASE — the single validation node's field contract.

These are unit tests against `execute_step`: no database, no model. They pin the
behaviour that made ``validationFailed`` look random — a configured field name is
resolved against the run's real input, and `None`/empty/whitespace are missing.

The label "Validate Details" is a step *name*; the implementation is the
`validation` step type, the same one the palette calls "Validation".
"""

from __future__ import annotations

import pytest

from src.workflow.steps import StepFailure, execute_step


def _step(required: list[str]) -> dict:
    return {
        "id": "check-1",
        "name": "Validate Details",
        "type": "validation",
        "config": {"requiredFields": required},
    }


def _state(**case: object) -> dict:
    return {"instanceId": "i-1", "input": dict(case), "steps": [], "cursor": 0}


async def _run(required: list[str], **case: object) -> dict:
    return await execute_step(_step(required), _state(**case), llm=object())


@pytest.mark.anyio
async def test_a_complete_case_passes_and_continues() -> None:
    event = await _run(["subject", "message"], subject="Leak", message="Pipe burst")
    assert event["status"] == "COMPLETED"
    assert event["stepType"] == "validation"
    assert event["result"]["checked"] == ["subject", "message"]


@pytest.mark.anyio
async def test_a_missing_field_fails_with_a_named_reason() -> None:
    with pytest.raises(StepFailure) as failure:
        await _run(["subject", "location"], subject="Leak")
    assert failure.value.code == "VALIDATION_FAILED"
    assert "location" in failure.value.message
    assert failure.value.fields == ["location"]
    # The message names configured fields only, never their values.
    assert "Leak" not in failure.value.message


@pytest.mark.anyio
async def test_empty_and_whitespace_values_are_missing() -> None:
    with pytest.raises(StepFailure) as failure:
        await _run(["subject", "message"], subject="", message="   ")
    assert failure.value.fields == ["subject", "message"]


@pytest.mark.anyio
async def test_a_null_value_is_missing_and_never_str_none() -> None:
    with pytest.raises(StepFailure) as failure:
        await _run(["location"], location=None)
    assert failure.value.fields == ["location"]


@pytest.mark.anyio
async def test_only_listed_fields_are_required() -> None:
    event = await _run(["subject"], subject="Leak")
    assert event["status"] == "COMPLETED"


@pytest.mark.anyio
async def test_a_nested_dotted_path_resolves() -> None:
    event = await _run(
        ["case_details.location"], case_details={"location": "Level 3"}
    )
    assert event["status"] == "COMPLETED"


@pytest.mark.anyio
async def test_a_nested_path_that_does_not_exist_is_missing() -> None:
    with pytest.raises(StepFailure) as failure:
        await _run(["case_details.location"], case_details={"room": "3"})
    assert failure.value.fields == ["case_details.location"]


@pytest.mark.anyio
async def test_the_literal_intake_key_still_resolves() -> None:
    # The intake step stores its reading as one dotted key; it must keep working.
    event = await _run(["intake.intake-1"], **{"intake.intake-1": "the letter text"})
    assert event["status"] == "COMPLETED"


@pytest.mark.anyio
async def test_a_malay_display_label_is_not_a_case_field() -> None:
    # The stored maintenance template used labels such as "ID Kes" as keys; that
    # can never pass, so it must fail with the label named instead of a mystery.
    with pytest.raises(StepFailure) as failure:
        await _run(["ID Kes", "Lokasi"], case_id="M-1", location="Level 3")
    assert failure.value.fields == ["ID Kes", "Lokasi"]


@pytest.mark.anyio
async def test_an_empty_required_list_is_a_harmless_no_op() -> None:
    event = await _run([], subject="Leak")
    assert event["status"] == "COMPLETED"
    assert event["result"]["checked"] == []


@pytest.mark.anyio
async def test_structured_values_count_when_non_empty() -> None:
    event = await _run(["tags", "facts"], tags=["a"], facts={"a": "b"})
    assert event["status"] == "COMPLETED"

    with pytest.raises(StepFailure) as failure:
        await _run(["tags", "facts"], tags=[], facts={})
    assert failure.value.fields == ["tags", "facts"]


@pytest.mark.anyio
async def test_a_workflow_started_with_empty_input_reproduces_the_failure() -> None:
    with pytest.raises(StepFailure) as failure:
        await _run(["equipment", "location"])
    assert failure.value.code == "VALIDATION_FAILED"
    assert failure.value.fields == ["equipment", "location"]
