"""CASE — delivery planning for terminal Gmail/Telegram steps.

The workflow engine calls `deliver_terminal` only after Gate 2 has been
approved. Provider communication (Gmail SMTP, Telegram Bot API) lives in
`src/integrations`; this module only resolves who and what to send, then hands
the plan to `DeliveryService`. That service decrypts the credential just in
time through the existing `VaultService`, sends, and drops it.

A terminal node either names its destination itself (`recipientMode=manual`) or
takes the destination and the message from the last AI step's answer
(`recipientMode=ai`). In AI mode the answer must end with a JSON object:

    Gmail:     {"to": "...", "subject": "...", "body": "..."}
    Telegram:  {"chat_id": "...", "text": "..."}

`resolve_plan` is pure (apart from reading attachment metadata), so Gate 2 can
show the same destination the send will use before a person approves it.

Nothing in this module logs or returns a raw recipient, chat id or token: the
event result carries `recipientHash` (SHA-256 of the normalised recipient) so
the audit record can identify the destination without storing PII.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Existing tests patch `src.workflow.outbound.aiosmtplib` / `.httpx`; both
# resolve to the shared client modules the integrations package uses, so they
# still intercept the real client. New code imports nothing provider-specific.
import aiosmtplib  # noqa: F401
import httpx  # noqa: F401

from ..integrations import DeliveryError, DeliveryService
from ..security.whitelist import identifier_hash
from ..standardization.utils import sha256_hex
from .attachments import (
    AttachmentError,
    StoredAttachment,
    attachment_items,
    read_attachment,
)
from .documents import MIME_BY_FORMAT, resolve_document

AI_STEP_TYPES = {"llm_agent", "agent_react"}
_FENCED_JSON = re.compile(r"```(?:json)?\s*([\[{].*?[\]}])\s*```", re.S | re.I)

AI_JSON_HELP = {
    "gmail": '{"to": "name@example.com", "subject": "...", "body": "..."}',
    "telegram": '{"chat_id": "-100123456", "text": "..."}',
}


@dataclass(frozen=True, slots=True)
class DeliveryPlan:
    """Who a terminal step will send to, and what it will send."""

    provider: str
    channel: str
    mode: str
    recipient: str
    subject: str
    body: str
    attachments: tuple[StoredAttachment, ...]
    # (path, file name, media type, attachment id) for generated documents.
    deliverables: tuple[tuple[Path, str, str, str], ...]
    # Who chose the destination: the workflow or the AI (AI_DECIDED), or a
    # reviewer who picked at Gate 2 (MANUAL). `recipient_changed_by_human` is
    # true only when that person replaced the AI's suggestion with a different
    # value.
    destination_mode: str = "MANUAL"
    recipient_changed_by_human: bool = False


def render(template: str, case_input: dict[str, Any]) -> str:
    """Fill `{{field}}` (and `{field}`) placeholders from the case input."""
    text = str(template or "")
    for key, value in (case_input or {}).items():
        rendered = str(value)
        text = text.replace("{{" + str(key) + "}}", rendered)
        text = text.replace("{" + str(key) + "}", rendered)
    return text


def latest_ai_text(events: Sequence[dict[str, Any]] | None) -> str:
    """The most recent non-empty answer from an AI step in this run."""
    for event in reversed(list(events or [])):
        if event.get("stepType") not in AI_STEP_TYPES:
            continue
        text = (event.get("result") or {}).get("text")
        if isinstance(text, str) and text.strip():
            return text
    return ""


def _json_object(text: str) -> dict[str, Any]:
    """Find the JSON object an AI answer ends with (plain or fenced)."""
    if not text:
        return {}
    candidates = [text.strip(), *_FENCED_JSON.findall(text)]
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            return {str(key).strip().lower(): value for key, value in payload.items()}
    return {}


def _pick(payload: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = payload.get(key)
        if value in (None, ""):
            continue
        if isinstance(value, list):
            value = ", ".join(str(item).strip() for item in value if str(item).strip())
        if isinstance(value, (str, int, float)) and str(value).strip():
            return str(value).strip()
    return ""


def _telegram_recipient(value: str) -> str:
    """Drop the standardisation prefix "tg:" from a chat id.

    The ingress layer names a Telegram sender "tg:<id>", so an AI answer can
    copy that form. The Bot API and the whitelist use the bare numeric id.
    """
    text = str(value or "").strip()
    if text.lower().startswith("tg:"):
        text = text[3:].strip().lstrip("@")
    return text


def _mode(config: dict[str, Any]) -> str:
    chosen = str(config.get("recipientMode") or "manual").strip().lower()
    return chosen if chosen in {"manual", "ai"} else "manual"


def _workflow_deliverables(
    events: Sequence[dict[str, Any]] | None,
) -> tuple[tuple[Path, str, str, str], ...]:
    """Find generated document outputs from completed Document nodes.

    Stored event paths are treated as untrusted input: `resolve_document`
    enforces that each file still exists inside the document builder folders.
    MIME types come from the file extension, not the stored event payload.
    """
    deliverables: list[tuple[Path, str, str, str]] = []
    seen: set[Path] = set()
    for event in events or []:
        if event.get("stepType") != "document" or event.get("status") != "COMPLETED":
            continue
        result = event.get("result") or {}
        path = resolve_document(result.get("file"))
        if path is None or path in seen:
            continue
        seen.add(path)
        fmt = path.suffix.lstrip(".").upper()
        mime_type = MIME_BY_FORMAT.get(fmt)
        if mime_type:
            # `text/html; charset=utf-8` is a valid content type but not a valid
            # attachment subtype, so keep only the media type here.
            doc_id = str(
                result.get("documentId")
                or result.get("document_id")
                or result.get("documentHash")
                or ""
            )
            if not re.fullmatch(r"[0-9a-f-]{32,64}", doc_id):
                doc_id = sha256_hex(path.name)
            stored_name = str(result.get("fileName") or path.name).replace("\\", "/")
            attachment_name = stored_name.rsplit("/", 1)[-1].strip() or path.name
            deliverables.append(
                (path, attachment_name, mime_type.split(";", 1)[0].strip(), doc_id)
            )
    return tuple(deliverables)


def resolve_plan(
    step: dict[str, Any],
    *,
    case_input: dict[str, Any],
    ai_text: str,
    prior_events: Sequence[dict[str, Any]] | None = None,
    recipient_choice: str | None = None,
) -> DeliveryPlan:
    """Work out the destination and message for one terminal step.

    `recipient_choice` is the destination a reviewer picked at Gate 2. When it
    is set it wins over both the configured and the AI-resolved recipient, the
    destination counts as MANUAL, and an AI answer without a recipient is no
    longer an error. The choice is checked against the whitelist before this
    call, so a person can never send to an unlisted destination.
    """
    provider = "gmail" if str(step.get("type")) == "gmail" else "telegram"
    config = dict(step.get("config") or {})
    mode = _mode(config)

    if provider == "gmail":
        recipient = render(config.get("emailRecipient") or "", case_input)
        subject = render(config.get("subject") or "", case_input)
        body = render(config.get("body") or "", case_input)
    else:
        recipient = render(config.get("telegramChatId") or "", case_input)
        subject = ""
        body = render(config.get("telegramMessage") or "", case_input)

    try:
        attachments = tuple(attachment_items(config.get("attachments")))
    except AttachmentError as exc:
        raise DeliveryError(exc.code, exc.message) from None

    # The node-level toggle controls generated files for both manual and AI
    # destinations. Existing templates without the key keep the previous AI
    # behaviour (attached), while a manual send can opt in explicitly.
    attach_raw = config.get("attachGenerated", True)
    if isinstance(attach_raw, str):
        attach_generated = attach_raw.strip().lower() not in {"0", "false", "no", "off"}
    else:
        attach_generated = bool(attach_raw)
    deliverables = _workflow_deliverables(prior_events) if attach_generated else ()

    if mode == "ai":
        payload = _json_object(ai_text)
        if provider == "gmail":
            # The destination must come from the AI: a stale manual address is
            # never used as a fallback.
            recipient = _pick(payload, "to", "recipient", "email", "emailrecipient")
            subject = _pick(payload, "subject", "title") or subject
            body = _pick(payload, "body", "message", "text") or body
        else:
            recipient = _pick(payload, "chat_id", "chatid", "chat", "to", "recipient")
            body = _pick(payload, "text", "body", "message") or body
        if not recipient and not str(recipient_choice or "").strip():
            raise DeliveryError(
                "AI_RECIPIENT_MISSING",
                "The AI step did not name a recipient. Ask it to answer with JSON "
                f"such as {AI_JSON_HELP[provider]}.",
            )

    if provider == "telegram":
        recipient = _telegram_recipient(recipient)

    override = str(recipient_choice or "").strip()
    if provider == "telegram":
        override = _telegram_recipient(override)
    suggested = recipient.strip()
    if override:
        same = (
            override.lower() == suggested.lower()
            if provider == "gmail"
            else override == suggested
        )
        recipient = override
        destination_mode = "MANUAL"
        recipient_changed = (not suggested) or (not same)
    else:
        recipient = suggested
        destination_mode = "AI_DECIDED" if mode == "ai" else "MANUAL"
        recipient_changed = False

    return DeliveryPlan(
        provider=provider,
        channel=provider.upper(),
        mode=mode,
        recipient=recipient,
        subject=subject,
        body=body,
        attachments=attachments,
        deliverables=deliverables,
        destination_mode=destination_mode,
        recipient_changed_by_human=recipient_changed,
    )


def _attachment_ids(plan: DeliveryPlan) -> list[str]:
    return [item.id for item in plan.attachments] + [
        doc_id for _, _, _, doc_id in plan.deliverables
    ]


def _files(plan: DeliveryPlan) -> list[tuple[str, str, bytes]]:
    """Read the bytes once per attempt; a missing file is a definite failure."""
    try:
        files = [
            (item.name, item.mime_type, read_attachment(item))
            for item in plan.attachments
        ]
        files.extend(
            (name, mime_type, path.read_bytes())
            for path, name, mime_type, _doc_id in plan.deliverables
        )
        return files
    except AttachmentError as exc:
        raise DeliveryError(exc.code, exc.message) from None
    except OSError:
        raise DeliveryError(
            "DELIVERABLE_UNAVAILABLE",
            "A document generated by this workflow is no longer available on disk.",
        ) from None


def _simulated_result(plan: DeliveryPlan, attachment_ids: list[str]) -> dict[str, Any]:
    return {
        "channel": plan.channel,
        "delivered": False,
        "mode": "simulated",
        "recipientMode": plan.mode,
        "destinationMode": plan.destination_mode,
        "recipientChangedByHuman": plan.recipient_changed_by_human,
        "credentialLoaded": False,
        "attachmentCount": len(attachment_ids),
        "attachmentIds": attachment_ids,
        "recipientHash": (
            identifier_hash(plan.provider, plan.recipient) if plan.recipient else None
        ),
    }


def _live_result(
    plan: DeliveryPlan,
    attachment_ids: list[str],
    record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The recorded outcome of a live delivery; replaying it never resends."""
    payload: dict[str, Any] = {
        "channel": plan.channel,
        "delivered": True,
        "mode": "live",
        "recipientMode": plan.mode,
        "destinationMode": plan.destination_mode,
        "recipientChangedByHuman": plan.recipient_changed_by_human,
        "credentialLoaded": True,
        "attachmentCount": len(attachment_ids),
        "attachmentIds": attachment_ids,
        "recipientHash": identifier_hash(plan.provider, plan.recipient),
        "durable": True,
    }
    if record is not None:
        payload.update(
            {
                "deliveryId": record["delivery_id"],
                "attempts": int(record.get("attempts") or 0),
                "deliveryStatus": record.get("status"),
            }
        )
    return payload


