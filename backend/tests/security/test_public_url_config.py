"""APP_BASE_URL drives OAuth callback, redirects and CORS for any deployment."""

from __future__ import annotations

import pytest

from src.security.config import SecuritySettings

_KEYS = (
    "APP_BASE_URL",
    "AUTH_PUBLIC_URL",
    "PUBLIC_URL",
    "DASHBOARD_URL",
    "GOOGLE_REDIRECT_URI",
    "AUTH_GOOGLE_REDIRECT_URI",
    "AUTH_REDIRECT_URI",
    "CORS_ORIGINS",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
)


def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize(
    "base",
    [
        "http://localhost:5174",
        "https://laptop.tailnet-example.ts.net",
        "https://case.example.com",
    ],
)
def test_app_base_url_derives_callback_redirects_and_cors(
    monkeypatch: pytest.MonkeyPatch, base: str
) -> None:
    _clean(monkeypatch)
    monkeypatch.setenv("APP_BASE_URL", f"{base}/")

    settings = SecuritySettings()

    assert settings.app_base_url == base
    assert settings.google_redirect_uri == f"{base}/api/auth/google/callback"
    assert settings.public_url == base
    assert settings.dashboard_url == base
    assert base in settings.cors_origins


def test_explicit_google_redirect_and_extra_cors_win(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean(monkeypatch)
    monkeypatch.setenv("APP_BASE_URL", "https://case.example.com")
    monkeypatch.setenv(
        "GOOGLE_REDIRECT_URI", "https://case.example.com/custom/callback"
    )
    monkeypatch.setenv("CORS_ORIGINS", "https://admin.example.com, https://case.example.com/")

    settings = SecuritySettings()

    assert settings.google_redirect_uri == "https://case.example.com/custom/callback"
    assert "https://admin.example.com" in settings.cors_origins
    assert settings.cors_origins.count("https://case.example.com") == 1


def test_google_is_optional_when_credentials_are_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean(monkeypatch)
    monkeypatch.setenv("APP_BASE_URL", "http://localhost:5174")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "")

    settings = SecuritySettings()

    assert settings.google_configured is False
    assert settings.google_redirect_uri == "http://localhost:5174/api/auth/google/callback"
