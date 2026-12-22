"""C-SAM-P2 Workstream E — a run stays bound to the version it started with.

Gate 1 already protects the working copy *before* execution (P3.1). These tests
cover the period *after* execution has started:

* a newer approved version does not change a running execution,
* deactivating the source template does not stop a running execution,
* a restart resumes the original version, not the latest one,
* two runs started from different versions stay independent,
* an approved template cannot be edited in place, so its running copies cannot
  drift,
* a new approved version is only available to new executions.

Every test uses the real PostgreSQL checkpointer. A run that resumed from
memory would prove nothing about a restart.
"""

from __future__ import annotations

import pytest

from src.workflow.errors import WorkflowError
from src.workflow.schemas import UpdateTemplateRequest, WorkflowStep

pytestmark = pytest.mark.integration


def _steps(extra: bool = False) -> list[WorkflowStep]:
    steps = [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="ai-1",
            name="Summarise",
            type="llm_agent",
            config={"instruction": "Summarise the case."},
        ),
        WorkflowStep(
            id="send-1",
            name="Send the outcome",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]
    if extra:
        steps.insert(
            2,
            WorkflowStep(
                id="notice-2",
                name="Second notice",
                type="notification",
                config={},
            ),
        )
    return steps


async def _approved(template_service, name: str, user, *, extra: bool = False) -> dict:
    created = await template_service.create(name, _steps(extra=extra), user)
    return await template_service.approve(created["templateId"], user, "Approved.")


async def _second_version(template_service, source_id: str, user) -> dict:
    draft = await template_service.create_version(source_id, user)
    updated = await template_service.update(
        draft["templateId"], UpdateTemplateRequest(steps=_steps(extra=True)), user
    )
    return await template_service.approve(updated["templateId"], user, "Approved v2.")


def _ids(detail: dict) -> list[str]:
    return [str(step["id"]) for step in detail["instance"]["steps"]]


