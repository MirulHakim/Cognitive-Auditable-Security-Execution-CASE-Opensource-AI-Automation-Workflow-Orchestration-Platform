"""CASE — Layered ingress whitelist engine.

Two allow layers govern whether an incoming Gmail or Telegram sender may start a
workflow:

1. WORKSPACE — organisation-wide rules, managed by ADMINs.
2. PERSONAL  — rules owned by one operator. Operator A's personal rules can
   never authorise a trigger for Operator B: the lookup is scoped by owner.

A rule is either EXACT (a full email address or a Telegram id/handle) or DOMAIN
(Gmail only, e.g. ``@company.com``). Evaluation checks the workspace layer first
and then the caller's own personal layer.

Privacy: audit details and fallback log lines only ever carry
``identifier_hash`` (SHA-256 of the normalised identifier) — never a raw email
address, Telegram username or chat id.

Audit actions used here already exist in ``src/audit/catalogue.py``:
WHITELIST_ADDED, WHITELIST_REMOVED and INGRESS_REJECTED_NOT_WHITELISTED.
``log_pending_mapping`` is the structured fallback for any future action that has
not been catalogued yet.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Optional, Sequence
from uuid import UUID

from psycopg import AsyncConnection
from psycopg import errors as pg_errors
from psycopg.rows import dict_row

from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger, NullAuditLogger
from ..storage.database import Database
from .deps import SecurityError
from .models import CurrentUser, Role
from .tokens import sha256_hex

logger = logging.getLogger(__name__)

SCOPES = ("WORKSPACE", "PERSONAL")
CHANNELS = ("GMAIL", "TELEGRAM")
MATCH_TYPES = ("EXACT", "DOMAIN")

ENTRY_COLUMNS = (
    "id, workspace_id, scope, operator_id, channel, match_type, "
    "identifier_value, identifier_hash, label, created_by, created_at"
)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DOMAIN_RE = re.compile(r"^@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_TELEGRAM_CHAT_ID_RE = re.compile(r"^-?\d{1,20}$")
_TELEGRAM_HANDLE_RE = re.compile(r"^[a-z][a-z0-9_]{2,31}$")

ReasonCode = Literal[
    "ALLOWED_WORKSPACE_EXACT",
    "ALLOWED_WORKSPACE_DOMAIN",
    "ALLOWED_PERSONAL_EXACT",
    "ALLOWED_PERSONAL_DOMAIN",
    "BLOCKED_NOT_WHITELISTED",
    "BLOCKED_INVALID_SENDER",
    "BLOCKED_INVALID_CHANNEL",
    "BLOCKED_GATE_ERROR",
]


class WhitelistValidationError(ValueError):
    """A sender identifier that cannot be stored as a rule."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class IngressDecision:
    allowed: bool
    matched_scope: Optional[str]
    matched_entry_id: Optional[str]
    reason_code: str


class IngressBlocked(Exception):
    """Raised by the gate so the intake path never starts a workflow."""

    def __init__(self, decision: IngressDecision) -> None:
        super().__init__(decision.reason_code)
        self.decision = decision


# ---------------------------------------------------------------------------
# Normalisation and hashing
# ---------------------------------------------------------------------------


def _clean(value: str) -> str:
    return (value or "").strip().lower()


