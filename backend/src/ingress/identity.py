"""CASE — stable message and mailbox identity for ingress.

Idempotency needs two identities, and neither may contain message content or a
credential:

* ``account_key`` — *which* mailbox/bot the message arrived at. For Gmail it is
  a hash of the address from the sealed credential; for Telegram it is the bot
  id from the token prefix (``<bot_id>:<secret>``). Rotating the secret part of
  a Telegram token keeps the same identity; pointing the Gmail credential at a
  different mailbox produces a different key.
* ``message_key`` — *which* message, from the provider's own stable identifier
  (RFC 5322 ``Message-ID`` for Gmail, ``update_id`` for Telegram), falling back
  to the IMAP UID when the header is absent.

The Gmail IMAP reader returns ``rfcMessageId`` and ``uidValidity`` in the raw
payload; a Message-ID is preferred over ``uidvalidity:uid`` because it survives
a UIDVALIDITY reset and a mailbox re-index.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

from ..standardization.utils import sha256_hex
from ..security.verification import parse_gmail_secret

RFC_MESSAGE_ID = "RFC_MESSAGE_ID"
IMAP_UID = "IMAP_UID"
TELEGRAM_UPDATE = "TELEGRAM_UPDATE"
UNKNOWN = "UNKNOWN"

# Telegram bot tokens are "<bot_id>:<secret>"; only the (public) bot id is used.
_TELEGRAM_BOT = re.compile(r"^\s*(\d{3,20})\s*:")


@dataclass(frozen=True, slots=True)
class MessageIdentity:
    key: str
    kind: str


# Fixed namespace for the execution id of an ingress message. Every run
# started from a claim is derived from it, so it must never change.
INGRESS_INSTANCE_NAMESPACE = uuid.UUID("5b0f8f0e-7d2c-5a1b-9e64-3c8a1d2f4b61")
# One message owns one run of the AI request flow, like one template.
AI_REQUEST_KEY = "ai-request"


def instance_id_for(claim_id: str, template_id: str) -> str:
    """The one execution id this claim owns for this template.

    UUID5 of the claim and the template, so the same message and template
    always map to the same run, a second template gets its own run, and a
    second message gets its own run. No content and no credential enter
    the name, and the result survives a process restart.
    """
    name = f"{str(claim_id).strip().lower()}:{str(template_id).strip()}"
    return str(uuid.uuid5(INGRESS_INSTANCE_NAMESPACE, name))


def gmail_account_key(secret: str) -> str:
    """Hash of the mailbox address, never the address or the app password."""
    address, _ = parse_gmail_secret(secret)
    return f"gmail:{sha256_hex(address.lower())[:32]}"


def telegram_account_key(token: str) -> str:
    """The bot id from the token prefix; the secret half is never stored."""
    match = _TELEGRAM_BOT.match(token or "")
    if match:
        return f"telegram:bot{match.group(1)}"
    # Unparseable token: derive an opaque, non-reversible identity so two
    # different tokens cannot share a cursor or a claim.
    return f"telegram:{sha256_hex(token or '')[:32]}"


def account_key(channel: str, secret: str) -> str:
    channel = (channel or "").strip().upper()
    if channel == "GMAIL":
        return gmail_account_key(secret)
    if channel == "TELEGRAM":
        return telegram_account_key(secret)
    return f"{channel.lower() or 'unknown'}:{sha256_hex(secret or '')[:32]}"


def _normalise_message_id(value: Any) -> str:
    text = str(value or "").strip()
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1]
    return text.strip().lower()


def message_identity(channel: str, raw: dict[str, Any]) -> MessageIdentity:
    """The provider's stable identity for one inbound message.

    Never message content: a Telegram update is identified by ``update_id`` (the
    Bot API's own deduplication key) and a Gmail mail by its RFC 5322
    ``Message-ID``, with the IMAP UID only as a fallback.
    """
    channel = (channel or "").strip().upper()
    payload = raw if isinstance(raw, dict) else {}

    if channel == "GMAIL":
        message_id = _normalise_message_id(payload.get("rfcMessageId"))
        if message_id:
            return MessageIdentity(sha256_hex(f"gmail|message-id|{message_id}"), RFC_MESSAGE_ID)
        uid = str(payload.get("id") or "").strip()
        uid_validity = str(payload.get("uidValidity") or "0").strip()
        if uid:
            return MessageIdentity(sha256_hex(f"gmail|uid|{uid_validity}|{uid}"), IMAP_UID)
        return MessageIdentity(sha256_hex("gmail|unknown"), UNKNOWN)

    if channel == "TELEGRAM":
        update_id = payload.get("update_id")
        if update_id is not None:
            return MessageIdentity(
                sha256_hex(f"telegram|update|{update_id}"), TELEGRAM_UPDATE
            )
        message = payload.get("message")
        if isinstance(message, dict) and message.get("chat") and message.get("message_id"):
            # Bare Message (no Update envelope): chat + message id is stable.
            identity = f"{message['chat'].get('id')}:{message['message_id']}"
            return MessageIdentity(sha256_hex(f"telegram|message|{identity}"), TELEGRAM_UPDATE)
        return MessageIdentity(sha256_hex("telegram|unknown"), UNKNOWN)

    return MessageIdentity(sha256_hex(f"{channel.lower()}|unknown"), UNKNOWN)


__all__ = [
    "AI_REQUEST_KEY",
    "INGRESS_INSTANCE_NAMESPACE",
    "MessageIdentity",
    "RFC_MESSAGE_ID",
    "IMAP_UID",
    "TELEGRAM_UPDATE",
    "UNKNOWN",
    "account_key",
    "gmail_account_key",
    "instance_id_for",
    "telegram_account_key",
    "message_identity",
]
