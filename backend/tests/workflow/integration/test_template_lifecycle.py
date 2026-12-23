"""Priority 2 — template lifecycle against a real PostgreSQL database.

Covers manual creation and persistence, human approval/rejection, activation and
deactivation (which is what makes a template eligible for matching), and
versioning, including the version an existing run keeps.
"""

from __future__ import annotations

import pytest
from psycopg.rows import dict_row

from src.audit.catalogue import AuditAction
from src.audit.port import NullAuditLogger
from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.workflow.errors import WorkflowError
from src.workflow.instance_service import template_executable
from src.workflow.schemas import UpdateTemplateRequest, WorkflowStep, step_to_json
from src.workflow.template_service import TemplateService, compute_template_hash

pytestmark = pytest.mark.integration

A = AuditAction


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


async def _reviews(db, template_id: str) -> list[dict]:
    return await _fetch(
        db,
        "SELECT status, reviewed_by, comments FROM template_reviews "
        " WHERE template_id = %s ORDER BY created_at ASC, review_id ASC",
        (template_id,),
    )


async def _target_actions(db, template_id: str) -> list[str]:
    rows = await _fetch(
        db,
        "SELECT action FROM audit_events "
        " WHERE target_type = 'template' AND target_id = %s ORDER BY seq",
        (template_id,),
    )
    return [row["action"] for row in rows]


async def _templates_named(db, name: str) -> list[dict]:
    return await _fetch(
        db,
        "SELECT template_id, version, is_active FROM workflow_templates WHERE name = %s",
        (name,),
    )


class _ChooseLlm:
    """A model that always names one template id (the matching boundary)."""

    model_name = "chooser-stub"

    def __init__(self, template_id: str) -> None:
        self._template_id = template_id

    async def generate_json(self, *args, **kwargs) -> dict:
        return {"templateId": self._template_id, "confidence": 0.93, "intentLabel": "case"}

    async def generate_text(self, *args, **kwargs) -> str:
        return "stub text"


def _chooser(stack, db, template_id: str) -> TemplateService:
    return TemplateService(db, stack.templates, _ChooseLlm(template_id), NullAuditLogger())


async def _approved_draft(stack, db, user, approver, name: str) -> dict:
    """An AI-drafted template a person approved: PENDING rules no longer apply."""
    service = TemplateService(
        db, stack.templates, _DraftLlm(), AuditService(PostgresAuditRepository(db))
    )
    created = (await service.generate("Draft a refund workflow.", user))["template"]
    template_id = created["templateId"]
    await stack.template_service.update(
        template_id, UpdateTemplateRequest(name=name), user
    )
    return await stack.template_service.approve(template_id, approver, "Draft reviewed.")


async def _pending_draft(stack, db, user, name: str) -> dict:
    """A direct AI-draft row: still PENDING, so PENDING-only rules apply."""
    steps = [step_to_json(step) for step in _steps()]
    return await stack.templates.create(
        name=name,
        steps=steps,
        origin="AI_DRAFTED",
        created_by=user.user_id,
        review_status="PENDING",
        review_comments="AI draft awaiting operator review.",
        template_hash=compute_template_hash(steps),
    )


