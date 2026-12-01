"""CASE — real outbound delivery for terminal Gmail/Telegram steps.

The workflow engine calls `deliver_terminal` only after Gate 2 has been
approved. Credentials are decrypted just in time by the existing
`VaultService.decrypt_secret` (never here), used for one send, and dropped.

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
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import aiosmtplib
import httpx

from ..security.verification import parse_gmail_secret
from ..security.whitelist import identifier_hash
from ..standardization.utils import sha256_hex
from .attachments import (
    AttachmentError,
    StoredAttachment,
    attachment_items,
    read_attachment,
)
from .documents import MIME_BY_FORMAT, resolve_document

GMAIL_SMTP_HOST = "smtp.gmail.com"
GMAIL_SMTP_PORT = 587
TELEGRAM_API_ROOT = "https://api.telegram.org"
DELIVERY_TIMEOUT_SECONDS = 20

AI_STEP_TYPES = {"llm_agent", "agent_react"}
_FENCED_JSON = re.compile(r"```(?:json)?\s*([\[{].*?[\]}])\s*```", re.S | re.I)

AI_JSON_HELP = {
    "gmail": '{"to": "name@example.com", "subject": "...", "body": "..."}',
    "telegram": '{"chat_id": "-100123456", "text": "..."}',
}


class DeliveryError(Exception):
    """A terminal step could not deliver; `code` is safe to expose."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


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
) -> DeliveryPlan:
    """Work out the destination and message for one terminal step."""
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
        if not recipient:
            raise DeliveryError(
                "AI_RECIPIENT_MISSING",
                "The AI step did not name a recipient. Ask it to answer with JSON "
                f"such as {AI_JSON_HELP[provider]}.",
            )

    return DeliveryPlan(
        provider=provider,
        channel=provider.upper(),
        mode=mode,
        recipient=recipient.strip(),
        subject=subject,
        body=body,
        attachments=attachments,
        deliverables=deliverables,
    )


async def send_gmail(
    *,
    secret: str,
    recipient: str,
    subject: str,
    body: str,
    attachments: Sequence[tuple[str, str, bytes]] = (),
) -> None:
    """Send one message through smtp.gmail.com:587 with STARTTLS."""
    try:
        address, password = parse_gmail_secret(secret)
    except ValueError:
        raise DeliveryError(
            "GMAIL_CREDENTIAL_INVALID", "The stored Gmail credential is unusable."
        ) from None
    target = (recipient or "").strip()
    if not target:
        raise DeliveryError("GMAIL_RECIPIENT_MISSING", "This Gmail step needs a recipient.")

    message = EmailMessage()
    message["From"] = address
    message["To"] = target
    message["Subject"] = subject or "CASE workflow result"
    message.set_content(body or "")
    for name, mime_type, data in attachments:
        maintype, _, subtype = (mime_type or "application/octet-stream").partition("/")
        message.add_attachment(
            data,
            maintype=maintype or "application",
            subtype=subtype or "octet-stream",
            filename=name,
        )

    client = aiosmtplib.SMTP(
        hostname=GMAIL_SMTP_HOST,
        port=GMAIL_SMTP_PORT,
        start_tls=True,
        timeout=DELIVERY_TIMEOUT_SECONDS,
    )
    try:
        await client.connect()
        await client.login(address, password)
        await client.send_message(message)
    except Exception:
        raise DeliveryError("GMAIL_DELIVERY_FAILED", "The email could not be sent.") from None
    finally:
        try:
            await client.quit()
        except Exception:
            pass


def _telegram_failed() -> DeliveryError:
    return DeliveryError("TELEGRAM_DELIVERY_FAILED", "Telegram refused the message.")


async def _telegram_ok(response: Any) -> None:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if response.status_code != 200 or not isinstance(payload, dict) or payload.get("ok") is not True:
        raise _telegram_failed()


