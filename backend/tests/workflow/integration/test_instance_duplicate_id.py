"""P3.2 F5 — a duplicate execution id is a conflict, never a 500 or an overwrite.

Ingress supplies the request id, so it becomes the run's instance id. A retried
delivery, or two concurrent requests with one id, must leave the first run
untouched and answer 409.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from psycopg.rows import dict_row

from src.workflow.errors import WorkflowError

pytestmark = pytest.mark.integration


async def _count(db, instance_id: str) -> int:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT count(*) AS total FROM workflow_instances WHERE instance_id = %s",
                (instance_id,),
            )
            row = await cur.fetchone()
            return int(row["total"])


@pytest.mark.anyio
async def test_a_duplicate_execution_id_returns_conflict_and_keeps_the_first_run(
    stack, db, user, approved_template
) -> None:
    run_id = str(uuid4())
    first = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "First"},
        user=user,
        instance_id=run_id,
    )
    original = first["instance"]

    with pytest.raises(WorkflowError) as refused:
        await stack.instance_service.start(
            template_id=approved_template["templateId"],
            case_input={"complainant": "Second"},
            user=user,
            instance_id=run_id,
        )

    assert refused.value.status_code == 409
    assert refused.value.code == "CONFLICT"
    assert refused.value.details["instanceId"] == run_id

    stored = await stack.instance_service.detail(run_id)
    assert stored["instance"]["input"]["complainant"] == "First"
    assert stored["instance"]["createdAt"] == original["createdAt"]
    assert stored["instance"]["status"] == original["status"]
    assert await _count(db, run_id) == 1


@pytest.mark.anyio
async def test_two_concurrent_starts_with_one_id_create_exactly_one_run(
    stack, db, user, approved_template
) -> None:
    run_id = str(uuid4())

    async def start(complainant: str):
        return await stack.instance_service.start(
            template_id=approved_template["templateId"],
            case_input={"complainant": complainant},
            user=user,
            instance_id=run_id,
        )

    results = await asyncio.gather(start("Left"), start("Right"), return_exceptions=True)
    successes = [item for item in results if isinstance(item, dict)]
    refusals = [item for item in results if isinstance(item, WorkflowError)]

    assert len(successes) == 1
    assert len(refusals) == 1
    assert refusals[0].status_code == 409
    assert await _count(db, run_id) == 1

    stored = await stack.instance_service.detail(run_id)
    # Whichever request won owns the run; the other one never overwrote it.
    assert stored["instance"]["input"]["complainant"] in {"Left", "Right"}
    assert successes[0]["instance"]["input"]["complainant"] == (
        stored["instance"]["input"]["complainant"]
    )
