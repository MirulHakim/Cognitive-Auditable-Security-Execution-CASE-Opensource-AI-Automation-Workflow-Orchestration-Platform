"""CASE — Security HTTP API.

Routes are grouped by the dashboard contract:

* /api/auth/*        sign-in lifecycle, heartbeat, presence, personal vault
* /api/operators*    directory, profile card, admin member management
* /api/invitations*  admin invitations and the public magic-link accept
* /api/users/me*     editable profile and theme preference

Errors always use the shared envelope `{"error": {code, message, details}}`.
"""

from __future__ import annotations

from html import escape
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from ..audit.catalogue import AuditAction
from ..storage.database import Database
from .context import SecurityContext
from .deps import (
    SecurityError,
    get_current_user,
    get_database,
    get_security_context,
    require_admin,
    require_same_origin,
)
from .models import CurrentUser, Role, permissions_for
from .services import (
    AuthFailure,
    InvitationError,
    MailDeliveryError,
    best_effort_log,
    display_name_from_email,
    public_operator,
)
from .store import public_invitation
from .telegram_links import TelegramLinkError, TelegramLinkService
from .tutorials import TUTORIAL_SECTIONS, is_known_section, normalise_section
from .vault import VAULT_PROVIDERS, VaultError
from .verification import CredentialVerificationError

router = APIRouter(prefix="/api", tags=["security"], dependencies=[Depends(require_same_origin)])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _error(status_code: int, code: str, message: str, details: Any = None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "details": details or {}}},
    )


def _no_store(response: Response) -> None:
    response.headers["cache-control"] = "private, no-store"


def _set_cookies(response: Response, context: SecurityContext, tokens: Any) -> None:
    settings = context.settings
    response.set_cookie(
        settings.session_cookie,
        tokens.access_token,
        max_age=tokens.access_expires_in,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        settings.refresh_cookie,
        tokens.refresh_token,
        max_age=tokens.refresh_expires_in,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/api/auth",
    )


def _clear_cookies(response: Response, context: SecurityContext) -> None:
    settings = context.settings
    response.delete_cookie(settings.session_cookie, path="/")
    response.delete_cookie(settings.refresh_cookie, path="/api/auth")
    response.delete_cookie(settings.oauth_state_cookie, path="/api/auth/google")


def _me(operator: dict[str, Any], context: SecurityContext) -> dict[str, Any]:
    return {
        "operator": public_operator(operator),
        "permissions": list(permissions_for(Role.from_db(operator["role"]))),
    }


def _invitation_failure_page(title: str, body: str, dashboard_url: str) -> str:
    href = escape(dashboard_url)
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\" />"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\" />"
        f"<title>{escape(title)}</title></head>"
        "<body style=\"font-family:system-ui,sans-serif;background:#0b0d10;color:#e5e7eb;"
        "display:grid;place-items:center;min-height:100vh;margin:0\">"
        "<main style=\"max-width:440px;padding:32px;border:1px solid #262b33;border-radius:16px;"
        "background:#12151a\">"
        f"<h1 style=\"font-size:20px;margin:0 0 8px\">{escape(title)}</h1>"
        f"<p style=\"color:#9ca3af;line-height:1.6\">{escape(body)}</p>"
        f"<a href=\"{href}\" style=\"display:inline-block;margin-top:8px;background:#e5e7eb;"
        "color:#111;padding:10px 16px;border-radius:8px;text-decoration:none;"
        "font-weight:600\">Go to sign in</a></main></body></html>"
    )


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class InviteBody(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    email: str = Field(min_length=3, max_length=254)
    role: Literal["operator", "auditor"]


class RoleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["operator", "auditor"]


class VaultConnectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=1, max_length=4096)
    # Gmail needs the mailbox address as well as the app password; Telegram
    # ignores it. Validation happens in the live upstream check, not here.
    email: str | None = Field(default=None, max_length=254)


