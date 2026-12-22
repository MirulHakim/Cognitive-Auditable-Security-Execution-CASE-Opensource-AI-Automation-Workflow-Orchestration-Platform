"""Start Node — duplicate-start guard against real PostgreSQL.

Design revision 4 §2: Option B. One active manual run (`WEB_APP`) per operator
per template. `RUNNING` and `PAUSED` block; every terminal status does not.

Every test asserts the persisted row count. A 409 alone does not prove the
guard, and a mocked database cannot prove the advisory lock.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import pytest
from psycopg.rows import dict_row

from src.security.models import CurrentUser
from src.workflow.errors import WorkflowError
from src.workflow.schemas import WorkflowStep

pytestmark = pytest.mark.integration


async def _count(db, template_id: str, created_by: str, source: str = "WEB_APP") -> int:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT count(*) AS total FROM workflow_instances "
                " WHERE template_id = %s AND created_by = %s AND source = %s",
                (template_id, created_by, source),
            )
            row = await cur.fetchone()
            return int(row["total"])


async def _set_status(db, instance_id: str, status: str, *, closed: bool) -> None:
    """Seed a lifecycle state directly; the engine's own tests cover the paths."""
    async with db.connection() as conn:
        await conn.execute(
            "UPDATE workflow_instances "
            "   SET status = %s, closed_at = CASE WHEN %s THEN now() ELSE NULL END "
            " WHERE instance_id = %s",
            (status, closed, instance_id),
        )


async def _seed_active_run(
    db,
    template_id: str,
    created_by: str | None,
    status: str,
    *,
    later_seconds: int = 1,
) -> str:
    """Copy one real row so a second active row exists without the API.

    Design §12 test 16/17: seed the rows in the isolated test database, never
    from production data. A later `created_at` makes the newest row known.
    """
    instance_id = str(uuid4())
    async with db.connection() as conn:
        await conn.execute(
            "INSERT INTO workflow_instances "
            " (instance_id, template_id, historical_template_id, template_lineage_id, "
            "  template_name, template_version, steps, input, "
            "  status, source, created_by, created_at, updated_at) "
            " SELECT %s, template_id, COALESCE(historical_template_id, template_id), "
            "        template_lineage_id, template_name, template_version, steps, "
            "        '{}'::jsonb, %s, 'WEB_APP', %s, "
            "        now() + make_interval(secs => %s), now() + make_interval(secs => %s) "
            "   FROM workflow_instances WHERE template_id = %s LIMIT 1",
            (
                instance_id,
                status,
                created_by,
                later_seconds,
                later_seconds,
                template_id,
            ),
        )
    return instance_id


async def _audit_count(db) -> int:
    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT count(*) FROM audit_events")
            row = await cur.fetchone()
    return int(row[0])


async def _second_template(stack, user: CurrentUser, name: str) -> dict[str, Any]:
    created = await stack.template_service.create(
        name,
        [
            WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
            WorkflowStep(id="ai-1", name="Summarise", type="llm_agent"),
        ],
        user,
    )
    return await stack.template_service.approve(created["templateId"], user, "Approved.")


@pytest.mark.anyio
async def test_a_second_start_is_refused_and_no_row_is_added(
    stack, db, user, approved_template
) -> None:
    template_id = approved_template["templateId"]
    first = await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=user
    )
    active_id = first["instance"]["instanceId"]

    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.start(
            template_id=template_id, case_input={"complainant": "B"}, user=user
        )

    assert refused.value.status_code == 409
    assert refused.value.code == "CONFLICT"
    assert refused.value.details == {
        "activeInstanceId": active_id,
        "activeCount": 1,
        "instanceStatus": "PAUSED",
        "templateId": template_id,
    }
    assert await _count(db, template_id, user.user_id) == 1


@pytest.mark.anyio
async def test_a_different_operator_may_run_the_same_template(
    stack, db, user, approver, approved_template
) -> None:
    template_id = approved_template["templateId"]
    await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=user
    )
    await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "B"}, user=approver
    )

    assert await _count(db, template_id, user.user_id) == 1
    assert await _count(db, template_id, approver.user_id) == 1


@pytest.mark.anyio
async def test_concurrent_starts_from_one_operator_create_one_row(
    stack, db, user, approved_template
) -> None:
    template_id = approved_template["templateId"]

    async def start(label: str):
        return await stack.instance_service.start(
            template_id=template_id, case_input={"complainant": label}, user=user
        )

    results = await asyncio.gather(start("Left"), start("Right"), return_exceptions=True)
    successes = [item for item in results if isinstance(item, dict)]
    refusals = [item for item in results if isinstance(item, WorkflowError)]

    assert len(successes) == 1
    assert len(refusals) == 1
    # The refusal came from this guard, not from the primary key.
    assert refusals[0].details["activeInstanceId"] == successes[0]["instance"]["instanceId"]
    assert await _count(db, template_id, user.user_id) == 1


@pytest.mark.anyio
async def test_a_running_row_blocks_the_next_start(stack, db, user, approved_template) -> None:
    template_id = approved_template["templateId"]
    first = await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=user
    )
    await _set_status(db, first["instance"]["instanceId"], "RUNNING", closed=False)

    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.start(
            template_id=template_id, case_input={"complainant": "B"}, user=user
        )

    assert refused.value.details["instanceStatus"] == "RUNNING"
    assert await _count(db, template_id, user.user_id) == 1


