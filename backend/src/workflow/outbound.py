"""CASE — delivery planning for terminal Gmail/Telegram steps.

The workflow engine calls `deliver_terminal` only after Gate 2 has been
approved. Provider communication (Gmail SMTP, Telegram Bot API) lives in
`src/integrations`; this module only resolves who and what to send, then hands
the plan to `DeliveryService`. That service decrypts the credential just in
time through the existing `VaultService`, sends, and drops it.

A terminal node either names its destination itself (`recipientMode=manual`) or
uses the last AI step's answer (`recipientMode=ai`). For Gmail, AI mode takes
the destination and message from a JSON object:

    Gmail:     {"to": "...", "subject": "...", "body": "..."}

For Telegram, the system resolves the recipient from the configured chat id or
the authorised workspace/personal whitelist. The AI answer supplies only the
message text or document caption; a `chat_id` in that answer never overrides the
system destination. Text-only delivery is still `{"text": "..."}`.

`resolve_plan` is pure (apart from reading attachment metadata), so Gate 2 can
show the same destination the send will use before a person approves it.

Nothing in this module logs or returns a raw recipient, chat id or token: the
event result carries `recipientHash` (SHA-256 of the normalised recipient) so
the audit record can identify the destination without storing PII.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Sequence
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
from .document_engine import (
    EXTENSION_BY_FORMAT,
    DocumentError,
    validate_xlsx_workbook,
)
from .document_formats import validate_generated_document
from .documents import MIME_BY_FORMAT, resolve_document

AI_STEP_TYPES = {"llm_agent", "agent_react"}
_FENCED_JSON = re.compile(r"```(?:json)?\s*([\[{].*?[\]}])\s*```", re.S | re.I)

AI_JSON_HELP = {
    "gmail": '{"to": "name@example.com", "subject": "...", "body": "..."}',
    "telegram": '{"text": "..."}',
}

_TELEGRAM_CHAT_ID = re.compile(r"-?\d{1,20}")
_TELEGRAM_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,31}")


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
    # Where the destination came from: CONFIG, WHITELIST, AI, REVIEWER or NONE.
    recipient_source: str = "NONE"
    # EMAIL for Gmail, NUMERIC or USERNAME for Telegram.
    destination_type: str = "EMAIL"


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
    """Drop the standardisation prefix "tg:" from a Telegram destination.

    The ingress layer names a Telegram sender "tg:<id>", so a configured value
    or reviewer pick can copy that form. The Bot API and the whitelist use the
    bare numeric id or @username.
    """
    text = str(value or "").strip()
    if text.lower().startswith("tg:"):
        text = text[3:].strip().lstrip("@")
    return text


def _telegram_destination(value: str) -> tuple[str, str]:
    """Return (kind, Bot API value) for a Telegram destination.

    Kind is NUMERIC, USERNAME, INVALID or NONE. A stored username becomes one
    @username value; a numeric id stays unchanged. No numeric id is invented.
    """
    text = _telegram_recipient(value)
    if not text:
        return "NONE", ""
    if _TELEGRAM_CHAT_ID.fullmatch(text):
        return "NUMERIC", text
    handle = text.lstrip("@")
    if _TELEGRAM_USERNAME.fullmatch(handle):
        return "USERNAME", f"@{handle}"
    return "INVALID", text


def is_telegram_chat_id(value: str) -> bool:
    """True for a numeric Bot API chat id (private chat, group or channel)."""
    return _telegram_destination(value)[0] == "NUMERIC"


def telegram_whitelist_recipient(identifier: str) -> str:
    """Turn a stored whitelist identifier into a Bot API destination value.

    A numeric id stays numeric. A stored bare username becomes @username; the
    public/private eligibility is checked later with Telegram getChat.
    """
    kind, value = _telegram_destination(identifier)
    return value if kind in {"NUMERIC", "USERNAME"} else ""


def _mode(config: dict[str, Any]) -> str:
    chosen = str(config.get("recipientMode") or "manual").strip().lower()
    return chosen if chosen in {"manual", "ai"} else "manual"


def _workflow_deliverables(
    events: Sequence[dict[str, Any]] | None,
    *,
    requested_format: str | None = None,
) -> tuple[tuple[Path, str, str, str], ...]:
    """Find generated document outputs from completed Document nodes.

    Stored event paths are treated as untrusted input: `resolve_document`
    enforces that each file still exists inside the document builder folders.
    MIME types come from the file extension, not the stored event payload.
    When the user explicitly requested a format, a deliverable in another
    format is refused instead of sent.
    """
    requested = str(requested_format or "").strip().upper()
    deliverables: list[tuple[Path, str, str, str]] = []
    seen: set[Path] = set()
    for event in events or []:
        if event.get("stepType") != "document" or event.get("status") != "COMPLETED":
            continue
        result = event.get("result") or {}
        recorded = result.get("file")
        path = resolve_document(recorded)
        if path is None:
            if recorded:
                raise DeliveryError(
                    "DELIVERABLE_UNAVAILABLE",
                    "A document generated by this workflow is no longer available on disk.",
                )
            continue
        if path in seen:
            continue
        seen.add(path)
        fmt = str(result.get("format") or path.suffix.lstrip(".")).upper()
        expected_extension = EXTENSION_BY_FORMAT.get(fmt)
        mime_type = MIME_BY_FORMAT.get(fmt)
        if expected_extension is None or mime_type is None:
            raise DeliveryError(
                "DELIVERABLE_INVALID",
                "The generated document format is not supported for delivery.",
            )
        if requested and fmt != requested:
            raise DeliveryError(
                "DELIVERABLE_INVALID",
                f"The generated file is {fmt}, but the request asked for {requested}.",
            )
        if path.suffix.lower() != f".{expected_extension}":
            raise DeliveryError(
                "DELIVERABLE_INVALID",
                f"The generated file does not have the .{expected_extension} extension.",
            )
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
        if not attachment_name.lower().endswith(f".{expected_extension}"):
            raise DeliveryError(
                "DELIVERABLE_INVALID",
                f"The generated file name does not have the .{expected_extension} extension.",
            )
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
    authorised_telegram: Sequence[str] = (),
    resolved_recipient: str | None = None,
) -> DeliveryPlan:
    """Work out the destination and message for one terminal step.

    `recipient_choice` is the destination a reviewer picked at Gate 2. When it
    is set it wins over both the configured and the system-resolved recipient,
    the destination counts as MANUAL, and an AI answer without a recipient is no
    longer an error. The choice is checked against the whitelist before this
    call, so a person can never send to an unlisted destination.

    For Telegram in AI mode, `resolved_recipient` is the authorised recipient
    the Gate 2 check already resolved. A configured chat id or a single
    authorised whitelist recipient wins over the AI answer; an AI `chat_id`
    cannot override either.
    """
    provider = "gmail" if str(step.get("type")) == "gmail" else "telegram"
    config = dict(step.get("config") or {})
    mode = _mode(config)

    configured_recipient = ""
    recipient_source = "NONE"
    needs_selection = False
    if provider == "gmail":
        recipient = render(config.get("emailRecipient") or "", case_input)
        subject = render(config.get("subject") or "", case_input)
        body = render(config.get("body") or "", case_input)
        if recipient.strip():
            recipient_source = "CONFIG"
    else:
        configured_recipient = _telegram_recipient(
            render(config.get("telegramChatId") or "", case_input)
        )
        recipient = configured_recipient
        subject = ""
        body = render(config.get("telegramMessage") or "", case_input)
        if configured_recipient:
            recipient_source = "CONFIG"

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
    deliverables = (
        _workflow_deliverables(
            prior_events,
            requested_format=str(case_input.get("_document_format") or ""),
        )
        if attach_generated
        else ()
    )

    if mode == "ai":
        payload = _json_object(ai_text)
        if provider == "gmail":
            # The destination must come from the AI: a stale manual address is
            # never used as a fallback.
            recipient = _pick(payload, "to", "recipient", "email", "emailrecipient")
            recipient_source = "AI" if recipient else "NONE"
            subject = _pick(payload, "subject", "title") or subject
            body = _pick(payload, "body", "message", "text") or body
        else:
            ai_recipient = _pick(
                payload, "chat_id", "chatid", "chat", "to", "recipient"
            )
            body = _pick(payload, "text", "body", "message") or body
            system_recipient = _telegram_recipient(
                str(resolved_recipient or "").strip()
            )
            candidates: list[str] = []
            numeric_candidates: list[str] = []
            seen: set[str] = set()
            for raw in authorised_telegram:
                value = telegram_whitelist_recipient(str(raw or "").strip())
                if not value:
                    continue
                key = value.casefold()
                if key in seen:
                    continue
                seen.add(key)
                candidates.append(value)
                if is_telegram_chat_id(value):
                    numeric_candidates.append(value)
            if configured_recipient:
                recipient = configured_recipient
                recipient_source = "CONFIG"
            elif system_recipient:
                recipient = system_recipient
                recipient_source = "WHITELIST"
            elif len(numeric_candidates) == 1:
                # Existing numeric preference; a reviewer can still pick a
                # username explicitly at Gate 2.
                recipient = numeric_candidates[0]
                recipient_source = "WHITELIST"
            elif len(numeric_candidates) > 1:
                recipient = ""
                recipient_source = "NONE"
                needs_selection = True
            elif len(candidates) == 1:
                recipient = candidates[0]
                recipient_source = "WHITELIST"
            elif candidates:
                recipient = ""
                recipient_source = "NONE"
                needs_selection = True
            else:
                recipient = _telegram_recipient(ai_recipient)
                recipient_source = "AI" if recipient else "NONE"

    if provider == "telegram":
        recipient = _telegram_recipient(recipient)
        kind, value = _telegram_destination(recipient)
        if kind in {"NUMERIC", "USERNAME"}:
            recipient = value

    override = str(recipient_choice or "").strip()
    if provider == "telegram":
        override = _telegram_recipient(override)
        kind, value = _telegram_destination(override)
        if kind in {"NUMERIC", "USERNAME"}:
            override = value
    suggested = recipient.strip()
    if override:
        same = (
            override.lower() == suggested.lower()
            if provider == "gmail"
            else override == suggested
        )
        recipient = override
        recipient_source = "REVIEWER"
        destination_mode = "MANUAL"
        recipient_changed = (not suggested) or (not same)
    else:
        recipient = suggested
        if mode == "ai":
            if provider == "telegram" and recipient_source == "WHITELIST":
                destination_mode = "WHITELIST"
            elif provider == "telegram" and recipient_source == "CONFIG":
                destination_mode = "MANUAL"
            else:
                destination_mode = "AI_DECIDED"
        else:
            destination_mode = "MANUAL"
        recipient_changed = False

    destination_type = "EMAIL" if provider == "gmail" else "NONE"
    if provider == "telegram" and recipient:
        kind, value = _telegram_destination(recipient)
        if kind not in {"NUMERIC", "USERNAME"}:
            raise DeliveryError(
                "TELEGRAM_DESTINATION_INVALID",
                "The Telegram destination must be a numeric chat ID or a valid @username.",
            )
        recipient = value
        destination_type = kind

    if mode == "ai" and not recipient:
        if provider == "gmail":
            raise DeliveryError(
                "AI_RECIPIENT_MISSING",
                "The AI step did not name a recipient. Ask it to answer with JSON "
                f"such as {AI_JSON_HELP[provider]}.",
            )
        if needs_selection:
            raise DeliveryError(
                "TELEGRAM_RECIPIENT_MISSING",
                "More than one authorised Telegram recipient is on the workspace "
                "or personal whitelist. Select one at Gate 2.",
            )
        raise DeliveryError(
            "TELEGRAM_RECIPIENT_MISSING",
            "No authorised Telegram recipient could be resolved. Add a Telegram "
            "contact to the workspace or personal whitelist, or set a chat id on "
            "this step.",
        )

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
        recipient_source=recipient_source,
        destination_type=destination_type,
    )


def _attachment_ids(plan: DeliveryPlan) -> list[str]:
    return [item.id for item in plan.attachments] + [
        doc_id for _, _, _, doc_id in plan.deliverables
    ]


def delivery_type(plan: DeliveryPlan) -> str:
    """The content type a reviewer approves: a message, a document, or both."""
    has_text = bool(plan.body.strip())
    has_files = bool(plan.attachments or plan.deliverables)
    if has_text and has_files:
        return "TEXT_AND_DOCUMENT"
    if has_files:
        return "DOCUMENT"
    if has_text:
        return "TEXT"
    return "EMPTY"


def _delivery_files(plan: DeliveryPlan) -> list[dict[str, Any]]:
    """Read every attachment and generated document once, with safe metadata."""
    try:
        items: list[dict[str, Any]] = []
        for attachment in plan.attachments:
            items.append(
                {
                    "kind": "ATTACHMENT",
                    "id": attachment.id,
                    "name": attachment.name,
                    "mimeType": attachment.mime_type,
                    "bytes": read_attachment(attachment),
                }
            )
        for path, name, mime_type, doc_id in plan.deliverables:
            data = path.read_bytes()
            fmt = path.suffix.lstrip(".").upper()
            expected_extension = EXTENSION_BY_FORMAT.get(fmt)
            if expected_extension is None or path.suffix.lower() != f".{expected_extension}":
                raise DeliveryError(
                    "DELIVERABLE_INVALID",
                    "The generated file does not match its format.",
                )
            try:
                validate_generated_document(fmt, data, strict=False)
                if fmt == "XLSX":
                    validate_xlsx_workbook(data)
            except DocumentError:
                raise DeliveryError(
                    "DELIVERABLE_INVALID",
                    "The generated document is invalid.",
                ) from None
            items.append(
                {
                    "kind": "DOCUMENT",
                    "id": doc_id,
                    "name": name,
                    "mimeType": mime_type,
                    "bytes": data,
                }
            )
        return items
    except AttachmentError as exc:
        raise DeliveryError(exc.code, exc.message) from None
    except OSError:
        raise DeliveryError(
            "DELIVERABLE_UNAVAILABLE",
            "A document generated by this workflow is no longer available on disk.",
        ) from None


def _files_from_items(items: Sequence[dict[str, Any]]) -> list[tuple[str, str, bytes]]:
    return [
        (str(item["name"]), str(item["mimeType"]), bytes(item["bytes"]))
        for item in items
    ]


def _files(plan: DeliveryPlan) -> list[tuple[str, str, bytes]]:
    """Read the bytes once per attempt; a missing file is a definite failure."""
    return _files_from_items(_delivery_files(plan))


def _integrity_error(code: str, message: str) -> DeliveryError:
    exc = DeliveryError(code, message)
    exc.integrity_verified = False
    return exc


def _clean_resolved_destination(
    resolved_destination: dict[str, Any] | None,
) -> dict[str, str] | None:
    if not isinstance(resolved_destination, dict):
        return None
    cleaned: dict[str, str] = {}
    for key in ("id", "type", "username"):
        value = resolved_destination.get(key)
        if value not in (None, ""):
            cleaned[key] = str(value)
    return cleaned or None


def _snapshot_payload(
    plan: DeliveryPlan,
    *,
    instance_id: str,
    step_id: str,
    files: Sequence[dict[str, Any]],
    resolved_destination: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "version": 1,
        "instanceId": instance_id,
        "stepId": step_id,
        "provider": plan.provider,
        "channel": plan.channel,
        "destinationType": plan.destination_type,
        "recipient": plan.recipient,
        "resolvedDestination": _clean_resolved_destination(resolved_destination),
        "subject": plan.subject,
        "body": plan.body,
        "deliveryType": delivery_type(plan),
        "attachments": [
            {
                "kind": item["kind"],
                "id": item["id"],
                "name": item["name"],
                "mimeType": item["mimeType"],
                "sha256": sha256_hex(bytes(item["bytes"])),
            }
            for item in files
        ],
    }


def _snapshot_summary(payload: dict[str, Any]) -> dict[str, Any]:
    attachments = list(payload["attachments"])
    return {
        "approved": True,
        "resolved": True,
        "snapshotVersion": payload["version"],
        "instanceId": payload["instanceId"],
        "stepId": payload["stepId"],
        "provider": payload["provider"],
        "channel": payload["channel"],
        "destinationType": payload["destinationType"],
        "resolvedDestination": payload["resolvedDestination"],
        "deliveryType": payload["deliveryType"],
        "recipientHash": identifier_hash(payload["provider"], payload["recipient"]),
        "subjectHash": sha256_hex(payload["subject"]),
        "bodyHash": sha256_hex(payload["body"]),
        "resolvedDestinationHash": sha256_hex(
            json.dumps(payload["resolvedDestination"], sort_keys=True, separators=(",", ":"))
        ),
        "attachmentHashes": [entry["sha256"] for entry in attachments],
        "attachmentManifestHashes": [
            sha256_hex(json.dumps(entry, sort_keys=True, separators=(",", ":")))
            for entry in attachments
        ],
        "attachmentCount": len(attachments),
        # The hash covers instance/step/destination/message/type/files. A
        # person approves this one value, not permission to send later.
        "snapshotHash": sha256_hex(
            json.dumps(payload, sort_keys=True, separators=(",", ":"))
        ),
    }


def build_delivery_snapshot(
    plan: DeliveryPlan,
    *,
    instance_id: str,
    step_id: str,
    resolved_destination: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Capture the exact immutable payload shown at Gate 2 for approval."""
    files = _delivery_files(plan)
    payload = _snapshot_payload(
        plan,
        instance_id=instance_id,
        step_id=step_id,
        files=files,
        resolved_destination=resolved_destination,
    )
    return _snapshot_summary(payload)


