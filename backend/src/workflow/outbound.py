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
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

# Existing tests patch `src.workflow.outbound.aiosmtplib` / `.httpx`; both
# resolve to the shared client modules the integrations package uses, so they
# still intercept the real client. New code imports nothing provider-specific.
import aiosmtplib  # noqa: F401
import httpx  # noqa: F401

from ..integrations import DeliveryError, DeliveryService
from ..security.whitelist import (
    WhitelistValidationError,
    identifier_hash,
    normalize_identifier,
)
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
    "gmail": (
        '{"to": ["name@example.com"], "recipients": [{"address": "name@example.com", '
        '"label": "Name"}], "subject": "...", "body": "...", "rationale": "..."}'
    ),
    "telegram": (
        '{"chat_id": ["-100123456"], "recipients": [{"chat_id": "-100123456", '
        '"label": "Name"}], "text": "...", "rationale": "..."}'
    ),
}

_MAX_RECIPIENTS = 50


@dataclass(frozen=True, slots=True)
class DeliveryTarget:
    """One resolved recipient, with optional friendly context for Gate 2."""

    recipient: str
    label: str = ""
    rationale: str = ""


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
    # All resolved targets, in order. `recipient` stays the first target for
    # older callers and single-recipient records.
    targets: tuple[DeliveryTarget, ...] = ()
    rationale: str = ""

    @property
    def recipients(self) -> tuple[str, ...]:
        return tuple(target.recipient for target in self.targets) if self.targets else (
            (self.recipient,) if self.recipient else ()
        )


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
    return text.lstrip("@") if text.startswith("@") else text


