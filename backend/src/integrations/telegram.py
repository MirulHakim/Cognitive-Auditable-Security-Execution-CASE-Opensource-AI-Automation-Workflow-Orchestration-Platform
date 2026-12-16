"""CASE — Telegram provider communication (Bot API).

Only this package talks to `api.telegram.org`. One terminal step sends text
alone with `sendMessage`, and sends text with files as the caption of the
first `sendDocument`, using the operator's decrypted bot token.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

import httpx

from .errors import DeliveryError

TELEGRAM_API_ROOT = "https://api.telegram.org"
DELIVERY_TIMEOUT_SECONDS = 20.0
TELEGRAM_CAPTION_MAX_LENGTH = 1024
_TELEGRAM_CHAT_ID = re.compile(r"^-?\d{1,20}$")
_TELEGRAM_USERNAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{2,31}$")


def _telegram_failed(*, may_have_sent: bool = False) -> DeliveryError:
    return DeliveryError(
        "TELEGRAM_DELIVERY_FAILED",
        "Telegram refused the message.",
        may_have_sent=may_have_sent,
    )


def _transport_failure(
    exc: Exception, *, sent_before: bool = False
) -> DeliveryError:
    """Keep transport errors safe and preserve whether sending is uncertain."""
    if isinstance(exc, httpx.ConnectError) and not sent_before:
        return DeliveryError(
            "TELEGRAM_DELIVERY_FAILED",
            "Telegram could not be reached, so the message was not sent.",
            retryable=True,
        )
    if sent_before:
        return DeliveryError(
            "TELEGRAM_DELIVERY_FAILED",
            "The message was sent, but a document could not be confirmed.",
            retryable=True,
            may_have_sent=True,
        )
    return DeliveryError(
        "TELEGRAM_DELIVERY_FAILED",
        "Telegram may have accepted the message, but it was not confirmed.",
        retryable=True,
        may_have_sent=True,
    )


def _delivery_refusal(
    status_code: int, payload: Any, *, may_have_sent: bool = False
) -> DeliveryError:
    """Map a Telegram send refusal to a safe code and a generic message.

    The provider description is only used to pick the code. It is never put in
    the error message, so no token or recipient detail can leak to logs or API
    responses. `may_have_sent` stays set for a failure after the first message.
    """
    description = ""
    if isinstance(payload, dict):
        description = str(payload.get("description") or "").lower()
        if status_code == 200:
            try:
                status_code = int(payload.get("error_code") or status_code)
            except (TypeError, ValueError):
                pass

    if status_code == 429 or "too many requests" in description or "retry after" in description:
        return DeliveryError(
            "TELEGRAM_RATE_LIMITED",
            "Telegram is rate limiting this bot. Try again later.",
            retryable=True,
            may_have_sent=may_have_sent,
        )
    if "blocked by the user" in description or "bot was blocked" in description:
        return DeliveryError(
            "TELEGRAM_BLOCKED_BY_USER",
            "The recipient blocked this bot. Ask the person to unblock the bot before sending.",
            may_have_sent=may_have_sent,
        )
    if (
        "bots can't send messages to bots" in description
        or "bot can't send messages to the bot" in description
        or "bot can't send messages to bots" in description
    ):
        return DeliveryError(
            "TELEGRAM_BOT_TO_BOT_FORBIDDEN",
            "Telegram does not allow a bot to send messages to a bot. Use a human chat ID or a public channel or group.",
            may_have_sent=may_have_sent,
        )
    if (
        "not enough rights" in description
        or "not enough permissions" in description
        or "chat_write_forbidden" in description
        or "have no rights" in description
        or "not a member" in description
        or "not a participant" in description
    ):
        return DeliveryError(
            "TELEGRAM_MISSING_RIGHTS",
            "The bot does not have permission to send messages to this chat. Add the bot as an admin or allow posting.",
            may_have_sent=may_have_sent,
        )
    if (
        "chat not found" in description
        or "chat_id_invalid" in description
        or "peer_id_invalid" in description
    ):
        return DeliveryError(
            "TELEGRAM_CHAT_NOT_FOUND",
            "Telegram could not find this chat. Check that the destination is correct.",
            may_have_sent=may_have_sent,
        )
    return _telegram_failed(may_have_sent=may_have_sent)


async def _telegram_ok(response: Any, *, may_have_sent: bool = False) -> None:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if response.status_code != 200 or not isinstance(payload, dict) or payload.get("ok") is not True:
        raise _delivery_refusal(
            response.status_code, payload, may_have_sent=may_have_sent
        )


def _chat_refusal(
    status_code: int, payload: Any, *, username: bool
) -> DeliveryError:
    description = ""
    if isinstance(payload, dict):
        description = str(payload.get("description") or "").lower()
    invalid_username = username and (
        "username_invalid" in description
        or "username not occupied" in description
        or "invalid username" in description
    )
    invalid_chat_id = not username and (
        "chat_id_invalid" in description
        or "peer_id_invalid" in description
        or "invalid chat id" in description
    )
    if "chat not found" in description or invalid_username or invalid_chat_id:
        if username:
            return DeliveryError(
                "TELEGRAM_USERNAME_INVALID",
                "This Telegram username is not valid or does not exist.",
            )
        return DeliveryError(
            "TELEGRAM_CHAT_NOT_FOUND",
            "Telegram could not find this chat.",
        )
    if status_code == 401 or "unauthorized" in description:
        return DeliveryError(
            "TELEGRAM_CREDENTIAL_REJECTED",
            "Telegram rejected the connected bot token.",
        )
    if status_code == 429 or "too many requests" in description:
        return DeliveryError(
            "TELEGRAM_RATE_LIMITED",
            "Telegram is busy. Try again in a moment.",
            retryable=True,
        )
    if (
        status_code == 403
        or "not a member" in description
        or "not enough rights" in description
        or "forbidden" in description
    ):
        if username:
            return DeliveryError(
                "TELEGRAM_USERNAME_INACCESSIBLE",
                "The bot cannot access this Telegram username. Check that the bot can see this channel or group.",
            )
        return DeliveryError(
            "TELEGRAM_CHAT_INACCESSIBLE",
            "The bot cannot access this Telegram chat.",
        )
    return DeliveryError(
        "TELEGRAM_DESTINATION_UNVERIFIED",
        "Telegram did not confirm this destination.",
    )


async def _get_chat(token: str, target: str, *, username: bool) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=DELIVERY_TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{TELEGRAM_API_ROOT}/bot{token}/getChat",
                params={"chat_id": target},
            )
    except Exception:
        raise DeliveryError(
            "TELEGRAM_DESTINATION_UNREACHABLE",
            "CASE could not reach Telegram to check this destination. Try again in a moment.",
            retryable=True,
        ) from None
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if (
        response.status_code != 200
        or not isinstance(payload, dict)
        or payload.get("ok") is not True
    ):
        raise _chat_refusal(response.status_code, payload, username=username)
    result = payload.get("result")
    if not isinstance(result, dict):
        raise DeliveryError(
            "TELEGRAM_DESTINATION_UNVERIFIED",
            "Telegram did not confirm this destination.",
        )
    return result


async def validate_telegram_destination(
    *, secret: str, destination: str, destination_type: str
) -> dict[str, Any]:
    """Use getChat to confirm a Telegram destination before approval.

    A public channel or public group username is kept as @username. A private
    user must use a numeric chat ID after starting the bot. A numeric chat ID
    is also checked with getChat so a missing or inaccessible chat is refused
    before approval. No numeric id is guessed or created from a username.
    """
    token = (secret or "").strip()
    if not token:
        raise DeliveryError(
            "TELEGRAM_CREDENTIAL_MISSING", "No Telegram bot token is connected."
        )
    target = (destination or "").strip()
    if not target:
        raise DeliveryError(
            "TELEGRAM_CHAT_MISSING", "This Telegram step needs a destination."
        )
    destination_kind = str(destination_type or "").strip().upper()
    if destination_kind == "NUMERIC":
        if not _TELEGRAM_CHAT_ID.fullmatch(target):
            raise DeliveryError(
                "TELEGRAM_DESTINATION_INVALID",
                "The Telegram destination must be a numeric chat ID or a valid @username.",
            )
        chat = await _get_chat(token, target, username=False)
        chat_type = str(chat.get("type") or "").strip().lower()
        chat_id = str(chat.get("id") or "").strip()
        if not chat_id or chat_id != target:
            raise DeliveryError(
                "TELEGRAM_DESTINATION_UNVERIFIED",
                "Telegram did not confirm this chat ID.",
            )
        if chat_type not in {"private", "group", "supergroup", "channel"}:
            raise DeliveryError(
                "TELEGRAM_DESTINATION_UNVERIFIED",
                "Telegram did not confirm a usable chat type for this chat ID.",
            )
        username = str(chat.get("username") or "").strip().lstrip("@")
        return {
            "id": chat_id,
            "type": chat_type,
            "username": f"@{username}" if username else None,
        }
    if destination_kind != "USERNAME":
        raise DeliveryError(
            "TELEGRAM_DESTINATION_INVALID",
            "The Telegram destination must be a numeric chat ID or a valid @username.",
        )
    handle = target.lstrip("@")
    if not target.startswith("@") or not _TELEGRAM_USERNAME.fullmatch(handle):
        raise DeliveryError(
            "TELEGRAM_USERNAME_INVALID",
            "Enter a Telegram username in the form @name.",
        )
    chat = await _get_chat(token, target, username=True)
    chat_type = str(chat.get("type") or "").lower()
    if chat_type == "private":
        raise DeliveryError(
            "TELEGRAM_USERNAME_PRIVATE",
            "This username belongs to a private chat that is not linked. Ask the recipient to connect to the CASE bot in Integrations; their linked username will then work, or use a numeric chat ID.",
        )
    if chat_type not in {"channel", "supergroup"}:
        raise DeliveryError(
            "TELEGRAM_USERNAME_UNSUPPORTED",
            "This Telegram username is not a public channel or public group. Use a numeric chat ID for this chat.",
        )
    names: set[str] = set()
    primary = str(chat.get("username") or "").strip().lstrip("@").casefold()
    if primary:
        names.add(primary)
    for item in chat.get("active_usernames") or []:
        if isinstance(item, str) and item.strip():
            names.add(item.strip().lstrip("@").casefold())
    if handle.casefold() not in names:
        raise DeliveryError(
            "TELEGRAM_USERNAME_UNSUPPORTED",
            "Telegram did not confirm this username as a public channel or group username.",
        )
    chat_id = str(chat.get("id") or "").strip()
    if not chat_id:
        raise DeliveryError(
            "TELEGRAM_DESTINATION_UNVERIFIED",
            "Telegram did not return a usable chat identity for this username.",
        )
    return {"id": chat_id, "type": chat_type, "username": f"@{handle}"}


async def send_telegram(
    *,
    secret: str,
    chat_id: str,
    text: str,
    attachments: Sequence[tuple[str, str, bytes]] = (),
) -> None:
    """Send text with any documents in one Telegram flow.

    When files are present, the text becomes the caption of the first document
    message instead of a separate `sendMessage`. Later documents are sent with
    no caption. Text-only delivery still uses `sendMessage`.
    """
    token = (secret or "").strip()
    if not token:
        raise DeliveryError("TELEGRAM_CREDENTIAL_MISSING", "No Telegram bot token is connected.")
    target = (chat_id or "").strip()
    if not target:
        raise DeliveryError("TELEGRAM_CHAT_MISSING", "This Telegram step needs a chat id.")

    # A step with no text and no file has nothing to send: report that before
    # any network call. Empty text with files is valid: send the files alone.
    has_text = bool((text or "").strip())
    if not has_text and not attachments:
        raise DeliveryError(
            "TELEGRAM_MESSAGE_EMPTY",
            "This Telegram step has no message text and no file to send.",
        )
    if attachments and has_text and len(text) > TELEGRAM_CAPTION_MAX_LENGTH:
        raise DeliveryError(
            "TELEGRAM_CAPTION_TOO_LONG",
            "The Telegram caption is longer than 1024 characters. Shorten the message or remove the file.",
        )

    async with httpx.AsyncClient(timeout=DELIVERY_TIMEOUT_SECONDS) as client:
        if not attachments:
            try:
                response = await client.post(
                    f"{TELEGRAM_API_ROOT}/bot{token}/sendMessage",
                    json={"chat_id": target, "text": text},
                )
            except Exception as exc:
                raise _transport_failure(exc) from None
            await _telegram_ok(response)
            return

        for index, (name, mime_type, data) in enumerate(attachments):
            form = {"chat_id": target}
            if index == 0 and has_text:
                form["caption"] = text
            try:
                response = await client.post(
                    f"{TELEGRAM_API_ROOT}/bot{token}/sendDocument",
                    data=form,
                    files={"document": (name, data, mime_type)},
                )
            except Exception as exc:
                raise _transport_failure(exc, sent_before=index > 0) from None
            await _telegram_ok(response, may_have_sent=index > 0)


__all__ = [
    "TELEGRAM_API_ROOT",
    "TELEGRAM_CAPTION_MAX_LENGTH",
    "send_telegram",
    "validate_telegram_destination",
]
