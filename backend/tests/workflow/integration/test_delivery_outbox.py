"""CASE — durable delivery (Task 6) over the real PostgreSQL ledger.

The provider network is replaced by `_FakeDelivery`, so no SMTP or Bot API call
is made. Every row, claim, attempt and outcome is a real database row, and the
instance is a real workflow instance created through the real service.
"""

from __future__ import annotations

from typing import Any

import pytest

from src.integrations import DeliveryError, DeliveryService
from src.workflow.delivery_outbox import DeliveryOutbox
from src.workflow.outbound import deliver_terminal, resolve_plan

pytestmark = pytest.mark.anyio

STEP = {
    "id": "deliver-1",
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
    """Stands in for the canonical integration service; never sends."""

    configured = True

    def __init__(self, outcomes: list[Exception] | None = None) -> None:
        self.outcomes = list(outcomes or [])
        self.calls: list[dict[str, Any]] = []

    async def deliver(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            raise outcome


async def _instance(stack, approved_template, user) -> str:
    detail = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"subject": "Refund"},
        user=user,
    )
    return str(detail["instance"]["instanceId"])


def _state(instance_id: str, user) -> dict[str, Any]:
    return {
        "instanceId": instance_id,
        "operatorId": user.user_id,
        "input": {"subject": "Refund"},
        "events": [],
    }


def _retryable() -> DeliveryError:
    return DeliveryError(
        "GMAIL_DELIVERY_FAILED", "The email could not be sent.", retryable=True
    )


# ---------------------------------------------------------------------------
# Successful delivery and bounded retries
# ---------------------------------------------------------------------------


async def test_a_live_delivery_is_recorded_as_delivered(
    db, stack, approved_template, user
) -> None:
    instance_id = await _instance(stack, approved_template, user)
    service = _FakeDelivery()
    outbox = DeliveryOutbox(db, service)

    result = await deliver_terminal(
        STEP, state=_state(instance_id, user), delivery=service, outbox=outbox
    )

    assert result["delivered"] is True
    assert result["mode"] == "live"
    assert result["durable"] is True
    assert result["deliveryStatus"] == "DELIVERED"
    assert len(service.calls) == 1
    assert service.calls[0]["recipient"] == "finance@example.com"

    row = await outbox.get(instance_id, STEP["id"])
    assert row is not None
    assert row["status"] == "DELIVERED"
    assert row["attempts"] == 1
    assert row["last_error"] is None
    assert row["delivered_at"] is not None


async def test_a_cancelled_run_is_never_sent_by_the_outbox(
    db, stack, approved_template, user
) -> None:
    instance_id = await _instance(stack, approved_template, user)
    await stack.instance_service.cancel(instance_id, user)
    service = _FakeDelivery()
    outbox = DeliveryOutbox(db, service)

    with pytest.raises(DeliveryError) as refused:
        await deliver_terminal(
            STEP, state=_state(instance_id, user), delivery=service, outbox=outbox
        )

    assert refused.value.code == "DELIVERY_CANCELLED"
    assert service.calls == []
    row = await outbox.get(instance_id, STEP["id"])
    assert row is not None
    assert row["status"] == "FAILED"
    assert row["last_error"] == "DELIVERY_CANCELLED"


async def test_a_retryable_failure_is_retried_then_delivered(
    db, stack, approved_template, user
) -> None:
    instance_id = await _instance(stack, approved_template, user)
    service = _FakeDelivery([_retryable(), _retryable()])
    outbox = DeliveryOutbox(db, service)

    result = await deliver_terminal(
        STEP, state=_state(instance_id, user), delivery=service, outbox=outbox
    )

    assert result["delivered"] is True
    assert len(service.calls) == 3
    row = await outbox.get(instance_id, STEP["id"])
    assert row is not None
    assert row["status"] == "DELIVERED"
    assert row["attempts"] == 3


async def test_retries_are_bounded_and_end_as_failed(
    db, stack, approved_template, user
) -> None:
    instance_id = await _instance(stack, approved_template, user)
    service = _FakeDelivery([_retryable(), _retryable(), _retryable()])
    outbox = DeliveryOutbox(db, service, max_attempts=2)

    with pytest.raises(DeliveryError) as refused:
        await deliver_terminal(
            STEP, state=_state(instance_id, user), delivery=service, outbox=outbox
        )

    assert refused.value.code == "DELIVERY_ATTEMPTS_EXHAUSTED"
    assert len(service.calls) == 2
    row = await outbox.get(instance_id, STEP["id"])
    assert row is not None
    assert row["status"] == "FAILED"
    assert row["attempts"] == 2
    assert row["last_error"] == "GMAIL_DELIVERY_FAILED"


async def test_a_non_retryable_failure_is_recorded_without_retrying(
    db, stack, approved_template, user
) -> None:
    instance_id = await _instance(stack, approved_template, user)
    service = _FakeDelivery(
        [DeliveryError("GMAIL_CREDENTIAL_INVALID", "The credential is unusable.")]
    )
    outbox = DeliveryOutbox(db, service)

    with pytest.raises(DeliveryError) as refused:
        await deliver_terminal(
            STEP, state=_state(instance_id, user), delivery=service, outbox=outbox
        )

    assert refused.value.code == "GMAIL_CREDENTIAL_INVALID"
    assert len(service.calls) == 1
    row = await outbox.get(instance_id, STEP["id"])
    assert row is not None
    assert row["status"] == "FAILED"
    assert row["attempts"] == 1


# ---------------------------------------------------------------------------
# Uncertain outcomes are never resent
# ---------------------------------------------------------------------------


