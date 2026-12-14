"""Zero-SQL admin bootstrap and the encrypted workspace setup wizard.

Every upstream is faked: no test reaches Google, Ollama, Gmail or the network.
The AES-256-GCM assertions use the real shared `SecretVault`, so a duplicated or
broken envelope would fail here.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.security import verification
from src.security.config import SecuritySettings
from src.security.deps import SecurityError, get_current_user
from src.security.models import CurrentUser, Role
from src.security.routes import router as security_router
from src.security.services import AuthFailure, AuthService
from src.security.setup_routes import router as setup_router
from src.security.store import bootstrap_allows_root_admin
from src.security.tokens import sign_oauth_state
from src.security.vault import SealedSecret, SecretVault, workspace_aad
from src.security.workspace import (
    WorkspaceError,
    WorkspaceRecord,
    WorkspaceSettingsService,
    reset_runtime,
)
from src.security.verification import gmail_secret

WS = UUID("6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b")
MASTER_KEY = "55" * 32
APP_PASSWORD = "abcd efgh ijkl mnop"
OLLAMA_TOKEN = "remote-ollama-token-value"


# ---------------------------------------------------------------------------
# Bootstrap rule (no database)
# ---------------------------------------------------------------------------


def test_bootstrap_rule_needs_zero_active_admins():
    assert bootstrap_allows_root_admin(
        active_admins=0, initial_admin_email="", email="first@example.com"
    )
    assert not bootstrap_allows_root_admin(
        active_admins=1, initial_admin_email="", email="second@example.com"
    )


def test_bootstrap_rule_honours_initial_admin_email():
    assert bootstrap_allows_root_admin(
        active_admins=0, initial_admin_email="Boss@Example.com", email="boss@example.com"
    )
    assert not bootstrap_allows_root_admin(
        active_admins=0, initial_admin_email="boss@example.com", email="someone@example.com"
    )


class _FakeGoogle:
    def __init__(self, *, sub: str, email: str, name: str) -> None:
        self._profile = SimpleNamespace(sub=sub, email=email, name=name)

    async def exchange_code(self, code: str, *, expected_nonce: str | None = None):
        return SimpleNamespace(profile=self._profile)


class _MemoryOperatorStore:
    """In-memory stand-in for the operators/auth_accounts tables."""

    def __init__(self) -> None:
        self.operators: list[dict] = []
        self.accounts: dict[str, str] = {}
        self.refresh_tokens: list[str] = []

    async def bootstrap_root_admin(self, **kwargs):
        active = [
            row
            for row in self.operators
            if row["role"] == "admin" and row["revoked_at"] is None
        ]
        if not bootstrap_allows_root_admin(
            active_admins=len(active),
            initial_admin_email=kwargs.get("initial_admin_email", ""),
            email=kwargs["email"],
        ):
            return None
        existing = next(
            (row for row in self.operators if row["email"].lower() == kwargs["email"].lower()),
            None,
        )
        if existing is not None:
            existing["role"] = "admin"
            self.accounts[kwargs["google_sub"]] = existing["operator_id"]
            return existing
        operator = {
            "operator_id": f"op-{len(self.operators) + 1}",
            "display_name": kwargs["display_name"],
            "email": kwargs["email"],
            "role": "admin",
            "contact_number": None,
            "revoked_at": None,
        }
        self.operators.append(operator)
        self.accounts[kwargs["google_sub"]] = operator["operator_id"]
        return operator

    async def find_account_by_google_sub(self, sub: str):
        operator_id = self.accounts.get(sub)
        if operator_id is None:
            return None
        return {"operator_id": operator_id}

    async def get_operator_by_email(self, email: str):
        return next(
            (row for row in self.operators if row["email"].lower() == email.lower()), None
        )

    async def get_operator(self, operator_id: str):
        return next((row for row in self.operators if row["operator_id"] == operator_id), None)

    async def link_account(self, *, google_sub: str, operator_id: str, email: str):
        self.accounts[google_sub] = operator_id
        return await self.get_operator(operator_id)

    async def touch_account(self, *, google_sub: str, email: str) -> None:
        return None

    async def create_refresh_token(self, **kwargs) -> None:
        self.refresh_tokens.append(kwargs["token_hash"])


def _auth(store, *, initial_admin_email: str = "") -> AuthService:
    settings = SecuritySettings(
        workspace_id=WS,
        jwt_secret="z" * 48,
        initial_admin_email=initial_admin_email,
    )
    return AuthService(settings, store=store, google=None)


async def _sign_in(auth: AuthService, *, sub: str, email: str, name: str = "Person"):
    auth.google = _FakeGoogle(sub=sub, email=email, name=name)
    cookie = sign_oauth_state(auth.settings, state="state-1", nonce="nonce-1")
    return await auth.complete_oauth(
        code="code-1", state_param="state-1", state_cookie=cookie
    )


@pytest.mark.anyio
async def test_first_google_sign_in_becomes_admin_without_sql():
    store = _MemoryOperatorStore()
    auth = _auth(store)

    operator, tokens = await _sign_in(
        auth, sub="google-1", email="first@example.com", name="First Admin"
    )

    assert operator["role"] == "admin"
    assert operator["email"] == "first@example.com"
    assert tokens.access_token
    assert len(store.operators) == 1


@pytest.mark.anyio
async def test_second_uninvited_user_gets_invitation_required():
    store = _MemoryOperatorStore()
    auth = _auth(store)
    await _sign_in(auth, sub="google-1", email="first@example.com")

    with pytest.raises(AuthFailure) as exc_info:
        await _sign_in(auth, sub="google-2", email="stranger@example.com")

    assert exc_info.value.reason_code == "INVITATION_REQUIRED"
    assert len(store.operators) == 1


@pytest.mark.anyio
async def test_initial_admin_email_reserves_the_bootstrap():
    store = _MemoryOperatorStore()
    auth = _auth(store, initial_admin_email="boss@example.com")

    with pytest.raises(AuthFailure) as exc_info:
        await _sign_in(auth, sub="google-2", email="someone@example.com")
    assert exc_info.value.reason_code == "INVITATION_REQUIRED"
    assert store.operators == []

    operator, _tokens = await _sign_in(
        auth, sub="google-1", email="Boss@Example.com", name="Boss"
    )
    assert operator["role"] == "admin"


# ---------------------------------------------------------------------------
# Workspace settings service + routes
# ---------------------------------------------------------------------------


class _MemoryWorkspaceStore:
    def __init__(self) -> None:
        self.row: dict | None = None

    @asynccontextmanager
    async def transaction(self):
        # Like BEGIN ... ROLLBACK: a block that raises leaves the old row.
        before = self.row
        try:
            yield "tx"
        except BaseException:
            self.row = before
            raise

    async def get(self, workspace_id: str) -> dict | None:
        return self.row

    async def upsert(self, record: WorkspaceRecord, session=None) -> dict:
        self.row = {**asdict(record), "updated_at": datetime.now(timezone.utc)}
        return self.row


class _FakeSMTP:
    fail_on_login = False
    hosts: list[tuple[str, int, bool]] = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        _FakeSMTP.hosts.append(
            (kwargs.get("hostname"), kwargs.get("port"), kwargs.get("start_tls"))
        )

    async def connect(self) -> None:
        return None

    async def login(self, username: str, password: str) -> None:
        if _FakeSMTP.fail_on_login:
            # A real bad password: Gmail answers and refuses the pair.
            raise verification.aiosmtplib.SMTPAuthenticationError(
                535, b"5.7.8 Username and Password not accepted"
            )

    async def quit(self) -> None:
        return None


class _FakeHttpResponse:
    def __init__(self, status_code: int, payload: object | None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> object:
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _FakeOllamaClient:
    response = _FakeHttpResponse(200, {"models": []})
    error: Exception | None = None
    calls: list[tuple[str, dict]] = []

    def __init__(self, *, timeout) -> None:
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url: str, headers=None):
        _FakeOllamaClient.calls.append((url, headers or {}))
        if _FakeOllamaClient.error is not None:
            raise _FakeOllamaClient.error
        return _FakeOllamaClient.response


def _service(audit=None) -> tuple[WorkspaceSettingsService, _MemoryWorkspaceStore]:
    reset_runtime()
    settings = SecuritySettings(workspace_id=WS, vault_master_key=MASTER_KEY)
    store = _MemoryWorkspaceStore()
    return WorkspaceSettingsService(settings, store, audit), store


def _admin() -> CurrentUser:
    return CurrentUser(
        user_id="op-admin",
        role=Role.ADMIN,
        workspace_id=WS,
        email="admin@example.com",
        display_name="Admin",
    )


@pytest.mark.anyio
async def test_status_before_setup_has_no_secret_fields():
    service, _store = _service()

    status = await service.status()

    assert status["setupCompleted"] is False
    assert status["workspaceId"] == str(WS)
    assert UUID(status["workspaceId"])
    assert status["ollamaHasToken"] is False
    assert status["smtpConfigured"] is False
    assert status["smtpUserMasked"] is None
    assert not any("cipher" in key.lower() for key in status)


@pytest.mark.anyio
async def test_test_ollama_returns_models_and_sends_the_bearer_token(monkeypatch):
    service, _store = _service()
    _FakeOllamaClient.error = None
    _FakeOllamaClient.calls = []
    _FakeOllamaClient.response = _FakeHttpResponse(
        200, {"models": [{"name": "qwen3.5:9b"}, {"name": "llama3:8b"}]}
    )
    monkeypatch.setattr("src.security.workspace.httpx.AsyncClient", _FakeOllamaClient)

    result = await service.test_ollama(
        base_url="http://127.0.0.1:11434/", api_key=OLLAMA_TOKEN
    )

    assert result == {"ok": True, "models": ["qwen3.5:9b", "llama3:8b"]}
    url, headers = _FakeOllamaClient.calls[0]
    assert url == "http://127.0.0.1:11434/api/tags"
    assert headers["authorization"] == f"Bearer {OLLAMA_TOKEN}"


@pytest.mark.anyio
async def test_test_ollama_unreachable_returns_stable_code(monkeypatch):
    service, _store = _service()
    _FakeOllamaClient.error = httpx.ConnectError("refused")
    monkeypatch.setattr("src.security.workspace.httpx.AsyncClient", _FakeOllamaClient)

    with pytest.raises(WorkspaceError) as exc_info:
        await service.test_ollama(base_url="http://host.docker.internal:11434")

    assert exc_info.value.code == "OLLAMA_UNREACHABLE"
    assert OLLAMA_TOKEN not in str(exc_info.value)
    _FakeOllamaClient.error = None


@pytest.mark.anyio
async def test_complete_setup_verifies_smtp_and_round_trips_both_envelopes(monkeypatch):
    service, store = _service()
    _FakeSMTP.fail_on_login = False
    _FakeSMTP.hosts = []
    monkeypatch.setattr(verification.aiosmtplib, "SMTP", _FakeSMTP)

    status = await service.complete(
        user=_admin(),
        workspace_name="CASE Lab",
        ollama_base_url="http://host.docker.internal:11434/",
        ollama_model="qwen3.5:9b",
        ollama_api_key=OLLAMA_TOKEN,
        smtp_user="Case.Notifications@Gmail.com",
        smtp_app_password=APP_PASSWORD,
        skip_smtp=False,
    )

    assert status["setupCompleted"] is True
    assert status["workspaceName"] == "CASE Lab"
    assert status["ollamaBaseUrl"] == "http://host.docker.internal:11434"
    assert status["ollamaHasToken"] is True
    assert status["smtpConfigured"] is True
    assert status["smtpUserMasked"] == "ca***@gmail.com"
    assert _FakeSMTP.hosts and _FakeSMTP.hosts[0][0] == "smtp.gmail.com"
    assert _FakeSMTP.hosts[0][2] is True  # STARTTLS, not implicit TLS

    row = store.row
    assert row is not None
    assert row["workspace_id"] == str(WS)
    UUID(row["workspace_id"])

    serialised = json.dumps({k: str(v) for k, v in row.items()})
    assert OLLAMA_TOKEN not in serialised
    assert "abcdefghijklmnop" not in serialised

    vault = SecretVault(MASTER_KEY)
    ollama = vault.unseal(
        SealedSecret(
            cipher_text=row["ollama_cipher_text"],
            iv=row["ollama_iv"],
            auth_tag=row["ollama_auth_tag"],
        ),
        aad=workspace_aad(str(WS), "ollama"),
    )
    smtp = vault.unseal(
        SealedSecret(
            cipher_text=row["smtp_cipher_text"],
            iv=row["smtp_iv"],
            auth_tag=row["smtp_auth_tag"],
        ),
        aad=workspace_aad(str(WS), "smtp"),
    )
    assert ollama == OLLAMA_TOKEN
    assert json.loads(smtp) == {
        "email": "case.notifications@gmail.com",
        "app_password": "abcdefghijklmnop",
    }

    # The persisted workspace never carries the plaintext and the runtime is
    # refreshed immediately (no restart needed).
    from src.security.workspace import get_runtime

    assert get_runtime().ollama_model == "qwen3.5:9b"
    assert get_runtime().smtp_password == "abcdefghijklmnop"
    assert "abcdefghijklmnop" not in serialised


@pytest.mark.anyio
async def test_complete_setup_rejects_bad_smtp_without_saving(monkeypatch):
    service, store = _service()
    _FakeSMTP.fail_on_login = True
    monkeypatch.setattr(verification.aiosmtplib, "SMTP", _FakeSMTP)

    with pytest.raises(WorkspaceError) as exc_info:
        await service.complete(
            user=_admin(),
            workspace_name="CASE Lab",
            ollama_base_url="http://127.0.0.1:11434",
            ollama_model="qwen3.5:9b",
            smtp_user="case@gmail.com",
            smtp_app_password=APP_PASSWORD,
            skip_smtp=False,
        )

    assert exc_info.value.code == "INVALID_GMAIL_CREDENTIALS"
    assert store.row is None


@pytest.mark.anyio
async def test_complete_setup_can_skip_smtp_for_local_development():
    service, store = _service()

    status = await service.complete(
        user=_admin(),
        workspace_name="Local Lab",
        ollama_base_url="http://127.0.0.1:11434",
        ollama_model="qwen3.5:9b",
    )

    assert status["setupCompleted"] is True
    assert status["smtpConfigured"] is False
    assert store.row is not None and store.row["smtp_cipher_text"] is None


# ---------------------------------------------------------------------------
# Audit: WORKSPACE_SETTINGS_UPDATED (Pattern A, setting names only)
# ---------------------------------------------------------------------------


def _audited_service():
    repository = InMemoryAuditRepository()
    service, store = _service(AuditService(repository))
    return service, store, repository


async def _settings_events(repository: InMemoryAuditRepository) -> list:
    events = await repository.list_events(WS)
    return [e for e in events if e.action == "WORKSPACE_SETTINGS_UPDATED"]


@pytest.mark.anyio
async def test_setup_is_audited_with_setting_names_only(monkeypatch):
    service, _store, repository = _audited_service()
    _FakeSMTP.fail_on_login = False
    monkeypatch.setattr(verification.aiosmtplib, "SMTP", _FakeSMTP)

    await service.complete(
        user=_admin(),
        workspace_name="CASE Lab",
        ollama_base_url="http://127.0.0.1:11434",
        ollama_model="qwen3.5:9b",
        ollama_api_key=OLLAMA_TOKEN,
        smtp_user="case@gmail.com",
        smtp_app_password=APP_PASSWORD,
    )

    [event] = await _settings_events(repository)
    assert event.details == {
        "section": "SETUP",
        "changed_fields": [
            "workspace_name", "ollama_base_url", "ollama_model",
            "ollama_api_key", "smtp_user", "smtp_app_password",
        ],
    }
    assert event.actor_id == "op-admin"
    assert event.actor_role.value == "ADMIN"
    assert (event.target_type, event.target_id) == ("workspace", str(WS))
    # Names only: no secret and no address reaches the hash chain.
    recorded = event.model_dump_json()
    for value in (OLLAMA_TOKEN, "abcdefghijklmnop", APP_PASSWORD, "case@gmail.com"):
        assert value not in recorded


@pytest.mark.anyio
async def test_settings_edit_records_only_what_changed():
    service, _store, repository = _audited_service()
    await service.complete(
        user=_admin(),
        workspace_name="Local Lab",
        ollama_base_url="http://127.0.0.1:11434",
        ollama_model="qwen3.5:9b",
    )

    # Same name re-sent, new model: only the model changed.
    await service.update(user=_admin(), workspace_name="Local Lab", ollama_model="llama3:8b")

    setup, edit = await _settings_events(repository)
    assert setup.details["section"] == "SETUP"
    assert edit.details == {"section": "SETTINGS", "changed_fields": ["ollama_model"]}


@pytest.mark.anyio
async def test_settings_edit_with_no_change_writes_no_event():
    service, _store, repository = _audited_service()
    await service.complete(
        user=_admin(),
        workspace_name="Local Lab",
        ollama_base_url="http://127.0.0.1:11434",
        ollama_model="qwen3.5:9b",
    )

    await service.update(user=_admin(), workspace_name="Local Lab")

    assert len(await _settings_events(repository)) == 1  # the setup event only


class _FailingAudit:
    async def log_event(self, **kwargs) -> None:
        raise RuntimeError("audit store unavailable")


@pytest.mark.anyio
async def test_a_failed_audit_write_rolls_back_the_settings_change():
    service, store = _service(_FailingAudit())

    with pytest.raises(RuntimeError):
        await service.complete(
            user=_admin(),
            workspace_name="Local Lab",
            ollama_base_url="http://127.0.0.1:11434",
            ollama_model="qwen3.5:9b",
        )

    # Pattern A: no settings change may exist without its audit event.
    assert store.row is None


# ---------------------------------------------------------------------------
# Route contract: status is safe, mutations are admin-only
# ---------------------------------------------------------------------------


def _api(service: WorkspaceSettingsService, user: CurrentUser) -> FastAPI:
    app = FastAPI()
    app.include_router(security_router)
    app.include_router(setup_router)

    async def handle_error(_request: Request, exc: SecurityError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            },
        )

    app.add_exception_handler(SecurityError, handle_error)
    app.state.security = SimpleNamespace(
        workspace=service,
        settings=SecuritySettings(workspace_id=WS, vault_master_key=MASTER_KEY),
    )
    app.dependency_overrides[get_current_user] = lambda: user
    return app


@pytest.mark.anyio
async def test_get_setup_status_before_and_after_complete_exposes_no_secrets(monkeypatch):
    service, _store = _service()
    _FakeSMTP.fail_on_login = False
    monkeypatch.setattr(verification.aiosmtplib, "SMTP", _FakeSMTP)
    app = _api(service, _admin())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        before = await client.get("/api/setup/status")
        assert before.status_code == 200
        assert before.json()["setupCompleted"] is False

        completed = await client.post(
            "/api/setup/complete",
            json={
                "workspaceName": "CASE Lab",
                "ollamaBaseUrl": "http://127.0.0.1:11434",
                "ollamaModel": "qwen3.5:9b",
                "ollamaApiKey": OLLAMA_TOKEN,
                "smtpUser": "case@gmail.com",
                "smtpAppPassword": APP_PASSWORD,
                "skipSmtp": False,
            },
        )
        assert completed.status_code == 200, completed.text
        assert completed.json()["setupCompleted"] is True

        after = await client.get("/api/setup/status")
        assert after.status_code == 200
        body = after.text
        assert "abcdefghijklmnop" not in body
        assert OLLAMA_TOKEN not in body
        assert "cipher" not in body.lower()
        assert after.json()["smtpUserMasked"] == "ca***@gmail.com"


@pytest.mark.anyio
async def test_setup_mutations_are_admin_only():
    service, _store = _service()
    operator = CurrentUser(
        user_id="op-1",
        role=Role.OPERATOR,
        workspace_id=WS,
        email="op@example.com",
        display_name="Op",
    )
    app = _api(service, operator)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/setup/complete",
            json={
                "workspaceName": "Nope",
                "ollamaBaseUrl": "http://127.0.0.1:11434",
                "ollamaModel": "qwen3.5:9b",
            },
        )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "ACCESS_FORBIDDEN"