class ProfileBody(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    display_name: str | None = Field(default=None, alias="displayName", min_length=1, max_length=120)
    contact_number: str | None = Field(default=None, alias="contactNumber", max_length=40)


class ThemeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    theme: Literal["light", "dark", "system"]


class TutorialCompleteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    section: str = Field(min_length=1, max_length=64)


# ---------------------------------------------------------------------------
# Sign-in lifecycle
# ---------------------------------------------------------------------------


@router.get("/auth/config")
async def auth_config(context: SecurityContext = Depends(get_security_context)):
    """Public, non-secret sign-in options for the dashboard login screen."""
    response = JSONResponse({"googleConfigured": context.settings.google_configured})
    _no_store(response)
    return response


@router.get("/auth/google/start")
async def google_start(context: SecurityContext = Depends(get_security_context)):
    if not context.settings.google_configured:
        return _error(503, "GOOGLE_NOT_CONFIGURED", "Google sign-in is not configured")
    url, state_cookie = context.auth.begin_oauth()
    response = RedirectResponse(url, status_code=302)
    response.set_cookie(
        context.settings.oauth_state_cookie,
        state_cookie,
        max_age=600,
        httponly=True,
        secure=context.settings.cookie_secure,
        samesite="lax",
        path="/api/auth/google",
    )
    return response


@router.get("/auth/google/callback")
async def google_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    context: SecurityContext = Depends(get_security_context),
):
    wants_json = "application/json" in request.headers.get("accept", "")
    if error:
        response = (
            _error(401, "GOOGLE_SIGN_IN_CANCELLED", "Google sign-in was cancelled")
            if wants_json
            else RedirectResponse(
                f"{context.settings.dashboard_url}/login?error={quote('SIGN_IN_CANCELLED')}",
                status_code=303,
            )
        )
        _clear_cookies(response, context)
        return response
    if not code:
        return _error(400, "GOOGLE_CODE_MISSING", "Google did not return an authorization code")

    try:
        operator, tokens = await context.auth.complete_oauth(
            code=code,
            state_param=state,
            state_cookie=request.cookies.get(context.settings.oauth_state_cookie),
        )
    except AuthFailure as exc:
        if wants_json:
            response = _error(401, exc.reason_code, "Sign-in could not be completed")
        else:
            response = RedirectResponse(
                f"{context.settings.dashboard_url}/login?error={quote(exc.reason_code)}",
                status_code=303,
            )
        _clear_cookies(response, context)
        return response
    except InvitationError as exc:
        return _error(exc.status_code, exc.reason_code, "Sign-in is not available")

    if wants_json:
        response = JSONResponse(_me(operator, context))
    else:
        response = RedirectResponse(f"{context.settings.dashboard_url}/", status_code=303)
    _set_cookies(response, context, tokens)
    response.delete_cookie(context.settings.oauth_state_cookie, path="/api/auth/google")
    return response


@router.post("/auth/refresh")
async def refresh(
    request: Request,
    context: SecurityContext = Depends(get_security_context),
):
    try:
        operator, tokens = await context.auth.refresh(
            request.cookies.get(context.settings.refresh_cookie)
        )
    except AuthFailure as exc:
        response = _error(401, exc.reason_code, "Your session has expired")
        _clear_cookies(response, context)
        return response
    response = JSONResponse(_me(operator, context))
    _set_cookies(response, context, tokens)
    _no_store(response)
    return response


@router.post("/auth/logout", status_code=204)
async def logout(
    request: Request,
    context: SecurityContext = Depends(get_security_context),
):
    await context.auth.logout(request.cookies.get(context.settings.refresh_cookie))
    response = Response(status_code=204)
    _clear_cookies(response, context)
    return response


@router.get("/auth/me")
async def auth_me(
    user: CurrentUser = Depends(get_current_user),
    context: SecurityContext = Depends(get_security_context),
):
    operator = await context.store.get_operator(user.user_id)
    if operator is None:
        raise SecurityError(401, "OPERATOR_NOT_FOUND", "Your account no longer exists")
    response = JSONResponse(context.auth.me_payload(operator, str(context.settings.workspace_id)))
    _no_store(response)
    return response


# ---------------------------------------------------------------------------
# First-timer guided tutorials
# ---------------------------------------------------------------------------


