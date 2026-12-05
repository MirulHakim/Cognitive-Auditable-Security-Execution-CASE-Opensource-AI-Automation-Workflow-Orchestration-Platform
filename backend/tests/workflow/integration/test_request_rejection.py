"""Phase 6 — rejecting an unsupported request exactly once, against PostgreSQL.

`POST /api/ai/requests/{id}/reject` used to append another
REQUEST_UNSUPPORTED + EXECUTION_CLOSED on every call, and answered 200 for an
id this workspace had never received. These tests run the real route, the real
`AuditService` over `PostgresAuditRepository`, the real shared `Database` and
the real provenance sealer; only the identity is injected.

Covered: 422 / 404 / the first rejection / a repeated rejection / a request
closed for another reason / a request that already started a run / a failed seal
/ concurrent rejections / the chain and the provenance record / the route's
existing permission requirements.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from psycopg.rows import dict_row

from src.ai_intent.request_flow import reject_request
from src.audit.catalogue import REQUIRED_DETAILS, AuditAction
from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.audit.verifier import verify_chain
from src.security.deps import get_current_user
from src.security.models import CurrentUser, Role
from src.security.store import SecurityStore
from src.workflow.config import get_workflow_settings
from src.workflow.errors import WorkflowError

pytestmark = pytest.mark.integration

A = AuditAction
WS = str(get_workflow_settings().workspace_id)
PATH = "/api/ai/requests/{}/reject"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _fetch(db: Any, query: str, params: tuple = ()) -> list[dict[str, Any]]:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(query, params)
            return list(await cur.fetchall())


async def _count(db: Any, query: str, params: tuple = ()) -> int:
    return int((await _fetch(db, query, params))[0]["count"])


async def _actions(db: Any, run_id: str) -> list[str]:
    rows = await _fetch(
        db,
        "SELECT action FROM audit_events WHERE execution_id = %s ORDER BY seq",
        (run_id,),
    )
    return [row["action"] for row in rows]


async def _received(audit: AuditService, run_id: str) -> None:
    """Ingress logs JOB_RECEIVED for every request before it can be rejected."""
    await audit.log_event(
        workspace_id=WS,
        actor="u-ingress",
        role="OPERATOR",
        action=A.JOB_RECEIVED.value,
        target=f"execution:{run_id}",
        source="GMAIL",
        outcome="SUCCESS",
        details={},
        execution_id=run_id,
    )


class _CountingSealer:
    """The real sealer, counting the attempts it is asked to make."""

    def __init__(self, delegate: AuditService) -> None:
        self._delegate = delegate
        self.calls: list[str] = []

    async def seal_provenance(self, workspace_id: str, execution_id: str) -> Any:
        self.calls.append(execution_id)
        return await self._delegate.seal_provenance(workspace_id, execution_id)


class _FailingSealer:
    def __init__(self) -> None:
        self.calls = 0

    async def seal_provenance(self, workspace_id: str, execution_id: str) -> Any:
        self.calls += 1
        raise RuntimeError("audit sealing is unavailable")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def audit(db: Any) -> AuditService:
    return AuditService(PostgresAuditRepository(db))


@pytest.fixture
def api_app(db: Any, audit: AuditService) -> Any:
    """The real `server.app`, with the real AuditService and the real pool."""

    import server

    application = server.app
    previous = (
        getattr(application.state, "audit_service", None),
        getattr(application.state, "database", None),
        getattr(application.state, "security_store", None),
    )
    application.state.audit_service = audit
    application.state.database = db
    # The lifespan sets this in production; the 401 case needs it so that the
    # unauthenticated request goes through the real session path.
    application.state.security_store = SecurityStore(db)
    try:
        yield application
    finally:
        application.dependency_overrides.clear()
        (
            application.state.audit_service,
            application.state.database,
            application.state.security_store,
        ) = previous


@pytest.fixture
async def client(api_app: FastAPI, user: CurrentUser) -> Any:
    api_app.dependency_overrides[get_current_user] = lambda: user
    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as session:
        yield session


# ---------------------------------------------------------------------------
# 1 — invalid and unknown ids never write anything
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_an_invalid_id_is_422_and_writes_no_event(client: Any, db: Any) -> None:
    response = await client.post(PATH.format("not-a-uuid"), json={})

    assert response.status_code == 422
    assert await _count(
        db, "SELECT count(*) AS count FROM audit_events WHERE execution_id = %s",
        ("not-a-uuid",),
    ) == 0


@pytest.mark.anyio
async def test_an_unknown_id_is_404_and_writes_no_event(client: Any, db: Any) -> None:
    run_id = str(uuid4())

    response = await client.post(PATH.format(run_id), json={})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"
    assert await _actions(db, run_id) == []
    assert await _count(
        db, "SELECT count(*) AS count FROM provenance_records WHERE execution_id = %s",
        (run_id,),
    ) == 0


# ---------------------------------------------------------------------------
# 2 — the first rejection, then the same rejection again
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_first_rejection_closes_and_seals_exactly_once(
    client: Any, db: Any, audit: AuditService
) -> None:
    run_id = str(uuid4())
    await _received(audit, run_id)

    response = await client.post(
        PATH.format(run_id), json={"reasonCode": "NO_TEMPLATE"}
    )

    assert response.status_code == 200
    assert response.json() == {
        "status": "UNSUPPORTED",
        "executionId": run_id,
        "reason": "NO_TEMPLATE",
        "sealed": True,
    }

    rows = await _fetch(
        db,
        "SELECT action, details FROM audit_events WHERE execution_id = %s ORDER BY seq",
        (run_id,),
    )
    assert [row["action"] for row in rows] == [
        A.JOB_RECEIVED.value,
        A.REQUEST_UNSUPPORTED.value,
        A.EXECUTION_CLOSED.value,
        A.PROVENANCE_RECORDED.value,
    ]
    assert rows[1]["details"] == {"reason_code": "NO_TEMPLATE"}
    assert rows[2]["details"] == {"final_status": "UNSUPPORTED"}
    REQUIRED_DETAILS[A.EXECUTION_CLOSED].model_validate(rows[2]["details"])

    # Closed as unsupported, but no run was ever created for it.
    assert await _count(
        db,
        "SELECT count(*) AS count FROM workflow_instances WHERE instance_id = %s",
        (UUID(run_id),),
    ) == 0

    (record,) = await _fetch(
        db,
        "SELECT result FROM provenance_records WHERE execution_id = %s",
        (run_id,),
    )
    assert record["result"]["final_status"] == "UNSUPPORTED"

    lineage = await audit.verify_lineage(
        WS, run_id, actor="u-auditor", role="AUDITOR"
    )
    assert lineage.is_valid
    assert (await verify_chain(PostgresAuditRepository(db), UUID(WS))).is_verified


@pytest.mark.anyio
async def test_a_repeated_rejection_writes_nothing_and_does_not_seal_again(
    client: Any, db: Any, user: CurrentUser, audit: AuditService
) -> None:
    run_id = str(uuid4())
    await _received(audit, run_id)
    first = await client.post(PATH.format(run_id), json={})
    assert first.status_code == 200

    sealer = _CountingSealer(audit)
    second = await reject_request(
        user=user,
        execution_id=run_id,
        audit=audit,
        sealer=sealer,
        ledger=audit.repository,
        db=db,
    )

    assert second == first.json()
    assert sealer.calls == []

    assert await _actions(db, run_id) == [
        A.JOB_RECEIVED.value,
        A.REQUEST_UNSUPPORTED.value,
        A.EXECUTION_CLOSED.value,
        A.PROVENANCE_RECORDED.value,
    ]
    assert await _count(
        db,
        "SELECT count(*) AS count FROM provenance_records WHERE execution_id = %s",
        (run_id,),
    ) == 1


# ---------------------------------------------------------------------------
# 3 — an execution that is already closed
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_an_execution_closed_for_another_reason_keeps_its_status(
    client: Any, db: Any, audit: AuditService
) -> None:
    run_id = str(uuid4())
    await _received(audit, run_id)
    await audit.log_event(
        workspace_id=WS,
        actor="u-operator",
        role="OPERATOR",
        action=A.EXECUTION_CLOSED.value,
        target=f"execution:{run_id}",
        source="WEB_APP",
        outcome="SUCCESS",
        details={"final_status": "FAILED"},
        execution_id=run_id,
    )

    response = await client.post(PATH.format(run_id), json={})

    assert response.status_code == 409
    assert response.json()["error"]["details"]["finalStatus"] == "FAILED"
    # Not reinterpreted as UNSUPPORTED and not closed a second time.
    assert await _actions(db, run_id) == [
        A.JOB_RECEIVED.value,
        A.EXECUTION_CLOSED.value,
    ]
    assert await _count(
        db,
        "SELECT count(*) AS count FROM audit_events WHERE execution_id = %s "
        "AND action = %s",
        (run_id, A.REQUEST_UNSUPPORTED.value),
    ) == 0


@pytest.mark.anyio
async def test_a_request_that_already_started_a_run_returns_409(
    client: Any, db: Any, stack: Any, user: CurrentUser, approved_template: dict[str, Any]
) -> None:
    started = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    run_id = started["instance"]["instanceId"]

    response = await client.post(PATH.format(run_id), json={})

    assert response.status_code == 409
    assert response.json()["error"]["details"]["executionId"] == run_id
    # The run keeps its single lineage: no marker, no second terminal event.
    assert await _count(
        db,
        "SELECT count(*) AS count FROM audit_events WHERE execution_id = %s "
        "AND action = %s",
        (run_id, A.REQUEST_UNSUPPORTED.value),
    ) == 0
    assert await _count(
        db,
        "SELECT count(*) AS count FROM audit_events WHERE execution_id = %s "
        "AND action = %s",
        (run_id, A.EXECUTION_CLOSED.value),
    ) == 0


# ---------------------------------------------------------------------------
# 4 — a failed seal, and concurrent rejections
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_failed_seal_writes_no_second_terminal_pair(
    db: Any, user: CurrentUser, audit: AuditService
) -> None:
    run_id = str(uuid4())
    await _received(audit, run_id)
    sealer = _FailingSealer()

    first = await reject_request(
        user=user,
        execution_id=run_id,
        audit=audit,
        sealer=sealer,
        ledger=audit.repository,
        db=db,
    )
    second = await reject_request(
        user=user,
        execution_id=run_id,
        audit=audit,
        sealer=sealer,
        ledger=audit.repository,
        db=db,
    )

    assert first["sealed"] is False
    assert second == first
    # One attempt per call, and still exactly the one terminal pair.
    assert sealer.calls == 2
    assert await _actions(db, run_id) == [
        A.JOB_RECEIVED.value,
        A.REQUEST_UNSUPPORTED.value,
        A.EXECUTION_CLOSED.value,
    ]
    assert await _count(
        db,
        "SELECT count(*) AS count FROM provenance_records WHERE execution_id = %s",
        (run_id,),
    ) == 0

    # The record the failed seal never wrote is completed later, still without a
    # second terminal event.
    healed = await reject_request(
        user=user,
        execution_id=run_id,
        audit=audit,
        sealer=audit,
        ledger=audit.repository,
        db=db,
    )
    assert healed["status"] == "UNSUPPORTED"
    assert healed["sealed"] is True
    assert await _actions(db, run_id) == [
        A.JOB_RECEIVED.value,
        A.REQUEST_UNSUPPORTED.value,
        A.EXECUTION_CLOSED.value,
        A.PROVENANCE_RECORDED.value,
    ]


@pytest.mark.anyio
async def test_concurrent_rejections_write_only_one_terminal_pair(
    db: Any, user: CurrentUser, audit: AuditService
) -> None:
    run_id = str(uuid4())
    await _received(audit, run_id)

    async def reject() -> dict[str, Any]:
        return await reject_request(
            user=user,
            execution_id=run_id,
            audit=audit,
            sealer=audit,
            ledger=audit.repository,
            db=db,
        )

    results = await asyncio.gather(*(reject() for _ in range(4)))

    # Every caller sees the same decision; only one of them wrote it.
    assert {result["status"] for result in results} == {"UNSUPPORTED"}
    assert {result["executionId"] for result in results} == {run_id}
    assert {result["reason"] for result in results} == {"NO_TEMPLATE"}
    assert await _actions(db, run_id) == [
        A.JOB_RECEIVED.value,
        A.REQUEST_UNSUPPORTED.value,
        A.EXECUTION_CLOSED.value,
        A.PROVENANCE_RECORDED.value,
    ]
    assert await _count(
        db,
        "SELECT count(*) AS count FROM provenance_records WHERE execution_id = %s",
        (run_id,),
    ) == 1
    assert (await verify_chain(PostgresAuditRepository(db), UUID(WS))).is_verified


@pytest.mark.anyio
async def test_two_concurrent_rejections_answer_the_same_way(
    db: Any, user: CurrentUser, audit: AuditService
) -> None:
    run_id = str(uuid4())
    await _received(audit, run_id)

    async def reject() -> dict[str, Any]:
        return await reject_request(
            user=user,
            execution_id=run_id,
            audit=audit,
            sealer=audit,
            ledger=audit.repository,
            db=db,
        )

    first, second = await asyncio.gather(reject(), reject())

    assert first == second
    assert first["status"] == "UNSUPPORTED"
    assert first["sealed"] is True


# ---------------------------------------------------------------------------
# 5 — the route keeps its permission requirements
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_route_requires_workflow_respond(api_app: FastAPI, db: Any) -> None:
    run_id = str(uuid4())
    transport = httpx.ASGITransport(app=api_app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as anon:
        anonymous = await anon.post(PATH.format(run_id), json={})
    assert anonymous.status_code == 401

    api_app.dependency_overrides[get_current_user] = lambda: _auditor()
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as session:
        forbidden = await session.post(PATH.format(run_id), json={})
    assert forbidden.status_code == 403

    # Neither refusal reached the rejection itself.
    assert await _actions(db, run_id) == []


def _auditor() -> CurrentUser:
    return CurrentUser(
        user_id="u-auditor",
        role=Role.AUDITOR,
        workspace_id=UUID(WS),
        email="auditor@example.com",
        display_name="Auditor",
    )
