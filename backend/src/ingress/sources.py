"""CASE — transport reads for the two ingress channels.

These functions only fetch raw payloads. Parsing and normalisation stay in
`src.standardization` (`gmail.to_message` / `telegram.to_message`); credential
decryption stays in `VaultService.decrypt_secret`.

The IMAP side never returns or logs the mailbox address or the App Password.
A failure is raised as `ImapError`, whose `code` is a stable, PII-free string
the worker can put in an audit event or a log line.
"""

from __future__ import annotations

import asyncio
import base64
import imaplib
import logging
import socket
import ssl
from email import policy
from email.parser import BytesParser
from typing import Any

import httpx

from ..workflow.errors import upstream
from ..security.verification import TELEGRAM_API_ROOT, parse_gmail_secret

logger = logging.getLogger(__name__)

# A connect, a LOGIN or one UID FETCH may not hold a worker thread longer than
# this. Without it a silent network drop blocks the operator until the socket
# gives up, which on Windows can be minutes.
IMAP_DEFAULT_TIMEOUT_SECONDS = 30.0

# Stable failure codes. Only these strings ever reach a log line or audit detail.
IMAP_CONNECT_FAILED = "IMAP_CONNECT_FAILED"
IMAP_AUTH_FAILED = "IMAP_AUTH_FAILED"
IMAP_TIMEOUT = "IMAP_TIMEOUT"
IMAP_SELECT_FAILED = "IMAP_SELECT_FAILED"
IMAP_SEARCH_FAILED = "IMAP_SEARCH_FAILED"
IMAP_CREDENTIAL_INVALID = "IMAP_CREDENTIAL_INVALID"

TELEGRAM_FILE_FAILED = "TELEGRAM_FILE_FAILED"
TELEGRAM_FILE_TOO_LARGE = "TELEGRAM_FILE_TOO_LARGE"


class TelegramFileError(Exception):
    """A classified Telegram attachment download failure."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ImapError(Exception):
    """A classified IMAP failure. `code` is safe to log; the cause is not kept."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _error_code(exc: BaseException, default: str) -> str:
    """Map an exception type to a stable code without keeping its message.

    An IMAP server reply can echo the mailbox name, so the message text is
    dropped and only the class of failure is kept.
    """
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return IMAP_TIMEOUT
    if isinstance(exc, (ssl.SSLError, OSError)):
        return IMAP_CONNECT_FAILED
    return default


def _imap_close(client: imaplib.IMAP4_SSL) -> None:
    """Close a connection whatever state it is in. Never raises."""
    try:
        client.logout()
        return
    except Exception:
        pass
    try:
        client.shutdown()
    except Exception:
        pass


def _open_inbox(
    host: str, port: int, email_address: str, app_password: str, timeout: float
) -> imaplib.IMAP4_SSL:
    """Connect, log in and select INBOX, or raise a classified `ImapError`."""
    try:
        client = imaplib.IMAP4_SSL(host, int(port), timeout=float(timeout))
    except Exception as exc:
        raise ImapError(_error_code(exc, IMAP_CONNECT_FAILED)) from None

    try:
        try:
            client.login(email_address, app_password)
        except Exception as exc:
            raise ImapError(_error_code(exc, IMAP_AUTH_FAILED)) from None
        try:
            status, _ = client.select("INBOX")
        except Exception as exc:
            raise ImapError(_error_code(exc, IMAP_SELECT_FAILED)) from None
        if status != "OK":
            # A mailbox that cannot be selected must not look like an empty one.
            raise ImapError(IMAP_SELECT_FAILED)
    except Exception:
        _imap_close(client)
        raise
    return client


def _credentials(secret: str) -> tuple[str, str]:
    """Read the vault plaintext; a bad blob is a credential failure, not a poll one."""
    try:
        return parse_gmail_secret(secret)
    except ValueError:
        raise ImapError(IMAP_CREDENTIAL_INVALID) from None


