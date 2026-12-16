"""CASE — Gmail provider communication (SMTP STARTTLS).

Only this package talks to `smtp.gmail.com`. The Workflow Module passes a
recipient, subject, body and attachment bytes; the credential is decrypted by
`DeliveryService` and dropped after the send.

The vault plaintext is parsed with the Security module's shared
`parse_gmail_secret` (``{"email": ..., "app_password": ...}``), so the
credential format has one owner.
"""

from __future__ import annotations

from collections.abc import Sequence
from email.message import EmailMessage

import aiosmtplib

from ..security.verification import parse_gmail_secret
from .errors import DeliveryError

GMAIL_SMTP_HOST = "smtp.gmail.com"
GMAIL_SMTP_PORT = 587
DELIVERY_TIMEOUT_SECONDS = 20.0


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

    try:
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
    except (TypeError, ValueError):
        # Invalid header text (for example a newline) or attachment metadata
        # fails before any connection is opened, so nothing was sent.
        raise DeliveryError(
            "GMAIL_MESSAGE_INVALID",
            "The email recipient, subject or attachment is not valid.",
        ) from None

    client = aiosmtplib.SMTP(
        hostname=GMAIL_SMTP_HOST,
        port=GMAIL_SMTP_PORT,
        start_tls=True,
        timeout=DELIVERY_TIMEOUT_SECONDS,
    )
    try:
        try:
            await client.connect()
            await client.login(address, password)
        except Exception:
            # Sign-in failed before a message was submitted: no send happened,
            # so a retry cannot duplicate one.
            raise DeliveryError(
                "GMAIL_SIGNIN_FAILED",
                "The Gmail sign-in failed, so the email was not sent.",
                retryable=True,
            ) from None
        try:
            await client.send_message(message)
        except Exception:
            # STARTTLS/SMTP can accept the message and then fail the reply:
            # the provider may hold it, and SMTP has no idempotency key.
            raise DeliveryError(
                "GMAIL_DELIVERY_FAILED",
                "Gmail may have accepted the email, but it was not confirmed.",
                retryable=True,
                may_have_sent=True,
            ) from None
    finally:
        try:
            await client.quit()
        except Exception:
            pass


__all__ = ["GMAIL_SMTP_HOST", "GMAIL_SMTP_PORT", "send_gmail"]