@router.post("/auth/tutorials/complete")
async def complete_tutorial(
    body: TutorialCompleteBody,
    user: CurrentUser = Depends(get_current_user),
    context: SecurityContext = Depends(get_security_context),
):
    """Mark one section's walkthrough as seen for the signed-in account.

    Idempotent by design: the dashboard calls this the moment a member presses
    Skip or Done (and when a browser retries after a dropped response), so the
    store appends the key at most once. The section is always taken from the
    verified session, never from the body, so one account cannot write progress
    onto another.
    """
    section = normalise_section(body.section)
    if not is_known_section(section):
        raise SecurityError(
            400,
            "UNKNOWN_TUTORIAL_SECTION",
            "That walkthrough does not exist.",
            {"sections": sorted(TUTORIAL_SECTIONS)},
        )
    completed = await context.store.complete_tutorial(user.user_id, section)
    if completed is None:
        raise SecurityError(401, "OPERATOR_NOT_FOUND", "Your account no longer exists")
    response = JSONResponse({"completedTutorials": completed})
    _no_store(response)
    return response


# ---------------------------------------------------------------------------
# Presence
# ---------------------------------------------------------------------------


@router.post("/auth/heartbeat")
async def heartbeat(
    user: CurrentUser = Depends(get_current_user),
    context: SecurityContext = Depends(get_security_context),
):
    response = JSONResponse(await context.presence.heartbeat(user))
    _no_store(response)
    return response


@router.get("/auth/presence")
async def presence(
    _user: CurrentUser = Depends(get_current_user),
    context: SecurityContext = Depends(get_security_context),
):
    response = JSONResponse(await context.presence.snapshot())
    _no_store(response)
    return response


# ---------------------------------------------------------------------------
# Personal integration vault
# ---------------------------------------------------------------------------


def _read_provider(provider: str) -> str:
    if provider not in VAULT_PROVIDERS:
        raise SecurityError(
            400,
            "UNSUPPORTED_VAULT_PROVIDER",
            "Vault supports the telegram and gmail providers only.",
            {"providers": list(VAULT_PROVIDERS)},
        )
    return provider


@router.get("/auth/vault")
async def vault_status(
    user: CurrentUser = Depends(get_current_user),
    context: SecurityContext = Depends(get_security_context),
):
    response = JSONResponse(await context.vault.status(user.user_id))
    _no_store(response)
    return response


@router.post("/auth/vault/{provider}")
async def vault_connect(
    provider: str,
    body: VaultConnectBody,
    user: CurrentUser = Depends(get_current_user),
    context: SecurityContext = Depends(get_security_context),
    db: Database = Depends(get_database),
):
    provider = _read_provider(provider)
    secret = body.token.strip()
    if not secret:
        return _error(400, "INVALID_VAULT_SECRET", "Enter the credential to connect.")
    # Prove the credential upstream before the transaction opens: a slow
    # provider must not hold a pooled database connection, and nothing is
    # written unless the provider accepted it.
    try:
        verified = await context.vault.verify(
            provider=provider, secret=secret, email=body.email
        )
    except CredentialVerificationError as exc:
        return _error(400, exc.code, exc.message)
    try:
        # Pattern A: the audit row is appended in the same transaction as the
        # secret write, so neither can exist without the other.
        async with db.transaction() as tx:
            result = await context.vault.connect(
                user=user,
                provider=provider,
                secret=secret,
                credential=verified,
                session=tx,
            )
    except VaultError as exc:
        if str(exc) == "unsupported provider":
            raise SecurityError(400, "UNSUPPORTED_VAULT_PROVIDER", "Unsupported provider") from None
        return _error(503, "VAULT_NOT_CONFIGURED", "The integration vault is not configured")
    response = JSONResponse(result)
    _no_store(response)
    return response


@router.delete("/auth/vault/{provider}")
async def vault_disconnect(
    provider: str,
    user: CurrentUser = Depends(get_current_user),
    context: SecurityContext = Depends(get_security_context),
    db: Database = Depends(get_database),
):
    provider = _read_provider(provider)
    try:
        async with db.transaction() as tx:
            result = await context.vault.disconnect(user=user, provider=provider, session=tx)
    except VaultError:
        return _error(503, "VAULT_NOT_CONFIGURED", "The integration vault is not configured")
    response = JSONResponse(result)
    _no_store(response)
    return response


