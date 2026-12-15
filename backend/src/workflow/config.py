"""CASE — Workflow configuration (template rules and execution limits)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from uuid import UUID


def _csv(name: str, default: str) -> tuple[str, ...]:
    raw = os.getenv(name) or default
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _int(name: str, default: int, *, minimum: int = 1, maximum: int = 10_000) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if minimum <= value <= maximum else default


def _bool(name: str, default: bool = False) -> bool:
    return (os.getenv(name) or str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class WorkflowSettings:
    max_steps: int
    supported_roles: tuple[str, ...]
    supported_channels: tuple[str, ...]
    allow_http_steps: bool
    # P3.4-A: selection conditions are stored and validated, but the matching
    # layer does not consult them until Phase B. Default off, so Phase A cannot
    # change which workflow an incoming message selects.
    selection_conditions_enabled: bool
    workspace_id: UUID
    documents_root: Path
    max_upload_bytes: int
    # Phase 1: production checkpoint fencing. Off by default; the fence and
    # WORKFLOW_FENCE_ENABLED are enabled together (see migrations 016/017).
    fence_enabled: bool
    lease_ttl_seconds: int
    heartbeat_seconds: int
    # Bounded renewal inside one reconciliation transaction. Must not exceed
    # the lease TTL: the renewal is a shorter, explicit window, never a second
    # lease.
    reconciliation_seconds: int


@lru_cache(maxsize=1)
def get_workflow_settings() -> WorkflowSettings:
    try:
        workspace_id = UUID(
            os.getenv("CASE_WORKSPACE_ID", "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b")
        )
    except ValueError as exc:
        raise RuntimeError("CASE_WORKSPACE_ID must be a UUID") from exc
    lease_ttl_seconds = _int(
        "WORKFLOW_LEASE_TTL_SECONDS", 60, minimum=10, maximum=3600
    )
    heartbeat_seconds = _int(
        "WORKFLOW_HEARTBEAT_SECONDS", 20, minimum=1, maximum=1200
    )
    reconciliation_seconds = _int(
        "WORKFLOW_RECONCILE_SECONDS", min(30, lease_ttl_seconds), minimum=5, maximum=120
    )
    # Fail closed at configuration time, not at write time. A heartbeat that
    # cannot beat twice inside one TTL means a lease can lapse while the engine
    # is still working, and the next checkpoint write is then rejected for a
    # reason the operator did not cause. A reconcile window longer than the TTL
    # would be a second lease, which the renewal must never be.
    if heartbeat_seconds * 2 >= lease_ttl_seconds:
        raise RuntimeError(
            "WORKFLOW_HEARTBEAT_SECONDS must be less than half of "
            "WORKFLOW_LEASE_TTL_SECONDS"
        )
    if reconciliation_seconds > lease_ttl_seconds:
        raise RuntimeError(
            "WORKFLOW_RECONCILE_SECONDS must not exceed "
            "WORKFLOW_LEASE_TTL_SECONDS"
        )
    return WorkflowSettings(
        max_steps=_int("MAX_STEPS", 50, minimum=1, maximum=200),
        supported_roles=_csv("SUPPORTED_ROLES", "officer,approver,coordinator"),
        supported_channels=_csv("SUPPORTED_NOTIFICATION_CHANNELS", "email,telegram"),
        allow_http_steps=_bool("ALLOW_HTTP_STEPS", False),
        selection_conditions_enabled=_bool("SELECTION_CONDITIONS_ENABLED", False),
        workspace_id=workspace_id,
        documents_root=Path(__file__).resolve().parents[1] / "document_generators",
        max_upload_bytes=_int("MAX_UPLOAD_BYTES", 15 * 1024 * 1024, minimum=1024),
        fence_enabled=_bool("WORKFLOW_FENCE_ENABLED", False),
        lease_ttl_seconds=lease_ttl_seconds,
        heartbeat_seconds=heartbeat_seconds,
        reconciliation_seconds=reconciliation_seconds,
    )


__all__ = ["WorkflowSettings", "get_workflow_settings"]
