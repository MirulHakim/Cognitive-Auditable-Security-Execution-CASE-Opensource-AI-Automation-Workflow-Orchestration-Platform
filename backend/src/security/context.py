"""CASE — Security context assembled once per application lifespan."""

from __future__ import annotations

from dataclasses import dataclass

from ..audit.port import AuditLogger
from ..storage.database import Database
from .config import SecuritySettings, get_settings
from .google import GoogleOAuth
from .services import (
    AuthService,
    InvitationService,
    Mailer,
    PresenceService,
    VaultService,
)
from .store import SecurityStore
from .workspace import WorkspaceSettingsService, WorkspaceStore


@dataclass(frozen=True, slots=True)
class SecurityContext:
    settings: SecuritySettings
    store: SecurityStore
    google: GoogleOAuth
    auth: AuthService
    invitations: InvitationService
    presence: PresenceService
    vault: VaultService
    workspace: WorkspaceSettingsService


def build_security_context(database: Database, audit: AuditLogger) -> SecurityContext:
    settings = get_settings()
    store = SecurityStore(database)
    google = GoogleOAuth(settings)
    return SecurityContext(
        settings=settings,
        store=store,
        google=google,
        auth=AuthService(settings, store, google, audit),
        invitations=InvitationService(settings, store, Mailer(settings), audit),
        presence=PresenceService(store),
        vault=VaultService(settings, store, audit),
        workspace=WorkspaceSettingsService(settings, WorkspaceStore(database), audit),
    )


__all__ = ["SecurityContext", "build_security_context"]
