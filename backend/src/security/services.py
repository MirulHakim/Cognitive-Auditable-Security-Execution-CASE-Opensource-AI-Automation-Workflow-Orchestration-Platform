"""CASE — Security services: sign-in, invitations, presence, profile, vault.

Audit contract in this module:

* Emitted (mapped in catalogue.py): INTEGRATION_CONNECTED,
  INTEGRATION_DISCONNECTED (pattern A, same transaction), AUTH_FAILED and
  ACCESS_FORBIDDEN (pattern C, best effort).
* Sign-in and operator lifecycle (ROOT_ADMIN_INITIALIZED, AUTHENTICATION_*,
  OPERATOR_INVITED, OPERATOR_INVITATION_WITHDRAWN, INVITATION_ACCEPTED, and in
  routes.py OPERATOR_REVOKED / OPERATOR_ROLE_CHANGED / OPERATOR_PROFILE_UPDATED)
  are pattern C. Emails appear only as `email_hash`.
* `_pending_mapping` stays as the structured fallback for any future action
  that has no catalogue entry yet.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from html import escape
from typing import Any, Literal

import aiosmtplib
from psycopg import AsyncConnection

from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger, NullAuditLogger
from .config import SecuritySettings
from .google import GoogleAuthError, GoogleNotConfigured, GoogleOAuth
from .models import CurrentUser, Role, permissions_for
from .store import (
    SecurityStore,
    display_name_from_email,
    invitation_status,
    public_invitation,
    public_operator,
)
from .tokens import (
    TokenError,
    hash_email,
    new_opaque_token,
    normalize_email,
    sha256_hex,
    sign_oauth_state,
    sign_session,
    verify_oauth_state,
)
from .vault import VAULT_PROVIDERS, SealedSecret, SecretVault, VaultError
from .verification import (
    GMAIL_UNREACHABLE,
    TELEGRAM_UNREACHABLE,
    CredentialVerificationError,
    VerifiedCredential,
    parse_gmail_secret,
    verify_gmail_app_password,
    verify_telegram_token,
)
from .workspace import get_runtime

logger = logging.getLogger(__name__)

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
INTEGRATION_LABELS = {"telegram": "Telegram bot token", "gmail": "Gmail app password"}
INTEGRATION_CHANNELS = {"telegram": "TELEGRAM", "gmail": "GMAIL"}
# How long a proven or rejected credential stays proven. A revoked password is
# caught within this window; a reconnect changes the row's updated_at and is
# checked at once. An unreachable provider is retried sooner: an outage is not
# a reason to send the person to the Integrations page.
CONNECTION_CHECK_TTL_SECONDS = 60
CONNECTION_CHECK_RETRY_SECONDS = 10

ConnectionCheck = Literal["OK", "MISSING", "REJECTED", "UNREACHABLE"]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _pending_mapping(action: str, **fields: Any) -> None:
    """Placeholder for an action that is not in the Audit catalogue yet.

    Deliberately a log line, not a `log_event` call: passing an unknown action
    would raise and break the request. The TODO markers are collected in the
    unification report for the Audit owner.
    """
    safe = " ".join(f"{key}={value}" for key, value in fields.items())
    logger.info("audit.mapping_pending action=%s %s", action, safe)


async def _best_effort_log(
    audit: AuditLogger | None,
    *,
    workspace_id: str,
    action: AuditAction,
    actor: str,
    role: str,
    target: str,
    details: dict[str, Any],
    outcome: str = "FAILURE",
) -> None:
    """Pattern C: never let a failed audit write replace the real HTTP result."""
    if audit is None:
        return
    try:
        await audit.log_event(
            workspace_id=workspace_id,
            actor=actor,
            role=role,
            action=action.value,
            target=target,
            source="WEB_APP",
            outcome=outcome,
            details=details,
            execution_id=None,
        )
    except Exception:
        logger.warning("security audit write failed action=%s", action.value, exc_info=False)


async def _write_audit(
    audit: AuditLogger | None,
    *,
    workspace_id: str,
    actor: str,
    role: str,
    action: AuditAction,
    target: str,
    details: dict[str, Any],
    outcome: str = "SUCCESS",
    session: AsyncConnection | None = None,
) -> None:
    """Pattern A: an audit failure aborts the caller's transaction."""
    if audit is None:
        return
    await audit.log_event(
        workspace_id=workspace_id,
        actor=actor,
        role=role,
        action=action.value,
        target=target,
        source="WEB_APP",
        outcome=outcome,
        details=details,
        execution_id=None,
        session=session,
    )


class AuthFailure(Exception):
    def __init__(self, reason_code: str, *, email: str | None = None) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.email = email


