"""The step result keeps a bounded copy of the reading.

The full text still reaches the next step through the run input. The Runs
window shows only the stored copy, so the visible length and the total read
must both be derivable from the result: `text` is the preview, `chars` is how
much was read. A silent cut would make a partial document look whole.
"""

from __future__ import annotations

from src.workflow.steps import TEXT_PREVIEW_CHARS, attachment_event

STEP = {"id": "intake-1", "name": "Upload", "type": "intake"}


def _event(text: str) -> dict:
    return attachment_event(STEP, {"fileName": "aduan.txt", "text": text, "chars": len(text)})


def test_a_long_reading_keeps_only_the_preview_but_reports_the_total() -> None:
    total = TEXT_PREVIEW_CHARS + 2500

    result = _event("x" * total)["result"]

    assert len(result["text"]) == TEXT_PREVIEW_CHARS
    assert result["chars"] == total


def test_a_short_reading_is_shown_in_full() -> None:
    result = _event("Paip bocor.")["result"]

    assert result["text"] == "Paip bocor."
    assert result["chars"] == len("Paip bocor.")


def test_a_missing_text_is_empty_not_failed() -> None:
    result = attachment_event(STEP, {})["result"]

    assert result["text"] == ""
    assert result["chars"] == 0
