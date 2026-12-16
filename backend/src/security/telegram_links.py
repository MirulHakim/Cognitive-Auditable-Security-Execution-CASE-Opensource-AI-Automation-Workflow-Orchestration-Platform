"""CASE — secure Telegram private-account linking.

A signed-in operator requests a short-lived, single-use deep link for their
connected CASE bot. When the recipient opens the link, Telegram sends
``/start <payload>`` to that bot. The ingress worker consumes the token,
captures the Telegram numeric user id and username, and stores the association
for the operator who owns that bot.

The numeric id is internal. Linking never grants whitelist permission: an
operator still has to authorise the recipient through the existing whitelist.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from psycopg import errors as pg_errors

from .models import CurrentUser
from .tokens import new_opaque_token, sha256_hex

LINK_TTL_SECONDS = 600
_TELEGRAM_USERNAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{2,31}$")
_LINK_TOKEN = re.compile(r"^[A-Za-z0-9_-]{20,64}$")


class TelegramLinkError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def normalize_bot_username(value: str | None) -> str:
    return str(value or "").strip().lstrip("@").lower()


def normalize_telegram_username(value: str | None) -> str | None:
    candidate = str(value or "").strip().lstrip("@")
    if not _TELEGRAM_USERNAME.fullmatch(candidate):
        return None
    return candidate.lower()


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def public_link(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    username = normalize_telegram_username(row.get("telegram_username"))
    if not username:
        return None
    return {
        "linked": True,
        "username": f"@{username}",
        "botUsername": f"@{normalize_bot_username(row.get('bot_username'))}" if row.get("bot_username") else None,
        "linkedAt": _iso(row.get("linked_at")),
        "updatedAt": _iso(row.get("updated_at")),
    }


class TelegramLinkService:
    """Deep-link creation, status and unlinking for one operator."""

    def __init__(self, vault: Any, store: Any) -> None:
        self.vault = vault
        self.store = store

    async def status(self, operator_id: str) -> dict[str, Any]:
        row = await self.store.get_telegram_link(operator_id)
        link = public_link(row)
        if link is not None:
            return link
        return {"linked": False, "username": None, "botUsername": None}

    async def create_deep_link(self, user: CurrentUser) -> dict[str, Any]:
        label_getter = getattr(self.vault, "credential_label", None)
        label = await label_getter(user.user_id, "telegram") if label_getter else None
        bot = normalize_bot_username(label)
        if not label or not bot:
            raise TelegramLinkError(
                409,
                "TELEGRAM_BOT_REQUIRED",
                "Connect a Telegram bot before linking a personal Telegram account.",
            )
        token = new_opaque_token()
        now = _utcnow()
        expires_at = now + timedelta(seconds=LINK_TTL_SECONDS)
        await self.store.create_telegram_link_token(
            operator_id=user.user_id,
            token_hash=sha256_hex(token),
            bot_username=bot,
            expires_at=expires_at,
        )
        return {
            "botUsername": f"@{bot}",
            "deepLink": f"https://t.me/{bot}?start={token}",
            "expiresAt": expires_at.isoformat(),
            "expiresInSeconds": LINK_TTL_SECONDS,
        }

    async def unlink(self, user: CurrentUser) -> dict[str, Any]:
        deleted = await self.store.revoke_telegram_link(user.user_id)
        return {"linked": False, "deleted": bool(deleted)}

    async def redeem_start(
        self,
        *,
        operator_id: str,
        bot_username: str | None,
        token: str,
        telegram_user_id: int | str,
        telegram_username: str | None,
    ) -> str:
        """Consume one deep-link token. Returns OK, INVALID, EXPIRED, USED or ALREADY_LINKED."""
        candidate = str(token or "").strip()
        if not _LINK_TOKEN.fullmatch(candidate):
            return "INVALID"
        username = normalize_telegram_username(telegram_username)
        if username is None:
            return "USERNAME_REQUIRED"
        bot = normalize_bot_username(bot_username)
        if not bot:
            return "INVALID"
        try:
            user_id = int(str(telegram_user_id).strip())
        except (TypeError, ValueError):
            return "INVALID"
        if user_id <= 0:
            return "INVALID"
        try:
            return await self.store.redeem_telegram_link(
                operator_id=operator_id,
                token_hash=sha256_hex(candidate),
                bot_username=bot,
                telegram_user_id=user_id,
                telegram_username=username,
            )
        except pg_errors.UniqueViolation:
            return "ALREADY_LINKED"


__all__ = [
    "LINK_TTL_SECONDS",
    "TelegramLinkError",
    "TelegramLinkService",
    "normalize_bot_username",
    "normalize_telegram_username",
    "public_link",
]
