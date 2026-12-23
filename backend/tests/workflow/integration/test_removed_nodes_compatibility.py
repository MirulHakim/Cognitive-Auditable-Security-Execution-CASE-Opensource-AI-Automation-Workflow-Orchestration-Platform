"""Removed workflow nodes stay stored but never match, edit or execute."""

from __future__ import annotations

import pytest

from src.workflow.errors import WorkflowError
from src.workflow.schemas import UpdateTemplateRequest
from src.workflow.template_service import compute_template_hash

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


async def _legacy_template(stack, db, user, *, approve: bool = True) -> str:
    steps = [
        {
            "id": "check-1",
            "name": "Validate the details",
            "type": "validation",
            "description": "",
            "config": {"requiredFields": ["location"]},
            "position": {"x": 80, "y": 80},
        },
        {
            "id": "review-1",
            "name": "Human sign-off",
            "type": "review",
            "description": "",
            "config": {},
            "position": {"x": 80, "y": 260},
        },
    ]
    created = await stack.templates.create(
        name="Legacy removed-node workflow",
        steps=steps,
        origin="MANUAL",
        created_by=user.user_id,
        review_status="APPROVED" if approve else "PENDING",
        review_comments=(
            "Approved before the nodes were removed." if approve else "Legacy draft."
        ),
        template_hash="a" * 64,
    )
    template_id = created["templateId"]
    if approve:
        async with db.connection() as conn:
            await conn.execute(
                "UPDATE workflow_templates SET is_active = TRUE "
                "WHERE template_id = %s::uuid",
                (template_id,),
            )
    return template_id


async def test_legacy_template_is_filtered_out_of_matcher_candidates(
    stack, db, user
) -> None:
    template_id = await _legacy_template(stack, db, user)

    candidates = await stack.template_service._candidates()

    assert template_id not in {row["templateId"] for row in candidates}
    # The row and its review history stay intact, visible and untouched.
    stored = await stack.template_service.get(template_id)
    assert stored["name"] == "Legacy removed-node workflow"
    assert [step["type"] for step in stored["steps"]] == ["validation", "review"]
    assert stored["reviewStatus"] == "APPROVED"


async def test_paused_legacy_run_fails_at_a_removed_step_with_unsupported_step(
    stack, user, approved_template
) -> None:
    started = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    assert started["instance"]["status"] == "PAUSED"
    assert started["pendingApproval"]["step"]["id"] == "gate_1"

    # Simulate a run stored before the nodes were removed: it waits at Gate 1
    # with a legacy working copy and a matching approved hash.
    legacy_steps = [
        {
            "id": "check-1",
            "name": "Validate the details",
            "type": "validation",
            "description": "",
            "config": {"requiredFields": ["location"]},
        },
        {
            "id": "review-1",
            "name": "Human sign-off",
            "type": "review",
            "description": "",
            "config": {},
        },
    ]
    await stack.instances.update_working_copy(
        instance_id,
        steps=legacy_steps,
        content_hash=compute_template_hash(legacy_steps),
        revision=1,
    )

    result = await stack.instance_service.respond(
        instance_id,
        approved=True,
        comments="Approved legacy copy.",
        user=user,
    )

    assert result["instance"]["status"] == "FAILED"
    assert result["instance"]["failureCode"] == "UNSUPPORTED_STEP"
    run = next(item for item in result["stepRuns"] if item["stepId"] == "check-1")
    assert run["status"] == "FAILED"
    assert run["result"]["reason"] == "UNSUPPORTED_STEP"
    assert "Validation Check" in run["result"]["message"]
    assert all(item["stepId"] != "review-1" for item in result["stepRuns"])


async def test_legacy_template_is_filtered_from_passed_selector_candidates(
    stack, db, user
) -> None:
    template_id = await _legacy_template(stack, db, user)
    stored = await stack.template_service.get(template_id)

    result = await stack.template_service.match_candidates(
        "Validate this legacy workflow request", [stored], selection_values={}
    )

    assert result["matched"] is False
    assert result.get("templateId") is None


async def test_legacy_template_start_is_refused_with_actionable_error(
    stack, db, user
) -> None:
    template_id = await _legacy_template(stack, db, user)

    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.start(
            template_id=template_id,
            case_input={"subject": "Refund"},
            user=user,
        )

    assert refused.value.status_code == 422
    assert refused.value.code == "UNPROCESSABLE"
    assert "Validation Check" in refused.value.message
    assert "Human Review" in refused.value.message
    assert "Remove it or create a new workflow using supported steps." in refused.value.message
    details = refused.value.details
    assert details["reasonCode"] == "UNSUPPORTED_STEP"
    assert {item["type"] for item in details["unsupportedSteps"]} == {
        "validation",
        "review",
    }
    async with db.connection() as conn:
        cursor = await conn.execute(
            "SELECT count(*) FROM workflow_instances WHERE template_id = %s::uuid",
            (template_id,),
        )
        row = await cursor.fetchone()
    assert row[0] == 0


async def test_legacy_template_edit_is_refused_and_stored_steps_stay(
    stack, db, user
) -> None:
    template_id = await _legacy_template(stack, db, user, approve=False)

    with pytest.raises(WorkflowError) as refused:
        await stack.template_service.update(
            template_id, UpdateTemplateRequest(name="Renamed legacy workflow"), user
        )

    assert refused.value.status_code == 422
    rules = refused.value.details["businessRules"]
    assert any(issue["rule"] == "removed-node" for issue in rules)
    stored = await stack.template_service.get(template_id)
    assert stored["name"] == "Legacy removed-node workflow"
    assert [step["type"] for step in stored["steps"]] == ["validation", "review"]
