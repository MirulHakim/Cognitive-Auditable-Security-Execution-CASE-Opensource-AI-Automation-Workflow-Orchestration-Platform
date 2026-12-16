"""CASE — Live credential verification for the personal integration vault.

A credential is only sealed and stored after the upstream provider accepts it:

* Telegram: `getMe` on the Bot API proves the token is a live bot.
* Gmail: an SMTP STARTTLS + AUTH handshake against smtp.gmail.com proves the
  address and 16-character Google App Password actually authenticate.

Nothing here logs, returns or persists the credential. Only the safe label
(bot @username or a masked address) leaves this module, and it travels to the
audit `scope_label` / vault metadata, never the secret.

A transport failure (timeout, DNS, reset) at either provider is reported as
unreachable, not as a rejected credential, so a short outage never tells a
person to reconnect.

The Gmail plaintext sealed in the vault is the JSON object
``{"email": ..., "app_password": ...}`` so a later mail node has both halves of
the credential without a second lookup.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

import aiosmtplib
import httpx

TELEGRAM_API_ROOT = "https://api.telegram.org"
GMAIL_SMTP_HOST = "smtp.gmail.com"
GMAIL_SMTP_PORT = 587
VERIFY_TIMEOUT_SECONDS = 10.0

INVALID_TELEGRAM_TOKEN = "INVALID_TELEGRAM_TOKEN"
TELEGRAM_UNREACHABLE = "TELEGRAM_UNREACHABLE"
INVALID_GMAIL_CREDENTIALS = "INVALID_GMAIL_CREDENTIALS"
GMAIL_UNREACHABLE = "GMAIL_UNREACHABLE"

INVALID_TELEGRAM_MESSAGE = (
    "Telegram rejected this bot token. Check the token from @BotFather and try again."
)
TELEGRAM_UNREACHABLE_MESSAGE = (
    "Could not reach Telegram to check the bot token. Check the network, then try again."
)
INVALID_GMAIL_MESSAGE = (
    "Could not authenticate with Gmail. Verify your email and 16-character Google App Password."
)
GMAIL_UNREACHABLE_MESSAGE = (
    "Could not reach Gmail to check the app password. Check the network, then try again."
)

# Bot tokens are `<bot id>:<secret>`; the shape check also stops a crafted value
# from escaping the /bot{token}/getMe path.
_TELEGRAM_TOKEN_PATTERN = re.compile(r"^[0-9]{5,}:[A-Za-z0-9_-]{10,}$")
_GMAIL_ADDRESS_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_GMAIL_APP_PASSWORD_PATTERN = re.compile(r"^[A-Za-z0-9]{16}$")


class CredentialVerificationError(Exception):
    """A stable, user-safe reason the provider rejected the credential."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _telegram_unreachable() -> CredentialVerificationError:
    return CredentialVerificationError(TELEGRAM_UNREACHABLE, TELEGRAM_UNREACHABLE_MESSAGE)


@dataclass(frozen=True, slots=True)
class VerifiedCredential:
    """What a successful upstream check yields: a safe label and canonical plaintext."""

    label: str
    secret: str


def mask_email(email: str) -> str:
    """`mirulhakim71421@gmail.com` -> `mi***@gmail.com` (metadata, not identity)."""
    local, _, domain = email.partition("@")
    visible = local[:2] if len(local) > 2 else local[:1]
    return f"{visible}***@{domain}"


def normalize_app_password(raw: str) -> str:
    """Google displays app passwords in four groups; the auth server wants 16 chars."""
    return "".join((raw or "").split())


def gmail_secret(email: str, app_password: str) -> str:
    payload = {"email": email, "app_password": app_password}
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def parse_gmail_secret(secret: str) -> tuple[str, str]:
    """Read the plaintext sealed by :func:`gmail_secret`.

    Raises ``ValueError`` with a message safe to show; callers translate it
    into their own error type.
    """
    try:
        payload = json.loads(secret or "")
    except (TypeError, ValueError):
        raise ValueError("The stored Gmail credential is unusable.") from None
    if not isinstance(payload, dict):
        raise ValueError("The stored Gmail credential is unusable.")
    address = str(payload.get("email") or "").strip().lower()
    password = normalize_app_password(str(payload.get("app_password") or ""))
    if not address or not password:
        raise ValueError("The stored Gmail credential is incomplete.")
    return address, password