# ---------------------------------------------------------------------------
# 1. Manual creation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_manual_template_is_persisted_pending_inactive_and_version_1(
    stack, db, user
) -> None:
    template = await stack.template_service.create("Manual refund case", _steps(), user)
    template_id = template["templateId"]

    # Every new template starts PENDING and inactive: a person approves it
    # before it can be activated or run, whatever its origin.
    assert template["origin"] == "MANUAL"
    assert template["reviewStatus"] == "PENDING"
    assert template["isActive"] is False
    assert template["version"] == 1
    assert template["basedOnVersion"] is None
    assert template["createdBy"] == user.user_id
    assert template["reviewedBy"] is None
    assert len(template["templateHash"]) == 64
    assert [step["id"] for step in template["steps"]] == ["notice-1", "doc-1", "send-1"]

    rows = await _fetch(
        db,
        "SELECT version, origin, is_active, template_hash, created_by, based_on_version "
        "  FROM workflow_templates WHERE template_id = %s",
        (template_id,),
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["version"] == 1
    assert row["origin"] == "MANUAL"
    assert row["is_active"] is False
    assert row["created_by"] == user.user_id
    assert row["based_on_version"] is None
    assert row["template_hash"] == template["templateHash"]

    reviews = await _reviews(db, template_id)
    assert [review["status"] for review in reviews] == ["PENDING"]
    assert reviews[0]["reviewed_by"] is None
    assert reviews[0]["comments"] == "Manual template awaiting operator approval."

    # The returned data is exactly what was persisted, and still PENDING.
    stored = await stack.template_service.get(template_id)
    assert stored["templateHash"] == template["templateHash"]
    assert stored["reviewStatus"] == "PENDING"
    assert stored["isActive"] is False
    assert [review["status"] for review in stored["reviews"]] == ["PENDING"]

    assert await _target_actions(db, template_id) == [A.TEMPLATE_CREATED.value]


@pytest.mark.anyio
async def test_a_manual_template_is_edited_while_pending_then_approved_and_activated(
    stack, db, user, approver
) -> None:
    created = await stack.template_service.create("Editable manual case", _steps(), user)
    template_id = created["templateId"]

    with pytest.raises(WorkflowError) as refuses_activate:
        await stack.template_service.activate(template_id, approver)
    assert refuses_activate.value.status_code == 409

    # A PENDING manual template may still change; the change keeps it PENDING.
    changed = _steps()
    changed[0] = WorkflowStep(id="notice-1", name="Notify twice", type="logic_condition", config={"expression": "subject != ''"})
    edited = await stack.template_service.update(
        template_id, UpdateTemplateRequest(steps=changed), user
    )
    assert edited["reviewStatus"] == "PENDING"
    assert edited["isActive"] is False
    assert edited["templateHash"] != created["templateHash"]

    # Approval is the only path to an active template, and it activates it.
    approved = await stack.template_service.approve(template_id, approver, "Looks right.")
    assert approved["reviewStatus"] == "APPROVED"
    assert approved["isActive"] is True
    assert approved["reviewedBy"] == approver.user_id

    started = await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=user
    )
    assert started["instance"]["status"] == "PAUSED"
    assert started["pendingApproval"]["step"]["id"] == "gate_1"


