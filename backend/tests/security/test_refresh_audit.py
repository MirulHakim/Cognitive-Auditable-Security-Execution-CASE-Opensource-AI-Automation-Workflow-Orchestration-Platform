"""Refresh-cookie failures reach the audit trail as AUTH_FAILED (AUDIT_GAPS gap 4).

The store is faked; the audit side is the real AuditService, so a details shape
the catalogue rejects, or a raw token in the record, fails here.
"""

from __future__ import annotations

from uuid import UUID

import pytest

from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.security.config import SecuritySettings
from src.security.services import AuthFailure, AuthService

WS = UUID("6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b")
COOKIE = "opaque-refresh-cookie-value"

pytestmark = pytest.mark.anyio


class _Store:
    """Answers rotate_refresh_token with a fixed status, like the real store."""

    def __init__(self, status: str, operator: dict | None = None) -> None:
        self.status = status
        self.operator = operator
        self.rotations = 0

    async def rotate_refresh_token(self, **kwargs) -> dict:
        self.rotations += 1
        result = {"status": self.status}
        if self.status in {"reuse", "ok"}:
            result["operator_id"] = "op-1"
        return result

    async def get_operator(self, operator_id: str) -> dict | None:
        return self.operator


def _auth(store: _Store) -> tuple[AuthService, InMemoryAuditRepository]:
    repository = InMemoryAuditRepository()
    settings = SecuritySettings(workspace_id=WS, jwt_secret="z" * 48)
    return AuthService(settings, store, google=None, audit=AuditService(repository)), repository


async def _auth_failed(repository: InMemoryAuditRepository) -> list:
    return [e for e in await repository.list_events(WS) if e.action == "AUTH_FAILED"]


@pytest.mark.parametrize(
    "status,reason",
    [
        ("missing", "REFRESH_INVALID"),  # cookie matches no stored token
        ("expired", "REFRESH_EXPIRED"),
        ("reuse", "REFRESH_REUSE"),  # a rotated token presented again
    ],
)
async def test_a_bad_refresh_cookie_is_audited(status, reason):
    auth, repository = _auth(_Store(status))

    with pytest.raises(AuthFailure) as raised:
        await auth.refresh(COOKIE)

    assert raised.value.reason_code == reason
    [event] = await _auth_failed(repository)
    assert event.details == {"provider": "session", "reason_code": reason}
    assert (event.target_type, event.target_id) == ("auth", "refresh")
    assert event.outcome.value == "FAILURE"
    assert COOKIE not in event.model_dump_json()  # never the cookie itself


async def test_a_revoked_operator_on_refresh_is_audited_with_an_email_hash_only():
    operator = {"operator_id": "op-1", "email": "gone@example.com", "role": "operator",
                "revoked_at": "2026-12-01T00:00:00+00:00"}
    auth, repository = _auth(_Store("ok", operator))

    with pytest.raises(AuthFailure):
        await auth.refresh(COOKIE)

    [event] = await _auth_failed(repository)
    assert event.details["reason_code"] == "ACCESS_REVOKED"
    assert event.details["provider"] == "session"
    assert "gone@example.com" not in event.model_dump_json()
    assert event.details["email_hash"]


async def test_no_refresh_cookie_is_not_audited():
    # A signed-out visitor: no credential was presented, so nothing is audited.
    store = _Store("missing")
    auth, repository = _auth(store)

    with pytest.raises(AuthFailure) as raised:
        await auth.refresh(None)

    assert raised.value.reason_code == "REFRESH_MISSING"
    assert await _auth_failed(repository) == []
    assert store.rotations == 0