async def send_telegram(
    *,
    secret: str,
    chat_id: str,
    text: str,
    attachments: Sequence[tuple[str, str, bytes]] = (),
) -> None:
    """Send one message, then any documents, through the operator's bot."""
    token = (secret or "").strip()
    if not token:
        raise DeliveryError("TELEGRAM_CREDENTIAL_MISSING", "No Telegram bot token is connected.")
    target = (chat_id or "").strip()
    if not target:
        raise DeliveryError("TELEGRAM_CHAT_MISSING", "This Telegram step needs a chat id.")

    try:
        async with httpx.AsyncClient(timeout=DELIVERY_TIMEOUT_SECONDS) as client:
            response = await client.post(
                f"{TELEGRAM_API_ROOT}/bot{token}/sendMessage",
                json={"chat_id": target, "text": text or ""},
            )
            await _telegram_ok(response)
            for name, mime_type, data in attachments:
                response = await client.post(
                    f"{TELEGRAM_API_ROOT}/bot{token}/sendDocument",
                    data={"chat_id": target},
                    files={"document": (name, data, mime_type)},
                )
                await _telegram_ok(response)
    except DeliveryError:
        raise
    except Exception:
        raise DeliveryError("TELEGRAM_DELIVERY_FAILED", "The Telegram message could not be sent.") from None


async def deliver_terminal(step: dict[str, Any], *, state: dict[str, Any], vault: Any) -> dict[str, Any]:
    """Decrypt the operator's credential and deliver one terminal step.

    Without a configured vault the step stays simulated (development and unit
    tests). With a vault, a missing or unusable credential is a real failure so
    a run never reports a delivery that did not happen.
    """
    plan = resolve_plan(
        step,
        case_input=dict(state.get("input") or {}),
        ai_text=latest_ai_text(state.get("events")),
        prior_events=state.get("events"),
    )

    attachment_ids = [item.id for item in plan.attachments] + [
        doc_id for _, _, _, doc_id in plan.deliverables
    ]
    if vault is None:
        return {
            "channel": plan.channel,
            "delivered": False,
            "mode": "simulated",
            "recipientMode": plan.mode,
            "credentialLoaded": False,
            "attachmentCount": len(attachment_ids),
            "attachmentIds": attachment_ids,
            "recipientHash": (
                identifier_hash(plan.provider, plan.recipient) if plan.recipient else None
            ),
        }

    operator_id = str(state.get("operatorId") or "")
    if not operator_id:
        raise DeliveryError("OPERATOR_MISSING", "This step has no operator to deliver as.")
    try:
        secret = await vault.decrypt_secret(operator_id, plan.provider)
    except Exception:
        secret = None
    if not secret:
        raise DeliveryError(
            "INTEGRATION_NOT_CONNECTED",
            f"Connect {plan.provider.title()} in the Integration Vault before this step can send.",
        )

    try:
        files = [(item.name, item.mime_type, read_attachment(item)) for item in plan.attachments]
        files.extend(
            (name, mime_type, path.read_bytes())
            for path, name, mime_type, _doc_id in plan.deliverables
        )
    except AttachmentError as exc:
        raise DeliveryError(exc.code, exc.message) from None
    except OSError:
        raise DeliveryError(
            "DELIVERABLE_UNAVAILABLE",
            "A document generated by this workflow is no longer available on disk.",
        ) from None

    if plan.provider == "gmail":
        await send_gmail(
            secret=secret,
            recipient=plan.recipient,
            subject=plan.subject,
            body=plan.body,
            attachments=files,
        )
    else:
        await send_telegram(
            secret=secret,
            chat_id=plan.recipient,
            text=plan.body,
            attachments=files,
        )

    return {
        "channel": plan.channel,
        "delivered": True,
        "mode": "live",
        "recipientMode": plan.mode,
        "credentialLoaded": True,
        "attachmentCount": len(attachment_ids),
        "attachmentIds": attachment_ids,
        "recipientHash": identifier_hash(plan.provider, plan.recipient),
    }


__all__ = [
    "AI_JSON_HELP",
    "DELIVERY_TIMEOUT_SECONDS",
    "DeliveryError",
    "DeliveryPlan",
    "GMAIL_SMTP_HOST",
    "GMAIL_SMTP_PORT",
    "TELEGRAM_API_ROOT",
    "deliver_terminal",
    "latest_ai_text",
    "_workflow_deliverables",
    "render",
    "resolve_plan",
    "send_gmail",
    "send_telegram",
]