def verify_delivery_snapshot(
    plan: DeliveryPlan,
    snapshot: dict[str, Any] | None,
    *,
    instance_id: str,
    step_id: str,
    files: Sequence[dict[str, Any]],
    resolved_destination: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Recompute the payload and fail closed if it differs from the approval."""
    if not isinstance(snapshot, dict) or snapshot.get("approved") is not True:
        raise _integrity_error(
            "DELIVERY_APPROVAL_MISSING",
            "This Telegram delivery has no explicit human approval. Approve it at Gate 2 before sending.",
        )
    if snapshot.get("resolved") is not True:
        raise _integrity_error(
            "DELIVERY_APPROVAL_MISSING",
            "No resolved Telegram delivery snapshot was approved. Prepare and approve a delivery before sending.",
        )
    expected_hash = str(snapshot.get("snapshotHash") or "").strip()
    if not expected_hash:
        raise _integrity_error(
            "DELIVERY_APPROVAL_MISSING",
            "The Telegram approval snapshot has no integrity hash. Request a new approval.",
        )
    if snapshot.get("instanceId") != instance_id or snapshot.get("stepId") != step_id:
        raise _integrity_error(
            "DELIVERY_PAYLOAD_CHANGED",
            "The approved Telegram delivery belongs to a different run or step. Request a new approval.",
        )
    current = _snapshot_summary(
        _snapshot_payload(
            plan,
            instance_id=instance_id,
            step_id=step_id,
            files=files,
            resolved_destination=resolved_destination,
        )
    )
    # Compare every approved field, not only the combined hash. A changed
    # snapshot field must also fail even if the old hash was left in place.
    if (
        current["recipientHash"] != snapshot.get("recipientHash")
        or current["provider"] != snapshot.get("provider")
        or current["channel"] != snapshot.get("channel")
        or current["destinationType"] != snapshot.get("destinationType")
        or current["resolvedDestinationHash"]
        != snapshot.get("resolvedDestinationHash")
    ):
        raise _integrity_error(
            "DELIVERY_RECIPIENT_CHANGED",
            "The Telegram destination changed after approval. Request a new approval before sending.",
        )
    if (
        current["bodyHash"] != snapshot.get("bodyHash")
        or current["subjectHash"] != snapshot.get("subjectHash")
        or current["deliveryType"] != snapshot.get("deliveryType")
    ):
        raise _integrity_error(
            "DELIVERY_MESSAGE_CHANGED",
            "The Telegram message changed after approval. Request a new approval before sending.",
        )
    if (
        current["attachmentHashes"] != snapshot.get("attachmentHashes")
        or current["attachmentManifestHashes"]
        != snapshot.get("attachmentManifestHashes")
    ):
        raise _integrity_error(
            "DELIVERY_DOCUMENT_CHANGED",
            "A Telegram document or attachment changed after approval. Request a new approval before sending.",
        )
    if current["snapshotHash"] != expected_hash:
        raise _integrity_error(
            "DELIVERY_PAYLOAD_CHANGED",
            "The approved Telegram delivery payload changed after approval. Request a new approval before sending.",
        )
    return current


def _simulated_result(
    plan: DeliveryPlan,
    attachment_ids: list[str],
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "channel": plan.channel,
        "delivered": False,
        "mode": "simulated",
        "recipientMode": plan.mode,
        "destinationMode": plan.destination_mode,
        "recipientSource": plan.recipient_source,
        "destinationType": plan.destination_type,
        "recipientChangedByHuman": plan.recipient_changed_by_human,
        "credentialLoaded": False,
        "attachmentCount": len(attachment_ids),
        "attachmentIds": attachment_ids,
        "recipientHash": (
            identifier_hash(plan.provider, plan.recipient) if plan.recipient else None
        ),
    }
    if snapshot is not None:
        payload["integrityVerified"] = True
        payload["snapshotHash"] = snapshot.get("snapshotHash")
    return payload


def _live_result(
    plan: DeliveryPlan,
    attachment_ids: list[str],
    record: dict[str, Any] | None = None,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The recorded outcome of a live delivery; replaying it never resends."""
    payload: dict[str, Any] = {
        "channel": plan.channel,
        "delivered": True,
        "mode": "live",
        "recipientMode": plan.mode,
        "destinationMode": plan.destination_mode,
        "recipientSource": plan.recipient_source,
        "destinationType": plan.destination_type,
        "recipientChangedByHuman": plan.recipient_changed_by_human,
        "credentialLoaded": True,
        "attachmentCount": len(attachment_ids),
        "attachmentIds": attachment_ids,
        "recipientHash": identifier_hash(plan.provider, plan.recipient),
        "durable": True,
    }
    if snapshot is not None:
        payload["integrityVerified"] = True
        payload["snapshotHash"] = snapshot.get("snapshotHash")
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


def _cancelled() -> DeliveryError:
    return DeliveryError(
        "DELIVERY_CANCELLED",
        "This workflow was cancelled before the delivery could be sent, so nothing "
        "was sent.",
    )


async def _after_lost_claim(
    outbox: Any,
    instance_id: str,
    step_id: str,
    plan: DeliveryPlan,
    attachment_ids: list[str],
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The claim was refused or lost; a closed run must not send."""
    if not await outbox.instance_open(instance_id):
        raise _cancelled()
    fresh = await outbox.get(instance_id, step_id)
    if fresh is None:
        raise DeliveryError(
            "DELIVERY_IN_PROGRESS", "Another worker owns this delivery."
        )
    if fresh["status"] == "DELIVERED":
        return _live_result(plan, attachment_ids, fresh, snapshot)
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
    resolved_recipient: str | None = None,
    approved_snapshot: dict[str, Any] | None = None,
    approved_by: str | None = None,
    authorise_recipient: Callable[[str, str, str], Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """Resolve one terminal step and deliver it through `DeliveryService`.

    `recipient_choice` is the Gate 2 reviewer's destination, if they picked one;
    it is validated against the whitelist before the graph resumes.

    A Telegram send also needs the immutable Gate 2 approval snapshot and the
    approving reviewer's id. Before any provider call the payload is rehashed,
    compared with that snapshot, and the recipient is checked against the
    current whitelist. A missing or changed approval fails closed.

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
        resolved_recipient=resolved_recipient,
    )

    instance_id = str(state.get("instanceId") or "")
    step_id = str(step["id"])
    is_telegram = plan.provider == "telegram"
    operator_id = str(state.get("operatorId") or "")
    service = delivery if delivery is not None else DeliveryService(vault)
    file_items: list[dict[str, Any]] | None = None
    verified_snapshot: dict[str, Any] | None = None
    current_resolved: dict[str, Any] | None = None
    if is_telegram:
        if not isinstance(approved_snapshot, dict) or approved_snapshot.get("approved") is not True:
            raise _integrity_error(
                "DELIVERY_APPROVAL_MISSING",
                "This Telegram delivery has no explicit human approval. Approve it at Gate 2 before sending.",
            )
        if approved_snapshot.get("resolved") is not True:
            raise _integrity_error(
                "DELIVERY_APPROVAL_MISSING",
                "No resolved Telegram delivery snapshot was approved. Prepare and approve a delivery before sending.",
            )
        file_items = _delivery_files(plan)
        expected_resolved = approved_snapshot.get("resolvedDestination")
        verified_snapshot = verify_delivery_snapshot(
            plan,
            approved_snapshot,
            instance_id=instance_id,
            step_id=step_id,
            files=file_items,
            resolved_destination=expected_resolved,
        )
        reviewer = str(approved_by or "").strip()
        if not reviewer or authorise_recipient is None:
            raise _integrity_error(
                "DELIVERY_AUTHORISATION_UNAVAILABLE",
                "The Telegram recipient could not be rechecked against the whitelist before sending.",
            )
        allowed = await authorise_recipient(reviewer, plan.channel, plan.recipient)
        if not allowed:
            raise _integrity_error(
                "DELIVERY_RECIPIENT_NOT_AUTHORISED",
                "The approved Telegram recipient is no longer on the workspace or personal whitelist.",
            )
        if plan.destination_type == "USERNAME" and service.configured:
            inspector = getattr(service, "validate_telegram_destination", None)
            if inspector is None:
                raise _integrity_error(
                    "DELIVERY_DESTINATION_UNVERIFIED",
                    "The Telegram username could not be rechecked before sending.",
                )
            try:
                current_resolved = await inspector(
                    operator_id=operator_id,
                    destination=plan.recipient,
                    destination_type=plan.destination_type,
                )
            except DeliveryError as exc:
                raise _integrity_error(exc.code, exc.message) from None
            verified_snapshot = verify_delivery_snapshot(
                plan,
                approved_snapshot,
                instance_id=instance_id,
                step_id=step_id,
                files=file_items,
                resolved_destination=current_resolved,
            )

    attachment_ids = _attachment_ids(plan)
    if not service.configured:
        return _simulated_result(plan, attachment_ids, verified_snapshot)

    # Public usernames stay @username destinations. A linked private account is
    # displayed as @username but sent to its verified numeric chat id internally.
    send_recipient = plan.recipient
    if (
        is_telegram
        and plan.destination_type == "USERNAME"
        and isinstance(current_resolved, dict)
        and str(current_resolved.get("type") or "").lower() == "private"
        and current_resolved.get("id")
    ):
        send_recipient = str(current_resolved["id"])

    files = (
        _files_from_items(file_items) if file_items is not None else _files(plan)
    )
    if outbox is None:
        # An engine built without a database (unit tests) still sends, but
        # without a durable record; production always wires the outbox.
        try:
            await service.deliver(
                provider=plan.provider,
                operator_id=operator_id,
                recipient=send_recipient,
                subject=plan.subject,
                body=plan.body,
                attachments=files,
            )
        except DeliveryError as exc:
            if is_telegram:
                exc.integrity_verified = True
            raise
        return _live_result(plan, attachment_ids, snapshot=verified_snapshot)

    if not instance_id:
        raise DeliveryError(
            "DELIVERY_RECORD_MISSING",
            "This run has no instance id, so its delivery cannot be recorded.",
        )

    record = await outbox.prepare(
        instance_id=instance_id,
        step_id=step_id,
        plan=plan,
        attachment_ids=attachment_ids,
    )
    if record["status"] == "DELIVERED":
        return _live_result(plan, attachment_ids, record, verified_snapshot)
    if record["status"] == "FAILED":
        if not await outbox.instance_open(instance_id):
            raise _cancelled()
        raise DeliveryError(
            "DELIVERY_FAILED",
            "This delivery is recorded as failed; an operator can review it "
            "in the delivery ledger.",
        )
    if record["status"] == "UNCERTAIN":
        raise _uncertain()

    claimed = await outbox.claim(instance_id, step_id)
    if claimed is None:
        return await _after_lost_claim(
            outbox, instance_id, step_id, plan, attachment_ids, verified_snapshot
        )
    record = claimed

    while True:
        try:
            await service.deliver(
                provider=plan.provider,
                operator_id=operator_id,
                recipient=send_recipient,
                subject=plan.subject,
                body=plan.body,
                attachments=files,
            )
        except DeliveryError as exc:
            if is_telegram:
                exc.integrity_verified = True
            if getattr(exc, "may_have_sent", False):
                await outbox.mark_uncertain(
                    instance_id, step_id, int(record["attempts"]), exc.code
                )
                raise _uncertain() from None
            if not getattr(exc, "retryable", False):
                await outbox.mark_failed(
                    instance_id, step_id, int(record["attempts"]), exc.code
                )
                raise
            if int(record["attempts"]) >= int(record["max_attempts"]):
                await outbox.mark_failed(
                    instance_id, step_id, int(record["attempts"]), exc.code
                )
                error = DeliveryError(
                    "DELIVERY_ATTEMPTS_EXHAUSTED",
                    "Delivery failed after the maximum number of attempts; an "
                    "operator can review it in the delivery ledger.",
                )
                if is_telegram:
                    error.integrity_verified = True
                raise error from None
            await outbox.mark_retryable(
                instance_id, step_id, int(record["attempts"]), exc.code
            )
            retry = await outbox.claim(instance_id, step_id)
            if retry is None:
                return await _after_lost_claim(
                    outbox, instance_id, step_id, plan, attachment_ids, verified_snapshot
                )
            record = retry
            continue
        delivered = await outbox.mark_delivered(
            instance_id, step_id, int(record["attempts"])
        )
        return _live_result(plan, attachment_ids, delivered, verified_snapshot)


__all__ = [
    "AI_JSON_HELP",
    "DeliveryError",
    "DeliveryPlan",
    "build_delivery_snapshot",
    "deliver_terminal",
    "delivery_type",
    "is_telegram_chat_id",
    "latest_ai_text",
    "_workflow_deliverables",
    "render",
    "resolve_plan",
    "verify_delivery_snapshot",
]