def normalize_identifier(channel: str, match_type: str, identifier: str) -> str:
    """Return the canonical value stored in ``identifier_value``.

    Raises WhitelistValidationError instead of guessing: a malformed rule must be
    rejected at the API, not silently stored in a form that never matches.
    """
    channel = (channel or "").strip().upper()
    match_type = (match_type or "").strip().upper()
    raw = (identifier or "").strip()
    if not raw:
        raise WhitelistValidationError("IDENTIFIER_REQUIRED", "Enter a sender or domain.")
    if channel not in CHANNELS:
        raise WhitelistValidationError("INVALID_CHANNEL", "Choose Gmail or Telegram.")
    if match_type not in MATCH_TYPES:
        raise WhitelistValidationError("INVALID_MATCH_TYPE", "Choose exact match or domain.")

    if channel == "GMAIL":
        value = _clean(raw)
        if "<" in value and ">" in value:  # "Finance <finance@company.com>"
            value = value[value.rfind("<") + 1 : value.rfind(">")].strip()
        if match_type == "DOMAIN":
            if not value.startswith("@"):
                value = f"@{value}"
            if not _DOMAIN_RE.match(value):
                raise WhitelistValidationError(
                    "INVALID_GMAIL_DOMAIN", "Use a domain like @company.com."
                )
            return value
        if len(value) > 254 or not _EMAIL_RE.match(value):
            raise WhitelistValidationError(
                "INVALID_GMAIL_ADDRESS", "Enter a full email address, e.g. name@company.com."
            )
        return value

    # Telegram: DOMAIN is not meaningful, and usernames/chat ids are exact.
    if match_type == "DOMAIN":
        raise WhitelistValidationError(
            "DOMAIN_NOT_SUPPORTED", "Domain rules are only available for Gmail."
        )
    value = _clean(raw).lstrip("@")
    if value.startswith("tg:"):
        value = value[3:].strip().lstrip("@")
    if not (_TELEGRAM_CHAT_ID_RE.match(value) or _TELEGRAM_HANDLE_RE.match(value)):
        raise WhitelistValidationError(
            "INVALID_TELEGRAM_ID", "Enter a numeric chat id or a username (3-32 characters)."
        )
    return value


def normalize_sender(channel: str, sender_identifier: str) -> tuple[str, Optional[str]]:
    """Return ``(identifier, gmail_domain)`` for an inbound sender.

    Unlike normalize_identifier this accepts whatever the channel supplied; a
    value that cannot be normalised simply never matches a stored rule.
    """
    channel = (channel or "").strip().upper()
    raw = (sender_identifier or "").strip()
    if channel == "GMAIL":
        value = _clean(raw)
        if "<" in value and ">" in value:
            value = value[value.rfind("<") + 1 : value.rfind(">")].strip()
        domain = f"@{value.rsplit('@', 1)[1]}" if "@" in value else None
        return value, domain
    value = _clean(raw).lstrip("@")
    # The standardisation layer names a Telegram sender "tg:<id>" and an AI
    # answer can copy that form. The whitelist stores the bare id or handle, so
    # drop the channel prefix before comparing.
    if value.startswith("tg:"):
        value = value[3:].strip().lstrip("@")
    return value, None


def identifier_hash(channel: str, sender_identifier: str) -> str:
    """SHA-256 of the normalised sender — the only form audit may record."""
    try:
        value, _ = normalize_sender(channel, sender_identifier)
    except Exception:  # defensive: hashing must never fail on odd input
        value = _clean(sender_identifier)
    return sha256_hex(value)


def public_entry(row: dict[str, Any]) -> dict[str, Any]:
    created_at = row.get("created_at")
    return {
        "id": str(row["id"]),
        "scope": row["scope"],
        "channel": row["channel"],
        "matchType": row["match_type"],
        "identifier": row["identifier_value"],
        "label": row.get("label"),
        "createdBy": str(row["created_by"]),
        "createdAt": created_at.isoformat() if isinstance(created_at, datetime) else str(created_at),
    }


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


async def _fetchone(
    conn: AsyncConnection, sql: str, params: Any = None
) -> dict[str, Any] | None:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql, params)
        return await cur.fetchone()


async def _fetchall(
    conn: AsyncConnection, sql: str, params: Any = None
) -> list[dict[str, Any]]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql, params)
        return await cur.fetchall()


