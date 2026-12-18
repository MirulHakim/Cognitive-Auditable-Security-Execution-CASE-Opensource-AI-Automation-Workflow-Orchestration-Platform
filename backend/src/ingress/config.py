"""CASE — Ingress listener configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache

DEFAULT_CLARIFICATION_TTL_SECONDS = 1800
DEFAULT_CLARIFICATION_MAX_ENTRIES = 1000


def _int(name: str, default: int, *, minimum: int = 1, maximum: int = 86_400) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if minimum <= value <= maximum else default


def _bool(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or ("true" if default else "false")).strip().lower()
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class IngressSettings:
    enabled: bool
    telegram_interval_seconds: int
    gmail_interval_seconds: int
    batch_size: int
    imap_host: str
    imap_port: int
    # Socket timeout for one IMAP connect/login/fetch. A silent network drop
    # must fail the operator's cycle, not hold the worker thread.
    imap_timeout_seconds: int = 30
    # Reliability (migration 015). Defaults keep an existing deployment that
    # never set them behaving as before, with idempotency switched on.
    lease_seconds: int = 60
    claim_stale_seconds: int = 600
    max_claim_attempts: int = 3
    gmail_auth_required: bool = False
    # Pending clarification context (migration 024).  Expired rows are purged
    # on write and each workspace keeps at most this many rows.
    clarification_ttl_seconds: int = DEFAULT_CLARIFICATION_TTL_SECONDS
    clarification_max_entries: int = DEFAULT_CLARIFICATION_MAX_ENTRIES


@lru_cache(maxsize=1)
def get_ingress_settings() -> IngressSettings:
    return IngressSettings(
        enabled=_bool("INGRESS_LISTENERS_ENABLED", True),
        telegram_interval_seconds=_int("TELEGRAM_POLL_INTERVAL_SECONDS", 3, minimum=1, maximum=300),
        gmail_interval_seconds=_int("GMAIL_POLL_INTERVAL_SECONDS", 30, minimum=5, maximum=3600),
        batch_size=_int("INGRESS_BATCH_SIZE", 20, minimum=1, maximum=100),
        imap_host=os.getenv("GMAIL_IMAP_HOST", "imap.gmail.com"),
        imap_port=_int("GMAIL_IMAP_PORT", 993, minimum=1, maximum=65_535),
        imap_timeout_seconds=_int("GMAIL_IMAP_TIMEOUT_SECONDS", 30, minimum=1, maximum=300),
        lease_seconds=_int("INGRESS_LEASE_SECONDS", 60, minimum=10, maximum=3600),
        claim_stale_seconds=_int("INGRESS_CLAIM_STALE_SECONDS", 600, minimum=30, maximum=86_400),
        max_claim_attempts=_int("INGRESS_MAX_CLAIM_ATTEMPTS", 3, minimum=1, maximum=20),
        gmail_auth_required=_bool("INGRESS_GMAIL_AUTH_REQUIRED", False),
        clarification_ttl_seconds=_int(
            "INGRESS_CLARIFICATION_TTL_SECONDS",
            DEFAULT_CLARIFICATION_TTL_SECONDS,
            minimum=1,
            maximum=86_400,
        ),
        clarification_max_entries=_int(
            "INGRESS_CLARIFICATION_MAX_ENTRIES",
            DEFAULT_CLARIFICATION_MAX_ENTRIES,
            minimum=1,
            maximum=100_000,
        ),
    )


__all__ = ["IngressSettings", "get_ingress_settings"]
