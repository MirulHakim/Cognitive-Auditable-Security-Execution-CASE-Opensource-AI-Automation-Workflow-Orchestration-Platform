from datetime import datetime, timezone
from uuid import UUID

import pytest
from fastapi import FastAPI
from starlette.requests import Request

from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.security.config import get_settings
from src.security.deps import SecurityError, get_current_user, require_permission
from src.security.models import Role
from src.security.tokens import sign_session

WS = get_settings().workspace_id


class _FakeStore:
    def __init__(self, row):
        self.row = row
        self.touched = 0

    async def get_operator(self, operator_id):
        return self.row

    async def touch_presence(self, operator_id, at=None):
        self.touched += 1


def _request(app, token: str | None = None, settings=None) -> Request:
    headers = []
    if token:
        headers.append((b"cookie", f"{settings.session_cookie}={token}".encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/operators/me",
            "headers": headers,
            "app": app,
        }
    )


def _app(store, audit) -> FastAPI:
    app = FastAPI()
    app.state.security_store = store
    app.state.audit_service = audit
    return app


def _row(role: str = "admin", revoked=None):
    return {
        "operator_id": "op-1",
        "display_name": "Operator One",
        "email": "op@example.com",
        "role": role,
        "revoked_at": revoked,
    }


@pytest.mark.anyio
async def test_role_comes_from_the_database_not_the_token():
    settings = get_settings()
    store = _FakeStore(_row(role="auditor"))
    app = _app(store, AuditService(InMemoryAuditRepository()))
    token = sign_session(
        settings, user_id="op-1", email="op@example.com", role="admin", workspace_id=str(WS)
    )

    user = await get_current_user(_request(app, token, settings), settings=settings, store=store)
    assert user.role is Role.AUDITOR
    assert "audit:export" in user.permissions
    assert store.touched == 1


@pytest.mark.anyio
async def test_revocation_takes_effect_on_the_next_request():
    settings = get_settings()
    store = _FakeStore(_row(role="operator", revoked=datetime.now(timezone.utc)))
    audit = AuditService(InMemoryAuditRepository())
    app = _app(store, audit)
    token = sign_session(
        settings, user_id="op-1", email="op@example.com", role="operator", workspace_id=str(WS)
    )

    with pytest.raises(SecurityError) as exc:
        await get_current_user(_request(app, token, settings), settings=settings, store=store)
    assert exc.value.status_code == 403
    assert exc.value.code == "ACCESS_REVOKED"


@pytest.mark.anyio
async def test_missing_session_returns_401_without_an_audit_row():
    settings = get_settings()
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    store = _FakeStore(_row())
    app = _app(store, audit)

    with pytest.raises(SecurityError) as exc:
        await get_current_user(_request(app, None, settings), settings=settings, store=store)
    assert exc.value.status_code == 401
    # Signed out is not a failed sign-in: no AUTH_FAILED row per page load.
    assert len(await repository.list_events(WS)) == 0


@pytest.mark.anyio
async def test_one_bad_cookie_in_a_burst_writes_one_auth_failed():
    settings = get_settings()
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    store = _FakeStore(_row())
    app = _app(store, audit)

    for _ in range(5):
        with pytest.raises(SecurityError):
            await get_current_user(
                _request(app, "not-a-jwt", settings), settings=settings, store=store
            )

    events = await repository.list_events(WS)
    assert [event.action for event in events] == ["AUTH_FAILED"]
    assert events[0].details["reason_code"] == "SESSION_INVALID"
    assert "not-a-jwt" not in events[0].model_dump_json()


@pytest.mark.anyio
async def test_permission_denial_returns_403_and_logs_forbidden():
    settings = get_settings()
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    store = _FakeStore(_row(role="operator"))
    app = _app(store, audit)
    token = sign_session(
        settings, user_id="op-1", email="op@example.com", role="operator", workspace_id=str(WS)
    )
    user = await get_current_user(_request(app, token, settings), settings=settings, store=store)

    checker = require_permission("users:manage")
    with pytest.raises(SecurityError) as exc:
        await checker(_request(app, token, settings), user=user, settings=settings)
    assert exc.value.status_code == 403
    events = await repository.list_events(WS)
    assert [event.action for event in events] == ["ACCESS_FORBIDDEN"]
    assert events[0].details["permission"] == "users:manage"
    assert events[0].actor_role.value == "OPERATOR"