def _split_values(value: Any) -> list[str]:
    """Accept a single string, a list of strings or legacy comma/newline text."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item or "").strip()]
    text = str(value).strip()
    if not text:
        return []
    return [part.strip() for part in re.split(r"[,;\n]+", text) if part.strip()]


def _clean_target(provider: str, value: str) -> str:
    text = str(value or "").strip()
    if provider == "telegram":
        return _telegram_recipient(text)
    return text


def _targets_from_values(
    provider: str,
    values: Sequence[str],
    *,
    labels: dict[str, str] | None = None,
    rationales: dict[str, str] | None = None,
) -> tuple[DeliveryTarget, ...]:
    """Validate, clean and de-duplicate recipients; raise on any invalid one.

    Dedupe uses the whitelist's canonical form (lowercase for Gmail, bare id or
    handle for Telegram) while the saved spelling is kept for display.
    """
    channel = "GMAIL" if provider == "gmail" else "TELEGRAM"
    seen: set[str] = set()
    targets: list[DeliveryTarget] = []
    clean_labels = {
        _clean_target(provider, key).lower(): label
        for key, label in (labels or {}).items()
        if str(label or "").strip()
    }
    clean_rationales = {
        _clean_target(provider, key).lower(): reason
        for key, reason in (rationales or {}).items()
        if str(reason or "").strip()
    }
    for raw in values:
        cleaned = _clean_target(provider, raw)
        if not cleaned:
            continue
        try:
            canonical = normalize_identifier(channel, "EXACT", cleaned)
        except WhitelistValidationError:
            noun = "email address" if provider == "gmail" else "Telegram chat id or username"
            raise DeliveryError(
                "RECIPIENT_INVALID",
                f"One recipient is not a valid {noun}. Fix or remove it before sending.",
            ) from None
        if canonical in seen:
            continue
        if len(targets) >= _MAX_RECIPIENTS:
            raise DeliveryError(
                "RECIPIENT_LIMIT_EXCEEDED",
                f"A send step can target at most {_MAX_RECIPIENTS} recipients.",
            )
        seen.add(canonical)
        targets.append(
            DeliveryTarget(
                recipient=cleaned,
                label=clean_labels.get(canonical, ""),
                rationale=clean_rationales.get(canonical, ""),
            )
        )
    return tuple(targets)


def _ai_targets(
    payload: dict[str, Any], provider: str
) -> tuple[tuple[DeliveryTarget, ...], str]:
    """Read structured recipients from the AI JSON, old single fields included."""
    rationale = _pick(payload, "rationale", "reason", "explanation", "notes")
    entries: list[DeliveryTarget] = []
    structured = payload.get("recipients") or payload.get("targets")
    if isinstance(structured, (list, tuple)):
        for item in structured:
            if isinstance(item, dict):
                lowered = {str(k).strip().lower(): v for k, v in item.items()}
                if provider == "gmail":
                    address = _pick(lowered, "address", "email", "to", "recipient")
                else:
                    address = _pick(
                        lowered, "chat_id", "chatid", "id", "recipient", "to", "username"
                    )
                label = _pick(lowered, "label", "name", "username", "display_name")
                reason = _pick(lowered, "rationale", "reason", "note", "explanation")
                if address:
                    entries.append(
                        DeliveryTarget(recipient=address, label=label, rationale=reason)
                    )
            elif isinstance(item, (str, int, float)) and str(item).strip():
                entries.append(DeliveryTarget(recipient=str(item).strip()))
    if entries:
        return tuple(entries), rationale

    if provider == "gmail":
        raw_values = _split_values(
            payload.get("to") or payload.get("recipient") or payload.get("email") or payload.get("emailrecipient")
        )
    else:
        raw_values = _split_values(
            payload.get("chat_id") or payload.get("chatid") or payload.get("chat") or payload.get("to") or payload.get("recipient")
        )
    labels: dict[str, str] = {}
    for key in ("labels", "recipient_labels"):
        mapping = payload.get(key)
        if isinstance(mapping, dict):
            labels.update({str(k): str(v) for k, v in mapping.items() if str(v or "").strip()})
    return tuple(DeliveryTarget(recipient=value) for value in raw_values), rationale


def _normalized_override(provider: str, value: str | Sequence[str] | None) -> tuple[str, ...]:
    if value is None:
        return ()
    values = _split_values(value) if isinstance(value, str) else _split_values(list(value))
    return tuple(target.recipient for target in _targets_from_values(provider, values))


def _validated_targets(
    provider: str, raw_targets: Sequence[DeliveryTarget]
) -> tuple[DeliveryTarget, ...]:
    return _targets_from_values(
        provider,
        [target.recipient for target in raw_targets],
        labels={target.recipient: target.label for target in raw_targets},
        rationales={target.recipient: target.rationale for target in raw_targets},
    )


def _same_targets(provider: str, left: Sequence[str], right: Sequence[str]) -> bool:
    channel = "GMAIL" if provider == "gmail" else "TELEGRAM"
    def canonical(values: Sequence[str]) -> list[str]:
        result: list[str] = []
        for value in values:
            try:
                result.append(normalize_identifier(channel, "EXACT", _clean_target(provider, value)))
            except WhitelistValidationError:
                result.append(_clean_target(provider, value).lower())
        return result
    return canonical(left) == canonical(right)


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
    rationale = ""

    if provider == "gmail":
        recipient_values = [
            render(item, case_input) for item in _split_values(config.get("emailRecipient"))
        ]
        subject = render(config.get("subject") or "", case_input)
        body = render(config.get("body") or "", case_input)
    else:
        recipient_values = [
            render(item, case_input) for item in _split_values(config.get("telegramChatId"))
        ]
        subject = ""
        body = render(config.get("telegramMessage") or "", case_input)
    targets = _targets_from_values(provider, recipient_values) if recipient_values else ()
    recipient = targets[0].recipient if targets else ""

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
            subject = _pick(payload, "subject", "title") or subject
            body = _pick(payload, "body", "message", "text") or body
        else:
            body = _pick(payload, "text", "body", "message") or body
        # The destination must come from the AI: a stale manual address is never
        # used as a fallback. A structured list supports one or many targets.
        raw_targets, rationale = _ai_targets(payload, provider)
        targets = _validated_targets(provider, raw_targets) if raw_targets else ()
        override_values = _normalized_override(provider, recipient_choice)
        if not targets and not override_values:
            raise DeliveryError(
                "AI_RECIPIENT_MISSING",
                "The AI step did not name a recipient. Ask it to answer with JSON "
                f"such as {AI_JSON_HELP[provider]}.",
            )
        recipient = targets[0].recipient if targets else ""

    override_values = _normalized_override(provider, recipient_choice)
    suggested_targets = targets
    suggested_values = [target.recipient for target in suggested_targets]
    if override_values:
        override_targets = _targets_from_values(provider, override_values)
        recipient_changed = not _same_targets(provider, override_values, suggested_values)
        targets = override_targets
        destination_mode = "MANUAL"
    else:
        destination_mode = "AI_DECIDED" if mode == "ai" else "MANUAL"
        recipient_changed = False
    recipient = targets[0].recipient if targets else ""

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
        targets=tuple(targets),
        rationale=rationale,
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


def _plan_targets(plan: DeliveryPlan) -> tuple[DeliveryTarget, ...]:
    if plan.targets:
        return plan.targets
    return (DeliveryTarget(plan.recipient),) if plan.recipient else ()


def _target_hash(plan: DeliveryPlan, target: DeliveryTarget) -> str | None:
    return identifier_hash(plan.provider, target.recipient) if target.recipient else None


def _outcome_counts(targets: list[dict[str, Any]]) -> tuple[int, int, int]:
    delivered = sum(1 for item in targets if item.get("status") == "DELIVERED")
    failed = sum(
        1
        for item in targets
        if item.get("status") in {"FAILED", "UNCERTAIN"}
    )
    return len(targets), delivered, failed


def _simulated_result(plan: DeliveryPlan, attachment_ids: list[str]) -> dict[str, Any]:
    resolved = _plan_targets(plan)
    hashes = [_target_hash(plan, target) for target in resolved]
    targets = [
        {"index": index + 1, "recipientHash": value, "status": "SIMULATED"}
        for index, value in enumerate(hashes)
    ] or [{"index": 1, "recipientHash": None, "status": "SIMULATED"}]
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
        "recipientHash": hashes[0] if hashes else None,
        "recipientCount": len(hashes) or 1,
        "recipientHashes": hashes,
        "deliveredCount": 0,
        "failedCount": 0,
        "targets": targets,
        "rationale": plan.rationale,
    }


def _live_result(
    plan: DeliveryPlan,
    attachment_ids: list[str],
    record: dict[str, Any] | None = None,
    target_statuses: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The recorded outcome of a live delivery; replaying it never resends."""
    resolved = _plan_targets(plan)
    hashes = [_target_hash(plan, target) for target in resolved]
    if target_statuses is None:
        status = str(record.get("status")) if record is not None else "DELIVERED"
        target_statuses = [
            {"index": index + 1, "recipientHash": value, "status": status}
            for index, value in enumerate(hashes)
        ] or [{"index": 1, "recipientHash": None, "status": status}]
    count, delivered_count, failed_count = _outcome_counts(target_statuses)
    payload: dict[str, Any] = {
        "channel": plan.channel,
        "delivered": failed_count == 0,
        "mode": "live",
        "recipientMode": plan.mode,
        "destinationMode": plan.destination_mode,
        "recipientChangedByHuman": plan.recipient_changed_by_human,
        "credentialLoaded": True,
        "attachmentCount": len(attachment_ids),
        "attachmentIds": attachment_ids,
        "recipientHash": hashes[0] if hashes else (
            identifier_hash(plan.provider, plan.recipient) if plan.recipient else None
        ),
        "recipientCount": count,
        "recipientHashes": hashes,
        "deliveredCount": delivered_count,
        "failedCount": failed_count,
        "targets": target_statuses,
        "rationale": plan.rationale,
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


async def _deliver_one_with_outbox(
    outbox: Any,
    instance_id: str,
    step_key: str,
    plan: DeliveryPlan,
    attachment_ids: list[str],
    files: list[tuple[str, str, bytes]],
    service: DeliveryService,
    operator_id: str,
) -> dict[str, Any]:
    record = await outbox.prepare(
        instance_id=instance_id,
        step_id=step_key,
        plan=plan,
        attachment_ids=attachment_ids,
    )
    if record["status"] == "DELIVERED":
        return record
    if record["status"] == "FAILED":
        raise DeliveryError(
            "DELIVERY_FAILED",
            "This delivery is recorded as failed; an operator can review it "
            "in the delivery ledger.",
        )
    if record["status"] == "UNCERTAIN":
        raise _uncertain()
    claimed = await outbox.claim(instance_id, step_key)
    if claimed is None:
        fresh = await outbox.get(instance_id, step_key)
        if fresh is None:
            raise DeliveryError(
                "DELIVERY_IN_PROGRESS", "Another worker owns this delivery."
            )
        if fresh["status"] == "DELIVERED":
            return fresh
        if fresh["status"] == "UNCERTAIN":
            raise _uncertain()
        if fresh["status"] == "FAILED":
            raise DeliveryError(
                "DELIVERY_FAILED",
                "This delivery is recorded as failed; an operator can review it "
                "in the delivery ledger.",
            )
        raise DeliveryError(
            "DELIVERY_IN_PROGRESS", "Another worker is delivering this step."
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
                    instance_id, step_key, int(record["attempts"]), exc.code
                )
                raise _uncertain() from None
            if not getattr(exc, "retryable", False):
                await outbox.mark_failed(
                    instance_id, step_key, int(record["attempts"]), exc.code
                )
                raise
            if int(record["attempts"]) >= int(record["max_attempts"]):
                await outbox.mark_failed(
                    instance_id, step_key, int(record["attempts"]), exc.code
                )
                raise DeliveryError(
                    "DELIVERY_ATTEMPTS_EXHAUSTED",
                    "Delivery failed after the maximum number of attempts; an "
                    "operator can review it in the delivery ledger.",
                ) from None
            await outbox.mark_retryable(
                instance_id, step_key, int(record["attempts"]), exc.code
            )
            retry = await outbox.claim(instance_id, step_key)
            if retry is None:
                fresh = await outbox.get(instance_id, step_key)
                if fresh is not None and fresh["status"] == "DELIVERED":
                    return fresh
                if fresh is not None and fresh["status"] == "UNCERTAIN":
                    raise _uncertain()
                raise DeliveryError(
                    "DELIVERY_IN_PROGRESS", "Another worker is delivering this step."
                )
            record = retry
            continue
        delivered = await outbox.mark_delivered(
            instance_id, step_key, int(record["attempts"])
        )
        return delivered if delivered is not None else record


async def _deliver_multi_target(
    plan: DeliveryPlan,
    *,
    step_id: str,
    state: dict[str, Any],
    service: DeliveryService,
    outbox: Any,
    files: list[tuple[str, str, bytes]],
    attachment_ids: list[str],
    operator_id: str,
) -> dict[str, Any]:
    """Send once per target, in order, recording each target's own outcome."""
    instance_id = str(state.get("instanceId") or "")
    if outbox is not None and not instance_id:
        raise DeliveryError(
            "DELIVERY_RECORD_MISSING",
            "This run has no instance id, so its delivery cannot be recorded.",
        )
    statuses: list[dict[str, Any]] = []
    errors: list[DeliveryError] = []
    for index, target in enumerate(_plan_targets(plan)):
        single = DeliveryPlan(
            provider=plan.provider,
            channel=plan.channel,
            mode=plan.mode,
            recipient=target.recipient,
            subject=plan.subject,
            body=plan.body,
            attachments=plan.attachments,
            deliverables=plan.deliverables,
            destination_mode=plan.destination_mode,
            recipient_changed_by_human=plan.recipient_changed_by_human,
            targets=(target,),
            rationale=plan.rationale,
        )
        status: dict[str, Any] = {
            "index": index + 1,
            "recipientHash": _target_hash(plan, target),
            "status": "FAILED",
        }
        try:
            if outbox is None:
                await service.deliver(
                    provider=plan.provider,
                    operator_id=operator_id,
                    recipient=target.recipient,
                    subject=plan.subject,
                    body=plan.body,
                    attachments=files,
                )
                status["status"] = "DELIVERED"
            else:
                record = await _deliver_one_with_outbox(
                    outbox,
                    instance_id,
                    f"{step_id}#{index + 1}",
                    single,
                    attachment_ids,
                    files,
                    service,
                    operator_id,
                )
                status.update(
                    {
                        "status": str(record.get("status") or "DELIVERED"),
                        "deliveryId": record.get("delivery_id"),
                        "attempts": int(record.get("attempts") or 0),
                    }
                )
        except DeliveryError as exc:
            status["errorCode"] = exc.code
            status["status"] = (
                "UNCERTAIN" if exc.code == "DELIVERY_UNCERTAIN" else "FAILED"
            )
            errors.append(exc)
        statuses.append(status)
    result = _live_result(plan, attachment_ids, None, statuses)
    if not errors:
        return result
    if int(result["deliveredCount"]) > 0:
        raise DeliveryError(
            "DELIVERY_PARTIAL_FAILED",
            f"{result['deliveredCount']} of {result['recipientCount']} recipients "
            "received the message; the others failed and can be retried.",
            details=result,
        )
    raise DeliveryError(errors[0].code, errors[0].message, details=result)


async def deliver_terminal(
    step: dict[str, Any],
    *,
    state: dict[str, Any],
    vault: Any = None,
    delivery: DeliveryService | None = None,
    outbox: Any = None,
    recipient_choice: str | Sequence[str] | None = None,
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
    if len(_plan_targets(plan)) > 1:
        return await _deliver_multi_target(
            plan,
            step_id=str(step["id"]),
            state=state,
            service=service,
            outbox=outbox,
            files=files,
            attachment_ids=attachment_ids,
            operator_id=operator_id,
        )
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
    "DeliveryTarget",
    "deliver_terminal",
    "latest_ai_text",
    "_workflow_deliverables",
    "render",
    "resolve_plan",
]
