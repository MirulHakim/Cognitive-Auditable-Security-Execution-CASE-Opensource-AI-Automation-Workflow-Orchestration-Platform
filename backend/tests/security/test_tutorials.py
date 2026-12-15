"""First-timer guided tutorials: per-account, idempotent completion state.

The route is exercised through HTTP with a fake store, so no PostgreSQL is
needed. The fake mirrors the SQL contract exactly: append once, ignore a
duplicate, and keep one list per operator_id.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from src.security.deps import SecurityError, get_current_user, get_security_context
from src.security.models import CurrentUser, Role
from src.security.routes import router as security_router
from src.security.store import public_operator

WS_UUID = UUID("6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b")
OPERATOR_A = "11111111-1111-4111-8111-111111111111"
OPERATOR_B = "22222222-2222-4222-8222-222222222222"


class FakeTutorialStore:
    """Same semantics as the JSONB UPDATE in SecurityStore.complete_tutorial."""

    def __init__(self, known: dict[str, list[str]] | None = None) -> None:
        self.completed: dict[str, list[str]] = dict(known or {})
        self.writes: list[tuple[str, str]] = []

    async def complete_tutorial(self, operator_id: str, section: str) -> list[str] | None:
        if operator_id not in self.completed:
            return None
        self.writes.append((operator_id, section))
        keys = self.completed[operator_id]
        if section not in keys:
            keys.append(section)
        return list(keys)


def _user(operator_id: str, role: Role = Role.OPERATOR) -> CurrentUser:
    return CurrentUser(
        user_id=operator_id,
        role=role,
        workspace_id=WS_UUID,
        email="member@example.com",
        display_name="Member",
    )


def _app(user: CurrentUser, store: FakeTutorialStore) -> FastAPI:
    app = FastAPI()
    app.include_router(security_router)

    @app.exception_handler(SecurityError)
    async def _handler(_request: Request, exc: SecurityError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_security_context] = lambda: SimpleNamespace(store=store)
    return app


async def _post(app: FastAPI, payload: dict) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/api/auth/tutorials/complete", json=payload)


@pytest.mark.anyio
async def test_completion_is_per_operator_and_idempotent():
    store = FakeTutorialStore({OPERATOR_A: [], OPERATOR_B: []})

    first = await _post(_app(_user(OPERATOR_A), store), {"section": "dashboard"})
    assert first.status_code == 200
    assert first.json() == {"completedTutorials": ["dashboard"]}

    # Skipping twice (or a client retry) must not duplicate the key.
    again = await _post(_app(_user(OPERATOR_A), store), {"section": "dashboard"})
    assert again.status_code == 200
    assert again.json() == {"completedTutorials": ["dashboard"]}

    # A second account has its own list; A's progress never leaks into it.
    other = await _post(_app(_user(OPERATOR_B, Role.AUDITOR), store), {"section": "audit"})
    assert other.status_code == 200
    assert other.json() == {"completedTutorials": ["audit"]}
    assert store.completed[OPERATOR_A] == ["dashboard"]
    assert store.completed[OPERATOR_B] == ["audit"]


@pytest.mark.anyio
async def test_accounts_without_the_column_value_start_empty():
    store = FakeTutorialStore({OPERATOR_A: [], OPERATOR_B: []})
    response = await _post(_app(_user(OPERATOR_A), store), {"section": "workflows"})
    assert response.json()["completedTutorials"] == ["workflows"]

    # public_operator is the /me payload: a fresh row reports an empty list.
    fresh = {
        "operator_id": OPERATOR_A,
        "display_name": "Member",
        "role": "operator",
        "email": "member@example.com",
        "contact_number": None,
        "created_at": None,
        "revoked_at": None,
        "completed_tutorials": [],
    }
    assert public_operator(fresh)["completedTutorials"] == []
    fresh["completed_tutorials"] = ["dashboard", "documents"]
    assert public_operator(fresh)["completedTutorials"] == ["dashboard", "documents"]


@pytest.mark.anyio
@pytest.mark.parametrize("section", ["runs", "run-detail", "notifications"])
async def test_every_runs_and_notifications_section_can_be_completed(section: str):
    # The Runs list, a run's detail page and Notifications each have a
    # walkthrough, so the allowlist must accept their keys or Skip is lost.
    store = FakeTutorialStore({OPERATOR_A: []})

    response = await _post(_app(_user(OPERATOR_A), store), {"section": section})

    assert response.status_code == 200
    assert store.completed[OPERATOR_A] == [section]


@pytest.mark.anyio
async def test_unknown_section_is_rejected_with_the_shared_envelope():
    store = FakeTutorialStore({OPERATOR_A: []})
    response = await _post(_app(_user(OPERATOR_A), store), {"section": "not-a-section"})
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "UNKNOWN_TUTORIAL_SECTION"
    assert set(body["error"]) == {"code", "message", "details"}
    assert store.writes == []


@pytest.mark.anyio
async def test_the_body_cannot_name_another_account():
    store = FakeTutorialStore({OPERATOR_A: [], OPERATOR_B: []})
    response = await _post(
        _app(_user(OPERATOR_A), store),
        {"section": "dashboard", "operatorId": OPERATOR_B},
    )
    # The section is taken from the verified session and unknown fields are
    # refused, so progress can only ever be written for the caller.
    assert response.status_code == 422
    assert store.writes == []


@pytest.mark.anyio
async def test_section_key_is_normalised_before_storage():
    store = FakeTutorialStore({OPERATOR_A: []})
    response = await _post(_app(_user(OPERATOR_A), store), {"section": "  Audit  "})
    assert response.status_code == 200
    assert response.json() == {"completedTutorials": ["audit"]}
