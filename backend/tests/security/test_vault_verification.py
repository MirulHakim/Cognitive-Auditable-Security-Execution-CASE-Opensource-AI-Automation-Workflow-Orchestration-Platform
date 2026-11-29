"""Live vault verification, audit failure logging and the login redirect path.

Every upstream is faked: no test reaches Telegram, Gmail or the network.
"""

import json
from datetime import datetime, timezone
from uuid import UUID

import pytest
from fastapi import FastAPI

from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.security import verification
from src.security.config import SecuritySettings
from src.security.models import CurrentUser, Role
from src.security.routes import router as security_router
from src.security.services import AuthFailure, AuthService, VaultService
from src.security.tokens import sign_oauth_state
from src.security.vault import SealedSecret, SecretVault
from src.security.verification import (
    INVALID_GMAIL_CREDENTIALS,
    INVALID_TELEGRAM_TOKEN,
    CredentialVerificationError,
    VerifiedCredential,
    verify_gmail_app_password,
    verify_telegram_token,
)

WS = UUID("6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b")
BOT_TOKEN = "123456789:AAHfakeTokenValueForTests_123"
APP_PASSWORD = "abcd efgh ijkl mnop"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, status_code: int, payload: object | None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> object:
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _FakeTelegramClient:
    response: _FakeResponse = _FakeResponse(401, {"ok": False})

    def __init__(self, *args, **kwargs) -> None:
        self.requested_url: str | None = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url: str, **kwargs) -> _FakeResponse:
        self.requested_url = url
        return self.response


class _FakeSMTP:
    fail_on_login = False

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs

    async def connect(self) -> None:
        return None

    async def login(self, username: str, password: str) -> None:
        if self.fail_on_login:
            raise OSError("535 authentication failed")

    async def quit(self) -> None:
        return None


class _FakeVaultStore:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    async def upsert_vault_secret(self, **kwargs):
        at = datetime.now(timezone.utc)
        self.rows[kwargs["provider"]] = {**kwargs, "updated_at": at}
        return at

    async def delete_vault_secret(self, operator_id, provider, session=None):
        return self.rows.pop(provider, None) is not None

    async def list_vault_entries(self, operator_id):
        return [
            {
                "provider": provider,
                "scope_label": row.get("scope_label"),
                "updated_at": row["updated_at"],
            }
            for provider, row in self.rows.items()
        ]

    async def find_vault_secret(self, operator_id, provider):
        return self.rows.get(provider)


def _service() -> tuple[VaultService, _FakeVaultStore, InMemoryAuditRepository]:
    repository = InMemoryAuditRepository()
    settings = SecuritySettings(workspace_id=WS, vault_master_key="44" * 32)
    store = _FakeVaultStore()
    return VaultService(settings, store, AuditService(repository)), store, repository


def _user() -> CurrentUser:
    return CurrentUser(
        user_id="op-1", role=Role.OPERATOR, workspace_id=WS, email="op@example.com", display_name="Op"
    )


# ---------------------------------------------------------------------------
# Telegram getMe
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_telegram_getme_401_is_rejected(monkeypatch):
    _FakeTelegramClient.response = _FakeResponse(401, {"ok": False, "description": "Unauthorized"})
    monkeypatch.setattr(verification.httpx, "AsyncClient", _FakeTelegramClient)

    with pytest.raises(CredentialVerificationError) as exc_info:
        await verify_telegram_token(BOT_TOKEN)
    assert exc_info.value.code == INVALID_TELEGRAM_TOKEN
    assert "BotFather" in exc_info.value.message
    assert BOT_TOKEN not in str(exc_info.value)


@pytest.mark.anyio
async def test_telegram_getme_ok_returns_the_bot_label(monkeypatch):
    _FakeTelegramClient.response = _FakeResponse(
        200,
        {"ok": True, "result": {"id": 1, "is_bot": True, "first_name": "CASE", "username": "CaseAlertsBot"}},
    )
    monkeypatch.setattr(verification.httpx, "AsyncClient", _FakeTelegramClient)

    verified = await verify_telegram_token(f"  {BOT_TOKEN}  ")
    assert verified.label == "@CaseAlertsBot"
    assert verified.secret == BOT_TOKEN