@pytest.mark.anyio
async def test_manual_creation_refuses_a_business_rule_violation_and_persists_nothing(
    stack, db, user
) -> None:
    # Send before the document: Gmail must close the flow.
    steps = [
        WorkflowStep(
            id="send-1",
            name="Send",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
        WorkflowStep(
            id="doc-1",
            name="Write after",
            type="document",
            config={"title": "Letter"},
        ),
    ]

    with pytest.raises(WorkflowError) as refused:
        await stack.template_service.create("Broken flow", steps, user)

    assert refused.value.status_code == 422
    issues = {issue["rule"] for issue in refused.value.details["businessRules"]}
    assert "terminal-last" in issues
    assert await _templates_named(db, "Broken flow") == []

    # A whitespace-only name is a business-rule refusal (422), never the DB
    # CHECK violation a raw insert would raise.
    with pytest.raises(WorkflowError) as blank:
        await stack.template_service.create("   ", _steps(), user)
    assert blank.value.status_code == 422
    assert {issue["rule"] for issue in blank.value.details["businessRules"]} == {
        "name-required"
    }
    assert await _templates_named(db, "") == []


# ---------------------------------------------------------------------------
# 2. Approval and rejection
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_approving_a_pending_template_activates_it(stack, db, user, approver) -> None:
    # develop approves a manual template on save, so only an AI draft is left
    # PENDING and is the one a person has to approve here.
    service = TemplateService(
        db, stack.templates, _DraftLlm(), AuditService(PostgresAuditRepository(db))
    )
    created = (await service.generate("Draft a refund workflow.", user))["template"]
    template_id = created["templateId"]
    assert created["reviewStatus"] == "PENDING"
    assert created["isActive"] is False

    approved = await stack.template_service.approve(
        template_id, approver, "The steps are right."
    )

    assert approved["reviewStatus"] == "APPROVED"
    assert approved["isActive"] is True
    assert approved["reviewedBy"] == approver.user_id
    assert approved["reviewComments"] == "The steps are right."

    reviews = await _reviews(db, template_id)
    assert [review["status"] for review in reviews] == ["PENDING", "APPROVED"]
    assert reviews[-1]["reviewed_by"] == approver.user_id

    assert await _target_actions(db, template_id) == [
        A.TEMPLATE_CREATED.value,
        A.AI_TEMPLATE_DRAFTED.value,
        A.TEMPLATE_APPROVED.value,
    ]

    candidates = await stack.template_service.list(
        {"is_active": "true", "status": "APPROVED"}
    )
    assert template_id in {item["templateId"] for item in candidates}

    with pytest.raises(WorkflowError) as again:
        await stack.template_service.approve(template_id, approver, "Again.")
    assert again.value.status_code == 409


@pytest.mark.anyio
async def test_a_rejected_template_stays_inactive_and_cannot_be_activated_or_run(
    stack, db, user, approver
) -> None:
    # A manual template is approved on save (develop), so rejection is exercised
    # on the one draft that still waits for a person: an AI draft.
    service = TemplateService(
        db, stack.templates, _DraftLlm(), AuditService(PostgresAuditRepository(db))
    )
    created = (await service.generate("Draft a rejected refund workflow.", user))["template"]
    template_id = created["templateId"]

    rejected = await stack.template_service.reject(
        template_id, approver, "It needs a validation step."
    )

    assert rejected["reviewStatus"] == "REJECTED"
    assert rejected["isActive"] is False
    assert rejected["reviewComments"] == "It needs a validation step."
    assert [review["status"] for review in await _reviews(db, template_id)] == [
        "PENDING",
        "REJECTED",
    ]
    assert await _target_actions(db, template_id) == [
        A.TEMPLATE_CREATED.value,
        A.AI_TEMPLATE_DRAFTED.value,
        A.TEMPLATE_REJECTED.value,
    ]

    # It can never run, never be activated, and never be approved.
    assert template_executable(rejected) is False
    with pytest.raises(WorkflowError) as refuses_start:
        await stack.instance_service.start(
            template_id=template_id, case_input={"complainant": "A"}, user=user
        )
    assert refuses_start.value.status_code == 409
    with pytest.raises(WorkflowError) as refuses_activate:
        await stack.template_service.activate(template_id, approver)
    assert refuses_activate.value.status_code == 409
    with pytest.raises(WorkflowError) as refuses_approve:
        await stack.template_service.approve(template_id, approver, None)
    assert refuses_approve.value.status_code == 409

    # A rejection needs a reason, and the stored row is unchanged by that refusal.
    other = await _pending_draft(stack, db, user, "Rejected without reason")
    with pytest.raises(WorkflowError) as reason:
        await stack.template_service.reject(other["templateId"], approver, "   ")
    assert reason.value.status_code == 422
    assert (await stack.template_service.get(other["templateId"]))["reviewStatus"] == "PENDING"

    # Editing a rejected draft re-submits it for review, still inactive.
    resubmitted = await stack.template_service.update(
        template_id, UpdateTemplateRequest(name="Rejected case (edited)"), user
    )
    assert resubmitted["reviewStatus"] == "PENDING"
    assert resubmitted["isActive"] is False
    assert resubmitted["name"] == "Rejected case (edited)"


class _DraftLlm:
    """A drafter stub: the model returns one complete, valid draft."""

    model_name = "drafter-stub"

    DRAFT = {
        "name": "AI leave reply",
        "steps": [
            {
                "id": "notice-1",
                "name": "Notify the requester",
                "type": "notification",
                "description": "",
                "config": {},
                "config": {},
            },
            {
                "id": "doc-1",
                "name": "Write the decision",
                "type": "document",
                "description": "",
                "config": {"title": "Leave decision"},
            },
            {
                "id": "send-1",
                "name": "Send the decision",
                "type": "gmail",
                "description": "",
                # The request states no address, so the draft lets the AI name
                # the recipient at run time (Gate 2 still checks it).
                "config": {"recipientMode": "ai"},
            },
        ],
    }

    async def generate_json(self, *args, **kwargs) -> dict:
        return self.DRAFT

    async def generate_text(self, *args, **kwargs) -> str:
        return "stub text"


@pytest.mark.anyio
async def test_a_generated_draft_is_persisted_pending_until_a_person_approves(
    stack, db, user, approver
) -> None:
    service = TemplateService(
        db,
        stack.templates,
        _DraftLlm(),
        AuditService(PostgresAuditRepository(db)),
    )

    result = await service.generate(
        "Draft a workflow that reviews a leave application and writes the reply.", user
    )
    template = result["template"]
    template_id = template["templateId"]

    assert template["origin"] == "AI_DRAFTED"
    assert template["reviewStatus"] == "PENDING"
    assert template["isActive"] is False
    assert template["version"] == 1
    assert len(template["templateHash"]) == 64
    assert template["createdBy"] == user.user_id

    rows = await _fetch(
        db,
        "SELECT origin, version, is_active FROM workflow_templates "
        " WHERE template_id = %s",
        (template_id,),
    )
    assert rows[0] == {"origin": "AI_DRAFTED", "version": 1, "is_active": False}
    assert await _reviews(db, template_id) == [
        {
            "status": "PENDING",
            "reviewed_by": None,
            "comments": "AI draft awaiting operator review.",
        }
    ]

    # The AI's own events are part of that run's lineage and never a decision.
    actions = await _target_actions(db, template_id)
    assert actions == [A.TEMPLATE_CREATED.value, A.AI_TEMPLATE_DRAFTED.value]
    assert A.TEMPLATE_APPROVED.value not in actions

    # It is not runnable, not a candidate, and the model naming it changes nothing.
    assert template_executable(template) is False
    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.start(
            template_id=template_id, case_input={"complainant": "A"}, user=user
        )
    assert refused.value.status_code == 409
    preview = await _chooser(stack, db, template_id).preview("Leave application")
    assert preview.get("templateId") != template_id

    approved = await stack.template_service.approve(
        template_id, approver, "A person read the draft."
    )
    assert approved["reviewStatus"] == "APPROVED"
    assert approved["isActive"] is True
    assert await _target_actions(db, template_id) == [
        A.TEMPLATE_CREATED.value,
        A.AI_TEMPLATE_DRAFTED.value,
        A.TEMPLATE_APPROVED.value,
    ]


@pytest.mark.anyio
async def test_an_ai_drafted_template_stays_pending_inactive_until_approved(
    stack, db, user, approver, fresh_candidates
) -> None:
    steps = [step_to_json(step) for step in _steps()]
    template = await stack.templates.create(
        name="AI drafted case",
        steps=steps,
        origin="AI_DRAFTED",
        created_by=user.user_id,
        review_status="PENDING",
        review_comments="AI draft awaiting operator review.",
        template_hash=compute_template_hash(steps),
    )
    template_id = template["templateId"]

    assert template["origin"] == "AI_DRAFTED"
    assert template["reviewStatus"] == "PENDING"
    assert template["isActive"] is False
    assert template_executable(template, run_once=False) is False

    # A PENDING draft is not a candidate, cannot be matched, and cannot start.
    candidates = await stack.template_service.list(
        {"is_active": "true", "status": "APPROVED"}
    )
    assert template_id not in {item["templateId"] for item in candidates}
    preview = await _chooser(stack, db, template_id).preview(
        "Notify the case and send the decision"
    )
    # Even when the model names it, a PENDING draft is never the selection.
    assert preview.get("templateId") != template_id
    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.start(
            template_id=template_id, case_input={"complainant": "A"}, user=user
        )
    assert refused.value.status_code == 409

    # A person approving it is the only way it becomes active and matchable.
    approved = await stack.template_service.approve(
        template_id, approver, "Draft reviewed."
    )
    assert approved["reviewStatus"] == "APPROVED"
    assert approved["isActive"] is True
    matched = await _chooser(stack, db, template_id).preview(
        "Notify the case and send the decision"
    )
    assert matched["matched"] is True
    assert matched["templateId"] == template_id
    assert matched["templateVersion"] == 1


# ---------------------------------------------------------------------------
# 3. Activation and deactivation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_deactivation_removes_a_template_from_matching_and_from_new_runs(
    stack, db, user, approver
) -> None:
    created = await stack.template_service.create("Deactivatable case", _steps(), user)
    template_id = created["templateId"]
    await stack.template_service.approve(template_id, approver, "Approved for the test.")

    deactivated = await stack.template_service.deactivate(template_id, approver)

    assert deactivated["isActive"] is False
    assert deactivated["reviewStatus"] == "APPROVED"
    assert await _target_actions(db, template_id) == [
        A.TEMPLATE_CREATED.value,
        A.TEMPLATE_APPROVED.value,
        A.TEMPLATE_DEACTIVATED.value,
    ]

    candidates = await stack.template_service.list(
        {"is_active": "true", "status": "APPROVED"}
    )
    assert template_id not in {item["templateId"] for item in candidates}
    preview = await _chooser(stack, db, template_id).preview(
        "Notify the case and send the decision"
    )
    # Even when the model names it, an inactive template is never selected.
    assert preview.get("templateId") != template_id

    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.start(
            template_id=template_id, case_input={"complainant": "A"}, user=user
        )
    assert refused.value.status_code == 409

    # Only an APPROVED template may be activated again, and it then runs.
    reactivated = await stack.template_service.activate(template_id, approver)
    assert reactivated["isActive"] is True
    assert await _target_actions(db, template_id) == [
        A.TEMPLATE_CREATED.value,
        A.TEMPLATE_APPROVED.value,
        A.TEMPLATE_DEACTIVATED.value,
        A.TEMPLATE_ACTIVATED.value,
    ]
    started = await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=user
    )
    assert started["instance"]["status"] == "PAUSED"
    assert started["pendingApproval"]["step"]["id"] == "gate_1"


