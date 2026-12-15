from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest

from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.security.config import SecuritySettings, get_settings
from src.security.models import CurrentUser, Role
from src.security.services import VaultService
from src.security.verification import VerifiedCredential
from src.security.tokens import (
    TokenError,
    sign_oauth_state,
    sign_session,
    verify_oauth_state,
    verify_session,
)
from src.security.vault import SecretVault, SealedSecret, VaultError, decode_master_key

WS = UUID("6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b")


def test_session_round_trip_and_workspace_claim():
    settings = get_settings()
    token = sign_session(
        settings, user_id="u-1", email="u@example.com", role="operator", workspace_id=str(WS)
    )
    claims = verify_session(settings, token)
    assert claims["sub"] == "u-1"
    assert claims["role"] == "operator"
    assert claims["workspace_id"] == str(WS)


def test_expired_or_tampered_session_is_rejected():
    settings = SecuritySettings(workspace_id=WS, jwt_secret="x" * 48)
    token = sign_session(
        settings, user_id="u-1", email="u@example.com", role="operator", workspace_id=str(WS)
    )
    with pytest.raises(TokenError):
        verify_session(settings, token + "x")
    with pytest.raises(TokenError):
        verify_session(settings, None)


def test_oauth_state_is_signed_with_its_own_audience():
    settings = SecuritySettings(workspace_id=WS, jwt_secret="y" * 48)
    cookie = sign_oauth_state(settings, state="state-1", nonce="nonce-1")
    state, nonce = verify_oauth_state(settings, cookie)
    assert (state, nonce) == ("state-1", "nonce-1")

    session = sign_session(
        settings, user_id="u-1", email="u@example.com", role="operator", workspace_id=str(WS)
    )
    with pytest.raises(TokenError):
        verify_oauth_state(settings, session)


def test_aes_gcm_round_trip_and_owner_binding():
    vault = SecretVault("11" * 32)
    sealed = vault.encrypt("telegram-secret", operator_id="op-1", provider="telegram")
    assert sealed.cipher_text != "telegram-secret"
    assert vault.decrypt(sealed, operator_id="op-1", provider="telegram") == "telegram-secret"

    with pytest.raises(VaultError):
        vault.decrypt(sealed, operator_id="op-2", provider="telegram")
    with pytest.raises(VaultError):
        vault.decrypt(sealed, operator_id="op-1", provider="gmail")


def test_tampered_ciphertext_fails_authentication():
    vault = SecretVault("22" * 32)
    sealed = vault.encrypt("secret", operator_id="op-1", provider="gmail")
    tampered = SealedSecret(
        cipher_text=("A" if sealed.cipher_text[0] != "A" else "B") + sealed.cipher_text[1:],
        iv=sealed.iv,
        auth_tag=sealed.auth_tag,
    )
    with pytest.raises(VaultError):
        vault.decrypt(tampered, operator_id="op-1", provider="gmail")


def test_master_key_accepts_hex_and_rejects_wrong_length():
    assert len(decode_master_key("ab" * 32)) == 32
    with pytest.raises(VaultError):
        decode_master_key("too-short")


class _FakeVaultStore:
    """In-memory stand-in for the auth_vault_secrets table."""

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


@pytest.mark.anyio
async def test_vault_connect_uses_pattern_a_and_never_audits_the_secret(monkeypatch):
    async def _verified(token: str) -> VerifiedCredential:
        return VerifiedCredential(label="@case_test_bot", secret=token)

    monkeypatch.setattr("src.security.services.verify_telegram_token", _verified)

    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    settings = SecuritySettings(workspace_id=WS, vault_master_key="33" * 32)
    store = _FakeVaultStore()
    service = VaultService(settings, store, audit)
    user = CurrentUser(user_id="op-1", role=Role.ADMIN, workspace_id=WS, email="op@example.com", display_name="Op")

    result = await service.connect(user=user, provider="telegram", secret="123456:abcdef")
    assert result["connected"] is True
    assert result["label"] == "@case_test_bot"
    events = await repository.list_events(WS)
    assert [event.action for event in events] == ["INTEGRATION_CONNECTED"]
    event = events[0]
    assert event.actor_role.value == "ADMIN"
    assert event.details["channel"] == "TELEGRAM"
    assert event.details["scope_label"] == "@case_test_bot"
    assert "123456:abcdef" not in str(event.details)
    assert "cipher" not in str(event.details).lower()

    # The internal JIT path decrypts only for the owner, in memory.
    assert await service.decrypt_secret("op-1", "telegram") == "123456:abcdef"
    assert await service.decrypt_secret("op-2", "telegram") is None

    removed = await service.disconnect(user=user, provider="telegram")
    assert removed["deleted"] is True
    events = await repository.list_events(WS)
    assert [event.action for event in events] == [
        "INTEGRATION_CONNECTED",
        "INTEGRATION_DISCONNECTED",
    ]
