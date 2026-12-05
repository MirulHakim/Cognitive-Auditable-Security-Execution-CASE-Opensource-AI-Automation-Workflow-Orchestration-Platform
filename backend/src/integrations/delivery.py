"""CASE — the integration service the Workflow Module consumes.

`DeliveryService` is the only entry point for external delivery:

    await delivery.deliver(
        provider="gmail" | "telegram",
        operator_id=..., recipient=..., subject=..., body=..., attachments=...
    )

It decrypts the operator's credential just in time through the shared
`VaultService`, sends through the provider module, and drops the credential.
`configured` is False when no vault is configured, which is how the workflow
keeps development and unit-test runs `simulated`.

Provider selection, credential lookup and credential errors live here so the
workflow engine never imports SMTP, httpx or a provider endpoint.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .errors import DeliveryError
from .gmail import send_gmail
from .telegram import send_telegram

SUPPORTED_PROVIDERS = ("gmail", "telegram")


class DeliveryService:
    """Gmail/Telegram delivery over the existing shared vault."""

    def __init__(self, vault: Any | None = None) -> None:
        self._vault = vault

    @property
    def configured(self) -> bool:
        """False when the vault is absent: the workflow stays simulated."""
        return self._vault is not None

    async def deliver(
        self,
        *,
        provider: str,
        operator_id: str,
        recipient: str,
        subject: str = "",
        body: str = "",
        attachments: Sequence[tuple[str, str, bytes]] = (),
    ) -> None:
        """Decrypt, send, and drop one provider credential."""
        channel = str(provider or "").strip().lower()
        if channel not in SUPPORTED_PROVIDERS:
            raise DeliveryError(
                "UNSUPPORTED_PROVIDER", "Only Gmail and Telegram can deliver."
            )
        if not self.configured:
            raise DeliveryError(
                "INTEGRATION_NOT_CONFIGURED", "The integration vault is not configured."
            )
        if not operator_id:
            raise DeliveryError(
                "OPERATOR_MISSING", "This step has no operator to deliver as."
            )
        try:
            # Just-in-time decryption through the shared vault; the plaintext
            # never leaves this call.
            secret = await self._vault.decrypt_secret(operator_id, channel)
        except Exception:
            secret = None
        if not secret:
            raise DeliveryError(
                "INTEGRATION_NOT_CONNECTED",
                f"Connect {channel.title()} in the Integration Vault "
                "before this step can send.",
            )

        if channel == "gmail":
            await send_gmail(
                secret=secret,
                recipient=recipient,
                subject=subject,
                body=body,
                attachments=attachments,
            )
        else:
            await send_telegram(
                secret=secret,
                chat_id=recipient,
                text=body,
                attachments=attachments,
            )


__all__ = ["DeliveryService", "SUPPORTED_PROVIDERS"]