class WhitelistStore:
    """All whitelist SQL lives here; callers receive plain dictionaries."""

    def __init__(self, database: Database) -> None:
        self._db = database

    async def list_for(
        self, workspace_id: str, operator_id: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        async with self._db.connection() as conn:
            workspace_rows = await _fetchall(
                conn,
                f"SELECT {ENTRY_COLUMNS} FROM ingress_whitelist_entries "
                " WHERE workspace_id = %s AND scope = 'WORKSPACE' "
                " ORDER BY created_at DESC",
                (workspace_id,),
            )
            personal_rows = await _fetchall(
                conn,
                f"SELECT {ENTRY_COLUMNS} FROM ingress_whitelist_entries "
                " WHERE workspace_id = %s AND scope = 'PERSONAL' AND operator_id = %s "
                " ORDER BY created_at DESC",
                (workspace_id, operator_id),
            )
        return [dict(row) for row in workspace_rows], [dict(row) for row in personal_rows]

    async def matching_rules(
        self, workspace_id: str, operator_id: str, channel: str
    ) -> list[dict[str, Any]]:
        """Workspace rules plus only this operator's personal rules.

        The owner predicate is the isolation boundary; a caller cannot widen it
        by passing another operator's id.
        """
        async with self._db.connection() as conn:
            rows = await _fetchall(
                conn,
                f"SELECT {ENTRY_COLUMNS} FROM ingress_whitelist_entries "
                " WHERE workspace_id = %s AND channel = %s "
                "   AND (scope = 'WORKSPACE' "
                "        OR (scope = 'PERSONAL' AND operator_id = %s)) "
                " ORDER BY CASE scope WHEN 'WORKSPACE' THEN 0 ELSE 1 END, created_at",
                (workspace_id, channel, operator_id),
            )
        return [dict(row) for row in rows]

    async def get(self, entry_id: str, workspace_id: str) -> dict[str, Any] | None:
        try:
            UUID(entry_id)
        except (ValueError, AttributeError):
            return None
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                f"SELECT {ENTRY_COLUMNS} FROM ingress_whitelist_entries "
                " WHERE id = %s AND workspace_id = %s",
                (entry_id, workspace_id),
            )
        return dict(row) if row else None

    async def create(
        self,
        *,
        workspace_id: str,
        scope: str,
        operator_id: str | None,
        channel: str,
        match_type: str,
        identifier_value: str,
        identifier_hash_value: str,
        label: str | None,
        created_by: str,
        session: AsyncConnection | None = None,
    ) -> dict[str, Any]:
        sql = (
            "INSERT INTO ingress_whitelist_entries "
            " (workspace_id, scope, operator_id, channel, match_type, "
            "  identifier_value, identifier_hash, label, created_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
            f"RETURNING {ENTRY_COLUMNS}"
        )
        params = (
            workspace_id,
            scope,
            operator_id,
            channel,
            match_type,
            identifier_value,
            identifier_hash_value,
            label,
            created_by,
        )
        if session is not None:
            row = await _fetchone(session, sql, params)
        else:
            async with self._db.transaction() as tx:
                row = await _fetchone(tx, sql, params)
        assert row is not None
        return dict(row)

    async def delete(
        self,
        entry_id: str,
        workspace_id: str,
        session: AsyncConnection | None = None,
    ) -> dict[str, Any] | None:
        sql = (
            "DELETE FROM ingress_whitelist_entries "
            " WHERE id = %s AND workspace_id = %s "
            f"RETURNING {ENTRY_COLUMNS}"
        )
        if session is not None:
            return await _fetchone(session, sql, (entry_id, workspace_id))
        async with self._db.transaction() as tx:
            return await _fetchone(tx, sql, (entry_id, workspace_id))


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def _rule_matches(row: dict[str, Any], value: str, domain: str | None) -> bool:
    if row["match_type"] == "EXACT":
        return row["identifier_value"] == value
    return domain is not None and row["identifier_value"] == domain


def entry_matches_sender(row: dict[str, Any], channel: str, sender_identifier: str) -> bool:
    """True when an inbound sender matches one stored rule.

    The single matcher shared by `evaluate_ingress`, `evaluate_ingress_identities`
    and per-trigger sender scope (`SPECIFIC_WHITELISTED`), so all of them use one
    normalisation and one comparison.
    """
    value, domain = normalize_sender(channel, sender_identifier)
    if not value:
        return False
    return _rule_matches(row, value, domain)


def entry_matches_any(
    row: dict[str, Any], channel: str, sender_identities: Sequence[str]
) -> bool:
    """True when the sender matches the rule by any one of its identities.

    A Telegram message carries a numeric id and, usually, a username. A stored
    rule may name either, so one matching identity is enough. The match is still
    one rule for one message, never a combination of two identities.
    """
    return any(
        entry_matches_sender(row, channel, identity) for identity in sender_identities
    )


