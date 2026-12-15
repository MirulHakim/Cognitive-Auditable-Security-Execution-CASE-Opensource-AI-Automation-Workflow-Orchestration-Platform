"""CASE — HTTP-level tests for `GET /api/ingress/status`.

These tests use the real `server.app`, so a router that is not registered in
`backend/server.py` fails here. The earlier tests call `build_status()` and
`ingress_status()` directly, which cannot prove the path is mounted.

Only identity is injected, through FastAPI's `dependency_overrides`. The
unauthenticated case runs with no override, so it exercises the real session
path and the real `require_permission` dependency.

Database: the isolated PostgreSQL test database from `conftest.py`.
"""

from __future__ import annotations

import hashlib
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from src.ingress.state import STATUS_ACTIVE, STATUS_ERROR, CursorStore
from src.security.config import get_settings
from src.security.deps import get_current_user
from src.security.models import CurrentUser, Role
from src.security.store import SecurityStore

pytestmark = pytest.mark.anyio

WS = str(get_settings().workspace_id)
GMAIL_ACCOUNT = "gmail:" + hashlib.sha256(b"finance@company.com").hexdigest()[:32]

LISTENER_FIELDS = {
    "channel",
    "label",
    "state",
    "healthy",
    "stale",
    "connected",
    "pollIntervalSeconds",
    "lastPollAt",
    "lastSuccessAt",
    "lastErrorCode",
    "lastErrorAt",
    "queue",
}


def _operator() -> CurrentUser:
    return CurrentUser(
        user_id="u-operator",
        role=Role.OPERATOR,
        workspace_id=UUID(WS),
        email="operator@example.com",
        display_name="Operator",
    )


@pytest.fixture
async def api_app(db) -> FastAPI:
    """The real application, with its data dependencies pointed at the test DB."""
    import server

    application = server.app
    previous_db = getattr(application.state, "database", None)
    previous_store = getattr(application.state, "security_store", None)
    application.state.database = db
    # The lifespan sets this in production; without it the 401 case would be a
    # 503 and the test would prove nothing about authentication.
    application.state.security_store = SecurityStore(db)
    try:
        yield application
    finally:
        application.dependency_overrides.clear()
        application.state.database = previous_db
        application.state.security_store = previous_store


async def _get(application: FastAPI, path: str = "/api/ingress/status") -> httpx.Response:
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path)


async def test_the_route_is_mounted_in_the_application(api_app) -> None:
    """A missing `include_router` shows up here, not only in the browser."""
    document = api_app.openapi()
    assert "/api/ingress/status" in document["paths"]
    assert "get" in document["paths"]["/api/ingress/status"]


async def test_unauthenticated_read_is_rejected(api_app) -> None:
    response = await _get(api_app)

    assert response.status_code == 401
    error = response.json()["error"]
    assert error["code"]
    assert set(error) == {"code", "message", "details"}


async def test_operator_with_workflow_read_gets_the_health_payload(api_app, db) -> None:
    api_app.dependency_overrides[get_current_user] = _operator
    # Other tests in this database share the two seeded operators, so start from
    # a known state instead of relying on execution order.
    async with db.connection() as conn:
        await conn.execute(
            "DELETE FROM ingress_listener_cursors WHERE operator_id = %s", ("u-operator",)
        )

    await CursorStore(db).record_health(
        "u-operator", "GMAIL", GMAIL_ACCOUNT, status=STATUS_ACTIVE, polled=True
    )
    response = await _get(api_app)

    assert response.status_code == 200
    # Personal health must never be cached by a proxy or a browser.
    assert response.headers["cache-control"] == "no-store"

    payload = response.json()
    assert set(payload) == {"enabled", "listeners", "reliability", "checkedAt"}
    assert isinstance(payload["enabled"], bool)
    assert {item["channel"] for item in payload["listeners"]} == {"GMAIL", "TELEGRAM"}
    assert all(set(item) == LISTENER_FIELDS for item in payload["listeners"])
    assert set(payload["reliability"]) == {
        "leaseSeconds",
        "claimStaleSeconds",
        "maxClaimAttempts",
        "gmailAuthRequired",
    }

    gmail = next(item for item in payload["listeners"] if item["channel"] == "GMAIL")
    assert gmail["connected"] is True
    assert gmail["healthy"] is True
    assert gmail["state"] == STATUS_ACTIVE
    assert gmail["queue"] == {"claimed": 0, "failed": 0, "deadLetter": 0}
    assert isinstance(gmail["lastPollAt"], str)

    telegram = next(item for item in payload["listeners"] if item["channel"] == "TELEGRAM")
    # Never contacted: nullable fields are still present and null-safe.
    assert telegram["connected"] is False
    assert telegram["lastPollAt"] is None
    assert telegram["lastSuccessAt"] is None
    assert telegram["lastErrorCode"] is None


async def test_the_payload_is_scoped_to_the_calling_operator(api_app, db) -> None:
    """Another operator's broken mailbox must not appear in this caller's panel."""
    # The test database is created once per run, so clear the cursor rows this
    # test reasons about instead of relying on execution order.
    caller_id = "u-operator"
    other_id = "u-other"
    api_app.dependency_overrides[get_current_user] = _operator
    async with db.connection() as conn:
        await conn.execute(
            "DELETE FROM ingress_listener_cursors WHERE operator_id IN (%s, %s)",
            (caller_id, other_id),
        )
    cursors = CursorStore(db)
    await cursors.record_health(
        other_id, "GMAIL", GMAIL_ACCOUNT, status=STATUS_ERROR, error_code="POLL_FAILED", polled=True
    )

    before = (await _get(api_app)).json()
    gmail_before = next(item for item in before["listeners"] if item["channel"] == "GMAIL")
    assert gmail_before["connected"] is False
    assert gmail_before["lastErrorCode"] is None

    await cursors.record_health(
        caller_id, "GMAIL", GMAIL_ACCOUNT, status=STATUS_ACTIVE, polled=True
    )

    after = (await _get(api_app)).json()
    gmail_after = next(item for item in after["listeners"] if item["channel"] == "GMAIL")
    assert gmail_after["connected"] is True
    assert gmail_after["state"] == STATUS_ACTIVE


async def test_the_response_carries_no_identity_or_message_data(api_app, db) -> None:
    api_app.dependency_overrides[get_current_user] = _operator
    await CursorStore(db).record_health(
        "u-operator", "TELEGRAM", "bot:123", status=STATUS_ERROR, error_code="TELEGRAM_UNAUTHORIZED"
    )

    body = (await _get(api_app)).text

    assert "u-operator" not in body
    assert "finance@company.com" not in body
    assert GMAIL_ACCOUNT not in body