@pytest.mark.anyio
async def test_telegram_vault_rejects_an_invalid_token_without_writing(monkeypatch):
    async def _rejected(token: str) -> VerifiedCredential:
        raise CredentialVerificationError(
            INVALID_TELEGRAM_TOKEN, verification.INVALID_TELEGRAM_MESSAGE
        )

    monkeypatch.setattr("src.security.services.verify_telegram_token", _rejected)
    service, store, repository = _service()

    with pytest.raises(CredentialVerificationError):
        await service.connect(user=_user(), provider="telegram", secret=BOT_TOKEN)

    assert store.rows == {}
    assert list(await repository.list_events(WS)) == []


@pytest.mark.anyio
async def test_telegram_vault_encrypts_and_saves_after_a_valid_getme(monkeypatch):
    async def _verified(token: str) -> VerifiedCredential:
        return VerifiedCredential(label="@CaseAlertsBot", secret=token)

    monkeypatch.setattr("src.security.services.verify_telegram_token", _verified)
    service, store, repository = _service()

    result = await service.connect(user=_user(), provider="telegram", secret=BOT_TOKEN)
    assert result["connected"] is True
    assert result["label"] == "@CaseAlertsBot"

    row = store.rows["telegram"]
    assert row["cipher_text"] and row["iv"] and row["auth_tag"]
    assert row["scope_label"] == "@CaseAlertsBot"
    assert BOT_TOKEN not in json.dumps({k: str(v) for k, v in row.items()})

    # The envelope really decrypts for its owner only.
    vault = SecretVault("44" * 32)
    sealed = SealedSecret(
        cipher_text=row["cipher_text"], iv=row["iv"], auth_tag=row["auth_tag"]
    )
    assert vault.decrypt(sealed, operator_id="op-1", provider="telegram") == BOT_TOKEN

    events = await repository.list_events(WS)
    assert [event.action for event in events] == ["INTEGRATION_CONNECTED"]
    assert events[0].details["scope_label"] == "@CaseAlertsBot"
    assert BOT_TOKEN not in str(events[0].details)

    status = await service.status("op-1")
    assert status["telegram"]["connected"] is True
    assert status["telegram"]["label"] == "@CaseAlertsBot"
    assert status["gmail"] == {"connected": False, "label": None, "updatedAt": None}


# ---------------------------------------------------------------------------
# Gmail SMTP handshake
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_gmail_smtp_handshake_failure_is_rejected(monkeypatch):
    _FakeSMTP.fail_on_login = True
    monkeypatch.setattr(verification.aiosmtplib, "SMTP", _FakeSMTP)

    with pytest.raises(CredentialVerificationError) as exc_info:
        await verify_gmail_app_password("mirul@gmail.com", APP_PASSWORD)
    assert exc_info.value.code == INVALID_GMAIL_CREDENTIALS
    assert "App Password" in exc_info.value.message


@pytest.mark.anyio
async def test_gmail_smtp_handshake_success_masks_the_address(monkeypatch):
    _FakeSMTP.fail_on_login = False
    monkeypatch.setattr(verification.aiosmtplib, "SMTP", _FakeSMTP)

    verified = await verify_gmail_app_password("Mirul@Gmail.com", APP_PASSWORD)
    assert verified.label == "mi***@gmail.com"

    # The sealed plaintext carries both halves of the credential.
    assert json.loads(verified.secret) == {
        "email": "mirul@gmail.com",
        "app_password": "abcdefghijklmnop",
    }


