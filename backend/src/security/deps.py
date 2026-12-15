"""CASE — FastAPI dependencies for identity and authorisation.

The access token is read from the Authorization header (non-browser clients) or
the HttpOnly session cookie (dashboard). The JWT is verified first, then the
operator is loaded from PostgreSQL on every request so a demotion or a hard
revocation takes effect immediately, not when the token expires.
"""

from __future__ import annotations

import logging
import time
from typing import Callable
from urllib.parse import urlparse

from fastapi import Depends, Request

from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger, NullAuditLogger
from ..storage.database import Database
from .config import SecuritySettings, get_settings
from .models import CurrentUser, Role, has_permission
from .store import SecurityStore
from .tokens import TokenError, sha256_hex, verify_session

logger = logging.getLogger(__name__)

# One page load fires several protected calls, and React StrictMode runs each
# effect twice. With the same bad cookie they all fail for the same reason, so
# one AUTH_FAILED per credential per window is enough for the trail.
_AUTH_FAILED_DEDUPE_SECONDS = 10.0
_auth_failed_seen: dict[tuple[str, str, str], float] = {}


def _first_in_burst(reason_code: str, actor: str, token: str | None) -> bool:
    now = time.monotonic()
    if len(_auth_failed_seen) > 512:
        for key, seen_at in list(_auth_failed_seen.items()):
            if now - seen_at >= _AUTH_FAILED_DEDUPE_SECONDS:
                del _auth_failed_seen[key]
    # Only a digest of the token is kept, never the token itself.
    key = (reason_code, actor, sha256_hex(token) if token else "")
    last = _auth_failed_seen.get(key)
    if last is not None and now - last < _AUTH_FAILED_DEDUPE_SECONDS:
        return False
    _auth_failed_seen[key] = now
    return True


