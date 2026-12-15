"""Priority 1A — PostgreSQL checkpointing, against a real PostgreSQL server.

Each test below uses the real AsyncPostgresSaver. A run that resumed from an
in-memory saver would prove nothing, so there is no MemorySaver fallback in any
of these paths and one test asserts that the application has none either.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

SERVER_PY = Path(__file__).resolve().parents[3] / "server.py"


@pytest.mark.anyio
async def test_paused_run_is_saved_under_its_own_thread(
    stack, db, user, approved_template
) -> None:
    detail = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = detail["instance"]["instanceId"]

    assert detail["instance"]["status"] == "PAUSED"
    assert detail["instance"]["cursorIndex"] == 0
    assert detail["pendingApproval"]["step"]["id"] == "gate_1"

    async with db.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT count(*) FROM checkpoints WHERE thread_id = %s", (instance_id,)
            )
            assert (await cur.fetchone())[0] > 0
            # Another run's state is never reachable through this thread id.
            await cur.execute(
                "SELECT count(*) FROM checkpoints WHERE thread_id = %s",
                ("00000000-0000-0000-0000-000000000000",),
            )
            assert (await cur.fetchone())[0] == 0


@pytest.mark.anyio
async def test_a_restart_resumes_the_paused_gate(
    stack, restart_stack, user, approved_template
) -> None:
    detail = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = detail["instance"]["instanceId"]

    # "Restart": a different pool, a different saver and different services.
    async with restart_stack() as restarted:
        assert restarted.llm.calls == 0
        result = await restarted.instance_service.respond(
            instance_id, approved=True, comments="Approved after the restart.", user=user
        )

    assert result["instance"]["status"] == "PAUSED"
    assert result["pendingApproval"]["step"]["id"] == "gate_2"
    # Gate 1 + the two automatic steps that ran: the state came back intact.
    assert result["instance"]["cursorIndex"] == 2
    assert {run["stepId"] for run in result["stepRuns"]} >= {
        "gate_1",
        "review-1",
        "ai-1",
    }


@pytest.mark.anyio
async def test_resuming_does_not_re_run_a_completed_step(
    stack, restart_stack, user, approved_template
) -> None:
    detail = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = detail["instance"]["instanceId"]

    async with restart_stack() as restarted:
        await restarted.instance_service.respond(
            instance_id, approved=True, comments=None, user=user
        )
        # The AI step ran exactly once, after the gate was approved.
        assert restarted.llm.calls == 1

        delivered = await restarted.instance_service.respond(
            instance_id, approved=True, comments="Ship it.", user=user
        )
        # Gate 2 resumes at the delivery step: the AI step is not re-executed.
        assert restarted.llm.calls == 1

    assert delivered["instance"]["status"] == "COMPLETED"
    assert delivered["instance"]["finalStatus"] == "DELIVERED"


def test_the_application_has_no_in_memory_checkpointer() -> None:
    source = SERVER_PY.read_text(encoding="utf-8")
    assert "MemorySaver" not in source
    assert "AsyncPostgresSaver" in source
