"""Editing a run's steps at Gate 1 (UNIFICATION_PLAN §S2), real PostgreSQL.

The operator may edit the working copy while the run waits at Gate 1. Only the
run changes; its template does not. Each edit is a revision recorded by
EXECUTION_TEMPLATE_MODIFIED, Gate 1 approves that revision, the engine runs the
edited steps, and the sealed lineage stays VALID. After Gate 1 the copy is
locked.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from psycopg.rows import dict_row

from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.workflow.config import get_workflow_settings
from src.workflow.errors import WorkflowError
from src.workflow.schemas import WorkflowStep

pytestmark = pytest.mark.integration

WS = get_workflow_settings().workspace_id


async def _start(stack, template, user) -> str:
    detail = await stack.instance_service.start(
        template_id=template["templateId"], case_input={"subject": "Refund"}, user=user
    )
    instance = detail["instance"]
    assert instance["status"] == "PAUSED" and instance["currentStep"] == "gate_1"
    return instance["instanceId"]


def _steps(instance: dict[str, Any]) -> list[WorkflowStep]:
    return [WorkflowStep.model_validate(step) for step in instance["steps"]]


def _without_send(instance: dict[str, Any]) -> list[WorkflowStep]:
    """Drop the Gmail step and reword the AI step: one removal, one setting."""
    steps = [step for step in _steps(instance) if step.type != "gmail"]
    for step in steps:
        if step.type == "llm_agent":
            step.config = {**(step.config or {}), "instruction": "Ringkaskan kes ini."}
    return steps


async def _audit(db, execution_id: str) -> list[dict[str, Any]]:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT action, details FROM audit_events WHERE execution_id = %s ORDER BY seq",
                (execution_id,),
            )
            return list(await cur.fetchall())


@pytest.mark.anyio
async def test_an_edit_at_gate_1_changes_this_run_only(stack, approved_template, user, db):
    run_id = await _start(stack, approved_template, user)
    before = (await stack.instance_service.detail(run_id))["instance"]

    detail = await stack.instance_service.edit_working_copy(
        run_id, steps=_without_send(before), user=user
    )

    instance = detail["instance"]
    assert instance["status"] == "PAUSED" and instance["currentStep"] == "gate_1"
    assert instance["workingCopyRevision"] == 1
    assert [step["type"] for step in instance["steps"]] == ["logic_condition", "llm_agent"]
    assert instance["approvedTemplateHash"] == instance["executedTemplateHash"]
    assert instance["approvedTemplateHash"] != before["approvedTemplateHash"]

    # The template itself is untouched.
    template = await stack.template_service.get(approved_template["templateId"])
    assert [step["type"] for step in template["steps"]] == ["logic_condition", "llm_agent", "gmail"]

    rows = await _audit(db, run_id)
    modified = next(row for row in rows if row["action"] == "EXECUTION_TEMPLATE_MODIFIED")
    assert modified["details"]["revision"] == 1
    assert modified["details"]["working_copy_id"] == run_id
    assert modified["details"]["previous_hash"] == before["approvedTemplateHash"]
    assert modified["details"]["content_hash"] == instance["approvedTemplateHash"]
    assert modified["details"]["changed_fields"] == ["steps.removed", "steps.settings"]
    # Field names only: the new instruction never reaches the audit log.
    assert "Ringkaskan" not in str([row["details"] for row in rows])
    resubmitted = [row for row in rows if row["action"] == "GATE1_SUBMITTED"]
    assert [row["details"]["revision"] for row in resubmitted] == [0, 1]


@pytest.mark.anyio
async def test_gate_1_approves_and_runs_the_edited_steps(stack, approved_template, user, db):
    run_id = await _start(stack, approved_template, user)
    instance = (await stack.instance_service.detail(run_id))["instance"]
    await stack.instance_service.edit_working_copy(run_id, steps=_without_send(instance), user=user)

    detail = await stack.instance_service.respond(run_id, approved=True, comments=None, user=user)
    ran = {run["stepId"] for run in detail["stepRuns"]}
    assert "ai-1" in ran
    assert detail["instance"]["currentStep"] == "gate_2"

    detail = await stack.instance_service.respond(run_id, approved=True, comments=None, user=user)
    assert detail["instance"]["status"] == "COMPLETED"
    # The removed Gmail step never ran.
    assert "send-1" not in {run["stepId"] for run in detail["stepRuns"]}

    rows = await _audit(db, run_id)
    approved = next(row for row in rows if row["action"] == "GATE1_APPROVED")
    started = next(row for row in rows if row["action"] == "EXECUTION_STARTED")
    assert approved["details"]["revision"] == 1
    assert started["details"]["approved_template_hash"] == started["details"]["executed_template_hash"]

    # The sealed record names the edited revision, and the lineage is VALID.
    audit = AuditService(PostgresAuditRepository(db))
    record = await PostgresAuditRepository(db).get_provenance(UUID(str(WS)), run_id)
    assert record is not None
    assert record.decision.working_copy_revision == 1
    assert record.execution.hashes_match is True
    result = await audit.verify_lineage(str(WS), run_id, actor="u-auditor", role="AUDITOR")
    assert result.is_valid, result.problems


@pytest.mark.anyio
async def test_the_working_copy_is_locked_after_gate_1(stack, approved_template, user):
    run_id = await _start(stack, approved_template, user)
    instance = (await stack.instance_service.detail(run_id))["instance"]
    await stack.instance_service.respond(run_id, approved=True, comments=None, user=user)

    with pytest.raises(WorkflowError) as caught:
        await stack.instance_service.edit_working_copy(
            run_id, steps=_without_send(instance), user=user
        )
    assert caught.value.status_code == 409


@pytest.mark.anyio
async def test_an_edit_must_pass_the_business_rules(stack, approved_template, user):
    run_id = await _start(stack, approved_template, user)
    instance = (await stack.instance_service.detail(run_id))["instance"]
    steps = _steps(instance)
    # Gmail must be the last step.
    broken = [steps[2], steps[0], steps[1]]

    with pytest.raises(WorkflowError) as caught:
        await stack.instance_service.edit_working_copy(run_id, steps=broken, user=user)
    assert caught.value.status_code == 422

    unchanged = (await stack.instance_service.detail(run_id))["instance"]
    assert unchanged["workingCopyRevision"] == 0
    assert unchanged["steps"] == instance["steps"]


@pytest.mark.anyio
async def test_moving_nodes_only_is_not_a_revision(stack, approved_template, user, db):
    run_id = await _start(stack, approved_template, user)
    instance = (await stack.instance_service.detail(run_id))["instance"]
    moved = _steps(instance)
    for index, step in enumerate(moved):
        step.position = {"x": 500 + index * 10, "y": 40}

    detail = await stack.instance_service.edit_working_copy(run_id, steps=moved, user=user)

    assert detail["instance"]["workingCopyRevision"] == 0
    assert "EXECUTION_TEMPLATE_MODIFIED" not in [row["action"] for row in await _audit(db, run_id)]
