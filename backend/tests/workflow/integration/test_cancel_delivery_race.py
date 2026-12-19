"""Cancellation and an in-flight delivery cannot both succeed."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.security.whitelist import WhitelistStore
from src.workflow.delivery_outbox import DeliveryOutbox
from src.workflow.engine import WorkflowEngine
from src.workflow.errors import WorkflowError
from src.workflow.instance_service import InstanceService

pytestmark = pytest.mark.integration


class _BlockingDelivery:
    configured = True

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def deliver(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        self.entered.set()
        await self.release.wait()


@pytest.mark.anyio
async def test_cancel_refuses_while_a_provider_send_is_in_progress(
    db, checkpointer, stack, user, approved_template
) -> None:
    delivery = _BlockingDelivery()
    audit = AuditService(PostgresAuditRepository(db))
    outbox = DeliveryOutbox(db, delivery)
    engine = WorkflowEngine(
        checkpointer=checkpointer,
        llm=stack.llm,
        vault=None,
        delivery=delivery,
        outbox=outbox,
        whitelist=WhitelistStore(db),
    )
    service = InstanceService(
        db,
        stack.templates,
        stack.instances,
        engine,
        stack.llm,
        vault=None,
        audit=audit,
    )
    started = await service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    await service.respond(instance_id, approved=True, comments=None, user=user)

    task = asyncio.create_task(
        service.respond(instance_id, approved=True, comments="Send it.", user=user)
    )
    try:
        await asyncio.wait_for(delivery.entered.wait(), timeout=10)
        with pytest.raises(WorkflowError) as refused:
            await service.cancel(instance_id, user)
        assert refused.value.status_code == 409
        assert refused.value.details.get("deliveryInProgress") is True
    finally:
        delivery.release.set()

    detail = await task
    assert len(delivery.calls) == 1
    assert detail["instance"]["status"] == "COMPLETED"
    assert detail["instance"]["finalStatus"] == "DELIVERED"
    row = await outbox.get(instance_id, "send-1")
    assert row is not None
    assert row["status"] == "DELIVERED"
