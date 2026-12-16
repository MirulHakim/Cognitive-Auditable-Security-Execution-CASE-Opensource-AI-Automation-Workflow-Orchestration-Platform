"""CASE — Security configuration.

One place for authentication, invitation, presence and vault settings. Values
come from the environment (backend/.env in development). No secret is ever
logged; the JWT secret and vault key are read here and used in memory only.
"""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from uuid import UUID

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parents[2]
load_dotenv(BACKEND_DIR / ".env")


def _str(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _int(name: str, default: int, *, minimum: int = 1, maximum: int = 10**9) -> int:
    try:
        value = int(_str(name, str(default)))
    except ValueError:
        return default
    return value if minimum <= value <= maximum else default


def _bool(name: str, default: bool = False) -> bool:
    raw = _str(name, "true" if default else "false").lower()
    return raw in {"1", "true", "yes", "on"}


def _csv(name: str, default: str = "") -> tuple[str, ...]:
    return tuple(part.strip() for part in _str(name, default).split(",") if part.strip())


def _first(*names: str, default: str = "") -> str:
    """Accept current and legacy key names without duplicating a value."""
    for name in names:
        value = _str(name)
        if value:
            return value
    return default


def _uuid(name: str, default: str) -> UUID:
    try:
        return UUID(_str(name, default))
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a UUID") from exc


_DEFAULT_APP_BASE_URL = "http://localhost:5174"


def _app_base_url() -> str:
    """One public origin for the dashboard and API (no trailing slash).

    APP_BASE_URL is the primary setting. AUTH_PUBLIC_URL / PUBLIC_URL and
    DASHBOARD_URL remain accepted so existing installs keep working.
    """
    return _first(
        "APP_BASE_URL",
        "AUTH_PUBLIC_URL",
        "PUBLIC_URL",
        "DASHBOARD_URL",
        default=_DEFAULT_APP_BASE_URL,
    ).rstrip("/")


def _cors_origins() -> tuple[str, ...]:
    """APP_BASE_URL plus any comma-separated extra browser origins."""
    base = _app_base_url()
    extra = _csv(
        "CORS_ORIGINS",
        "http://localhost:5174,http://127.0.0.1:5174,http://localhost:4174,http://127.0.0.1:4174",
    )
    origins: list[str] = []
    for origin in (base, *extra):
        cleaned = origin.rstrip("/")
        if cleaned and cleaned not in origins:
            origins.append(cleaned)
    return tuple(origins)


@dataclass(frozen=True)
class SecuritySettings:
    environment: str = field(default_factory=lambda: _str("APP_ENV", "development").lower())
    database_url: str = field(
        default_factory=lambda: _str(
            "DATABASE_URL", "postgresql://case_app:case_app_dev@127.0.0.1:5433/case_workflow_db"
        )
    )
    workspace_id: UUID = field(
        default_factory=lambda: _uuid("CASE_WORKSPACE_ID", "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b")
    )

    jwt_secret: str = field(default_factory=lambda: _str("AUTH_JWT_SECRET") or _str("CASE_JWT_SECRET"))
    jwt_issuer: str = field(default_factory=lambda: _str("AUTH_JWT_ISSUER", "case"))
    jwt_audience: str = field(default_factory=lambda: _str("AUTH_JWT_AUDIENCE", "case-dashboard"))
    access_ttl_seconds: int = field(default_factory=lambda: _int("AUTH_ACCESS_TTL_SECONDS", 900))
    refresh_ttl_seconds: int = field(
        default_factory=lambda: _int("AUTH_REFRESH_TTL_SECONDS", 14 * 24 * 3600)
    )

    session_cookie: str = field(default_factory=lambda: _str("AUTH_SESSION_COOKIE", "case_session"))
    refresh_cookie: str = field(default_factory=lambda: _str("AUTH_REFRESH_COOKIE", "case_refresh"))
    oauth_state_cookie: str = field(
        default_factory=lambda: _str("AUTH_OAUTH_STATE_COOKIE", "case_oauth_state")
    )
    cookie_secure: bool = field(default_factory=lambda: _bool("AUTH_COOKIE_SECURE", False))

    google_client_id: str = field(default_factory=lambda: _str("GOOGLE_CLIENT_ID"))
    google_client_secret: str = field(default_factory=lambda: _str("GOOGLE_CLIENT_SECRET"))
    google_redirect_uri: str = field(
        default_factory=lambda: _first(
            "GOOGLE_REDIRECT_URI",
            "AUTH_GOOGLE_REDIRECT_URI",
            "AUTH_REDIRECT_URI",
            default=f"{_app_base_url()}/api/auth/google/callback",
        )
    )
    google_hosted_domain: str = field(default_factory=lambda: _str("GOOGLE_HOSTED_DOMAIN"))

    app_base_url: str = field(default_factory=_app_base_url)
    public_url: str = field(
        default_factory=lambda: _first(
            "AUTH_PUBLIC_URL", "PUBLIC_URL", default=_app_base_url()
        ).rstrip("/")
    )
    dashboard_url: str = field(
        default_factory=lambda: _str("DASHBOARD_URL", _app_base_url()).rstrip("/")
    )

    invitation_ttl_minutes: int = field(default_factory=lambda: _int("AUTH_INVITATION_TTL_MINUTES", 120))
    dev_log_magic_links: bool = field(default_factory=lambda: _bool("AUTH_DEV_LOG_MAGIC_LINKS", False))
    invitation_app_name: str = field(default_factory=lambda: _str("AUTH_APP_NAME", "CASE"))
    # Optional pre-login allow-list for the root admin. Empty means "the first
    # person who completes Google sign-in on an admin-less database".
    initial_admin_email: str = field(
        default_factory=lambda: _str("INITIAL_ADMIN_EMAIL").strip().lower()
    )

    smtp_host: str = field(default_factory=lambda: _str("SMTP_HOST"))
    smtp_port: int = field(default_factory=lambda: _int("SMTP_PORT", 587))
    smtp_user: str = field(default_factory=lambda: _str("SMTP_USER"))
    smtp_password: str = field(default_factory=lambda: _str("SMTP_PASS"))
    smtp_secure: bool = field(default_factory=lambda: _bool("SMTP_SECURE", False))
    smtp_debug: bool = field(default_factory=lambda: _bool("SMTP_DEBUG", False))
    smtp_from: str = field(default_factory=lambda: _str("AUTH_EMAIL_FROM") or _str("SMTP_USER"))
    smtp_reply_to: str = field(default_factory=lambda: _str("AUTH_EMAIL_REPLY_TO"))

    vault_master_key: str = field(default_factory=lambda: _str("VAULT_MASTER_KEY"))
    cors_origins: tuple[str, ...] = field(default_factory=_cors_origins)

    @property
    def is_production(self) -> bool:
        return self.environment in {"production", "prod"}

    @property
    def google_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret and self.google_redirect_uri)

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_from)

    def resolved_jwt_secret(self) -> str:
        """Fail closed in production; otherwise one ephemeral secret per process.

        Generating a fresh secret per call would sign a token with one key and
        verify it with another, so no development session could survive its own
        first request.
        """
        global _EPHEMERAL_JWT_SECRET
        if self.jwt_secret:
            return self.jwt_secret
        if self.is_production:
            raise RuntimeError("AUTH_JWT_SECRET is required in production")
        if _EPHEMERAL_JWT_SECRET is None:
            logger.warning(
                "AUTH_JWT_SECRET is not set: using an ephemeral development secret; "
                "all sessions end when the process restarts"
            )
            _EPHEMERAL_JWT_SECRET = secrets.token_urlsafe(48)
        return _EPHEMERAL_JWT_SECRET


_EPHEMERAL_JWT_SECRET: str | None = None


@lru_cache(maxsize=1)
def get_settings() -> SecuritySettings:
    return SecuritySettings()


__all__ = ["BACKEND_DIR", "SecuritySettings", "get_settings"]
