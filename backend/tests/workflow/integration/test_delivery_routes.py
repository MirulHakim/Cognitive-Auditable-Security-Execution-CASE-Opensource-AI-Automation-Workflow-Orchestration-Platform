"""CASE — delivery ledger API (Task 6).

The app is the real `server.app`; only identity and the workflow context are
injected. The provider is a fake, so nothing is sent. The ledger rows are real.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.security.deps import get_current_user
from src.security.store import SecurityStore
from src.workflow.config import get_workflow_settings
from src.workflow.context import WorkflowContext, get_workflow_context
from src.workflow.delivery_outbox import DeliveryOutbox
from src.workflow.document_repo import DocumentRepo
from src.workflow.document_service import DocumentService
from src.workflow.outbound import resolve_plan

pytestmark = pytest.mark.anyio

STEP = {
    "id": "deliver-route-1",
    "name": "Send the decision",
    "type": "gmail",
    "description": "",
    "config": {
        "emailRecipient": "finance@example.com",
        "subject": "Refund decision",
        "body": "Approved",
    },
}


class _FakeDelivery:
    configured = True

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def deliver(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


@pytest.fixture
def delivery_app(db, stack) -> FastAPI:
    import server

    application = server.app
    auditor = AuditService(PostgresAuditRepository(db))
    outbox = DeliveryOutbox(db, _FakeDelivery())
    context = WorkflowContext(
        settings=get_workflow_settings(),
        llm=stack.llm,
        templates=stack.templates,
        template_service=stack.template_service,
        instances=stack.instances,
        instance_service=stack.instance_service,
        documents=DocumentRepo(db),
        document_service=DocumentService(DocumentRepo(db), stack.llm, auditor),
        engine=stack.engine,
        delivery_outbox=outbox,
    )
    application.state.audit_service = auditor
    application.state.security_store = SecurityStore(db)
    application.dependency_overrides[get_workflow_context] = lambda: context
    try:
        yield application
    finally:
        application.dependency_overrides.clear()


@pytest.fixture
async def delivery_client(delivery_app, user):
    delivery_app.dependency_overrides[get_current_user] = lambda: user
    transport = httpx.ASGITransport(app=delivery_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as session:
        yield session


@pytest.fixture
async def instance_id(stack, approved_template, user) -> str:
    detail = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"subject": "Refund"},
        user=user,
    )
    return str(detail["instance"]["instanceId"])


async def _uncertain(db, instance_id: str) -> tuple[DeliveryOutbox, str]:
    outbox = DeliveryOutbox(db, _FakeDelivery())
    plan = resolve_plan(STEP, case_input={}, ai_text="", prior_events=[])
    await outbox.prepare(
        instance_id=instance_id, step_id=STEP["id"], plan=plan, attachment_ids=[]
    )
    claimed = await outbox.claim(instance_id, STEP["id"])
    assert claimed is not None
    row = await outbox.mark_uncertain(
        instance_id, STEP["id"], int(claimed["attempts"]), "GMAIL_DELIVERY_FAILED"
    )
    assert row is not None
    return outbox, row["delivery_id"]


async def test_an_operator_can_resolve_an_uncertain_delivery(
    db, delivery_client, instance_id
) -> None:
    outbox, delivery_id = await _uncertain(db, instance_id)

    response = await delivery_client.post(
        f"/api/instances/{instance_id}/deliveries/{delivery_id}/resolve",
        json={"resolution": "DELIVERED"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()["delivery"]
    assert payload["status"] == "DELIVERED"
    assert payload["delivery_id"] == delivery_id

    again = await delivery_client.post(
        f"/api/instances/{instance_id}/deliveries/{delivery_id}/resolve",
        json={"resolution": "FAILED"},
    )
    assert again.status_code == 409

    listed = await delivery_client.get(f"/api/instances/{instance_id}/deliveries")
    assert listed.status_code == 200
    rows = listed.json()["deliveries"]
    assert [row["delivery_id"] for row in rows] == [delivery_id]
    assert rows[0]["status"] == "DELIVERED"


async def test_an_invalid_resolution_is_refused(
    db, delivery_client, instance_id
) -> None:
    _, delivery_id = await _uncertain(db, instance_id)

    response = await delivery_client.post(
        f"/api/instances/{instance_id}/deliveries/{delivery_id}/resolve",
        json={"resolution": "RETRY"},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_the_delivery_ledger_requires_a_session(delivery_app, instance_id) -> None:
    transport = httpx.ASGITransport(app=delivery_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(f"/api/instances/{instance_id}/deliveries")

    assert response.status_code == 401
