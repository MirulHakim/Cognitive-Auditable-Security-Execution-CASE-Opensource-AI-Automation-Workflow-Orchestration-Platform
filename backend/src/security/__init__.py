"""CASE — Security module (authentication, RBAC, invitations, presence, vault).

The package exposes one router and one context object. `attach_security` wires
the context onto `app.state.security`; the Audit module keeps its own
`app.state.audit_service`, which is passed in here rather than imported.
"""

from __future__ import annotations

from fastapi import FastAPI

from ..audit.port import AuditLogger, NullAuditLogger
from ..storage.database import Database
from .context import SecurityContext, build_security_context
from .routes import router
from .setup_routes import router as setup_router

__all__ = [
    "router",
    "setup_router",
    "SecurityContext",
    "build_security_context",
    "attach_security",
]


def attach_security(app: FastAPI, database: Database, audit: AuditLogger | None = None) -> SecurityContext:
    context = build_security_context(database, audit or NullAuditLogger())
    app.state.security_store = context.store
    app.state.security = context
    app.state.workspace_settings = context.workspace
    return context
