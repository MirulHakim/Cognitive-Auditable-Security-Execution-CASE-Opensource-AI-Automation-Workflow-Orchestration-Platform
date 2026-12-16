"""Google ID-token verification tests.

These tests use a locally generated RSA key and a fake HTTP transport so they
never contact Google and never contain real credentials or tokens.
"""

from __future__ import annotations

import json
import time
from uuid import UUID

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from src.security import google as google_module
from src.security.config import SecuritySettings
from src.security.google import GoogleAuthError, GoogleOAuth

WS = UUID("6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b")
CLIENT_ID = "test-client-id.apps.googleusercontent.com"


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeAsyncClient:
    def __init__(self, *, id_token: str, jwks: dict) -> None:
        self._id_token = id_token
        self._jwks = jwks

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, *, data=None, headers=None):
        return _FakeResponse({"id_token": self._id_token, "access_token": "fake"})

    async def get(self, url, *, headers=None):
        return _FakeResponse(self._jwks)


def _settings() -> SecuritySettings:
    return SecuritySettings(
        workspace_id=WS,
        google_client_id=CLIENT_ID,
        google_client_secret="test-only-secret",
        google_redirect_uri="http://localhost:5174/api/auth/google/callback",
    )


def _key_material() -> tuple[object, dict]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": "test-kid", "use": "sig", "alg": "RS256"})
    return private_key, {"keys": [jwk]}


def _token(private_key: object, *, iat: int, exp: int, nonce: str = "nonce-1") -> str:
    claims = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "sub": "google-sub-1",
        "email": "member@example.com",
        "email_verified": True,
        "name": "Test Member",
        "nonce": nonce,
        "iat": iat,
        "exp": exp,
    }
    return jwt.encode(
        claims, private_key, algorithm="RS256", headers={"kid": "test-kid"}
    )


def _install_transport(monkeypatch, *, id_token: str, jwks: dict) -> None:
    def _factory(*args, **kwargs):
        return _FakeAsyncClient(id_token=id_token, jwks=jwks)

    monkeypatch.setattr(google_module.httpx, "AsyncClient", _factory)


@pytest.mark.anyio
async def test_exchange_accepts_small_future_iat_clock_skew(monkeypatch):
    private_key, jwks = _key_material()
    now = int(time.time())
    # The measured host clock was behind Google by about 1-2 seconds.
    id_token = _token(private_key, iat=now + 4, exp=now + 3600)
    _install_transport(monkeypatch, id_token=id_token, jwks=jwks)

    exchange = await GoogleOAuth(_settings()).exchange_code(
        "fake-code", expected_nonce="nonce-1"
    )

    assert exchange.profile.sub == "google-sub-1"
    assert exchange.profile.email == "member@example.com"
    assert exchange.profile.email_verified is True


@pytest.mark.anyio
async def test_exchange_still_rejects_token_expired_beyond_leeway(monkeypatch):
    private_key, jwks = _key_material()
    now = int(time.time())
    id_token = _token(private_key, iat=now - 7200, exp=now - 120)
    _install_transport(monkeypatch, id_token=id_token, jwks=jwks)

    with pytest.raises(GoogleAuthError) as failure:
        await GoogleOAuth(_settings()).exchange_code("fake-code", expected_nonce="nonce-1")

    assert failure.value.reason_code == "GOOGLE_TOKEN_INVALID"


@pytest.mark.anyio
async def test_exchange_still_rejects_wrong_nonce(monkeypatch):
    private_key, jwks = _key_material()
    now = int(time.time())
    id_token = _token(
        private_key,
        iat=now,
        exp=now + 3600,
        nonce="other-nonce",
    )
    _install_transport(monkeypatch, id_token=id_token, jwks=jwks)

    with pytest.raises(GoogleAuthError) as failure:
        await GoogleOAuth(_settings()).exchange_code("fake-code", expected_nonce="nonce-1")

    assert failure.value.reason_code == "GOOGLE_NONCE_MISMATCH"
