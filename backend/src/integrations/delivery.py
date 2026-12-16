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
from .telegram import send_telegram, validate_telegram_destination

SUPPORTED_PROVIDERS = ("gmail", "telegram")


class DeliveryService:
    """Gmail/Telegram delivery over the existing shared vault."""

    def __init__(self, vault: Any | None = None, telegram_links: Any | None = None) -> None:
        self._vault = vault
        self._telegram_links = telegram_links

    @property
    def configured(self) -> bool:
        """False when the vault is absent or unconfigured: the workflow stays simulated."""
        if self._vault is None:
            return False
        return bool(getattr(self._vault, "configured", True))

    async def validate_telegram_destination(
        self,
        *,
        operator_id: str,
        destination: str,
        destination_type: str,
    ) -> dict[str, Any]:
        """Decrypt the run operator's bot and validate a Telegram destination."""
        if not self.configured:
            raise DeliveryError(
                "INTEGRATION_NOT_CONFIGURED", "The integration vault is not configured."
            )
        if not operator_id:
            raise DeliveryError(
                "OPERATOR_MISSING", "This step has no operator to check the bot for."
            )
        try:
            secret = await self._vault.decrypt_secret(operator_id, "telegram")
        except Exception:
            secret = None
        if not secret:
            raise DeliveryError(
                "TELEGRAM_CREDENTIAL_MISSING",
                "Connect Telegram in the Integration Vault before this destination can be checked.",
            )
        linked: dict[str, Any] | None = None
        if destination_type == "USERNAME" and self._telegram_links is not None:
            label_getter = getattr(self._vault, "credential_label", None)
            label = await label_getter(operator_id, "telegram") if label_getter else None
            if label:
                finder = getattr(self._telegram_links, "find_telegram_link_by_username", None)
                if finder is not None:
                    linked = await finder(label, destination)
            if linked is not None:
                linked_username = str(linked.get("telegram_username") or "").lstrip("@").lower()
                numeric = str(linked.get("telegram_user_id") or "")
                resolved = await validate_telegram_destination(
                    secret=secret,
                    destination=numeric,
                    destination_type="NUMERIC",
                )
                if str(resolved.get("type") or "").lower() != "private":
                    raise DeliveryError(
                        "TELEGRAM_DESTINATION_UNVERIFIED",
                        "Telegram did not confirm this linked account as a private chat.",
                    )
                actual = str(resolved.get("username") or "").lstrip("@").lower()
                if not actual or actual != linked_username:
                    raise DeliveryError(
                        "TELEGRAM_USERNAME_CHANGED",
                        "This linked Telegram account changed or removed its username. Ask the recipient to reconnect to the CASE bot, then approve again.",
                    )
                return {
                    "id": numeric,
                    "type": "private",
                    "username": f"@{linked_username}",
                }
        return await validate_telegram_destination(
            secret=secret,
            destination=destination,
            destination_type=destination_type,
        )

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