@pytest.mark.anyio
async def test_gmail_vault_rejects_bad_credentials_without_writing(monkeypatch):
    async def _rejected(email: str, password: str) -> VerifiedCredential:
        raise CredentialVerificationError(INVALID_GMAIL_CREDENTIALS, "rejected")

    monkeypatch.setattr("src.security.services.verify_gmail_app_password", _rejected)
    service, store, repository = _service()

    with pytest.raises(CredentialVerificationError):
        await service.connect(
            user=_user(), provider="gmail", secret=APP_PASSWORD, email="mirul@gmail.com"
        )

    assert store.rows == {}
    assert list(await repository.list_events(WS)) == []


@pytest.mark.anyio
async def test_gmail_vault_encrypts_and_saves_after_a_valid_handshake(monkeypatch):
    async def _verified(email: str, password: str) -> VerifiedCredential:
        from src.security.verification import gmail_secret

        return VerifiedCredential(
            label="mi***@gmail.com", secret=gmail_secret(email, "".join(password.split()))
        )

    monkeypatch.setattr("src.security.services.verify_gmail_app_password", _verified)
    service, store, repository = _service()

    result = await service.connect(
        user=_user(), provider="gmail", secret=APP_PASSWORD, email="mirul@gmail.com"
    )
    assert result["connected"] is True
    assert result["label"] == "mi***@gmail.com"

    row = store.rows["gmail"]
    assert row["cipher_text"] and row["iv"] and row["auth_tag"]
    assert "abcdefghijklmnop" not in row["cipher_text"]
    assert "mirul@gmail.com" not in json.dumps(
        {k: str(v) for k, v in row.items() if k != "scope_label"}
    )

    events = await repository.list_events(WS)
    assert [event.action for event in events] == ["INTEGRATION_CONNECTED"]
    assert events[0].details["channel"] == "GMAIL"
    assert events[0].details["scope_label"] == "mi***@gmail.com"
    assert "abcdefghijklmnop" not in str(events[0].details)


# ---------------------------------------------------------------------------
# Failed OAuth: audit (pattern C) + dashboard redirect
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_failed_google_exchange_logs_auth_failed_without_the_email(monkeypatch):
    from src.security.google import GoogleAuthError

    class _FailingGoogle:
        async def exchange_code(self, code: str, *, expected_nonce: str | None = None):
            raise GoogleAuthError("GOOGLE_DOMAIN_NOT_ALLOWED")

    repository = InMemoryAuditRepository()
    settings = SecuritySettings(workspace_id=WS, jwt_secret="x" * 48)
    auth = AuthService(settings, store=None, google=_FailingGoogle(), audit=AuditService(repository))
    state_cookie = sign_oauth_state(settings, state="state-1", nonce="nonce-1")

    with pytest.raises(AuthFailure) as exc_info:
        await auth.complete_oauth(code="code-1", state_param="state-1", state_cookie=state_cookie)
    assert exc_info.value.reason_code == "GOOGLE_DOMAIN_NOT_ALLOWED"

    events = await repository.list_events(WS)
    assert [event.action for event in events] == ["AUTH_FAILED"]
    assert events[0].details["reason_code"] == "GOOGLE_DOMAIN_NOT_ALLOWED"
    assert "@" not in str(events[0].details)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "reason",
    ["INVITATION_REQUIRED", "ACCESS_REVOKED", "OAUTH_STATE_INVALID", "GOOGLE_DOMAIN_NOT_ALLOWED"],
)
async def test_callback_redirects_to_login_with_the_error_code(reason):
    class _RejectingAuth:
        async def complete_oauth(self, **kwargs):
            raise AuthFailure(reason)

    class _Context:
        settings = SecuritySettings(
            workspace_id=WS,
            jwt_secret="y" * 48,
            dashboard_url="http://localhost:5174",
        )
        auth = _RejectingAuth()

    app = FastAPI()
    app.include_router(security_router)
    app.state.security = _Context()

    import httpx

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/api/auth/google/callback?code=code-1&state=state-1", follow_redirects=False
        )

    assert response.status_code == 303
    assert response.headers["location"] == f"http://localhost:5174/login?error={reason}"
    assert "case_session" in response.headers.get("set-cookie", "") or response.headers.get(
        "set-cookie", ""
    ).count("case_") >= 1