class SecurityError(Exception):
    """HTTP-shaped failure rendered by the security exception handler."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


def get_database(request: Request) -> Database:
    database = getattr(request.app.state, "database", None)
    if database is None:
        raise SecurityError(503, "DATABASE_UNAVAILABLE", "Database is not ready")
    return database


def get_security_store(request: Request) -> SecurityStore:
    store = getattr(request.app.state, "security_store", None)
    if store is None:
        raise SecurityError(503, "SECURITY_UNAVAILABLE", "Security module is not ready")
    return store


def get_audit(request: Request) -> AuditLogger:
    return getattr(request.app.state, "audit_service", None) or NullAuditLogger()


def get_security_context(request: Request):
    context = getattr(request.app.state, "security", None)
    if context is None:
        raise SecurityError(503, "SECURITY_UNAVAILABLE", "Security module is not ready")
    return context


def settings_dep() -> SecuritySettings:
    return get_settings()


def _token_from(request: Request, settings: SecuritySettings) -> str | None:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        value = header[7:].strip()
        if value:
            return value
    return request.cookies.get(settings.session_cookie)


async def _audit_auth_failed(
    request: Request,
    settings: SecuritySettings,
    reason_code: str,
    *,
    actor: str = "anonymous",
    token: str | None = None,
) -> None:
    # A signed-out browser is not a failed sign-in: without this, every
    # protected call from the login screen writes its own AUTH_FAILED row.
    if reason_code == "SESSION_MISSING" or not _first_in_burst(reason_code, actor, token):
        return
    audit = get_audit(request)
    try:
        await audit.log_event(
            workspace_id=str(settings.workspace_id),
            actor=actor,
            role="SYSTEM",
            action=AuditAction.AUTH_FAILED.value,
            target="auth:session",
            source="WEB_APP",
            outcome="FAILURE",
            details={"provider": "session", "reason_code": reason_code},
            execution_id=None,
        )
    except Exception:
        logger.warning("security audit write failed action=AUTH_FAILED")


async def get_current_user(
    request: Request,
    settings: SecuritySettings = Depends(settings_dep),
    store: SecurityStore = Depends(get_security_store),
) -> CurrentUser:
    token = _token_from(request, settings)
    try:
        claims = verify_session(settings, token)
    except TokenError as exc:
        await _audit_auth_failed(request, settings, exc.reason_code, token=token)
        raise SecurityError(401, exc.reason_code, "Your session is not valid") from None

    if claims["workspace_id"] != str(settings.workspace_id):
        await _audit_auth_failed(
            request, settings, "WORKSPACE_MISMATCH", actor=claims["sub"], token=token
        )
        raise SecurityError(401, "WORKSPACE_MISMATCH", "Your session is not valid for this workspace")

    operator = await store.get_operator(claims["sub"])
    if operator is None:
        await _audit_auth_failed(
            request, settings, "OPERATOR_NOT_FOUND", actor=claims["sub"], token=token
        )
        raise SecurityError(401, "OPERATOR_NOT_FOUND", "Your account no longer exists")
    if operator.get("revoked_at") is not None:
        await _audit_auth_failed(
            request, settings, "ACCESS_REVOKED", actor=claims["sub"], token=token
        )
        raise SecurityError(403, "ACCESS_REVOKED", "Your access has been revoked")

    try:
        role = Role.from_db(operator["role"])
    except ValueError:
        await _audit_auth_failed(
            request, settings, "ROLE_INVALID", actor=claims["sub"], token=token
        )
        raise SecurityError(403, "ROLE_INVALID", "Your account has an invalid role") from None

    # Heartbeat on activity; the store throttles the write to once per 30s.
    try:
        await store.touch_presence(operator["operator_id"])
    except Exception:
        logger.debug("presence update failed", exc_info=False)

    return CurrentUser(
        user_id=str(operator["operator_id"]),
        role=role,
        workspace_id=settings.workspace_id,
        email=str(operator["email"]),
        display_name=str(operator["display_name"]),
        revoked_at=operator.get("revoked_at"),
    )


async def _forbidden(request: Request, settings: SecuritySettings, user: CurrentUser, permission: str) -> None:
    audit = get_audit(request)
    try:
        await audit.log_event(
            workspace_id=str(settings.workspace_id),
            actor=user.user_id,
            role=user.audit_role,
            action=AuditAction.ACCESS_FORBIDDEN.value,
            target=f"permission:{permission}",
            source="WEB_APP",
            outcome="FAILURE",
            details={"permission": permission},
            execution_id=None,
        )
    except Exception:
        logger.warning("security audit write failed action=ACCESS_FORBIDDEN")


def require_permission(permission: str) -> Callable:
    async def dependency(
        request: Request,
        user: CurrentUser = Depends(get_current_user),
        settings: SecuritySettings = Depends(settings_dep),
    ) -> CurrentUser:
        if not has_permission(user.role, permission):
            await _forbidden(request, settings, user, permission)
            raise SecurityError(
                403,
                "ACCESS_FORBIDDEN",
                "You do not have permission to perform this action",
                {"permission": permission},
            )
        return user

    dependency.__name__ = f"require_{permission.replace(':', '_')}"
    return dependency


require_admin = require_permission("users:manage")
read_templates = require_permission("template:read")
read_workflow = require_permission("workflow:read")


def allowed_origins(settings: SecuritySettings) -> set[str]:
    origins = set(settings.cors_origins)
    origins.add(settings.dashboard_url.rstrip("/"))
    origins.add(settings.public_url.rstrip("/"))
    return {origin for origin in origins if origin}


async def require_same_origin(
    request: Request, settings: SecuritySettings = Depends(settings_dep)
) -> None:
    """CSRF defence for cookie-authenticated mutations.

    SameSite=Lax already blocks cross-site POSTs; this also rejects a forged
    Origin from a browser. Non-browser clients (no Origin/Referer) pass, which
    keeps API tests and server-to-server calls working.
    """
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    origin = request.headers.get("origin")
    if not origin:
        referer = request.headers.get("referer")
        if referer:
            parsed = urlparse(referer)
            origin = f"{parsed.scheme}://{parsed.netloc}"
    if not origin:
        return
    origin = origin.rstrip("/")
    # Same origin: the browser's Origin names the host the request was sent to,
    # whatever port the dashboard runs on. A proxy that rewrites Host is covered
    # by the allowlist below (`public_url` and `dashboard_url` are always in it).
    host = request.headers.get("host")
    if host and origin == f"{request.url.scheme}://{host}":
        return
    if origin not in allowed_origins(settings):
        raise SecurityError(403, "ORIGIN_NOT_ALLOWED", "Request origin is not allowed")


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


__all__ = [
    "SecurityError",
    "get_database",
    "get_security_store",
    "get_audit",
    "get_current_user",
    "require_permission",
    "require_admin",
    "require_same_origin",
    "allowed_origins",
    "client_ip",
]