class InvitationError(Exception):
    def __init__(self, reason_code: str, *, status_code: int = 400) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.status_code = status_code


class MailDeliveryError(Exception):
    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


@dataclass(frozen=True, slots=True)
class SessionTokens:
    access_token: str
    refresh_token: str
    access_expires_in: int
    refresh_expires_in: int


class AuthService:
    def __init__(
        self,
        settings: SecuritySettings,
        store: SecurityStore,
        google: GoogleOAuth,
        audit: AuditLogger | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.google = google
        self.audit = audit or NullAuditLogger()

    # -- OAuth ---------------------------------------------------------

    def begin_oauth(self) -> tuple[str, str]:
        """Return (authorization URL, signed state cookie value)."""
        state = new_opaque_token()
        nonce = new_opaque_token()
        url = self.google.authorization_url(state=state, nonce=nonce)
        return url, sign_oauth_state(self.settings, state=state, nonce=nonce)

    async def complete_oauth(
        self, *, code: str, state_param: str | None, state_cookie: str | None
    ) -> tuple[dict[str, Any], SessionTokens]:
        try:
            cookie_state, nonce = verify_oauth_state(self.settings, state_cookie)
        except TokenError as exc:
            await self._failed(None, exc.reason_code)
            raise AuthFailure(exc.reason_code) from None
        if not state_param or state_param != cookie_state:
            await self._failed(None, "OAUTH_STATE_MISMATCH")
            raise AuthFailure("OAUTH_STATE_MISMATCH")

        try:
            exchange = await self.google.exchange_code(code, expected_nonce=nonce)
        except GoogleNotConfigured:
            raise InvitationError("GOOGLE_NOT_CONFIGURED", status_code=503) from None
        except GoogleAuthError as exc:
            await self._failed(None, exc.reason_code)
            raise AuthFailure(exc.reason_code) from None

        profile = exchange.profile
        try:
            operator = await self._resolve_operator(profile)
        except AuthFailure as exc:
            await self._failed(profile.email, exc.reason_code)
            raise
        await self.store.touch_account(google_sub=profile.sub, email=profile.email)

        tokens = await self.issue_session(operator)
        await _best_effort_log(
            self.audit,
            workspace_id=str(self.settings.workspace_id),
            action=AuditAction.AUTHENTICATION_SUCCESS,
            actor=str(operator["operator_id"]),
            role=Role.from_db(operator["role"]).audit_value,
            target=f"operator:{operator['operator_id']}",
            details={"channel": "GOOGLE"},
            outcome="SUCCESS",
        )
        return operator, tokens

    async def _resolve_operator(self, profile: Any) -> dict[str, Any]:
        bootstrapped = await self.store.bootstrap_root_admin(
            google_sub=profile.sub,
            email=profile.email,
            display_name=profile.name,
            workspace_id=str(self.settings.workspace_id),
            initial_admin_email=self.settings.initial_admin_email,
        )
        if bootstrapped is not None:
            await _best_effort_log(
                self.audit,
                workspace_id=str(self.settings.workspace_id),
                action=AuditAction.ROOT_ADMIN_INITIALIZED,
                actor=str(bootstrapped["operator_id"]),
                role="ADMIN",
                target=f"operator:{bootstrapped['operator_id']}",
                details={"channel": "GOOGLE"},
                outcome="SUCCESS",
            )
            return bootstrapped

        account = await self.store.find_account_by_google_sub(profile.sub)
        if account is not None:
            operator = await self.store.get_operator(account["operator_id"])
            if operator is None or operator.get("revoked_at") is not None:
                raise AuthFailure("ACCESS_REVOKED", email=profile.email)
            return operator

        operator = await self.store.get_operator_by_email(profile.email)
        if operator is None:
            raise AuthFailure("INVITATION_REQUIRED", email=profile.email)
        if operator.get("revoked_at") is not None:
            raise AuthFailure("ACCESS_REVOKED", email=profile.email)

        linked = await self.store.link_account(
            google_sub=profile.sub, operator_id=operator["operator_id"], email=profile.email
        )
        if linked is None:
            raise AuthFailure("ACCOUNT_LINK_CONFLICT", email=profile.email)
        return linked

    # -- sessions ------------------------------------------------------

    def tokens_for(self, operator: dict[str, Any]) -> SessionTokens:
        role = Role.from_db(operator["role"])
        access = sign_session(
            self.settings,
            user_id=operator["operator_id"],
            email=operator["email"],
            role=role.value,
            workspace_id=str(self.settings.workspace_id),
        )
        return SessionTokens(
            access_token=access,
            refresh_token="",
            access_expires_in=self.settings.access_ttl_seconds,
            refresh_expires_in=self.settings.refresh_ttl_seconds,
        )

    async def issue_session(self, operator: dict[str, Any]) -> SessionTokens:
        base = self.tokens_for(operator)
        refresh = new_opaque_token()
        await self.store.create_refresh_token(
            token_hash=sha256_hex(refresh),
            operator_id=operator["operator_id"],
            expires_at=_utcnow() + timedelta(seconds=self.settings.refresh_ttl_seconds),
        )
        return SessionTokens(
            access_token=base.access_token,
            refresh_token=refresh,
            access_expires_in=base.access_expires_in,
            refresh_expires_in=base.refresh_expires_in,
        )

    async def refresh(self, refresh_token: str | None) -> tuple[dict[str, Any], SessionTokens]:
        if not refresh_token:
            # Not audited: a signed-out dashboard calls refresh with no cookie
            # on every visit. It is "not signed in", not an attempt with a bad
            # credential, so no AUTH_FAILED row is written.
            raise AuthFailure("REFRESH_MISSING")
        new_refresh = new_opaque_token()
        result = await self.store.rotate_refresh_token(
            old_hash=sha256_hex(refresh_token),
            new_hash=sha256_hex(new_refresh),
            new_expires_at=_utcnow() + timedelta(seconds=self.settings.refresh_ttl_seconds),
        )
        status = result["status"]
        if status == "missing":
            # A cookie that matches no token: forged, guessed or from a wiped database.
            await self._refresh_failed(None, "REFRESH_INVALID")
            raise AuthFailure("REFRESH_INVALID")
        if status == "expired":
            await self._refresh_failed(None, "REFRESH_EXPIRED")
            raise AuthFailure("REFRESH_EXPIRED")
        if status == "reuse":
            await self._refresh_failed(None, "REFRESH_REUSE")
            raise AuthFailure("REFRESH_REUSE")

        operator = await self.store.get_operator(result["operator_id"])
        if operator is None or operator.get("revoked_at") is not None:
            await self._refresh_failed(operator["email"] if operator else None, "ACCESS_REVOKED")
            raise AuthFailure("ACCESS_REVOKED")

        base = self.tokens_for(operator)
        return (
            operator,
            SessionTokens(
                access_token=base.access_token,
                refresh_token=new_refresh,
                access_expires_in=base.access_expires_in,
                refresh_expires_in=base.refresh_expires_in,
            ),
        )

    async def logout(self, refresh_token: str | None) -> None:
        if not refresh_token:
            return
        operator_id = await self.store.revoke_refresh_token(sha256_hex(refresh_token))
        if not operator_id:
            return
        await self.store.set_presence_offline(operator_id)
        operator = await self.store.get_operator(operator_id)
        await _best_effort_log(
            self.audit,
            workspace_id=str(self.settings.workspace_id),
            action=AuditAction.AUTHENTICATION_LOGOUT,
            actor=str(operator_id),
            role=Role.from_db(operator["role"]).audit_value if operator else "SYSTEM",
            target=f"session:{operator_id}",
            details={"reason_code": "USER_LOGOUT"},
            outcome="SUCCESS",
        )

    async def _failed(
        self,
        email: str | None,
        reason_code: str,
        *,
        provider: str = "google",
        target: str = "auth:google",
    ) -> None:
        details: dict[str, Any] = {"provider": provider, "reason_code": reason_code}
        if email:
            details["email_hash"] = hash_email(email)
        await _best_effort_log(
            self.audit,
            workspace_id=str(self.settings.workspace_id),
            action=AuditAction.AUTH_FAILED,
            actor="anonymous",
            role="SYSTEM",
            target=target,
            details=details,
        )

    async def _refresh_failed(self, email: str | None, reason_code: str) -> None:
        """AUTH_FAILED for the refresh cookie: the same shape deps.py uses for a session."""
        await self._failed(email, reason_code, provider="session", target="auth:refresh")

    @staticmethod
    def me_payload(operator: dict[str, Any], workspace_id: str) -> dict[str, Any]:
        role = Role.from_db(operator["role"])
        return {
            "operator": public_operator(operator),
            "permissions": list(permissions_for(role)),
            "workspaceId": workspace_id,
        }


ROLE_LABELS = {"operator": "Operator", "auditor": "Auditor"}


def _expiry_phrase(minutes: int) -> str:
    minutes = max(1, int(minutes))
    if minutes % 60 == 0:
        hours = minutes // 60
        return "1 hour" if hours == 1 else f"{hours} hours"
    return f"{minutes} minutes"


def render_invitation_email(
    *, app_name: str, role: str, magic_link: str, ttl_minutes: int
) -> tuple[str, str]:
    """Return (plaintext, html) for a single-use invitation.

    Every dynamic value is HTML-escaped. The table-based layout and inline CSS
    are deliberate: Gmail, Outlook and Apple Mail strip <style> blocks and drop
    modern layout primitives, so the card has to survive on attributes alone.
    """
    app = escape(app_name)
    role_label = ROLE_LABELS.get(role.strip().lower(), role.strip().title())
    role_html = escape(role_label)
    href = escape(magic_link, quote=True)
    expiry = escape(_expiry_phrase(ttl_minutes))
    expiry_html = expiry

    text = (
        f"{app_name}\n\n"
        f"You have been invited to {app_name} as {role_label}.\n\n"
        "Accept your invitation (single-use link):\n"
        f"{magic_link}\n\n"
        f"This link expires in {_expiry_phrase(ttl_minutes)}. After that, ask an "
        "administrator to send a new invitation.\n\n"
        "If you were not expecting this invitation, you can safely ignore this email.\n"
    )

    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<meta name="color-scheme" content="light" />
<title>Your {app} invitation</title>
</head>
<body style="margin:0;padding:0;background-color:#F6F2EA;">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent;">
Your single-use {app} invitation expires in {expiry_html}.
</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
       style="background-color:#F6F2EA;">
<tr><td align="center" style="padding:40px 16px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
       style="max-width:560px;background-color:#FFFDF9;border:1px solid #E6DFD0;border-radius:16px;">
<tr><td style="padding:36px 40px 8px 40px;">
<div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;font-size:11px;letter-spacing:0.16em;text-transform:uppercase;color:#8A6D3B;font-weight:700;">
{app} &middot; Secure workspace
</div>
<h1 style="margin:18px 0 0 0;font-family:Georgia,'Times New Roman',serif;font-size:26px;line-height:1.25;color:#1F1D1A;font-weight:700;">
You&rsquo;re invited to {app}
</h1>
<p style="margin:14px 0 0 0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;font-size:15px;line-height:1.6;color:#5C574F;">
An administrator invited this address to join <strong style="color:#1F1D1A;">{app}</strong>.
</p>
<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:20px 0 0 0;">
<tr><td style="background-color:#F3EFE6;border:1px solid #E4DEC9;border-radius:999px;padding:7px 16px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;font-size:12px;font-weight:700;letter-spacing:0.04em;color:#5C574F;">
Role: {role_html}
</td></tr>
</table>
<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:28px 0 0 0;">
<tr><td align="center" bgcolor="#0F5C6B" style="border-radius:10px;">
<a href="{href}" style="display:inline-block;padding:15px 32px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;font-size:15px;font-weight:700;color:#FFFFFF;text-decoration:none;border-radius:10px;">
Accept Invitation
</a>
</td></tr>
</table>
<p style="margin:22px 0 0 0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;font-size:13px;line-height:1.6;color:#5C574F;">
This single-use link expires in <strong style="color:#1F1D1A;">{expiry_html}</strong>. After that, ask an administrator to send a new invitation.
</p>
</td></tr>
<tr><td style="padding:24px 40px 32px 40px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
       style="border-top:1px solid #EFE8DA;">
<tr><td style="padding-top:20px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;font-size:12px;line-height:1.6;color:#6B655B;">
If the button does not work, copy and paste this link into your browser:
</td></tr>
<tr><td style="padding-top:8px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;font-size:12px;line-height:1.6;word-break:break-all;">
<a href="{href}" style="color:#0F5C6B;text-decoration:underline;">{href}</a>
</td></tr>
<tr><td style="padding-top:16px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;font-size:12px;line-height:1.6;color:#6B655B;">
If you were not expecting this invitation, you can safely ignore this email.
</td></tr>
</table>
</td></tr>
</table>
<p style="margin:18px 0 0 0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;font-size:11px;line-height:1.6;color:#8C8579;">
Sent by {app}. This mailbox does not monitor replies.
</p>
</td></tr>
</table>
</body>
</html>"""
    return text, html


class Mailer:
    def __init__(self, settings: SecuritySettings) -> None:
        self.settings = settings

    async def send_invitation(self, *, email: str, role: str, magic_link: str) -> str:
        # Workspace Settings (sealed in PostgreSQL, projected into memory) take
        # precedence; .env SMTP remains the fallback for existing installs.
        runtime = get_runtime()
        if runtime.smtp_configured:
            host = runtime.smtp_host
            port = runtime.smtp_port
            username = runtime.smtp_user
            password = runtime.smtp_password
            use_tls = False
            start_tls = True
            sender = runtime.smtp_user or ""
        elif self.settings.smtp_configured:
            host = self.settings.smtp_host
            port = self.settings.smtp_port
            username = self.settings.smtp_user or None
            password = self.settings.smtp_password or None
            use_tls = self.settings.smtp_secure
            start_tls = not self.settings.smtp_secure
            sender = self.settings.smtp_from
        else:
            if self.settings.dev_log_magic_links:
                # Development only: this link is a credential. Never enable in production.
                logger.info("invitation.magic_link email=%s role=%s link=%s", email, role, magic_link)
                return "DEV_LOG"
            raise MailDeliveryError("SMTP_NOT_CONFIGURED")

        text, html = render_invitation_email(
            app_name=self.settings.invitation_app_name,
            role=role,
            magic_link=magic_link,
            ttl_minutes=self.settings.invitation_ttl_minutes,
        )
        message = EmailMessage()
        message["From"] = sender
        message["To"] = email
        message["Subject"] = f"Your {self.settings.invitation_app_name} invitation"
        if self.settings.smtp_reply_to:
            message["Reply-To"] = self.settings.smtp_reply_to
        message.set_content(text)
        message.add_alternative(html, subtype="html")

        try:
            await aiosmtplib.send(
                message,
                hostname=host,
                port=port,
                username=username,
                password=password,
                use_tls=use_tls,
                start_tls=start_tls,
                timeout=20,
            )
        except Exception as exc:
            name = type(exc).__name__.upper()
            if "AUTH" in name:
                code = "SMTP_AUTH_FAILED"
            elif "CONNECT" in name or "TIMEOUT" in name:
                code = "SMTP_CONNECT_FAILED"
            else:
                code = "SMTP_SEND_FAILED"
            logger.warning("invitation.delivery_failed code=%s", code)
            raise MailDeliveryError(code) from None
        return "SMTP"


class InvitationService:
    def __init__(
        self, settings: SecuritySettings, store: SecurityStore, mailer: Mailer, audit: AuditLogger | None = None
    ) -> None:
        self.settings = settings
        self.store = store
        self.mailer = mailer
        self.audit = audit or NullAuditLogger()

    def _magic_link(self, token: str) -> str:
        return f"{self.settings.public_url}/api/invitations/accept?token={token}"

    async def create(self, *, email: str, role: str, invited_by: str) -> dict[str, Any]:
        email = normalize_email(email)
        if not EMAIL_PATTERN.match(email):
            raise InvitationError("INVALID_EMAIL", status_code=422)
        try:
            role_enum = Role.from_db(role)
        except ValueError:
            raise InvitationError("INVALID_ROLE", status_code=422) from None
        existing = await self.store.get_operator_by_email(email)
        if existing is not None:
            raise InvitationError("OPERATOR_ALREADY_EXISTS", status_code=409)

        token = new_opaque_token()
        expires_at = _utcnow() + timedelta(minutes=self.settings.invitation_ttl_minutes)
        invitation = await self.store.create_invitation(
            email=email,
            role=role_enum.value,
            invited_by=invited_by,
            workspace_id=str(self.settings.workspace_id),
            token_hash=sha256_hex(token),
            expires_at=expires_at,
        )

        channel = "EMAIL"
        try:
            channel = await self.mailer.send_invitation(
                email=email, role=role_enum.value, magic_link=self._magic_link(token)
            )
        except MailDeliveryError as exc:
            await self.store.revoke_invitation(str(invitation["invitation_id"]))
            await _best_effort_log(
                self.audit,
                workspace_id=str(self.settings.workspace_id),
                action=AuditAction.OPERATOR_INVITED,
                actor=str(invited_by),
                role="ADMIN",
                target=f"invitation:{invitation['invitation_id']}",
                details={
                    "email_hash": hash_email(email),
                    "delivery": "FAILED",
                    "reason_code": exc.reason_code,
                },
                outcome="FAILURE",
            )
            raise

        await _best_effort_log(
            self.audit,
            workspace_id=str(self.settings.workspace_id),
            action=AuditAction.OPERATOR_INVITED,
            actor=str(invited_by),
            role="ADMIN",
            target=f"invitation:{invitation['invitation_id']}",
            details={
                "email_hash": hash_email(email),
                "role_granted": role_enum.value.upper(),
                "delivery": "SENT",
                "channel": channel,
            },
            outcome="SUCCESS",
        )
        return {
            "invitation": public_invitation(invitation),
            "delivery": "SENT",
            "channel": channel,
        }

    async def accept(self, token: str) -> dict[str, Any]:
        if not token:
            raise InvitationError("INVITATION_TOKEN_MISSING", status_code=400)
        result = await self.store.claim_invitation(
            token_hash=sha256_hex(token), workspace_id=str(self.settings.workspace_id)
        )
        status = result["status"]
        if status == "ok":
            operator = result["operator"]
            await _best_effort_log(
                self.audit,
                workspace_id=str(self.settings.workspace_id),
                action=AuditAction.INVITATION_ACCEPTED,
                actor=str(operator["operator_id"]),
                role=Role.from_db(operator["role"]).audit_value,
                target=f"operator:{operator['operator_id']}",
                details={"invitation_id": str(result["invitation"]["invitation_id"])},
                outcome="SUCCESS",
            )
            return {
                "operator": public_operator(operator),
                # The operator row now exists; the invitee must sign in with the
                # invited Google address so the account links to it.
                "next": f"{self.settings.public_url}/api/auth/google/start",
            }
        if status == "email_taken":
            raise InvitationError("OPERATOR_ALREADY_EXISTS", status_code=409)
        message = {
            "invalid": "INVITATION_INVALID",
            "expired": "INVITATION_EXPIRED",
            "consumed": "INVITATION_ALREADY_ACCEPTED",
            "revoked": "INVITATION_REVOKED",
        }.get(status, "INVITATION_INVALID")
        raise InvitationError(message, status_code=410 if status != "invalid" else 404)

    async def withdraw(self, invitation_id: str, *, actor_id: str) -> dict[str, Any]:
        invitation = await self.store.find_invitation(invitation_id)
        if invitation is None:
            raise InvitationError("INVITATION_NOT_FOUND", status_code=404)
        status = invitation_status(invitation)
        if status != "PENDING":
            raise InvitationError(f"INVITATION_{status}", status_code=409)
        withdrawn = await self.store.withdraw_invitation(invitation_id, _utcnow())
        if withdrawn is None:
            raise InvitationError("INVITATION_NOT_PENDING", status_code=409)
        await _best_effort_log(
            self.audit,
            workspace_id=str(self.settings.workspace_id),
            action=AuditAction.OPERATOR_INVITATION_WITHDRAWN,
            actor=str(actor_id),
            role="ADMIN",
            target=f"invitation:{invitation_id}",
            details={"email_hash": hash_email(withdrawn["email"])},
            outcome="SUCCESS",
        )
        return {"withdrawn": True, "invitation": public_invitation(withdrawn)}

    async def directory_pending(self) -> list[dict[str, Any]]:
        """Pending invitations that have not yet produced a member, newest first."""
        now = _utcnow()
        invitations = await self.store.list_invitations()
        known = {operator["email"].lower() for operator in await self.store.list_operators()}
        result: list[dict[str, Any]] = []
        for invitation in invitations:
            if invitation["email"].lower() in known:
                continue
            if invitation_status(invitation, now) != "PENDING":
                continue
            result.append(invitation)
        return result


class PresenceService:
    """Presence derived from last activity plus the explicit sign-out flag.

    `online` requires both: recently seen AND not signed out. The timestamp
    alone would leave a logged-out member green for two minutes; the flag alone
    would leave a crashed session green forever.
    """

    OFFLINE_AFTER_SECONDS = 120
    HEARTBEAT_EVERY_SECONDS = 60

    def __init__(self, store: SecurityStore) -> None:
        self.store = store

    async def heartbeat(self, user: CurrentUser) -> dict[str, Any]:
        at = _utcnow()
        await self.store.touch_presence(user.user_id, at)
        return {
            "online": True,
            "lastSeenAt": at.isoformat(),
            "heartbeatEverySeconds": self.HEARTBEAT_EVERY_SECONDS,
            "offlineAfterSeconds": self.OFFLINE_AFTER_SECONDS,
        }

    async def snapshot(self) -> dict[str, Any]:
        at = _utcnow()
        rows = await self.store.list_presence()
        members = []
        for row in rows:
            last_seen = row.get("last_seen_at")
            age_seconds = (at - last_seen).total_seconds() if last_seen else None
            is_online = bool(row.get("is_online"))
            members.append(
                {
                    "operatorId": row["operator_id"],
                    "displayName": row["display_name"],
                    "role": row["role"],
                    "online": is_online
                    and age_seconds is not None
                    and age_seconds <= self.OFFLINE_AFTER_SECONDS,
                    "lastSeenAt": last_seen.isoformat() if last_seen else None,
                    "lastSeenSecondsAgo": None
                    if age_seconds is None
                    else max(0, round(age_seconds)),
                    "isOnline": is_online,
                }
            )
        return {
            "generatedAt": at.isoformat(),
            "offlineAfterSeconds": self.OFFLINE_AFTER_SECONDS,
            "heartbeatEverySeconds": self.HEARTBEAT_EVERY_SECONDS,
            "members": members,
        }


class VaultService:
    def __init__(self, settings: SecuritySettings, store: SecurityStore, audit: AuditLogger | None = None) -> None:
        self.settings = settings
        self.store = store
        self.audit = audit or NullAuditLogger()
        self._vault: SecretVault | None = None
        self._configured = bool(settings.vault_master_key)
        # (operator, provider) -> (expires_at, row updated_at, outcome)
        self._connection_checks: dict[tuple[str, str], tuple[float, str, ConnectionCheck]] = {}

    def _cipher(self) -> SecretVault:
        if self._vault is None:
            if not self.settings.vault_master_key:
                raise VaultError("VAULT_MASTER_KEY is not configured")
            self._vault = SecretVault(self.settings.vault_master_key)
        return self._vault

    def _open(self, row: dict[str, Any], operator_id: str, provider: str) -> str:
        """Decrypt one stored envelope for its owner. Never logged."""
        return self._cipher().decrypt(
            SealedSecret(
                cipher_text=row["cipher_text"], iv=row["iv"], auth_tag=row["auth_tag"]
            ),
            operator_id=operator_id,
            provider=provider,
        )

    @property
    def configured(self) -> bool:
        return self._configured

    async def status(self, operator_id: str) -> dict[str, Any]:
        """Safe connection metadata per provider; never a secret or ciphertext.

        A stored row is not proof the provider still accepts it, so every
        connected provider carries the cached live check. The verifier separates
        a refused credential from an outage, so the page can say "reconnect"
        without calling a network blip a bad token or password.
        """
        entries = {row["provider"]: row for row in await self.store.list_vault_entries(operator_id)}
        payload: dict[str, Any] = {}
        for provider in VAULT_PROVIDERS:
            row = entries.get(provider)
            updated_at = row.get("updated_at") if row else None
            payload[provider] = {
                "connected": row is not None,
                "label": (row.get("scope_label") if row else None) or None,
                "updatedAt": updated_at.isoformat() if updated_at else None,
            }
            if row is not None:
                payload[provider]["state"] = await self.check_connection(operator_id, provider)
            if provider == "telegram":
                getter = getattr(self.store, "get_telegram_link", None)
                if getter is not None:
                    from .telegram_links import public_link

                    payload[provider]["link"] = public_link(await getter(operator_id))
        return payload

    async def credential_label(self, operator_id: str, provider: str) -> str | None:
        """The safe provider label saved for this operator, never the secret."""
        entries = await self.store.list_vault_entries(operator_id)
        for row in entries:
            if row.get("provider") == provider:
                label = row.get("scope_label")
                return str(label) if label else None
        return None

    async def check_connection(self, operator_id: str, provider: str) -> ConnectionCheck:
        """Prove the stored credential still works upstream, with a short cache.

        Returns "MISSING" when nothing is stored, "OK" when the provider accepted
        the credential, "REJECTED" when it refused it, and "UNREACHABLE" when the
        provider could not be asked. A stored row is not proof: a token or app
        password can be revoked while the row stays. The result is cached and
        keyed by the row's updated_at, so a reconnect is checked again at once
        while a page that polls Gate 2 does not sign in on every request. A
        rejection is kept for CONNECTION_CHECK_TTL_SECONDS; an unreachable
        provider is retried after CONNECTION_CHECK_RETRY_SECONDS, because an
        outage is not a bad credential.
        """
        channel = (provider or "").strip().lower()
        if channel not in VAULT_PROVIDERS or not self._configured:
            return "MISSING"
        row = await self.store.find_vault_secret(operator_id, channel)
        if row is None:
            return "MISSING"

        fingerprint = str(row.get("updated_at") or "")
        key = (operator_id, channel)
        now = time.monotonic()
        cached = self._connection_checks.get(key)
        if cached is not None and cached[0] > now and cached[1] == fingerprint:
            return cached[2]

        outcome: ConnectionCheck = "REJECTED"
        try:
            secret = self._open(row, operator_id, channel)
        except VaultError:
            # A row that will not open is not a working credential.
            secret = None
        if secret:
            email = None
            if channel == "gmail":
                try:
                    email, secret = parse_gmail_secret(secret)
                except ValueError:
                    secret = ""
            try:
                await self.verify(provider=channel, secret=secret, email=email)
                outcome = "OK"
            except CredentialVerificationError as exc:
                outcome = (
                    "UNREACHABLE"
                    if exc.code in {GMAIL_UNREACHABLE, TELEGRAM_UNREACHABLE}
                    else "REJECTED"
                )

        ttl = (
            CONNECTION_CHECK_RETRY_SECONDS
            if outcome == "UNREACHABLE"
            else CONNECTION_CHECK_TTL_SECONDS
        )
        self._connection_checks[key] = (now + ttl, fingerprint, outcome)
        return outcome

    async def verify(
        self, *, provider: str, secret: str, email: str | None = None
    ) -> VerifiedCredential:
        """Prove the credential works upstream before anything is sealed."""
        provider = provider.strip().lower()
        if provider == "telegram":
            return await verify_telegram_token(secret)
        if provider == "gmail":
            return await verify_gmail_app_password(email or "", secret)
        raise VaultError("unsupported provider")

    async def connect(
        self,
        *,
        user: CurrentUser,
        provider: str,
        secret: str,
        email: str | None = None,
        credential: VerifiedCredential | None = None,
        session: AsyncConnection | None = None,
    ) -> dict[str, Any]:
        provider = provider.strip().lower()
        if provider not in VAULT_PROVIDERS:
            raise VaultError("unsupported provider")
        verified = credential or await self.verify(
            provider=provider, secret=secret, email=email
        )
        sealed: SealedSecret = self._cipher().encrypt(
            verified.secret, operator_id=user.user_id, provider=provider
        )
        previous_label = await self.credential_label(user.user_id, provider) if provider == "telegram" else None
        updated_at = await self.store.upsert_vault_secret(
            operator_id=user.user_id,
            provider=provider,
            cipher_text=sealed.cipher_text,
            iv=sealed.iv,
            auth_tag=sealed.auth_tag,
            scope_label=verified.label,
            session=session,
        )
        if (
            provider == "telegram"
            and previous_label
            and previous_label.strip().casefold() != verified.label.strip().casefold()
        ):
            revoke = getattr(self.store, "revoke_telegram_link", None)
            if revoke is not None:
                await revoke(user.user_id, session=session)
        integration_id = f"vault-{user.user_id}-{provider}"
        await _write_audit(
            self.audit,
            workspace_id=str(self.settings.workspace_id),
            actor=user.user_id,
            role=user.audit_role,
            action=AuditAction.INTEGRATION_CONNECTED,
            target=f"integration:{integration_id}",
            details={
                "integration_id": integration_id,
                "channel": INTEGRATION_CHANNELS[provider],
                "scope_label": verified.label,
            },
            session=session,
        )
        return {
            "provider": provider,
            "connected": True,
            "label": verified.label,
            "updatedAt": updated_at.isoformat(),
        }

    async def disconnect(
        self, *, user: CurrentUser, provider: str, session: AsyncConnection | None = None
    ) -> dict[str, Any]:
        provider = provider.strip().lower()
        if provider not in VAULT_PROVIDERS:
            raise VaultError("unsupported provider")
        removed = await self.store.delete_vault_secret(user.user_id, provider, session=session)
        if provider == "telegram":
            revoke = getattr(self.store, "revoke_telegram_link", None)
            if revoke is not None:
                await revoke(user.user_id, session=session)
        if removed:
            integration_id = f"vault-{user.user_id}-{provider}"
            await _write_audit(
                self.audit,
                workspace_id=str(self.settings.workspace_id),
                actor=user.user_id,
                role=user.audit_role,
                action=AuditAction.INTEGRATION_DISCONNECTED,
                target=f"integration:{integration_id}",
                details={
                    "integration_id": integration_id,
                    "channel": INTEGRATION_CHANNELS[provider],
                    "scope_label": INTEGRATION_LABELS[provider],
                },
                session=session,
            )
        return {"provider": provider, "connected": False, "deleted": removed}

    async def decrypt_secret(self, operator_id: str, provider: str) -> str | None:
        """Just-in-time decryption for the workflow engine. Never logged."""
        row = await self.store.find_vault_secret(operator_id, provider.strip().lower())
        if row is None:
            return None
        if row.get("operator_id") is not None and str(row["operator_id"]) != operator_id:
            # Defence in depth: a store must never hand back another owner's row.
            return None
        return self._open(row, operator_id, provider.strip().lower())


# Public alias: routes use it for actions awaiting a catalogue entry.
log_pending_mapping = _pending_mapping
# Public alias: routes use it for operator-lifecycle events (pattern C).
best_effort_log = _best_effort_log

__all__ = [
    "AuthService",
    "log_pending_mapping",
    "best_effort_log",
    "AuthFailure",
    "SessionTokens",
    "Mailer",
    "MailDeliveryError",
    "InvitationService",
    "InvitationError",
    "PresenceService",
    "VaultService",
    "display_name_from_email",
    "public_operator",
]