@router.post("/auth/telegram/link")
async def create_telegram_link(
    user: CurrentUser = Depends(get_current_user),
    context: SecurityContext = Depends(get_security_context),
):
    service = TelegramLinkService(context.vault, context.store)
    try:
        result = await service.create_deep_link(user)
    except TelegramLinkError as exc:
        return _error(exc.status_code, exc.code, exc.message)
    response = JSONResponse(result)
    _no_store(response)
    return response


@router.delete("/auth/telegram/link")
async def delete_telegram_link(
    user: CurrentUser = Depends(get_current_user),
    context: SecurityContext = Depends(get_security_context),
):
    service = TelegramLinkService(context.vault, context.store)
    result = await service.unlink(user)
    response = JSONResponse(result)
    _no_store(response)
    return response


# ---------------------------------------------------------------------------
# Directory, profile and member management
# ---------------------------------------------------------------------------


@router.get("/operators")
async def list_operators(
    user: CurrentUser = Depends(get_current_user),
    context: SecurityContext = Depends(get_security_context),
):
    operators = await context.store.list_operators()
    active: list[dict[str, Any]] = []
    for row in operators:
        entry = public_operator(row)
        entry["status"] = "revoked" if row.get("revoked_at") else "active"
        entry["isPending"] = False
        active.append(entry)

    pending: list[dict[str, Any]] = []
    if user.role is Role.ADMIN:
        for invitation in await context.invitations.directory_pending():
            public = public_invitation(invitation)
            pending.append(
                {
                    "id": f"invitation:{public['invitationId']}",
                    "displayName": display_name_from_email(public["email"]),
                    "email": public["email"],
                    "role": public["role"],
                    "revokedAt": None,
                    "status": "pending",
                    "isPending": True,
                    "invitationId": public["invitationId"],
                    "invitedBy": public["invitedBy"],
                    "invitedAt": public["createdAt"],
                    "expiresAt": public["expiresAt"],
                }
            )

    merged = pending + active
    response = JSONResponse(
        {
            "operators": merged,
            "count": len(merged),
            "pendingCount": len(pending),
        }
    )
    _no_store(response)
    return response


@router.get("/operators/me")
async def operators_me(
    user: CurrentUser = Depends(get_current_user),
    context: SecurityContext = Depends(get_security_context),
):
    operator = await context.store.get_operator(user.user_id)
    if operator is None:
        raise SecurityError(401, "OPERATOR_NOT_FOUND", "Your account no longer exists")
    response = JSONResponse(context.auth.me_payload(operator, str(context.settings.workspace_id)))
    _no_store(response)
    return response


@router.delete("/operators/{operator_id}")
async def revoke_member(
    operator_id: str,
    user: CurrentUser = Depends(require_admin),
    context: SecurityContext = Depends(get_security_context),
):
    if operator_id == user.user_id:
        return _error(409, "CANNOT_REVOKE_SELF", "You cannot remove your own access")
    target = await context.store.get_operator(operator_id)
    if target is None:
        return _error(404, "OPERATOR_NOT_FOUND", "That member does not exist")
    if target.get("revoked_at") is not None:
        return _error(409, "OPERATOR_ALREADY_REVOKED", "That member is already revoked")

    revoked = await context.store.revoke_operator(operator_id)
    if revoked is None:
        return _error(409, "OPERATOR_ALREADY_REVOKED", "That member is already revoked")
    await context.store.purge_credentials(operator_id)
    await best_effort_log(
        context.auth.audit,
        workspace_id=str(context.settings.workspace_id),
        action=AuditAction.OPERATOR_REVOKED,
        actor=str(user.user_id),
        role=user.audit_role,
        target=f"operator:{operator_id}",
        details={"target_role": Role.from_db(target["role"]).audit_value, "mode": "SOFT"},
        outcome="SUCCESS",
    )
    return {"operator": public_operator(revoked)}


