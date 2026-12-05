"""CASE — provider integrations (Gmail, Telegram).

The one place provider-specific outbound communication lives. The Workflow
Module consumes `DeliveryService` and never implements SMTP or Bot API calls
itself.

Shared pieces, not duplicated:

* credentials are decrypted just in time by the Security module's
  `VaultService` (the same vault every module uses);
* the Gmail vault plaintext is parsed by the Security module's parser;
* provider failures are structured (`DeliveryError.code`) so the engine can
  record the delivery outcome without exposing a token or provider response.
"""

from .delivery import SUPPORTED_PROVIDERS, DeliveryService
from .errors import DeliveryError

__all__ = ["DeliveryError", "DeliveryService", "SUPPORTED_PROVIDERS"]
