"""CASE — the operator-requested draft runs once for its own request (D2)."""

from __future__ import annotations

from uuid import uuid4

import pytest

from src.ai_intent.request_flow import start_draft


class _FakeInstances:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def start(self, **kwargs):
        self.calls.append(kwargs)
        return {"instance": {"instanceId": kwargs.get("instance_id")}}


@pytest.mark.anyio
async def test_start_draft_runs_once_and_reuses_the_request_execution_id():
    instances = _FakeInstances()
    execution_id = str(uuid4())

    result = await start_draft(
        instances=instances,
        template_id="draft-1",
        case_input={"subject": "road damage complaint"},
        user=object(),  # the fake never reads the user
        execution_id=execution_id,
        source="GMAIL",
    )

    assert result["status"] == "STARTED"
    assert result["runOnce"] is True
    assert result["executionId"] == execution_id
    call = instances.calls[0]
    assert call["template_id"] == "draft-1"
    assert call["instance_id"] == execution_id
    assert call["run_once"] is True
    assert call["ai_template_id"] == "draft-1"
    assert call["source"] == "GMAIL"


@pytest.mark.anyio
async def test_start_draft_refuses_a_non_uuid_execution_id():
    with pytest.raises(ValueError):
        await start_draft(
            instances=_FakeInstances(),
            template_id="draft-1",
            case_input={},
            user=object(),
            execution_id="not-a-uuid",
        )