@pytest.mark.anyio
async def test_terminal_statuses_do_not_block(stack, db, user, approved_template) -> None:
    template_id = approved_template["templateId"]
    started = await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=user
    )
    # Use the id the call returned, not a list order: two rows may share a
    # timestamp, and the test must never depend on that tie.
    current = started["instance"]["instanceId"]
    for status in ("COMPLETED", "REJECTED", "CANCELLED", "FAILED"):
        await _set_status(db, current, status, closed=True)
        started = await stack.instance_service.start(
            template_id=template_id, case_input={"complainant": status}, user=user
        )
        current = started["instance"]["instanceId"]

    # One original row plus one row per terminal status.
    assert await _count(db, template_id, user.user_id) == 5


@pytest.mark.anyio
async def test_a_terminal_row_without_closed_at_does_not_block(
    stack, db, user, approved_template
) -> None:
    """Legacy rows predate `closed_at`; `status` alone must decide (§2)."""
    template_id = approved_template["templateId"]
    first = await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=user
    )
    await _set_status(db, first["instance"]["instanceId"], "CANCELLED", closed=False)

    await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "B"}, user=user
    )
    assert await _count(db, template_id, user.user_id) == 2


@pytest.mark.anyio
async def test_run_once_does_not_bypass_the_guard(stack, db, user, approved_template) -> None:
    """§3: `runOnce` is client-supplied, so it is never an exemption."""
    template_id = approved_template["templateId"]
    await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=user
    )

    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.start(
            template_id=template_id,
            case_input={"complainant": "B"},
            user=user,
            run_once=True,
            instance_id=str(uuid4()),
        )

    assert refused.value.status_code == 409
    assert await _count(db, template_id, user.user_id) == 1


@pytest.mark.anyio
async def test_an_ingress_source_is_not_affected(
    stack, db, user, approved_template
) -> None:
    """The predicate is `WEB_APP` only, so ingress channels still start (§2)."""
    template_id = approved_template["templateId"]
    await stack.instance_service.start(
        template_id=template_id,
        case_input={"complainant": "A"},
        user=user,
        source="GMAIL",
    )
    await stack.instance_service.start(
        template_id=template_id,
        case_input={"complainant": "B"},
        user=user,
        source="GMAIL",
    )

    assert await _count(db, template_id, user.user_id, source="GMAIL") == 2
    assert await _count(db, template_id, user.user_id) == 0


@pytest.mark.anyio
async def test_a_second_template_for_the_same_operator_is_not_blocked(
    stack, db, user, approved_template
) -> None:
    await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    other = await _second_template(stack, user, "Second case")
    await stack.instance_service.start(
        template_id=other["templateId"], case_input={"complainant": "B"}, user=user
    )

    assert await _count(db, other["templateId"], user.user_id) == 1


@pytest.mark.anyio
async def test_two_existing_active_rows_return_the_newest_and_count_two(
    stack, db, user, approved_template
) -> None:
    """Design §12 test 16: duplicate rows already exist before the guard."""
    template_id = approved_template["templateId"]
    await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=user
    )
    newest = await _seed_active_run(db, template_id, user.user_id, "RUNNING")

    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.start(
            template_id=template_id, case_input={"complainant": "B"}, user=user
        )

    assert refused.value.status_code == 409
    assert refused.value.details["activeInstanceId"] == newest
    assert refused.value.details["activeCount"] == 2
    assert refused.value.details["instanceStatus"] == "RUNNING"
    # The refusal inserted nothing: the two seeded rows are still all there is.
    assert await _count(db, template_id, user.user_id) == 2


@pytest.mark.anyio
async def test_a_null_owner_run_never_blocks_or_names_another_operator(
    stack, db, user, approver, approved_template
) -> None:
    """Design §12 test 17: a deleted operator's run belongs to nobody."""
    template_id = approved_template["templateId"]
    # A real row first, so the seed can copy its required columns.
    await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=approver
    )
    orphan = await _seed_active_run(db, template_id, None, "RUNNING")

    started = await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "B"}, user=user
    )
    assert started["instance"]["instanceId"] != orphan
    assert await _count(db, template_id, user.user_id) == 1

    # The next refusal names the caller's own run, never the NULL-owner row.
    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.start(
            template_id=template_id, case_input={"complainant": "C"}, user=user
        )
    assert refused.value.details["activeInstanceId"] == started["instance"]["instanceId"]
    assert refused.value.details["activeCount"] == 1


@pytest.mark.anyio
async def test_a_refused_start_writes_no_instance_and_no_audit_event(
    stack, db, user, approved_template
) -> None:
    """Design §9: a refusal creates no execution and no audit event."""
    template_id = approved_template["templateId"]
    await stack.instance_service.start(
        template_id=template_id, case_input={"complainant": "A"}, user=user
    )
    rows_before = await _count(db, template_id, user.user_id)
    audit_before = await _audit_count(db)

    with pytest.raises(WorkflowError):
        await stack.instance_service.start(
            template_id=template_id, case_input={"complainant": "B"}, user=user
        )

    assert await _count(db, template_id, user.user_id) == rows_before
    assert await _audit_count(db) == audit_before