async def test_a_may_have_sent_failure_is_uncertain_and_not_resent(
    db, stack, approved_template, user
) -> None:
    instance_id = await _instance(stack, approved_template, user)
    service = _FakeDelivery(
        [
            DeliveryError(
                "GMAIL_DELIVERY_FAILED",
                "Gmail may have accepted the email.",
                retryable=True,
                may_have_sent=True,
            )
        ]
    )
    outbox = DeliveryOutbox(db, service)

    with pytest.raises(DeliveryError) as refused:
        await deliver_terminal(
            STEP, state=_state(instance_id, user), delivery=service, outbox=outbox
        )
    assert refused.value.code == "DELIVERY_UNCERTAIN"

    row = await outbox.get(instance_id, STEP["id"])
    assert row is not None
    assert row["status"] == "UNCERTAIN"
    assert row["attempts"] == 1
    assert row["uncertain_at"] is not None

    with pytest.raises(DeliveryError) as resumed:
        await deliver_terminal(
            STEP, state=_state(instance_id, user), delivery=service, outbox=outbox
        )
    assert resumed.value.code == "DELIVERY_UNCERTAIN"
    assert len(service.calls) == 1


async def test_two_workers_cannot_claim_the_same_delivery(
    db, stack, approved_template, user
) -> None:
    instance_id = await _instance(stack, approved_template, user)
    outbox = DeliveryOutbox(db, _FakeDelivery())
    plan = resolve_plan(STEP, case_input={}, ai_text="", prior_events=[])
    await outbox.prepare(
        instance_id=instance_id, step_id=STEP["id"], plan=plan, attachment_ids=[]
    )

    first = await outbox.claim(instance_id, STEP["id"])
    second = await outbox.claim(instance_id, STEP["id"])

    assert first is not None
    assert second is None
    assert first["attempts"] == 1


# ---------------------------------------------------------------------------
# Crash recovery: before the send, and after it but before the checkpoint
# ---------------------------------------------------------------------------


async def test_a_crash_before_send_becomes_uncertain_not_retried(
    db, stack, approved_template, user
) -> None:
    instance_id = await _instance(stack, approved_template, user)
    service = _FakeDelivery()
    outbox = DeliveryOutbox(db, service, lease_seconds=300)
    plan = resolve_plan(STEP, case_input={}, ai_text="", prior_events=[])
    await outbox.prepare(
        instance_id=instance_id, step_id=STEP["id"], plan=plan, attachment_ids=[]
    )
    assert await outbox.claim(instance_id, STEP["id"]) is not None

    # The owner disappeared before sending. After the lease, the claim is
    # expired to UNCERTAIN (the process may have sent just before dying).
    recovered = await outbox.claim(instance_id, STEP["id"], lease_seconds=0)

    assert recovered is None
    assert service.calls == []
    row = await outbox.get(instance_id, STEP["id"])
    assert row is not None
    assert row["status"] == "UNCERTAIN"
    assert row["last_error"] == "LEASE_EXPIRED_BEFORE_OUTCOME"


async def test_a_crash_after_send_before_checkpoint_is_not_resent(
    db, stack, approved_template, user
) -> None:
    instance_id = await _instance(stack, approved_template, user)
    service = _FakeDelivery()
    outbox = DeliveryOutbox(db, service)
    plan = resolve_plan(STEP, case_input={}, ai_text="", prior_events=[])
    await outbox.prepare(
        instance_id=instance_id, step_id=STEP["id"], plan=plan, attachment_ids=[]
    )
    claimed = await outbox.claim(instance_id, STEP["id"])
    assert claimed is not None
    # The provider accepted the message, then the process died before the
    # LangGraph checkpoint recorded it.
    await service.deliver(
        provider=plan.provider,
        operator_id=user.user_id,
        recipient=plan.recipient,
        subject=plan.subject,
        body=plan.body,
        attachments=[],
    )

    # On resume, the expired claim becomes UNCERTAIN and no second send occurs.
    with pytest.raises(DeliveryError) as refused:
        await deliver_terminal(
            STEP,
            state=_state(instance_id, user),
            delivery=service,
            outbox=DeliveryOutbox(db, service, lease_seconds=0),
        )

    assert refused.value.code == "DELIVERY_UNCERTAIN"
    assert len(service.calls) == 1
    row = await outbox.get(instance_id, STEP["id"])
    assert row is not None
    assert row["status"] == "UNCERTAIN"
    assert row["attempts"] == 1


async def test_a_replayed_run_reuses_the_recorded_delivery(
    db, stack, approved_template, user
) -> None:
    instance_id = await _instance(stack, approved_template, user)
    first_service = _FakeDelivery()
    first = await deliver_terminal(
        STEP,
        state=_state(instance_id, user),
        delivery=first_service,
        outbox=DeliveryOutbox(db, first_service),
    )
    assert first["delivered"] is True

    second_service = _FakeDelivery()
    second = await deliver_terminal(
        STEP,
        state=_state(instance_id, user),
        delivery=second_service,
        outbox=DeliveryOutbox(db, second_service),
    )

    assert second["delivered"] is True
    assert second["deliveryStatus"] == "DELIVERED"
    assert second["attempts"] == 1
    assert second_service.calls == []


# ---------------------------------------------------------------------------
# Simulated delivery stays distinct from live delivery
# ---------------------------------------------------------------------------


async def test_an_unconfigured_integration_stays_simulated_and_records_nothing(
    db, stack, approved_template, user
) -> None:
    instance_id = await _instance(stack, approved_template, user)
    outbox = DeliveryOutbox(db, DeliveryService())

    result = await deliver_terminal(
        STEP,
        state=_state(instance_id, user),
        delivery=DeliveryService(),
        outbox=outbox,
    )

    assert result["delivered"] is False
    assert result["mode"] == "simulated"
    assert await outbox.get(instance_id, STEP["id"]) is None
