"""CASE — Ingress listeners (Gmail IMAP + Telegram Bot API).

One dispatcher, one cursor store, one worker module. Message parsing, sender
authorisation and normalisation are delegated to the existing
`standardize_message` / `IngressGate` / `SecretVault` implementations; nothing
here re-implements crypto, whitelist matching or channel parsing.
"""

from .config import IngressSettings, get_ingress_settings
from .dispatcher import IngressDispatcher, IngressOutcome
from .state import CursorStore, IngressOperatorStore
from .worker import (
    IngressRuntime,
    build_ingress_runtime,
    start_ingress_workers,
    stop_ingress_workers,
)

__all__ = [
    "IngressSettings",
    "get_ingress_settings",
    "IngressDispatcher",
    "IngressOutcome",
    "CursorStore",
    "IngressOperatorStore",
    "IngressRuntime",
    "build_ingress_runtime",
    "start_ingress_workers",
    "stop_ingress_workers",
]