@pytest.mark.anyio
async def test_a_new_approved_version_does_not_change_a_running_execution(
    stack, user
) -> None:
    version_1 = await _approved(stack.template_service, "Version pin case", user)
    started = await stack.instance_service.start(
        template_id=version_1["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    original_ids = _ids(started)
    assert started["instance"]["templateVersion"] == 1
    assert "notice-2" not in original_ids

    version_2 = await _second_version(stack.template_service, version_1["templateId"], user)
    assert version_2["version"] == 2
    assert version_2["isActive"] is True
    # Approving v2 deactivates v1 for new starts. The running copy is unaffected.
    assert version_2["templateId"] != version_1["templateId"]

    paused = await stack.instance_service.respond(
        instance_id, approved=True, comments="Plan is fine.", user=user
    )
    assert paused["instance"]["templateVersion"] == 1
    assert paused["instance"]["templateId"] == version_1["templateId"]
    assert _ids(paused) == original_ids
    assert paused["pendingApproval"]["step"]["id"] == "gate_2"

    done = await stack.instance_service.respond(
        instance_id, approved=True, comments="Deliver it.", user=user
    )
    assert done["instance"]["status"] == "COMPLETED"
    assert done["instance"]["templateVersion"] == 1
    assert {run["stepId"] for run in done["stepRuns"]} == set(original_ids) | {
        "gate_1",
        "gate_2",
    }


@pytest.mark.anyio
async def test_a_new_approved_version_is_only_available_to_new_executions(
    stack, user
) -> None:
    version_1 = await _approved(stack.template_service, "Version gate case", user)
    started = await stack.instance_service.start(
        template_id=version_1["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]

    await _second_version(stack.template_service, version_1["templateId"], user)

    # v1 is approved but no longer active, so only v2 can start now.
    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.start(
            template_id=version_1["templateId"],
            case_input={"complainant": "B"},
            user=user,
        )
    assert refused.value.status_code == 409

    done = await stack.instance_service.respond(
        instance_id, approved=False, comments="Not needed.", user=user
    )
    assert done["instance"]["templateVersion"] == 1
    assert done["instance"]["finalStatus"] == "REJECTED_GATE1"


@pytest.mark.anyio
async def test_deactivating_the_source_template_does_not_stop_a_running_execution(
    stack, user
) -> None:
    version_1 = await _approved(stack.template_service, "Deactivation case", user)
    started = await stack.instance_service.start(
        template_id=version_1["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    original_ids = _ids(started)

    await stack.template_service.deactivate(version_1["templateId"], user)

    paused = await stack.instance_service.respond(
        instance_id, approved=True, comments="Plan is fine.", user=user
    )
    assert paused["instance"]["status"] == "PAUSED"
    assert _ids(paused) == original_ids

    done = await stack.instance_service.respond(
        instance_id, approved=True, comments="Deliver it.", user=user
    )
    assert done["instance"]["status"] == "COMPLETED"
    assert done["instance"]["templateVersion"] == 1


@pytest.mark.anyio
async def test_a_restarted_run_resumes_its_original_version_not_the_latest(
    stack, restart_stack, user
) -> None:
    version_1 = await _approved(stack.template_service, "Restart version case", user)
    started = await stack.instance_service.start(
        template_id=version_1["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    original_ids = _ids(started)

    paused = await stack.instance_service.respond(
        instance_id, approved=True, comments="Plan is fine.", user=user
    )
    assert paused["pendingApproval"]["step"]["id"] == "gate_2"

    # A newer version is approved while the run waits at Gate 2.
    await _second_version(stack.template_service, version_1["templateId"], user)

    async with restart_stack() as restarted:
        done = await restarted.instance_service.respond(
            instance_id, approved=True, comments="Deliver it.", user=user
        )

    assert done["instance"]["status"] == "COMPLETED"
    assert done["instance"]["templateVersion"] == 1
    assert _ids(done) == original_ids
    assert {run["stepId"] for run in done["stepRuns"]} == set(original_ids) | {
        "gate_1",
        "gate_2",
    }


@pytest.mark.anyio
async def test_two_runs_started_from_different_versions_stay_independent(
    stack, user
) -> None:
    version_1 = await _approved(stack.template_service, "Two version case", user)
    first = await stack.instance_service.start(
        template_id=version_1["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    first_id = first["instance"]["instanceId"]
    first_steps = _ids(first)

    version_2 = await _second_version(stack.template_service, version_1["templateId"], user)
    second = await stack.instance_service.start(
        template_id=version_2["templateId"],
        case_input={"complainant": "B"},
        user=user,
    )
    second_id = second["instance"]["instanceId"]
    second_steps = _ids(second)
    assert second["instance"]["templateVersion"] == 2
    assert "notice-2" in second_steps and "notice-2" not in first_steps

    await stack.instance_service.respond(
        first_id, approved=True, comments="Plan.", user=user
    )
    first_done = await stack.instance_service.respond(
        first_id, approved=True, comments="Deliver.", user=user
    )
    assert first_done["instance"]["templateVersion"] == 1
    assert _ids(first_done) == first_steps

    await stack.instance_service.respond(
        second_id, approved=True, comments="Plan.", user=user
    )
    second_done = await stack.instance_service.respond(
        second_id, approved=True, comments="Deliver.", user=user
    )
    assert second_done["instance"]["templateVersion"] == 2
    assert _ids(second_done) == second_steps


@pytest.mark.anyio
async def test_an_approved_template_cannot_be_edited_in_place_while_it_runs(
    stack, user
) -> None:
    version_1 = await _approved(stack.template_service, "Immutability case", user)
    started = await stack.instance_service.start(
        template_id=version_1["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    original_ids = _ids(started)

    with pytest.raises(WorkflowError) as refused:
        await stack.template_service.update(
            version_1["templateId"],
            UpdateTemplateRequest(steps=_steps(extra=True)),
            user,
        )
    assert refused.value.status_code == 409

    done = await stack.instance_service.respond(
        instance_id, approved=True, comments="Plan.", user=user
    )
    assert _ids(done) == original_ids