@router.delete("/auth/operators/{operator_id}")
async def delete_member(
    operator_id: str,
    user: CurrentUser = Depends(require_admin),
    context: SecurityContext = Depends(get_security_context),
):
    if operator_id == user.user_id:
        return _error(409, "CANNOT_REVOKE_SELF", "You cannot delete your own account")
    result = await context.store.delete_operator(operator_id)
    if not result["deleted"]:
        return _error(404, "OPERATOR_NOT_FOUND", "That member does not exist")
    await best_effort_log(
        context.auth.audit,
        workspace_id=str(context.settings.workspace_id),
        action=AuditAction.OPERATOR_REVOKED,
        actor=str(user.user_id),
        role=user.audit_role,
        target=f"operator:{operator_id}",
        details={
            "mode": "HARD",
            "accounts_deleted": result["accounts"],
            "refresh_tokens_revoked": result["refreshTokens"],
            "invitations_unlinked": result["invitationsUnlinked"],
        },
        outcome="SUCCESS",
    )
    return {
        "revoked": True,
        "operatorId": operator_id,
        "deleted": {
            "accounts": result["accounts"],
            "refreshTokens": result["refreshTokens"],
            "invitationsUnlinked": result["invitationsUnlinked"],
        },
    }


@router.patch("/operators/{operator_id}/role")
async def set_member_role(
    operator_id: str,
    body: RoleBody,
    user: CurrentUser = Depends(require_admin),
    context: SecurityContext = Depends(get_security_context),
):
    if operator_id == user.user_id:
        return _error(409, "CANNOT_CHANGE_OWN_ROLE", "You cannot change your own role")
    target = await context.store.get_operator(operator_id)
    if target is None:
        return _error(404, "OPERATOR_NOT_FOUND", "That member does not exist")
    if target.get("revoked_at") is not None:
        return _error(409, "OPERATOR_REVOKED", "That member's access has been revoked")
    if Role.from_db(target["role"]) is Role.ADMIN:
        return _error(409, "CANNOT_CHANGE_ADMIN_ROLE", "An administrator's role cannot be changed")

    updated = await context.store.set_role(operator_id, body.role)
    if updated is None:
        return _error(404, "OPERATOR_NOT_FOUND", "That member does not exist")
    operator = {**updated, "revoked_at": updated.get("revoked_at")}
    await best_effort_log(
        context.auth.audit,
        workspace_id=str(context.settings.workspace_id),
        action=AuditAction.OPERATOR_ROLE_CHANGED,
        actor=str(user.user_id),
        role=user.audit_role,
        target=f"operator:{operator_id}",
        details={
            "previous_role": Role.from_db(target["role"]).audit_value,
            "new_role": body.role.upper(),
        },
        outcome="SUCCESS",
    )
    return {"operator": public_operator(operator)}


def _profile_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["operator_id"],
        "displayName": row["display_name"],
        "email": row["email"],
        "role": row["role"],
        "contactNumber": row.get("contact_number"),
        "themePreference": row.get("theme_preference"),
    }


@router.get("/users/me")
async def get_profile(
    user: CurrentUser = Depends(get_current_user),
    context: SecurityContext = Depends(get_security_context),
):
    row = await context.store.get_profile(user.user_id)
    if row is None:
        raise SecurityError(404, "PROFILE_NOT_FOUND", "Your profile could not be loaded")
    response = JSONResponse({"profile": _profile_payload(row)})
    _no_store(response)
    return response


