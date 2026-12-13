"""A design-time File Intake sample is configuration, never run input.

The sample metadata lives in the intake node's config. The run still pauses
for the operator to upload the real document, and the intake payload must not
carry the sample.
"""

from src.workflow.steps import intake_payload


def _state(config: dict) -> dict:
    step = {
        "id": "intake-1",
        "name": "Upload the form",
        "type": "intake",
        "config": config,
    }
    return {"instanceId": "i-1", "cursor": 0, "steps": [step]}


def test_intake_payload_ignores_a_design_time_sample() -> None:
    state = _state(
        {
            "acceptedFileTypes": ["pdf"],
            "instruction": "Read the signed form.",
            "sample": {
                "id": "0123456789abcdef0123456789abcdef.pdf",
                "name": "sample.pdf",
                "mimeType": "application/pdf",
                "bytes": 2048,
            },
        }
    )

    payload = intake_payload(state, state["steps"][0])

    assert "sample" not in payload
    assert payload["acceptedFileTypes"] == ["pdf"]
    assert payload["instruction"] == "Read the signed form."


def test_two_intake_steps_keep_their_own_configuration() -> None:
    steps = [
        {
            "id": "intake-1",
            "name": "Upload the form",
            "type": "intake",
            "config": {"acceptedFileTypes": ["pdf"], "instruction": "Read the form."},
        },
        {
            "id": "intake-2",
            "name": "Upload the receipt",
            "type": "intake",
            "config": {"acceptedFileTypes": ["png"], "instruction": "Read the receipt."},
        },
    ]
    state = {"instanceId": "i-1", "cursor": 1, "steps": steps}

    payload = intake_payload(state, steps[1])

    # The pause names its own step, so a file read here belongs to intake-2.
    assert payload["step"]["id"] == "intake-2"
    assert payload["acceptedFileTypes"] == ["png"]
    assert payload["instruction"] == "Read the receipt."


def test_intake_payload_is_unchanged_without_a_sample() -> None:
    state = _state({"acceptedFileTypes": ["pdf", "png"], "instruction": "Read it."})

    payload = intake_payload(state, state["steps"][0])

    assert payload["acceptedFileTypes"] == ["pdf", "png"]
    assert payload["instruction"] == "Read it."
