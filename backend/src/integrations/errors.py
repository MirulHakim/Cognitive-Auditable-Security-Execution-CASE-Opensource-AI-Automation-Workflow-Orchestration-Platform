"""CASE — structured provider errors.

`DeliveryError.code` is a stable, user-safe code; `message` never contains a
 token, address or raw provider response. The Workflow Module records `code` in
the step result, the run's failure code, and the audit detail, so delivery
failures stay explainable without leaking credentials.

`retryable` says whether trying again could succeed without a person changing
configuration. `may_have_sent` says the provider may have accepted the message
even though the call failed. Neither Gmail (SMTP) nor the Telegram Bot API
supports a client idempotency key, so a may-have-sent failure must never be
retried blindly: the outbox records it as UNCERTAIN and a person resolves it.
"""

from __future__ import annotations


class DeliveryError(Exception):
    """A terminal step could not deliver; `code` is safe to expose."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        may_have_sent: bool = False,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.may_have_sent = may_have_sent
        # Safe per-target outcome summary (hashes/counts only, never recipients).
        self.details = details


__all__ = ["DeliveryError"]
