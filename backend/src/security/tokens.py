"""CASE — Session, OAuth-state and opaque-token primitives.

The browser never receives a token in JavaScript: the access and refresh JWTs
are transported in HttpOnly cookies. The refresh token is opaque, single-use and
rotated; only its SHA-256 digest is stored.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import jwt

from .config import SecuritySettings


class TokenError(Exception):
    """A session/state token is missing, malformed, expired or has wrong claims."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


def _now() -> datetime:
    return datetime.now(timezone.utc)


def new_opaque_token() -> str:
    return secrets.token_urlsafe(32)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def hash_email(email: str) -> str:
    """Privacy-preserving identifier for audit details (never the address)."""
    return sha256_hex(normalize_email(email))


def constant_time_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def sign_session(
    settings: SecuritySettings,
    *,
    user_id: str,
    email: str,
    role: str,
    workspace_id: str,
) -> str:
    now = _now()
    payload = {
        "sub": user_id,
        "email": email,
        "role": role,
        "workspace_id": workspace_id,
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=settings.access_ttl_seconds)).timestamp()),
        "jti": secrets.token_hex(16),
    }
    return jwt.encode(payload, settings.resolved_jwt_secret(), algorithm="HS256")


def verify_session(settings: SecuritySettings, token: str | None) -> dict[str, Any]:
    if not token:
        raise TokenError("SESSION_MISSING")
    try:
        payload = jwt.decode(
            token,
            settings.resolved_jwt_secret(),
            algorithms=["HS256"],
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            options={"require": ["sub", "exp", "iat", "iss", "aud"]},
        )
    except jwt.ExpiredSignatureError:
        raise TokenError("SESSION_EXPIRED") from None
    except jwt.InvalidTokenError:
        raise TokenError("SESSION_INVALID") from None

    if not isinstance(payload.get("sub"), str) or not payload["sub"]:
        raise TokenError("SESSION_INVALID")
    if payload.get("role") not in {"admin", "operator", "auditor"}:
        raise TokenError("SESSION_INVALID")
    if not isinstance(payload.get("workspace_id"), str):
        raise TokenError("SESSION_INVALID")
    return payload


def sign_oauth_state(settings: SecuritySettings, *, state: str, nonce: str) -> str:
    now = _now()
    payload = {
        "state": state,
        "nonce": nonce,
        "typ": "oauth",
        "iss": settings.jwt_issuer,
        "aud": f"{settings.jwt_audience}:oauth",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=10)).timestamp()),
    }
    return jwt.encode(payload, settings.resolved_jwt_secret(), algorithm="HS256")


def verify_oauth_state(settings: SecuritySettings, token: str | None) -> tuple[str, str]:
    if not token:
        raise TokenError("OAUTH_STATE_MISSING")
    try:
        payload = jwt.decode(
            token,
            settings.resolved_jwt_secret(),
            algorithms=["HS256"],
            issuer=settings.jwt_issuer,
            audience=f"{settings.jwt_audience}:oauth",
            options={"require": ["exp", "iat", "iss", "aud"]},
        )
    except jwt.ExpiredSignatureError:
        raise TokenError("OAUTH_STATE_EXPIRED") from None
    except jwt.InvalidTokenError:
        raise TokenError("OAUTH_STATE_INVALID") from None
    if payload.get("typ") != "oauth":
        raise TokenError("OAUTH_STATE_INVALID")
    state, nonce = payload.get("state"), payload.get("nonce")
    if not isinstance(state, str) or not isinstance(nonce, str):
        raise TokenError("OAUTH_STATE_INVALID")
    return state, nonce


__all__ = [
    "TokenError",
    "new_opaque_token",
    "sha256_hex",
    "normalize_email",
    "hash_email",
    "constant_time_equal",
    "sign_session",
    "verify_session",
    "sign_oauth_state",
    "verify_oauth_state",
]