@router.patch("/users/me")
async def update_profile(
    body: ProfileBody,
    user: CurrentUser = Depends(get_current_user),
    context: SecurityContext = Depends(get_security_context),
):
    display_name = body.display_name.strip() if body.display_name is not None else None
    contact_provided = bool(
        {"contactNumber", "contact_number"} & set(body.model_fields_set)
    )
    contact = (body.contact_number or "").strip() or None if contact_provided else None
    if display_name is not None and not display_name:
        return _error(422, "INVALID_DISPLAY_NAME", "Display name cannot be empty")
    row = await context.store.update_profile(
        user.user_id,
        display_name=display_name,
        contact_number=contact,
        contact_provided=contact_provided,
    )
    if row is None:
        raise SecurityError(404, "PROFILE_NOT_FOUND", "Your profile could not be loaded")
    changed = []
    if display_name is not None:
        changed.append("displayName")
    if contact_provided:
        changed.append("contactNumber")
    # Field names only, never the new display name or phone number.
    await best_effort_log(
        context.auth.audit,
        workspace_id=str(context.settings.workspace_id),
        action=AuditAction.OPERATOR_PROFILE_UPDATED,
        actor=str(user.user_id),
        role=user.audit_role,
        target=f"operator:{user.user_id}",
        details={"changed_fields": ",".join(changed)},
        outcome="SUCCESS",
    )
    profile = await context.store.get_profile(user.user_id)
    response = JSONResponse({"profile": _profile_payload(profile or row)})
    _no_store(response)
    return response


@router.patch("/users/me/preferences")
async def update_theme(
    body: ThemeBody,
    user: CurrentUser = Depends(get_current_user),
    context: SecurityContext = Depends(get_security_context),
):
    persisted = await context.store.set_theme_preference(user.user_id, body.theme)
    response = JSONResponse({"themePreference": body.theme, "persisted": persisted})
    _no_store(response)
    return response


# ---------------------------------------------------------------------------
# Invitations
# ---------------------------------------------------------------------------


@router.post("/invitations", status_code=201)
async def create_invitation(
    body: InviteBody,
    user: CurrentUser = Depends(require_admin),
    context: SecurityContext = Depends(get_security_context),
):
    try:
        result = await context.invitations.create(
            email=body.email, role=body.role, invited_by=user.user_id
        )
    except InvitationError as exc:
        return _error(exc.status_code, exc.reason_code, "The invitation could not be created")
    except MailDeliveryError as exc:
        return _error(
            502,
            "INVITATION_DELIVERY_FAILED",
            "The invitation could not be sent. Try again or check the mail settings.",
            {"channel": "EMAIL", "reason": exc.reason_code},
        )
    response = JSONResponse(result, status_code=201)
    _no_store(response)
    return response


@router.get("/invitations")
async def list_invitations(
    _user: CurrentUser = Depends(require_admin),
    context: SecurityContext = Depends(get_security_context),
):
    rows = await context.store.list_invitations()
    response = JSONResponse({"invitations": [public_invitation(row) for row in rows]})
    _no_store(response)
    return response


@router.delete("/invitations/{invitation_id}")
async def withdraw_invitation(
    invitation_id: str,
    user: CurrentUser = Depends(require_admin),
    context: SecurityContext = Depends(get_security_context),
):
    try:
        result = await context.invitations.withdraw(invitation_id, actor_id=user.user_id)
    except InvitationError as exc:
        return _error(exc.status_code, exc.reason_code, "The invitation could not be withdrawn")
    response = JSONResponse(result)
    _no_store(response)
    return response


@router.get("/invitations/accept")
async def accept_invitation(
    request: Request,
    token: str = "",
    context: SecurityContext = Depends(get_security_context),
):
    wants_json = "application/json" in request.headers.get("accept", "")
    try:
        result = await context.invitations.accept(token)
    except InvitationError as exc:
        if wants_json:
            return _error(exc.status_code, exc.reason_code, "This invitation cannot be used")
        return Response(
            _invitation_failure_page(
                "Invitation unavailable",
                "This invitation link is invalid, expired or already used. "
                "Ask an administrator for a new one.",
                context.settings.dashboard_url,
            ),
            status_code=exc.status_code,
            media_type="text/html",
        )
    if wants_json:
        return JSONResponse(result)
    return RedirectResponse(result["next"], status_code=303)


# ---------------------------------------------------------------------------
# Sign-in helpers for the dashboard
# ---------------------------------------------------------------------------


@router.get("/auth/session")
async def session_probe(user: CurrentUser = Depends(get_current_user)):
    return {"authenticated": True, "operatorId": user.user_id, "role": user.role.value}


__all__ = ["router"]
