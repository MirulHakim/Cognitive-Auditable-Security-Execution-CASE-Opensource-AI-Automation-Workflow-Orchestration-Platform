"""CASE — Google OpenID Connect (authorization code + ID-token verification).

Identity only (`openid email profile`): invitations are sent by the CASE system
mailbox, so CASE never asks an admin to delegate Gmail sending.

The ID token is verified against Google's published JWKS, with the audience,
issuer and nonce all checked. A token that fails any check is rejected rather
than trusted for its claims.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
import jwt

from .config import SecuritySettings

logger = logging.getLogger(__name__)

AUTHORIZATION_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
JWKS_URI = "https://www.googleapis.com/oauth2/v3/certs"
SCOPES = ("openid", "email", "profile")
# Google can issue an ID token in the same second as the callback, and a local
# clock may be a little behind Google's. A bounded leeway prevents a fresh
# token's `iat`/`exp` from being rejected while still rejecting stale tokens.
ID_TOKEN_LEEWAY_SECONDS = 60


class GoogleNotConfigured(Exception):
    pass


class GoogleAuthError(Exception):
    """A stable, non-secret reason code for a failed Google exchange."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


@dataclass(frozen=True, slots=True)
class GoogleProfile:
    sub: str
    email: str
    email_verified: bool
    name: str
    hosted_domain: str | None


@dataclass(frozen=True, slots=True)
class GoogleTokens:
    access_token: str | None
    refresh_token: str | None
    expires_at: datetime | None
    scopes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GoogleExchange:
    profile: GoogleProfile
    tokens: GoogleTokens


class GoogleOAuth:
    def __init__(self, settings: SecuritySettings) -> None:
        self._settings = settings

    def _require_config(self) -> None:
        if not self._settings.google_configured:
            raise GoogleNotConfigured("Google sign-in is not configured")

    def authorization_url(self, *, state: str, nonce: str) -> str:
        self._require_config()
        params = {
            "client_id": self._settings.google_client_id,
            "redirect_uri": self._settings.google_redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "state": state,
            "nonce": nonce,
            "prompt": "select_account",
        }
        if self._settings.google_hosted_domain:
            params["hd"] = self._settings.google_hosted_domain
        return f"{AUTHORIZATION_ENDPOINT}?{urlencode(params)}"

    async def exchange_code(self, code: str, *, expected_nonce: str | None = None) -> GoogleExchange:
        self._require_config()
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.post(
                    TOKEN_ENDPOINT,
                    data={
                        "code": code,
                        "client_id": self._settings.google_client_id,
                        "client_secret": self._settings.google_client_secret,
                        "redirect_uri": self._settings.google_redirect_uri,
                        "grant_type": "authorization_code",
                    },
                    headers={"accept": "application/json"},
                )
                if response.status_code >= 400:
                    raise GoogleAuthError("GOOGLE_EXCHANGE_FAILED")
                payload = response.json()
                id_token = payload.get("id_token")
                if not isinstance(id_token, str) or not id_token:
                    raise GoogleAuthError("GOOGLE_NO_ID_TOKEN")

                jwks_response = await client.get(JWKS_URI, headers={"accept": "application/json"})
                jwks_response.raise_for_status()
        except GoogleAuthError:
            raise
        except Exception:
            # Never surface Google's body: it can contain token fragments.
            raise GoogleAuthError("GOOGLE_EXCHANGE_FAILED") from None

        try:
            header = jwt.get_unverified_header(id_token)
            key_set = jwt.PyJWKSet.from_dict(jwks_response.json())
            signing_key = next((key for key in key_set.keys if key.key_id == header.get("kid")), None)
            if signing_key is None:
                raise GoogleAuthError("GOOGLE_KEY_NOT_FOUND")
            claims = jwt.decode(
                id_token,
                signing_key.key,
                algorithms=["RS256"],
                audience=self._settings.google_client_id,
                issuer=["https://accounts.google.com", "accounts.google.com"],
                options={"require": ["sub", "email", "aud", "iss", "exp", "iat"]},
                leeway=ID_TOKEN_LEEWAY_SECONDS,
            )
        except GoogleAuthError:
            raise
        except Exception as exc:
            # Safe diagnostic only: never log the token, claims or exception text.
            logger.warning("google.id_token_rejected error=%s", type(exc).__name__)
            raise GoogleAuthError("GOOGLE_TOKEN_INVALID") from None

        if claims.get("email_verified") is not True:
            raise GoogleAuthError("GOOGLE_EMAIL_UNVERIFIED")
        if expected_nonce and claims.get("nonce") != expected_nonce:
            raise GoogleAuthError("GOOGLE_NONCE_MISMATCH")
        if self._settings.google_hosted_domain and claims.get("hd") != self._settings.google_hosted_domain:
            raise GoogleAuthError("GOOGLE_DOMAIN_NOT_ALLOWED")

        email = str(claims.get("email", "")).strip().lower()
        if not email or "@" not in email:
            raise GoogleAuthError("GOOGLE_EMAIL_MISSING")

        expires_at = None
        if isinstance(payload.get("expires_in"), (int, float)):
            expires_at = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(
                seconds=int(payload["expires_in"])
            )

        return GoogleExchange(
            profile=GoogleProfile(
                sub=str(claims["sub"]),
                email=email,
                email_verified=True,
                name=str(claims.get("name") or email.split("@", 1)[0]).strip() or "CASE member",
                hosted_domain=claims.get("hd"),
            ),
            tokens=GoogleTokens(
                access_token=payload.get("access_token"),
                refresh_token=payload.get("refresh_token"),
                expires_at=expires_at,
                scopes=tuple(str(payload.get("scope", "")).split()),
            ),
        )


__all__ = [
    "GoogleOAuth",
    "GoogleProfile",
    "GoogleTokens",
    "GoogleExchange",
    "GoogleAuthError",
    "GoogleNotConfigured",
]