def _imap_latest_uid(
    host: str, port: int, email_address: str, app_password: str, timeout: float
) -> int:
    client = _open_inbox(host, port, email_address, app_password, timeout)
    try:
        status, data = client.uid("search", None, "ALL")
        if status != "OK":
            raise ImapError(IMAP_SEARCH_FAILED)
        parts = (data[0] or b"").split() if data else []
        return max((int(part) for part in parts if part.isdigit()), default=0)
    finally:
        _imap_close(client)


def _imap_fetch(
    host: str,
    port: int,
    email_address: str,
    app_password: str,
    last_uid: int,
    limit: int,
    timeout: float,
) -> list[tuple[int, dict[str, Any]]]:
    """Read the next page of messages after `last_uid`.

    `BODY.PEEK[]` is used instead of `RFC822` so reading a message does not
    mark it as seen in the operator's mailbox.

    The page stops at the first message that cannot be fetched. The caller
    advances the cursor only to the messages it received, so the failed UID is
    retried on the next cycle instead of being skipped.
    """
    client = _open_inbox(host, port, email_address, app_password, timeout)
    try:
        # UIDVALIDITY quantifies the UID space: a mailbox rebuild changes it, so
        # a fallback UID identity can never collide across two mailboxes or a
        # reset. It is a number, never content.
        try:
            _, validity = client.response("UIDVALIDITY")
            uid_validity = str((validity[0] or b"0").decode("ascii")) if validity else "0"
        except Exception:
            uid_validity = "0"
        status, data = client.uid("search", None, f"UID {int(last_uid) + 1}:*")
        if status != "OK":
            raise ImapError(IMAP_SEARCH_FAILED)
        parts = (data[0] or b"").split() if data else []
        # "UID n:*" always returns at least the highest message; the bound check
        # drops it when it is not new.
        uids = sorted({int(part) for part in parts if part.isdigit() and int(part) > int(last_uid)})
        messages: list[tuple[int, dict[str, Any]]] = []
        for uid in uids[: max(1, int(limit))]:
            try:
                status, payload = client.uid("fetch", str(uid), "(BODY.PEEK[])")
            except Exception as exc:
                logger.warning("gmail imap fetch failed uid=%s code=%s", uid, _error_code(exc, "IMAP_ERROR"))
                break
            if status != "OK" or not payload:
                logger.warning("gmail imap fetch returned no body uid=%s", uid)
                break
            raw = next((part[1] for part in payload if isinstance(part, tuple) and len(part) > 1), None)
            if not isinstance(raw, bytes) or not raw:
                logger.warning("gmail imap fetch returned no body uid=%s", uid)
                break
            # The Gmail adapter accepts format='raw': base64url RFC 822 bytes.
            parsed = BytesParser(policy=policy.default).parsebytes(raw)
            messages.append(
                (
                    uid,
                    {
                        "id": f"imap:{uid}",
                        "raw": base64.urlsafe_b64encode(raw).decode("ascii").rstrip("="),
                        "internalDate": parsed.get("Date"),
                        # Stable provider identity for idempotency. Absent on
                        # old mail; the UID + UIDVALIDITY pair answers then.
                        "rfcMessageId": parsed.get("Message-ID"),
                        "uidValidity": uid_validity,
                    },
                )
            )
        return messages
    finally:
        _imap_close(client)


async def gmail_latest_uid(
    *, secret: str, host: str, port: int, timeout: float = IMAP_DEFAULT_TIMEOUT_SECONDS
) -> int:
    email_address, app_password = _credentials(secret)
    return await asyncio.to_thread(
        _imap_latest_uid, host, port, email_address, app_password, float(timeout)
    )