def _uncertain() -> DeliveryError:
    return DeliveryError(
        "DELIVERY_UNCERTAIN",
        "The provider may already have accepted this delivery, so it is not resent "
        "automatically. An operator must confirm it in the delivery ledger.",
    )


async def _after_lost_claim(
    outbox: Any,
    instance_id: str,
    step_id: str,
    plan: DeliveryPlan,
    attachment_ids: list[str],
) -> dict[str, Any]:
    """The claim was lost to another worker (or an expired lease)."""
    fresh = await outbox.get(instance_id, step_id)
    if fresh is None:
        raise DeliveryError(
            "DELIVERY_IN_PROGRESS", "Another worker owns this delivery."
        )
    if fresh["status"] == "DELIVERED":
        return _live_result(plan, attachment_ids, fresh)
    if fresh["status"] == "UNCERTAIN":
        raise _uncertain()
    if fresh["status"] == "FAILED":
        raise DeliveryError(
            "DELIVERY_FAILED",
            "This delivery is already recorded as failed; an operator can retry it.",
        )
    raise DeliveryError(
        "DELIVERY_IN_PROGRESS", "Another worker is delivering this step."
    )


async def deliver_terminal(
    step: dict[str, Any],
    *,
    state: dict[str, Any],
    vault: Any = None,
    delivery: DeliveryService | None = None,
    outbox: Any = None,
    recipient_choice: str | None = None,
) -> dict[str, Any]:
    """Resolve one terminal step and deliver it through `DeliveryService`.

    `recipient_choice` is the Gate 2 reviewer's destination, if they picked one;
    it is validated against the whitelist before the graph resumes.

    Without a configured vault the step stays simulated (development and unit
    tests): nothing is sent and no ledger row is created, so the simulated
    outcome remains visibly different from a live one.

    A live delivery goes through the durable outbox (Task 6): the intended
    delivery is recorded first, then claimed atomically, then sent. A provider
    error that may have been accepted is recorded UNCERTAIN and never resent;
    a definite error is retried at most `max_attempts` times. This module never
    talks to SMTP or the Bot API: the integration service decrypts, sends and
    drops the credential.
    """
    plan = resolve_plan(
        step,
        case_input=dict(state.get("input") or {}),
        ai_text=latest_ai_text(state.get("events")),
        prior_events=state.get("events"),
        recipient_choice=recipient_choice,
    )

    attachment_ids = _attachment_ids(plan)
    service = delivery if delivery is not None else DeliveryService(vault)
    if not service.configured:
        return _simulated_result(plan, attachment_ids)

    files = _files(plan)
    operator_id = str(state.get("operatorId") or "")
    if outbox is None:
        # An engine built without a database (unit tests) still sends, but
        # without a durable record; production always wires the outbox.
        await service.deliver(
            provider=plan.provider,
            operator_id=operator_id,
            recipient=plan.recipient,
            subject=plan.subject,
            body=plan.body,
            attachments=files,
        )
        return _live_result(plan, attachment_ids)

    instance_id = str(state.get("instanceId") or "")
    if not instance_id:
        raise DeliveryError(
            "DELIVERY_RECORD_MISSING",
            "This run has no instance id, so its delivery cannot be recorded.",
        )

    record = await outbox.prepare(
        instance_id=instance_id,
        step_id=str(step["id"]),
        plan=plan,
        attachment_ids=attachment_ids,
    )
    if record["status"] == "DELIVERED":
        return _live_result(plan, attachment_ids, record)
    if record["status"] == "FAILED":
        raise DeliveryError(
            "DELIVERY_FAILED",
            "This delivery is recorded as failed; an operator can review it "
            "in the delivery ledger.",
        )
    if record["status"] == "UNCERTAIN":
        raise _uncertain()

    claimed = await outbox.claim(instance_id, str(step["id"]))
    if claimed is None:
        return await _after_lost_claim(
            outbox, instance_id, str(step["id"]), plan, attachment_ids
        )
    record = claimed

    while True:
        try:
            await service.deliver(
                provider=plan.provider,
                operator_id=operator_id,
                recipient=plan.recipient,
                subject=plan.subject,
                body=plan.body,
                attachments=files,
            )
        except DeliveryError as exc:
            if getattr(exc, "may_have_sent", False):
                await outbox.mark_uncertain(
                    instance_id, str(step["id"]), int(record["attempts"]), exc.code
                )
                raise _uncertain() from None
            if not getattr(exc, "retryable", False):
                await outbox.mark_failed(
                    instance_id, str(step["id"]), int(record["attempts"]), exc.code
                )
                raise
            if int(record["attempts"]) >= int(record["max_attempts"]):
                await outbox.mark_failed(
                    instance_id, str(step["id"]), int(record["attempts"]), exc.code
                )
                raise DeliveryError(
                    "DELIVERY_ATTEMPTS_EXHAUSTED",
                    "Delivery failed after the maximum number of attempts; an "
                    "operator can review it in the delivery ledger.",
                ) from None
            await outbox.mark_retryable(
                instance_id, str(step["id"]), int(record["attempts"]), exc.code
            )
            retry = await outbox.claim(instance_id, str(step["id"]))
            if retry is None:
                return await _after_lost_claim(
                    outbox, instance_id, str(step["id"]), plan, attachment_ids
                )
            record = retry
            continue
        delivered = await outbox.mark_delivered(
            instance_id, str(step["id"]), int(record["attempts"])
        )
        return _live_result(plan, attachment_ids, delivered)


__all__ = [
    "AI_JSON_HELP",
    "DeliveryError",
    "DeliveryPlan",
    "deliver_terminal",
    "latest_ai_text",
    "_workflow_deliverables",
    "render",
    "resolve_plan",
]