async def evaluate_ingress_identities(
    *,
    store: WhitelistStore,
    workspace_id: str,
    operator_id: str,
    channel: str,
    sender_identities: Sequence[str],
) -> IngressDecision:
    """Decide whether a sender may enter, given all of its identities.

    ``sender_identities`` is ordered most stable first (the primary identity is
    item 0). A rule matches when it matches any one of them; the layers and the
    reason codes are exactly those of the single-identity evaluation. Workspace
    rules are checked first (layer 1), then only this operator's personal rules
    (layer 2). Absence from both is a block.
    """
    channel = (channel or "").strip().upper()
    if channel not in CHANNELS:
        return IngressDecision(False, None, None, "BLOCKED_INVALID_CHANNEL")

    # Normalise once: an unreadable value is dropped, so a message with no
    # readable identity is a block, exactly as before.
    identities = [
        value
        for value in (normalize_sender(channel, str(item or ""))[0] for item in sender_identities)
        if value
    ]
    if not identities:
        return IngressDecision(False, None, None, "BLOCKED_INVALID_SENDER")

    rules = await store.matching_rules(workspace_id, operator_id, channel)

    for row in rules:
        if row.get("scope") != "WORKSPACE" or not entry_matches_any(
            row, channel, identities
        ):
            continue
        suffix = "EXACT" if row["match_type"] == "EXACT" else "DOMAIN"
        return IngressDecision(True, "WORKSPACE", str(row["id"]), f"ALLOWED_WORKSPACE_{suffix}")

    for row in rules:
        # Defence in depth: the query already excludes other operators.
        if row.get("scope") != "PERSONAL" or str(row.get("operator_id")) != str(operator_id):
            continue
        if not entry_matches_any(row, channel, identities):
            continue
        suffix = "EXACT" if row["match_type"] == "EXACT" else "DOMAIN"
        return IngressDecision(True, "PERSONAL", str(row["id"]), f"ALLOWED_PERSONAL_{suffix}")

    return IngressDecision(False, None, None, "BLOCKED_NOT_WHITELISTED")


async def evaluate_ingress(
    *,
    store: WhitelistStore,
    workspace_id: str,
    operator_id: str,
    channel: str,
    sender_identifier: str,
) -> IngressDecision:
    """Decide whether one identifier may enter for this operator.

    The single-value entry point, used where the sender has only one identity
    (a Gmail address, a delivery destination). Ingress with several identities
    calls `evaluate_ingress_identities` directly.
    """
    return await evaluate_ingress_identities(
        store=store,
        workspace_id=workspace_id,
        operator_id=operator_id,
        channel=channel,
        sender_identities=(sender_identifier,),
    )


# ---------------------------------------------------------------------------
# Audit helpers
# ---------------------------------------------------------------------------


