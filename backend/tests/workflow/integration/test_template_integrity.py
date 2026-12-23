"""P3.1 — template hash enforcement (F1) and approved-template immutability (F2).

These run the real services against PostgreSQL. F1 checks that a working copy
that no longer matches what Gate 1 approved is refused before EXECUTION_STARTED.
F2 checks that an approved template, whatever its origin, is only changed by a
new version that goes back through review.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from psycopg.rows import dict_row

from src.audit.catalogue import AuditAction
from src.workflow.errors import WorkflowError
from src.workflow.schemas import UpdateTemplateRequest, WorkflowStep, step_to_json
from src.workflow.template_service import compute_template_hash

pytestmark = pytest.mark.integration

A = AuditAction
PURPOSE = "Handle staff leave applications and send the decision letter."


def _steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="doc-1",
            name="Write the letter",
            type="document",
            config={"title": "Decision letter"},
        ),
        WorkflowStep(
            id="send-1",
            name="Send the result",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


async def _fetch(db, sql: str, params=()) -> list[dict]:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return await cur.fetchall()


def _runnable_steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="ai-1",
            name="Summarise",
            type="llm_agent",
            config={"instruction": "Summarise the case."},
        ),
        WorkflowStep(
            id="send-1",
            name="Send the result",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


async def _purpose_template(stack, user, name: str) -> dict:
    created = await stack.template_service.create(
        name, _runnable_steps(), user, purpose=PURPOSE
    )
    return await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )


async def _target_actions(db, template_id: str) -> list[str]:
    rows = await _fetch(
        db,
        "SELECT action FROM audit_events "
        " WHERE target_type = 'template' AND target_id = %s ORDER BY seq",
        (template_id,),
    )
    return [row["action"] for row in rows]


# ---------------------------------------------------------------------------
# F1 — template hash enforcement
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_an_unchanged_working_copy_passes_the_hash_check(
    stack, db, user, approved_template, audit_actions
) -> None:
    started = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    # The run stores the approved hash and the hash it executed with.
    assert started["instance"]["approvedTemplateHash"] == approved_template["templateHash"]
    assert (
        started["instance"]["executedTemplateHash"]
        == started["instance"]["approvedTemplateHash"]
    )

    detail = await stack.instance_service.respond(
        instance_id, approved=True, comments="The plan is fine.", user=user
    )
    assert detail["instance"]["status"] == "PAUSED"
    assert detail["pendingApproval"]["step"]["id"] == "gate_2"

    actions = await audit_actions(instance_id)
    assert actions.count(A.EXECUTION_STARTED.value) == 1
    assert A.EXECUTION_TEMPLATE_MODIFY_REJECTED.value not in actions


@pytest.mark.anyio
async def test_a_changed_working_copy_is_refused_before_execution_starts(
    stack, db, user, approved_template, audit_actions
) -> None:
    started = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    approved_hash = started["instance"]["approvedTemplateHash"]

    # An edit to the stored working copy after the run was created.
    edited = [step_to_json(step) for step in _steps()]
    edited[0]["name"] = "Notify the case (changed after start)"
    async with db.connection() as conn:
        await conn.execute(
            "UPDATE workflow_instances SET steps = %s::jsonb WHERE instance_id = %s",
            (json.dumps(edited), instance_id),
        )

    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.respond(
            instance_id, approved=True, comments="Approve anyway.", user=user
        )
    assert refused.value.status_code == 409
    assert refused.value.details["reasonCode"] == "WORKING_COPY_MODIFIED"

    # No execution began: no gate decision, no EXECUTION_STARTED, no step ran.
    actions = await audit_actions(instance_id)
    assert actions.count(A.EXECUTION_TEMPLATE_MODIFY_REJECTED.value) == 1
    assert A.EXECUTION_STARTED.value not in actions
    assert A.GATE1_APPROVED.value not in actions
    # The refusal must never be logged as a Gate 2 decision.
    assert A.GATE2_APPROVED.value not in actions
    assert A.GATE2_REJECTED.value not in actions
    assert A.EXECUTION_CLOSED.value in actions

    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "FAILED"
    assert detail["instance"]["failureCode"] == "TEMPLATE_MODIFY_REJECTED"
    assert detail["instance"]["closedAt"] is not None
    assert detail["stepRuns"] == []
    assert stack.llm.calls == 0
    # The approved hash is untouched by the refusal.
    assert detail["instance"]["approvedTemplateHash"] == approved_hash


@pytest.mark.anyio
async def test_the_rejection_event_carries_hashes_and_no_template_content(
    stack, db, user, approved_template, audit_actions
) -> None:
    started = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "Secret Person"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    edited = [step_to_json(step) for step in _steps()]
    edited[0]["name"] = "Changed"
    async with db.connection() as conn:
        await conn.execute(
            "UPDATE workflow_instances SET steps = %s::jsonb WHERE instance_id = %s",
            (json.dumps(edited), instance_id),
        )

    with pytest.raises(WorkflowError):
        await stack.instance_service.respond(
            instance_id, approved=True, comments=None, user=user
        )

    rows = await _fetch(
        db,
        "SELECT details FROM audit_events "
        " WHERE execution_id = %s AND action = %s",
        (instance_id, A.EXECUTION_TEMPLATE_MODIFY_REJECTED.value),
    )
    assert len(rows) == 1
    details = rows[0]["details"]
    assert details["reason_code"] == "WORKING_COPY_MODIFIED"
    assert details["approved_template_hash"] == started["instance"]["approvedTemplateHash"]
    assert len(details["working_copy_hash"]) == 64
    assert details["approved_template_hash"] != details["working_copy_hash"]
    # Never template content, a prompt or recipient data.
    text = str(details)
    assert "Notify the case" not in text
    assert "a@example.com" not in text
    assert "Secret Person" not in text


@pytest.mark.anyio
async def test_a_purpose_bearing_approved_working_copy_passes_and_completes(
    stack, db, user, audit_actions
) -> None:
    template = await _purpose_template(stack, user, "Purpose run")
    assert template["templateHash"] == compute_template_hash(template["steps"], PURPOSE)

    started = await stack.instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance = started["instance"]
    instance_id = instance["instanceId"]
    expected_working_copy = compute_template_hash(instance["steps"])
    assert instance["approvedTemplateHash"] == expected_working_copy
    assert instance["executedTemplateHash"] == expected_working_copy
    # The template hash covers purpose; the run working copy covers its steps.
    assert instance["approvedTemplateHash"] != template["templateHash"]

    selected = await _fetch(
        db,
        "SELECT details FROM audit_events "
        " WHERE execution_id = %s AND action = %s",
        (instance_id, A.TEMPLATE_MANUALLY_SELECTED.value),
    )
    assert selected[0]["details"]["source_template_hash"] == template["templateHash"]

    paused = await stack.instance_service.respond(
        instance_id, approved=True, comments="The plan is fine.", user=user
    )
    assert paused["instance"]["status"] == "PAUSED"
    assert paused["pendingApproval"]["step"]["id"] == "gate_2"
    assert paused["instance"]["steps"] == instance["steps"]
    assert paused["instance"]["approvedTemplateHash"] == expected_working_copy

    actions = await audit_actions(instance_id)
    assert actions.count(A.EXECUTION_STARTED.value) == 1
    assert A.EXECUTION_TEMPLATE_MODIFY_REJECTED.value not in actions
    started_event = await _fetch(
        db,
        "SELECT details FROM audit_events "
        " WHERE execution_id = %s AND action = %s",
        (instance_id, A.EXECUTION_STARTED.value),
    )
    started_details = started_event[0]["details"]
    assert started_details["approved_template_hash"] == expected_working_copy
    assert started_details["executed_template_hash"] == expected_working_copy

    done = await stack.instance_service.respond(
        instance_id, approved=True, comments="Deliver it.", user=user
    )
    assert done["instance"]["status"] == "COMPLETED"
    assert done["instance"]["finalStatus"] == "DELIVERED"


@pytest.mark.anyio
async def test_a_post_approval_node_configuration_change_is_refused(
    stack, db, user, audit_actions
) -> None:
    template = await _purpose_template(stack, user, "Purpose config tamper")
    started = await stack.instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    approved_hash = started["instance"]["approvedTemplateHash"]

    edited = [step_to_json(step) for step in _runnable_steps()]
    next(step for step in edited if step["id"] == "send-1")["config"][
        "emailRecipient"
    ] = "ops@example.com"
    async with db.connection() as conn:
        await conn.execute(
            "UPDATE workflow_instances SET steps = %s::jsonb WHERE instance_id = %s",
            (json.dumps(edited), instance_id),
        )

    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.respond(
            instance_id, approved=True, comments="Approve anyway.", user=user
        )
    assert refused.value.status_code == 409
    assert refused.value.details["reasonCode"] == "WORKING_COPY_MODIFIED"

    actions = await audit_actions(instance_id)
    assert actions.count(A.EXECUTION_TEMPLATE_MODIFY_REJECTED.value) == 1
    assert A.EXECUTION_STARTED.value not in actions
    assert A.GATE1_APPROVED.value not in actions
    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "FAILED"
    assert detail["instance"]["failureCode"] == "TEMPLATE_MODIFY_REJECTED"
    assert detail["instance"]["closedAt"] is not None
    assert detail["instance"]["approvedTemplateHash"] == approved_hash
    sealed = await _fetch(
        db,
        "SELECT count(*) AS n FROM provenance_records WHERE execution_id = %s",
        (instance_id,),
    )
    assert sealed[0]["n"] == 1


@pytest.mark.anyio
async def test_a_concurrent_working_copy_modification_cannot_bypass_the_hash_check(
    stack, db, user, audit_actions
) -> None:
    template = await _purpose_template(stack, user, "Purpose concurrent tamper")
    started = await stack.instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]

    edited = [step_to_json(step) for step in _runnable_steps()]
    edited[0]["name"] = "Notify the case (changed concurrently)"
    async with db.transaction() as tx:
        await tx.execute(
            "SELECT instance_id FROM workflow_instances WHERE instance_id = %s FOR UPDATE",
            (instance_id,),
        )
        await tx.execute(
            "UPDATE workflow_instances SET steps = %s::jsonb WHERE instance_id = %s",
            (json.dumps(edited), instance_id),
        )
        decision = asyncio.create_task(
            stack.instance_service.respond(
                instance_id, approved=True, comments="Race it.", user=user
            )
        )
        await asyncio.sleep(0.2)
        assert decision.done() is False

    with pytest.raises(WorkflowError) as refused:
        await decision
    assert refused.value.status_code == 409
    assert refused.value.details["reasonCode"] == "WORKING_COPY_MODIFIED"

    actions = await audit_actions(instance_id)
    assert actions.count(A.EXECUTION_TEMPLATE_MODIFY_REJECTED.value) == 1
    assert A.EXECUTION_STARTED.value not in actions
    assert A.GATE1_APPROVED.value not in actions


@pytest.mark.anyio
async def test_a_purpose_bearing_snapshot_survives_reload_after_restart(
    stack, restart_stack, user, audit_actions
) -> None:
    template = await _purpose_template(stack, user, "Purpose restart")
    started = await stack.instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance = started["instance"]
    instance_id = instance["instanceId"]

    async with restart_stack() as restarted:
        reloaded = await restarted.instance_service.detail(instance_id)
        assert reloaded["instance"]["status"] == "PAUSED"
        assert reloaded["instance"]["approvedTemplateHash"] == instance["approvedTemplateHash"]
        assert reloaded["instance"]["steps"] == instance["steps"]
        paused = await restarted.instance_service.respond(
            instance_id, approved=True, comments="Approved after reload.", user=user
        )
    assert paused["instance"]["status"] == "PAUSED"
    assert paused["pendingApproval"]["step"]["id"] == "gate_2"
    actions = await audit_actions(instance_id)
    assert actions.count(A.EXECUTION_STARTED.value) == 1
    assert A.EXECUTION_TEMPLATE_MODIFY_REJECTED.value not in actions


# ---------------------------------------------------------------------------
# F2 — approved template immutability
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_an_approved_manual_template_cannot_be_edited_in_place(
    stack, db, user
) -> None:
    created = await stack.template_service.create("Frozen manual case", _steps(), user)
    template_id = created["templateId"]
    await stack.template_service.approve(template_id, user, "Approved for the test.")

    with pytest.raises(WorkflowError) as refused:
        await stack.template_service.update(
            template_id, UpdateTemplateRequest(name="Renamed in place"), user
        )
    assert refused.value.status_code == 409

    with pytest.raises(WorkflowError) as refused_steps:
        await stack.template_service.update(
            template_id, UpdateTemplateRequest(steps=_steps()), user
        )
    assert refused_steps.value.status_code == 409

    # The refusal changed nothing: name, steps and hash are as saved.
    stored = await stack.template_service.get(template_id)
    assert stored["name"] == "Frozen manual case"
    assert stored["templateHash"] == created["templateHash"]
    assert stored["reviewStatus"] == "APPROVED"
    assert A.TEMPLATE_UPDATED.value not in await _target_actions(db, template_id)


@pytest.mark.anyio
async def test_an_approved_ai_draft_cannot_be_edited_in_place(stack, db, user) -> None:
    steps = [step_to_json(step) for step in _steps()]
    template = await stack.templates.create(
        name="Frozen draft case",
        steps=steps,
        origin="AI_DRAFTED",
        created_by=user.user_id,
        review_status="APPROVED",
        review_comments="Reviewed.",
        template_hash=compute_template_hash(steps),
    )
    template_id = template["templateId"]

    with pytest.raises(WorkflowError) as refused:
        await stack.template_service.update(
            template_id, UpdateTemplateRequest(name="Renamed in place"), user
        )
    assert refused.value.status_code == 409
    stored = await stack.template_service.get(template_id)
    assert stored["name"] == "Frozen draft case"
    assert stored["templateHash"] == template["templateHash"]


@pytest.mark.anyio
async def test_a_new_manual_version_waits_for_review_and_keeps_the_old_one(
    stack, db, user, approver
) -> None:
    v1 = await stack.template_service.create("Versioned manual case", _steps(), user)
    await stack.template_service.approve(
        v1["templateId"], user, "Approved for the test."
    )

    v2 = await stack.template_service.create_version(v1["templateId"], user)
    assert v2["version"] == 2
    assert v2["basedOnVersion"] == 1
    # A new version does not inherit approval or active status.
    assert v2["reviewStatus"] == "PENDING"
    assert v2["isActive"] is False
    assert v2["templateHash"] == v1["templateHash"]

    # The version may be edited while it is a draft: the content change happens
    # here, not on the approved row.
    changed = _steps()
    changed[0] = WorkflowStep(id="notice-1", name="Notify twice", type="logic_condition", config={"expression": "subject != ''"})
    edited = await stack.template_service.update(
        v2["templateId"], UpdateTemplateRequest(steps=changed), user
    )
    assert edited["reviewStatus"] == "PENDING"
    assert edited["templateHash"] != v1["templateHash"]

    old = await stack.template_service.get(v1["templateId"])
    assert old["name"] == "Versioned manual case"
    assert old["reviewStatus"] == "APPROVED"
    assert old["isActive"] is True
    assert old["templateHash"] == v1["templateHash"]
    assert old["steps"][0]["name"] == "Notify the case"

    # Only a person can make the new version the approved one.
    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.start(
            template_id=v2["templateId"], case_input={"complainant": "A"}, user=user
        )
    assert refused.value.status_code == 409

    approved = await stack.template_service.approve(
        v2["templateId"], approver, "The change is right."
    )
    assert approved["reviewStatus"] == "APPROVED"
    assert approved["isActive"] is True
    assert approved["templateHash"] == edited["templateHash"]

    retired = await stack.template_service.get(v1["templateId"])
    assert retired["isActive"] is False
    assert retired["templateHash"] == v1["templateHash"]


@pytest.mark.anyio
async def test_an_existing_run_keeps_its_snapshot_after_a_new_version(
    stack, db, user, approver, audit_actions
) -> None:
    v1 = await stack.template_service.create("Snapshot manual case", _steps(), user)
    await stack.template_service.approve(
        v1["templateId"], user, "Approved for the test."
    )
    started = await stack.instance_service.start(
        template_id=v1["templateId"], case_input={"complainant": "A"}, user=user
    )
    instance_id = started["instance"]["instanceId"]
    snapshot = [step["name"] for step in started["instance"]["steps"]]

    v2 = await stack.template_service.create_version(v1["templateId"], user)
    changed = _steps()
    changed[0] = WorkflowStep(id="notice-1", name="A different notice", type="logic_condition", config={"expression": "subject != ''"})
    await stack.template_service.update(
        v2["templateId"], UpdateTemplateRequest(steps=changed), user
    )
    await stack.template_service.approve(v2["templateId"], approver, "Approved.")

    # The run keeps version 1 and its own steps; it still executes.
    detail = await stack.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )
    assert detail["instance"]["templateVersion"] == 1
    assert detail["instance"]["templateId"] == v1["templateId"]
    assert [step["name"] for step in detail["instance"]["steps"]] == snapshot
    assert detail["instance"]["status"] == "PAUSED"
    actions = await audit_actions(instance_id)
    assert actions.count(A.EXECUTION_STARTED.value) == 1
    assert A.EXECUTION_TEMPLATE_MODIFY_REJECTED.value not in actions