# ---------------------------------------------------------------------------
# 4. Versioning
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_new_version_increments_and_preserves_the_approved_row(
    stack, db, user, approver
) -> None:
    # A manual copy would be approved on save; an approved AI draft keeps the
    # PENDING-on-new-version rule this test is about.
    v1 = await _approved_draft(stack, db, user, approver, "Versioned case")

    v2 = await stack.template_service.create_version(v1["templateId"], user)

    assert v2["version"] == 2
    assert v2["basedOnVersion"] == 1
    assert v2["reviewStatus"] == "PENDING"
    assert v2["isActive"] is False
    assert v2["templateId"] != v1["templateId"]
    # The hash identifies content, so an unchanged copy keeps it.
    assert v2["templateHash"] == v1["templateHash"]

    # The approved row is untouched until the new version is approved.
    old = await stack.template_service.get(v1["templateId"])
    assert old["version"] == 1
    assert old["reviewStatus"] == "APPROVED"
    assert old["isActive"] is True
    assert old["templateHash"] == v1["templateHash"]

    versions = await stack.template_service.versions(v1["templateId"])
    assert [(item["version"], item["templateId"]) for item in versions] == [
        (2, v2["templateId"]),
        (1, v1["templateId"]),
    ]

    # Approving v2 retires v1, but never deletes it.
    await stack.template_service.approve(v2["templateId"], approver, "Version two.")
    retired = await stack.template_service.get(v1["templateId"])
    assert retired["version"] == 1
    assert retired["reviewStatus"] == "APPROVED"
    assert retired["isActive"] is False

    rows = await _fetch(
        db,
        "SELECT version, is_active FROM workflow_templates "
        " WHERE name = %s ORDER BY version",
        ("Versioned case",),
    )
    assert [(row["version"], row["is_active"]) for row in rows] == [(1, False), (2, True)]

    # A third version starts from the second and keeps increasing.
    v3 = await stack.template_service.create_version(v2["templateId"], user)
    assert v3["version"] == 3
    assert v3["basedOnVersion"] == 2
    assert [item["version"] for item in await stack.template_service.versions(
        v1["templateId"]
    )] == [3, 2, 1]

    # A PENDING template cannot be versioned, and an approved one cannot be edited.
    with pytest.raises(WorkflowError) as pending:
        await stack.template_service.create_version(v3["templateId"], user)
    assert pending.value.status_code == 409
    with pytest.raises(WorkflowError) as immutable:
        await stack.template_service.update(
            v1["templateId"], UpdateTemplateRequest(name="Edited"), user
        )
    assert immutable.value.status_code == 409


