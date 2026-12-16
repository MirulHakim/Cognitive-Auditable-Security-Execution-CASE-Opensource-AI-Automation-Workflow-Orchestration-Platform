"""CASE — Telegram provider communication (Bot API).

Only this package talks to `api.telegram.org`. One terminal step sends its
text with `sendMessage`, then every generated document or uploaded attachment
with `sendDocument`, using the operator's decrypted bot token.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import httpx

from .errors import DeliveryError

TELEGRAM_API_ROOT = "https://api.telegram.org"
DELIVERY_TIMEOUT_SECONDS = 20.0


def _telegram_failed(*, may_have_sent: bool = False) -> DeliveryError:
    return DeliveryError(
        "TELEGRAM_DELIVERY_FAILED",
        "Telegram refused the message.",
        may_have_sent=may_have_sent,
    )


async def _telegram_ok(response: Any, *, may_have_sent: bool = False) -> None:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if response.status_code != 200 or not isinstance(payload, dict) or payload.get("ok") is not True:
        raise _telegram_failed(may_have_sent=may_have_sent)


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
    # Numeric ids are passed through; a bare username needs its @ prefix.
    if not target.lstrip("-").isdigit() and not target.startswith("@"):
        target = f"@{target}"

    # Telegram refuses sendMessage when the text is empty. A step that only
    # sends a generated document is valid, so skip the empty text and send the
    # files. A step with no text and no file has nothing to send: report that
    # before any network call.
    has_text = bool((text or "").strip())
    if not has_text and not attachments:
        raise DeliveryError(
            "TELEGRAM_MESSAGE_EMPTY",
            "This Telegram step has no message text and no file to send.",
        )

    async with httpx.AsyncClient(timeout=DELIVERY_TIMEOUT_SECONDS) as client:
        if has_text:
            try:
                response = await client.post(
                    f"{TELEGRAM_API_ROOT}/bot{token}/sendMessage",
                    json={"chat_id": target, "text": text},
                )
            except httpx.ConnectError:
                # No connection was made, so the bot never received the message.
                raise DeliveryError(
                    "TELEGRAM_DELIVERY_FAILED",
                    "Telegram could not be reached, so the message was not sent.",
                    retryable=True,
                ) from None
            except Exception:
                # A timeout after the request left the machine may still be accepted.
                raise DeliveryError(
                    "TELEGRAM_DELIVERY_FAILED",
                    "Telegram may have accepted the message, but it was not confirmed.",
                    retryable=True,
                    may_have_sent=True,
                ) from None
            await _telegram_ok(response)
        for name, mime_type, data in attachments:
            try:
                response = await client.post(
                    f"{TELEGRAM_API_ROOT}/bot{token}/sendDocument",
                    data={"chat_id": target},
                    files={"document": (name, data, mime_type)},
                )
            except Exception:
                # The text message is already in the chat; resending would
                # post it again, and Telegram has no idempotency key.
                raise DeliveryError(
                    "TELEGRAM_DELIVERY_FAILED",
                    "The message was sent, but a document could not be confirmed.",
                    retryable=True,
                    may_have_sent=True,
                ) from None
            await _telegram_ok(response, may_have_sent=True)


__all__ = ["TELEGRAM_API_ROOT", "send_telegram"]
