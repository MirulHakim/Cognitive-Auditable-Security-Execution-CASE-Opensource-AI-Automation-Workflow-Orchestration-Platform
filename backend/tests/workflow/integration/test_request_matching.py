"""Priority 3A — matching an inbound request against the stored templates.

These run the real `TemplateService`, `InstanceService` and checkpointer
against a real PostgreSQL database. Only the model is a stub: the point is
that the candidate filter, the fallback and the run agree with the rows on
disk (template_reviews + workflow_templates), not with a fake list.

Covered:

* an APPROVED and active template is chosen and the run starts under the
  request's own execution id (instance id == thread id),
* an approved but *inactive* template is never chosen, even when the model
  names it, and a NO_MATCH starts nothing,
* the deterministic score still matches when the model is unreachable.
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from src.ai_intent.llm import LlmUnavailable
from src.ai_intent.request_flow import start_request
from src.audit.catalogue import AuditAction
from src.standardization.schemas import (
    MessageSource,
    Sender,
    StandardMessage,
    VerificationMethod,
)
from src.workflow.config import get_workflow_settings
from src.workflow.schemas import WorkflowStep

pytestmark = pytest.mark.integration

A = AuditAction
WS = str(get_workflow_settings().workspace_id)


class _ModelLlm:
    """Stands in for the shared Ollama client and records every call."""

    model_name = "stub-model"

    def __init__(self) -> None:
        self.chosen: str | None = None
        self.json_calls = 0

    async def generate_json(self, *args, **kwargs):
        self.json_calls += 1
        return {"templateId": self.chosen, "confidence": 0.92, "intentLabel": "hive permit"}

    async def generate_text(self, *args, **kwargs):
        return "stub text"

    async def health(self):
        return {"reachable": True, "models": [self.model_name]}


class _OfflineLlm(_ModelLlm):
    """A model server that is not running at all."""

    async def generate_json(self, *args, **kwargs):
        self.json_calls += 1
        raise LlmUnavailable("OLLAMA_UNAVAILABLE")

    async def generate_text(self, *args, **kwargs):
        raise LlmUnavailable("OLLAMA_UNAVAILABLE")


def _steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="send-1",
            name="Send the outcome",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


def _message(body: str) -> StandardMessage:
    return StandardMessage(
        workspace_id=WS,
        source=MessageSource.WEB_FORM,
        source_message_id=str(uuid4()),
        sender=Sender(
            id="resident@example.com",
            verified=True,
            verification_method=VerificationMethod.JWT,
        ),
        received_at=datetime.now(timezone.utc),
        subject=None,
        body_text=body,
        raw_hash="a" * 64,
    )


async def _run(stack, user, text: str, *, run_id: str) -> dict:
    return await start_request(
        templates=stack.template_service,
        instances=stack.instance_service,
        message=_message(text),
        user=user,
        execution_id=run_id,
    )


@pytest.mark.anyio
async def test_an_active_approved_template_is_matched_and_run(
    custom_stack, user, audit_actions, db, fresh_candidates
) -> None:
    stack = custom_stack(_ModelLlm())
    name = "Quarantine permit beekeeping hives"
    created = await stack.template_service.create(name, _steps(), user)
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    stack.llm.chosen = template["templateId"]
    run_id = str(uuid4())

    # Same candidates, same database, without recording a decision.
    preview = await stack.template_service.preview(name)
    assert preview["matched"] is True
    assert preview["templateId"] == template["templateId"]
    assert preview["method"] == "LLM"
    assert preview["modelConfidence"] == "0.92"
    assert preview["confidenceBasis"] == "MATCHING_EVIDENCE"
    assert 0.0 <= float(preview["confidence"]) <= 1.0
    assert preview["confidence"] != preview["modelConfidence"]
    assert preview["scoreMargin"] is not None
    assert preview["candidatesChecked"] >= 1

    result = await _run(stack, user, name, run_id=run_id)

    assert result["status"] == "STARTED"
    assert result["templateId"] == template["templateId"]
    assert result["runOnce"] is False
    instance = result["instance"]["instance"]
    assert instance["instanceId"] == run_id
    assert instance["templateName"] == name
    assert result["instance"]["pendingApproval"]["step"]["id"] == "gate_1"

    actions = await audit_actions(run_id)
    assert actions[0] == A.AI_TEMPLATE_SELECTED.value
    assert A.TEMPLATE_INSTANTIATED.value in actions
    assert A.GATE1_SUBMITTED.value in actions
    assert A.TEMPLATE_MANUALLY_SELECTED.value not in actions
    assert A.AI_TEMPLATE_NO_MATCH.value not in actions

    # The paused run is checkpointed under the request's execution id.
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT count(*) FROM checkpoints WHERE thread_id = %s", (run_id,)
            )
            assert (await cur.fetchone())[0] > 0


@pytest.mark.anyio
async def test_an_inactive_template_is_never_selected_even_when_the_model_names_it(
    custom_stack, user, audit_actions, fresh_candidates
) -> None:
    stack = custom_stack(_ModelLlm())
    name = "Zebra beekeeping licence renewal"
    created = await stack.template_service.create(name, _steps(), user)
    approved = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    deactivated = await stack.template_service.deactivate(approved["templateId"], user)

    assert deactivated["reviewStatus"] == "APPROVED"
    assert deactivated["isActive"] is False

    stack.llm.chosen = approved["templateId"]
    run_id = str(uuid4())

    result = await _run(stack, user, name, run_id=run_id)

    # The model answered and named an approved template, and was still refused.
    assert stack.llm.json_calls >= 1
    assert result["status"] == "NO_MATCH"
    assert result["executionId"] == run_id
    assert await stack.instances.list({"template_id": approved["templateId"]}) == []

    actions = await audit_actions(run_id)
    assert A.AI_TEMPLATE_NO_MATCH.value in actions
    assert A.AI_TEMPLATE_SELECTED.value not in actions
    assert A.TEMPLATE_INSTANTIATED.value not in actions


@pytest.mark.anyio
async def test_the_token_score_still_matches_when_the_model_is_unreachable(
    custom_stack, user, audit_actions, fresh_candidates
) -> None:
    stack = custom_stack(_OfflineLlm())
    name = "Hive relocation permit for a rooftop garden"
    created = await stack.template_service.create(name, _steps(), user)
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    run_id = str(uuid4())

    result = await _run(stack, user, name, run_id=run_id)

    assert stack.llm.json_calls >= 1
    assert result["status"] == "STARTED"
    assert result["templateId"] == template["templateId"]
    assert result["instance"]["pendingApproval"]["step"]["id"] == "gate_1"

    actions = await audit_actions(run_id)
    assert A.AI_TEMPLATE_SELECTED.value in actions
    assert A.AI_TEMPLATE_NO_MATCH.value not in actions
