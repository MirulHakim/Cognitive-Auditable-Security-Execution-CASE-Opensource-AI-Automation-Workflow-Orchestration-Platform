"""CASE — Security roles, permissions and the request identity.

Roles are stored lowercase in PostgreSQL (the dashboard and legacy tables use
that form) and uppercase in the audit trail (Audit's ActorRoleEnum). This module
is the single conversion point, so a role can never leak across a boundary in
the wrong case.

Permissions are a LIST per role, never a ranking: an AUDITOR can export the
audit trail while an ADMIN cannot (AUDIT_MODULE_PLAN §3 rule 9).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from uuid import UUID


class Role(str, Enum):
    ADMIN = "admin"
    OPERATOR = "operator"
    AUDITOR = "auditor"

    @classmethod
    def from_db(cls, value: str) -> "Role":
        try:
            return cls(value.strip().lower())
        except (ValueError, AttributeError):
            raise ValueError(f"unknown role: {value!r}") from None

    @property
    def audit_value(self) -> str:
        return self.value.upper()


# Template / workflow permissions (dashboard contract)
TEMPLATE_READ = "template:read"
TEMPLATE_CREATE = "template:create"
TEMPLATE_GENERATE = "template:generate"
TEMPLATE_EDIT = "template:edit"
TEMPLATE_DEACTIVATE = "template:deactivate"
TEMPLATE_DELETE = "template:delete"
TEMPLATE_APPROVE = "template:approve"
WORKFLOW_READ = "workflow:read"
WORKFLOW_START = "workflow:start"
WORKFLOW_RESPOND = "workflow:respond"
WORKFLOW_CANCEL = "workflow:cancel"
USERS_MANAGE = "users:manage"

# Audit permissions (must match backend/src/audit/auth.py)
AUDIT_READ = "audit:read"
AUDIT_VERIFY = "audit:verify"
AUDIT_EXPORT = "audit:export"

_READ_ONLY = frozenset({TEMPLATE_READ, WORKFLOW_READ, AUDIT_READ, AUDIT_VERIFY})

ROLE_PERMISSIONS: dict[Role, frozenset[str]] = {
    Role.AUDITOR: _READ_ONLY | {AUDIT_EXPORT},
    Role.OPERATOR: _READ_ONLY
    | {
        TEMPLATE_CREATE,
        TEMPLATE_GENERATE,
        TEMPLATE_EDIT,
        TEMPLATE_DEACTIVATE,
        TEMPLATE_DELETE,
        TEMPLATE_APPROVE,
        WORKFLOW_START,
        WORKFLOW_RESPOND,
        WORKFLOW_CANCEL,
    },
    # Admin is a superset of operator plus member management, except audit
    # export: that stays with the auditor (separation of duties).
    Role.ADMIN: _READ_ONLY
    | {
        TEMPLATE_CREATE,
        TEMPLATE_GENERATE,
        TEMPLATE_EDIT,
        TEMPLATE_DEACTIVATE,
        TEMPLATE_DELETE,
        TEMPLATE_APPROVE,
        WORKFLOW_START,
        WORKFLOW_RESPOND,
        WORKFLOW_CANCEL,
        USERS_MANAGE,
    },
}


def permissions_for(role: Role) -> tuple[str, ...]:
    return tuple(sorted(ROLE_PERMISSIONS.get(role, frozenset())))


def has_permission(role: Role, permission: str) -> bool:
    return permission in ROLE_PERMISSIONS.get(role, frozenset())


@dataclass(frozen=True, slots=True)
class CurrentUser:
    """The verified identity of one request, loaded from the live database."""

    user_id: str
    role: Role
    workspace_id: UUID
    email: str
    display_name: str
    revoked_at: object | None = None

    @property
    def permissions(self) -> tuple[str, ...]:
        return permissions_for(self.role)

    @property
    def audit_role(self) -> str:
        return self.role.audit_value


__all__ = [
    "Role",
    "CurrentUser",
    "ROLE_PERMISSIONS",
    "permissions_for",
    "has_permission",
    "TEMPLATE_READ",
    "TEMPLATE_CREATE",
    "TEMPLATE_GENERATE",
    "TEMPLATE_EDIT",
    "TEMPLATE_DEACTIVATE",
    "TEMPLATE_DELETE",
    "TEMPLATE_APPROVE",
    "WORKFLOW_READ",
    "WORKFLOW_START",
    "WORKFLOW_RESPOND",
    "WORKFLOW_CANCEL",
    "USERS_MANAGE",
    "AUDIT_READ",
    "AUDIT_VERIFY",
    "AUDIT_EXPORT",
]
