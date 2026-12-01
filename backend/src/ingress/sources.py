"""CASE — transport reads for the two ingress channels.

These functions only fetch raw payloads. Parsing and normalisation stay in
`src.standardization` (`gmail.to_message` / `telegram.to_message`); credential
decryption stays in `VaultService.decrypt_secret`.
"""

from __future__ import annotations

import asyncio
import base64
import imaplib
from email import policy
from email.parser import BytesParser
from typing import Any

import httpx

from ..workflow.errors import upstream
from ..security.verification import TELEGRAM_API_ROOT, parse_gmail_secret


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


def _imap_connect(host: str, port: int, email_address: str, app_password: str) -> imaplib.IMAP4_SSL:
    client = imaplib.IMAP4_SSL(host, port)
    try:
        client.login(email_address, app_password)
        client.select("INBOX")
    except Exception:
        try:
            client.shutdown()
        except Exception:
            pass
        raise
    return client


def _imap_latest_uid(host: str, port: int, email_address: str, app_password: str) -> int:
    client = _imap_connect(host, port, email_address, app_password)
    try:
        status, data = client.uid("search", None, "ALL")
        if status != "OK":
            return 0
        parts = (data[0] or b"").split() if data else []
        return max((int(part) for part in parts if part.isdigit()), default=0)
    finally:
        try:
            client.logout()
        except Exception:
            pass


def _imap_fetch(
    host: str, port: int, email_address: str, app_password: str, last_uid: int, limit: int
) -> list[tuple[int, dict[str, Any]]]:
    client = _imap_connect(host, port, email_address, app_password)
    try:
        status, data = client.uid("search", None, f"UID {int(last_uid) + 1}:*")
        if status != "OK":
            return []
        parts = (data[0] or b"").split() if data else []
        uids = sorted({int(part) for part in parts if part.isdigit() and int(part) > int(last_uid)})
        messages: list[tuple[int, dict[str, Any]]] = []
        for uid in uids[: max(1, int(limit))]:
            status, payload = client.uid("fetch", str(uid), "(RFC822)")
            if status != "OK" or not payload:
                continue
            raw = next((part[1] for part in payload if isinstance(part, tuple) and len(part) > 1), None)
            if not isinstance(raw, bytes) or not raw:
                continue
            # Gmail's adapter accepts format='raw': base64url RFC 822 bytes.
            parsed = BytesParser(policy=policy.default).parsebytes(raw)
            messages.append(
                (
                    uid,
                    {
                        "id": f"imap:{uid}",
                        "raw": base64.urlsafe_b64encode(raw).decode("ascii").rstrip("="),
                        "internalDate": parsed.get("Date"),
                    },
                )
            )
        return messages
    finally:
        try:
            client.logout()
        except Exception:
            pass


async def gmail_latest_uid(*, secret: str, host: str, port: int) -> int:
    email_address, app_password = parse_gmail_secret(secret)
    return await asyncio.to_thread(_imap_latest_uid, host, port, email_address, app_password)


async def fetch_gmail_messages(
    *, secret: str, last_uid: int, host: str, port: int, limit: int
) -> list[tuple[int, dict[str, Any]]]:
    email_address, app_password = parse_gmail_secret(secret)
    return await asyncio.to_thread(
        _imap_fetch, host, port, email_address, app_password, int(last_uid), int(limit)
    )


__all__ = [
    "fetch_gmail_messages",
    "fetch_telegram_updates",
    "gmail_latest_uid",
]