def log_pending_mapping(
    action: str,
    *,
    actor: str,
    role: str,
    source: str,
    target: str,
    workspace_id: str,
    correlation_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Structured, PII-free fallback for an action not yet in the catalogue.

    General safety net for a future action: every action emitted today is
    catalogued, so nothing is waiting on it. A new action should be added to
    src/audit/catalogue.py (with a REQUIRED_DETAILS model) rather than left
    here. Callers must only pass identifier_hash, never raw senders.
    """
    logger.warning(
        "audit.mapping_pending action=%s actor=%s role=%s source=%s target=%s "
        "workspace_id=%s correlation_id=%s details=%s",
        action,
        actor,
        role,
        source,
        target,
        workspace_id,
        correlation_id or "-",
        details or {},
    )


async def _write_audit(
    audit: AuditLogger,
    *,
    action: str,
    actor: str,
    role: str,
    source: str,
    target: str,
    workspace_id: str,
    outcome: str,
    details: dict[str, Any],
    execution_id: str | None = None,
    session: AsyncConnection | None = None,
) -> None:
    try:
        catalogued = AuditAction(action)
    except ValueError:
        log_pending_mapping(
            action,
            actor=actor,
            role=role,
            source=source,
            target=target,
            workspace_id=workspace_id,
            correlation_id=execution_id,
            details=details,
        )
        return
    await audit.log_event(
        workspace_id=workspace_id,
        actor=actor,
        role=role,
        action=catalogued.value,
        target=target,
        source=source,
        outcome=outcome,
        details=details,
        execution_id=execution_id,
        session=session,
    )


# ---------------------------------------------------------------------------
# Service (validation, RBAC and audit)
# ---------------------------------------------------------------------------


class WhitelistService:
    def __init__(
        self,
        store: WhitelistStore,
        *,
        audit: AuditLogger | None = None,
        workspace_id: str = "",
    ) -> None:
        self.store = store
        self.audit = audit or NullAuditLogger()
        self.workspace_id = workspace_id

    async def list(self, user: CurrentUser) -> dict[str, Any]:
        workspace_rows, personal_rows = await self.store.list_for(
            self.workspace_id, user.user_id
        )
        return {
            "workspaceEntries": [public_entry(row) for row in workspace_rows],
            "personalEntries": [public_entry(row) for row in personal_rows],
            "canManageWorkspace": user.role is Role.ADMIN,
        }

    async def add(
        self,
        user: CurrentUser,
        *,
        scope: str,
        channel: str,
        match_type: str,
        identifier: str,
        label: str | None = None,
        session: AsyncConnection | None = None,
    ) -> dict[str, Any]:
        scope = (scope or "").strip().upper()
        channel = (channel or "").strip().upper()
        match_type = (match_type or "").strip().upper()

        if scope not in SCOPES:
            raise SecurityError(422, "INVALID_SCOPE", "Choose workspace or personal scope.")
        if scope == "WORKSPACE" and user.role is not Role.ADMIN:
            raise SecurityError(
                403,
                "FORBIDDEN",
                "Only a workspace administrator can manage the general whitelist.",
                {"requiredPermission": "users:manage"},
            )
        if channel not in CHANNELS:
            raise SecurityError(422, "INVALID_CHANNEL", "Choose Gmail or Telegram.")
        if match_type not in MATCH_TYPES:
            raise SecurityError(422, "INVALID_MATCH_TYPE", "Choose exact match or domain.")

        try:
            value = normalize_identifier(channel, match_type, identifier)
        except WhitelistValidationError as exc:
            raise SecurityError(
                422, exc.code, exc.message, {"field": "identifier"}
            ) from None

        clean_label = (label or "").strip() or None
        if clean_label is not None and len(clean_label) > 128:
            raise SecurityError(
                422, "INVALID_LABEL", "Labels must be 128 characters or fewer."
            )

        owner_id = user.user_id if scope == "PERSONAL" else None
        digest = sha256_hex(value)
        try:
            row = await self.store.create(
                workspace_id=self.workspace_id,
                scope=scope,
                operator_id=owner_id,
                channel=channel,
                match_type=match_type,
                identifier_value=value,
                identifier_hash_value=digest,
                label=clean_label,
                created_by=user.user_id,
                session=session,
            )
        except pg_errors.UniqueViolation:
            raise SecurityError(
                409,
                "WHITELIST_ENTRY_EXISTS",
                "That sender is already on this whitelist.",
            ) from None

        await _write_audit(
            self.audit,
            action=AuditAction.WHITELIST_ADDED.value,
            actor=user.user_id,
            role=user.audit_role,
            source="WEB_APP",
            target=f"whitelist:{row['id']}",
            workspace_id=self.workspace_id,
            outcome="SUCCESS",
            details={
                "scope": scope,
                "channel": channel,
                "match_type": match_type,
                "identifier_hash": digest,
            },
            session=session,
        )
        return public_entry(row)

    async def remove(
        self,
        user: CurrentUser,
        entry_id: str,
        *,
        session: AsyncConnection | None = None,
    ) -> dict[str, Any]:
        row = await self.store.get(entry_id, self.workspace_id)
        if row is None:
            raise SecurityError(
                404, "WHITELIST_ENTRY_NOT_FOUND", "That whitelist rule no longer exists."
            )

        scope = row["scope"]
        if scope == "WORKSPACE" and user.role is not Role.ADMIN:
            raise SecurityError(
                403,
                "FORBIDDEN",
                "Only a workspace administrator can remove a general whitelist rule.",
                {"requiredPermission": "users:manage"},
            )
        if scope == "PERSONAL" and str(row.get("operator_id")) != str(user.user_id):
            raise SecurityError(
                403, "FORBIDDEN", "You can only remove your own personal whitelist rules."
            )

        deleted = await self.store.delete(entry_id, self.workspace_id, session=session)
        if deleted is None:
            raise SecurityError(
                404, "WHITELIST_ENTRY_NOT_FOUND", "That whitelist rule no longer exists."
            )

        await _write_audit(
            self.audit,
            action=AuditAction.WHITELIST_REMOVED.value,
            actor=user.user_id,
            role=user.audit_role,
            source="WEB_APP",
            target=f"whitelist:{entry_id}",
            workspace_id=self.workspace_id,
            outcome="SUCCESS",
            details={
                "scope": scope,
                "channel": row["channel"],
                "match_type": row["match_type"],
                "identifier_hash": row["identifier_hash"],
            },
            session=session,
        )
        return {"deleted": True, "id": str(entry_id)}

    async def test(
        self, user: CurrentUser, *, channel: str, sender_identifier: str
    ) -> dict[str, Any]:
        decision = await evaluate_ingress(
            store=self.store,
            workspace_id=self.workspace_id,
            operator_id=user.user_id,
            channel=channel,
            sender_identifier=sender_identifier,
        )
        return {
            "allowed": decision.allowed,
            "matchedScope": decision.matched_scope,
            "matchedEntryId": decision.matched_entry_id,
            "reasonCode": decision.reason_code,
        }


# ---------------------------------------------------------------------------
# Intake gate
# ---------------------------------------------------------------------------


class IngressGate:
    """Blocks an unlisted sender before a workflow run is started.

    On a block, the gate emits INGRESS_REJECTED_NOT_WHITELISTED (Pattern C: a
    failed audit write never changes the security decision) carrying only the
    sender's hash, then raises IngressBlocked. A failed evaluation is a block
    too (reason BLOCKED_GATE_ERROR), so an error can never fail open.
    """

    def __init__(
        self,
        store: WhitelistStore,
        *,
        audit: AuditLogger | None = None,
        workspace_id: str = "",
    ) -> None:
        self.store = store
        self.audit = audit or NullAuditLogger()
        self.workspace_id = workspace_id

    async def authorize(
        self,
        *,
        workspace_id: str,
        operator_id: str,
        channel: str,
        sender_identifier: str = "",
        execution_id: str | None = None,
        request_ref: str | None = None,
        sender_identifiers: Sequence[str] | None = None,
    ) -> IngressDecision:
        """Authorise one message for one operator.

        `sender_identifiers` is every identity the message offers, most stable
        first; it defaults to the single `sender_identifier`. The first value is
        the primary identity, and it is the only one the audit hashes. One
        message still gets one decision and one rejection.
        """
        identities = tuple(sender_identifiers or ()) or (sender_identifier,)
        try:
            decision = await evaluate_ingress_identities(
                store=self.store,
                workspace_id=workspace_id,
                operator_id=operator_id,
                channel=channel,
                sender_identities=identities,
            )
        except Exception:
            # FAIL CLOSED: a whitelist lookup that errors or times out must never
            # let a sender in. The sender is treated exactly like a non-match and
            # the rejection below is audited; the cause stays in the log only
            # (a driver error can echo a value from the query).
            logger.warning(
                "ingress gate evaluation failed channel=%s",
                (channel or "")[:64],
            )
            decision = IngressDecision(False, None, None, "BLOCKED_GATE_ERROR")
        if decision.allowed:
            return decision

        details = {
            "channel": (channel or "").strip().upper(),
            "reason_code": decision.reason_code,
            "identifier_hash": identifier_hash(channel, identities[0]),
            "matched_scope": None,
        }
        if request_ref:
            details["request_ref"] = request_ref
        try:
            await _write_audit(
                self.audit,
                action=AuditAction.INGRESS_REJECTED_NOT_WHITELISTED.value,
                actor="system",
                role="SYSTEM",
                source=details["channel"] if details["channel"] in CHANNELS else "SYSTEM",
                target=f"ingress:{details['channel'] or 'UNKNOWN'}",
                workspace_id=workspace_id,
                outcome="FAILURE",
                details=details,
                execution_id=execution_id,
            )
        except Exception:
            logger.warning(
                "ingress audit write failed action=INGRESS_REJECTED_NOT_WHITELISTED"
            )
        raise IngressBlocked(decision)


__all__ = [
    "SCOPES",
    "CHANNELS",
    "MATCH_TYPES",
    "WhitelistValidationError",
    "IngressDecision",
    "IngressBlocked",
    "WhitelistStore",
    "WhitelistService",
    "IngressGate",
    "evaluate_ingress",
    "evaluate_ingress_identities",
    "entry_matches_sender",
    "entry_matches_any",
    "normalize_identifier",
    "normalize_sender",
    "identifier_hash",
    "public_entry",
    "log_pending_mapping",
]