async def verify_telegram_token(token: str) -> VerifiedCredential:
    token = (token or "").strip()
    if not _TELEGRAM_TOKEN_PATTERN.match(token):
        raise CredentialVerificationError(INVALID_TELEGRAM_TOKEN, INVALID_TELEGRAM_MESSAGE)

    url = f"{TELEGRAM_API_ROOT}/bot{token}/getMe"
    try:
        async with httpx.AsyncClient(timeout=VERIFY_TIMEOUT_SECONDS) as client:
            response = await client.get(url, headers={"accept": "application/json"})
    except Exception:
        # Timeouts, DNS failures and resets do not prove the token is bad.
        raise _telegram_unreachable() from None

    if response.status_code >= 500 or response.status_code in {408, 429}:
        raise _telegram_unreachable()

    payload: object
    try:
        payload = response.json()
    except ValueError:
        raise _telegram_unreachable() from None

    if response.status_code != 200 or not isinstance(payload, dict) or payload.get("ok") is not True:
        raise CredentialVerificationError(INVALID_TELEGRAM_TOKEN, INVALID_TELEGRAM_MESSAGE)

    result = payload.get("result")
    bot = result if isinstance(result, dict) else {}
    username = str(bot.get("username") or "").strip()
    first_name = str(bot.get("first_name") or "").strip()
    label = f"@{username}" if username else (first_name or "Telegram bot")
    return VerifiedCredential(label=label[:128], secret=token)


async def verify_gmail_app_password(email: str, app_password: str) -> VerifiedCredential:
    address = (email or "").strip().lower()
    password = normalize_app_password(app_password)
    if not _GMAIL_ADDRESS_PATTERN.match(address) or not _GMAIL_APP_PASSWORD_PATTERN.match(password):
        raise CredentialVerificationError(INVALID_GMAIL_CREDENTIALS, INVALID_GMAIL_MESSAGE)

    client = aiosmtplib.SMTP(
        hostname=GMAIL_SMTP_HOST,
        port=GMAIL_SMTP_PORT,
        start_tls=True,
        timeout=VERIFY_TIMEOUT_SECONDS,
    )
    try:
        await client.connect()
        await client.login(address, password)
    except aiosmtplib.SMTPAuthenticationError:
        # Gmail answered and refused this address and password pair.
        raise CredentialVerificationError(INVALID_GMAIL_CREDENTIALS, INVALID_GMAIL_MESSAGE) from None
    except Exception:
        # A timeout, a DNS failure, a reset or a refused connection says nothing
        # about the password, so it must not be reported as a rejection.
        raise CredentialVerificationError(GMAIL_UNREACHABLE, GMAIL_UNREACHABLE_MESSAGE) from None
    finally:
        try:
            await client.quit()
        except Exception:
            pass

    return VerifiedCredential(label=mask_email(address)[:128], secret=gmail_secret(address, password))


async def verify_credential(
    provider: str, *, secret: str, email: str | None = None
) -> VerifiedCredential:
    if provider == "telegram":
        return await verify_telegram_token(secret)
    if provider == "gmail":
        return await verify_gmail_app_password(email or "", secret)
    raise CredentialVerificationError("UNSUPPORTED_VAULT_PROVIDER", "Unsupported provider")


__all__ = [
    "CredentialVerificationError",
    "VerifiedCredential",
    "GMAIL_UNREACHABLE",
    "GMAIL_UNREACHABLE_MESSAGE",
    "INVALID_GMAIL_CREDENTIALS",
    "INVALID_GMAIL_MESSAGE",
    "INVALID_TELEGRAM_MESSAGE",
    "INVALID_TELEGRAM_TOKEN",
    "TELEGRAM_UNREACHABLE",
    "TELEGRAM_UNREACHABLE_MESSAGE",
    "gmail_secret",
    "mask_email",
    "normalize_app_password",
    "parse_gmail_secret",
    "verify_credential",
    "verify_gmail_app_password",
    "verify_telegram_token",
]