async def fetch_gmail_messages(
    *,
    secret: str,
    last_uid: int,
    host: str,
    port: int,
    limit: int,
    timeout: float = IMAP_DEFAULT_TIMEOUT_SECONDS,
) -> list[tuple[int, dict[str, Any]]]:
    email_address, app_password = _credentials(secret)
    return await asyncio.to_thread(
        _imap_fetch,
        host,
        port,
        email_address,
        app_password,
        int(last_uid),
        int(limit),
        float(timeout),
    )


async def fetch_telegram_file(
    token: str,
    file_id: str,
    *,
    max_bytes: int = 15 * 1024 * 1024,
    timeout_seconds: float = 30.0,
) -> bytes:
    """Resolve and download one attachment; the token never leaves this call.

    The Bot API exposes a file path from getFile, then the bytes from /file.
    Only one file is held in memory at a time and its size is checked before
    the caller parses it.
    """
    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            meta_response = await client.get(
                f"{TELEGRAM_API_ROOT}/bot{token}/getFile",
                params={"file_id": str(file_id)},
            )
            try:
                meta = meta_response.json()
            except ValueError:
                raise TelegramFileError(TELEGRAM_FILE_FAILED) from None
            if (
                meta_response.status_code != 200
                or not isinstance(meta, dict)
                or meta.get("ok") is not True
                or not isinstance(meta.get("result"), dict)
                or not meta["result"].get("file_path")
            ):
                raise TelegramFileError(TELEGRAM_FILE_FAILED)
            result = meta["result"]
            try:
                declared = int(result.get("file_size") or 0)
            except (TypeError, ValueError):
                declared = 0
            if declared > int(max_bytes):
                raise TelegramFileError(TELEGRAM_FILE_TOO_LARGE)
            file_path = str(result["file_path"]).lstrip("/")
            response = await client.get(
                f"{TELEGRAM_API_ROOT}/file/bot{token}/{file_path}"
            )
    except TelegramFileError:
        raise
    except Exception:
        raise TelegramFileError(TELEGRAM_FILE_FAILED) from None
    if response.status_code != 200:
        raise TelegramFileError(TELEGRAM_FILE_FAILED)
    data = response.content
    if not isinstance(data, (bytes, bytearray)):
        raise TelegramFileError(TELEGRAM_FILE_FAILED)
    if len(data) > int(max_bytes):
        raise TelegramFileError(TELEGRAM_FILE_TOO_LARGE)
    return bytes(data)


async def fetch_telegram_updates(
    token: str, *, offset: int, limit: int, timeout_seconds: int = 5
) -> list[dict[str, Any]]:
    """Long-poll one page of updates; the token never leaves this call."""
    try:
        async with httpx.AsyncClient(timeout=timeout_seconds + 10) as client:
            response = await client.get(
                f"{TELEGRAM_API_ROOT}/bot{token}/getUpdates",
                params={"offset": int(offset), "limit": int(limit), "timeout": int(timeout_seconds)},
            )
    except Exception:
        raise upstream("telegram getUpdates failed") from None
    try:
        payload = response.json()
    except ValueError:
        raise upstream("telegram getUpdates returned a non-JSON body") from None
    if response.status_code != 200 or not isinstance(payload, dict) or payload.get("ok") is not True:
        raise upstream("telegram getUpdates was refused")
    result = payload.get("result")
    return [item for item in result if isinstance(item, dict)] if isinstance(result, list) else []


__all__ = [
    "ImapError",
    "IMAP_AUTH_FAILED",
    "IMAP_CONNECT_FAILED",
    "IMAP_CREDENTIAL_INVALID",
    "IMAP_DEFAULT_TIMEOUT_SECONDS",
    "IMAP_SEARCH_FAILED",
    "IMAP_SELECT_FAILED",
    "IMAP_TIMEOUT",
    "TELEGRAM_FILE_FAILED",
    "TELEGRAM_FILE_TOO_LARGE",
    "TelegramFileError",
    "fetch_gmail_messages",
    "fetch_telegram_file",
    "fetch_telegram_updates",
    "gmail_latest_uid",
]