@pytest.mark.anyio
async def test_an_existing_run_keeps_the_template_version_it_started_with(
    stack, db, user, approver
) -> None:
    v1 = await _approved_draft(stack, db, user, approver, "Retained version")
    started = await stack.instance_service.start(
        template_id=v1["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    assert started["instance"]["templateVersion"] == 1
    assert started["instance"]["templateId"] == v1["templateId"]

    v2 = await stack.template_service.create_version(v1["templateId"], user)
    await stack.template_service.approve(v2["templateId"], approver, "Version two.")

    # The run that already started still points at version 1 and its row.
    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["templateVersion"] == 1
    assert detail["instance"]["templateId"] == v1["templateId"]
    assert detail["instance"]["status"] == "PAUSED"

    rows = await _fetch(
        db,
        "SELECT template_id, template_version, template_name FROM workflow_instances "
        " WHERE instance_id = %s",
        (instance_id,),
    )
    assert str(rows[0]["template_id"]) == v1["templateId"]
    assert rows[0]["template_version"] == 1
    assert rows[0]["template_name"] == "Retained version"

    # The retired version starts no new run; the active one still does.
    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.start(
            template_id=v1["templateId"],
            case_input={"complainant": "B"},
            user=user,
        )
    assert refused.value.status_code == 409
    fresh = await stack.instance_service.start(
        template_id=v2["templateId"],
        case_input={"complainant": "B"},
        user=user,
    )
    assert fresh["instance"]["templateVersion"] == 2
    assert fresh["instance"]["templateId"] == v2["templateId"]


@pytest.mark.anyio
async def test_a_draft_that_breaks_a_rule_can_be_rejected_but_not_approved(
    stack, db, user, approver
) -> None:
    created = await stack.template_service.create("Draft without recipient", _steps(), user)
    template_id = created["templateId"]
    # An older draft can predate a rule, so the stored steps are changed directly.
    async with db.connection() as conn:
        await conn.execute(
            "UPDATE workflow_templates SET steps = jsonb_set(steps, '{2,config}', '{}'::jsonb) "
            " WHERE template_id = %s",
            (template_id,),
        )

    with pytest.raises(WorkflowError) as refused:
        await stack.template_service.approve(template_id, approver, None)
    assert refused.value.status_code == 422

    rejected = await stack.template_service.reject(template_id, approver, "No recipient.")
    assert rejected["reviewStatus"] == "REJECTED"
    assert rejected["isActive"] is False
    assert (await _target_actions(db, template_id))[-1] == A.TEMPLATE_REJECTED.value


# ---------------------------------------------------------------------------
# 5. Deactivation is an approved-only transition (P3.2 F6)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_pending_or_rejected_template_cannot_be_deactivated(
    stack, db, user, approver
) -> None:
    pending = await stack.template_service.create("Pending deactivate case", _steps(), user)
    template_id = pending["templateId"]

    with pytest.raises(WorkflowError) as refused_pending:
        await stack.template_service.deactivate(template_id, user)
    assert refused_pending.value.status_code == 409
    assert refused_pending.value.details["reviewStatus"] == "PENDING"

    stored = await stack.template_service.get(template_id)
    assert stored["isActive"] is False
    assert stored["reviewStatus"] == "PENDING"
    assert A.TEMPLATE_DEACTIVATED.value not in await _target_actions(db, template_id)

    await stack.template_service.reject(template_id, approver, "Needs work.")
    with pytest.raises(WorkflowError) as refused_rejected:
        await stack.template_service.deactivate(template_id, user)
    assert refused_rejected.value.status_code == 409
    assert refused_rejected.value.details["reviewStatus"] == "REJECTED"
    assert A.TEMPLATE_DEACTIVATED.value not in await _target_actions(db, template_id)


@pytest.mark.anyio
async def test_deactivation_does_not_change_a_run_that_already_started(
    stack, db, user, approver
) -> None:
    created = await stack.template_service.create("Running during deactivation", _steps(), user)
    template_id = created["templateId"]
    await stack.template_service.approve(template_id, approver, "Approved.")
    started = await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=user
    )
    instance_id = started["instance"]["instanceId"]
    snapshot = started["instance"]["steps"]

    await stack.template_service.deactivate(template_id, approver)

    # The paused run keeps its own snapshot and still reaches Gate 2.
    detail = await stack.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )
    assert detail["pendingApproval"]["step"]["id"] == "gate_2"
    assert detail["instance"]["steps"] == snapshot
    assert detail["instance"]["templateVersion"] == 1

    # But no new run may start from the deactivated template.
    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.start(
            template_id=template_id, case_input={"complainant": "B"}, user=user
        )
    assert refused.value.status_code == 409
