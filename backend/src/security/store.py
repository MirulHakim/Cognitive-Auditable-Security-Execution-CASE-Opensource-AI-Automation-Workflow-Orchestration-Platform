"""CASE — PostgreSQL storage for identity, sessions, presence and the vault.

All SQL lives here. Callers receive plain dictionaries, never cursors, so the
security services and routes stay independent of psycopg. Every statement is
parameterised; no value is interpolated into SQL.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from ..storage.database import Database

OPERATOR_COLUMNS = (
    "operator_id, display_name, role, email, contact_number, created_at, revoked_at, "
    "completed_tutorials"
)
INVITATION_COLUMNS = (
    "invitation_id, email, role, invited_by, workspace_id, token_hash, created_at, "
    "expires_at, consumed_at, accepted_operator_id, revoked_at"
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def normalize_bot(value: str | None) -> str:
    return str(value or "").strip().lstrip("@").lower()


def display_name_from_email(email: str) -> str:
    local = (email or "").split("@", 1)[0].replace(".", " ").replace("_", " ").strip()
    return " ".join(part.capitalize() for part in local.split()) or "CASE member"


def bootstrap_allows_root_admin(
    *, active_admins: int, initial_admin_email: str, email: str
) -> bool:
    """Zero-SQL first-admin rule.

    While the workspace has no active admin, the first verified Google sign-in
    becomes the root admin. If ``INITIAL_ADMIN_EMAIL`` is configured, only that
    address may claim the role; everyone else falls through to the normal
    invitation-only path.
    """
    if active_admins > 0:
        return False
    expected = (initial_admin_email or "").strip().lower()
    if not expected:
        return True
    return expected == (email or "").strip().lower()


async def _fetchone(conn: AsyncConnection, sql: str, params: Any = None) -> dict[str, Any] | None:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql, params)
        return await cur.fetchone()


async def _fetchall(conn: AsyncConnection, sql: str, params: Any = None) -> list[dict[str, Any]]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql, params)
        return await cur.fetchall()


def public_operator(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["operator_id"],
        "displayName": row["display_name"],
        "email": row["email"],
        "role": row["role"],
        "revokedAt": row["revoked_at"].isoformat() if row.get("revoked_at") else None,
        # Section keys whose first-time walkthrough this account has already
        # finished or skipped. Used by the dashboard to stop re-opening it.
        "completedTutorials": [
            key for key in (row.get("completed_tutorials") or []) if isinstance(key, str)
        ],
    }


def public_invitation(row: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    at = now or _utcnow()
    status = invitation_status(row, at)
    return {
        "invitationId": str(row["invitation_id"]),
        "email": row["email"],
        "role": row["role"],
        "invitedBy": row.get("invited_by"),
        "createdAt": row["created_at"].isoformat(),
        "expiresAt": row["expires_at"].isoformat(),
        "consumedAt": row["consumed_at"].isoformat() if row.get("consumed_at") else None,
        "acceptedOperatorId": row.get("accepted_operator_id"),
        "revokedAt": row["revoked_at"].isoformat() if row.get("revoked_at") else None,
        "status": status,
    }


def invitation_status(row: dict[str, Any], now: datetime | None = None) -> str:
    at = now or _utcnow()
    if row.get("consumed_at"):
        return "ACCEPTED"
    if row.get("revoked_at"):
        return "REVOKED"
    if row["expires_at"] <= at:
        return "EXPIRED"
    return "PENDING"


class SecurityStore:
    def __init__(self, database: Database) -> None:
        self._db = database

    # ------------------------------------------------------------------
    # Operators
    # ------------------------------------------------------------------

    async def get_operator(self, operator_id: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await _fetchone(conn, f"SELECT {OPERATOR_COLUMNS} FROM operators WHERE operator_id = %s", (operator_id,))
        return dict(row) if row else None

    async def get_operator_by_email(self, email: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn, f"SELECT {OPERATOR_COLUMNS} FROM operators WHERE lower(email) = lower(%s)", (email,)
            )
        return dict(row) if row else None

    async def resolve_operator(self, identifier: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                f"SELECT {OPERATOR_COLUMNS} FROM operators "
                "WHERE operator_id = %s OR lower(email) = lower(%s) LIMIT 1",
                (identifier, identifier),
            )
        return dict(row) if row else None

    async def list_operators(self) -> list[dict[str, Any]]:
        async with self._db.connection() as conn:
            rows = await _fetchall(
                conn,
                f"SELECT {OPERATOR_COLUMNS} FROM operators "
                "ORDER BY revoked_at NULLS FIRST, display_name",
            )
        return [dict(row) for row in rows]

    async def count_operators(self) -> int:
        async with self._db.connection() as conn:
            row = await _fetchone(conn, "SELECT count(*) AS n FROM operators")
        return int(row["n"]) if row else 0

    async def create_operator(
        self, *, email: str, display_name: str, role: str, operator_id: str | None = None
    ) -> dict[str, Any]:
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                f"INSERT INTO operators (operator_id, display_name, role, email) "
                f"VALUES (%s, %s, %s, %s) RETURNING {OPERATOR_COLUMNS}",
                (operator_id or str(uuid4()), display_name, role, email),
            )
        assert row is not None
        return dict(row)

    async def complete_tutorial(self, operator_id: str, section: str) -> list[str] | None:
        """Append `section` once and return the account's full completed list.

        The append happens in a single UPDATE, so concurrent requests from two
        tabs cannot lose each other's key, and `?` skips a duplicate instead of
        reordering the array. Returns None when the account no longer exists.
        """
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                "UPDATE operators "
                "   SET completed_tutorials = CASE "
                "         WHEN completed_tutorials ? %s THEN completed_tutorials "
                "         ELSE completed_tutorials || to_jsonb(%s::text) "
                "       END "
                " WHERE operator_id = %s "
                "RETURNING completed_tutorials",
                (section, section, operator_id),
            )
        if row is None:
            return None
        return [key for key in (row.get("completed_tutorials") or []) if isinstance(key, str)]

    async def set_role(self, operator_id: str, role: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                f"UPDATE operators SET role = %s WHERE operator_id = %s RETURNING {OPERATOR_COLUMNS}",
                (role, operator_id),
            )
        return dict(row) if row else None

    async def revoke_operator(self, operator_id: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                f"UPDATE operators SET revoked_at = now() "
                f"WHERE operator_id = %s AND revoked_at IS NULL RETURNING {OPERATOR_COLUMNS}",
                (operator_id,),
            )
        return dict(row) if row else None

    async def restore_operator(
        self, operator_id: str, *, display_name: str, email: str, role: str
    ) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                "UPDATE operators SET revoked_at = NULL, display_name = %s, email = %s, role = %s "
                f"WHERE operator_id = %s RETURNING {OPERATOR_COLUMNS}",
                (display_name, email, role, operator_id),
            )
        return dict(row) if row else None

    async def update_profile(
        self,
        operator_id: str,
        *,
        display_name: str | None,
        contact_number: str | None,
        contact_provided: bool = False,
    ) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                "UPDATE operators SET "
                "display_name = COALESCE(%s, display_name), "
                "contact_number = CASE WHEN %s THEN %s ELSE contact_number END "
                f"WHERE operator_id = %s RETURNING {OPERATOR_COLUMNS}",
                (display_name, contact_provided, contact_number, operator_id),
            )
        return dict(row) if row else None

    async def get_profile(self, operator_id: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                "SELECT o.operator_id, o.display_name, o.email, o.role, o.contact_number, "
                "       a.theme_preference "
                "  FROM operators o LEFT JOIN auth_accounts a ON a.operator_id = o.operator_id "
                " WHERE o.operator_id = %s",
                (operator_id,),
            )
        return dict(row) if row else None

    async def set_theme_preference(self, operator_id: str, theme: str) -> bool:
        async with self._db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE auth_accounts SET theme_preference = %s WHERE operator_id = %s",
                    (theme, operator_id),
                )
                return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Google identity
    # ------------------------------------------------------------------

    async def find_account_by_google_sub(self, google_sub: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                "SELECT a.account_id, a.operator_id, a.google_sub, a.email, "
                "       o.display_name, o.role, o.revoked_at "
                "  FROM auth_accounts a JOIN operators o ON o.operator_id = a.operator_id "
                " WHERE a.google_sub = %s",
                (google_sub,),
            )
        return dict(row) if row else None

    async def bootstrap_root_admin(
        self,
        *,
        google_sub: str,
        email: str,
        display_name: str,
        workspace_id: str,
        initial_admin_email: str = "",
    ) -> dict[str, Any] | None:
        """Create or promote the first admin atomically.

        Returns None when an active admin already exists, when the configured
        allow-list does not match, or when the Google identity is already bound
        to a different operator. A concurrent first sign-in is serialised by the
        transaction advisory lock, so exactly one admin can be created.
        """
        async with self._db.transaction() as tx:
            await tx.execute("SELECT pg_advisory_xact_lock(hashtext('case:root_admin'))")
            admins = await _fetchone(
                tx,
                "SELECT count(*) AS n FROM operators "
                " WHERE role = 'admin' AND revoked_at IS NULL",
            )
            if not bootstrap_allows_root_admin(
                active_admins=int(admins["n"]) if admins else 0,
                initial_admin_email=initial_admin_email,
                email=email,
            ):
                return None

            # Never let a first sign-in steal an identity bound to another row.
            linked = await _fetchone(
                tx, "SELECT operator_id FROM auth_accounts WHERE google_sub = %s", (google_sub,)
            )
            now = _utcnow()
            existing = await _fetchone(
                tx,
                f"SELECT {OPERATOR_COLUMNS} FROM operators "
                " WHERE lower(email) = lower(%s) FOR UPDATE",
                (email,),
            )
            if existing is not None:
                if existing.get("revoked_at") is not None:
                    return None
                if linked is not None and str(linked["operator_id"]) != str(existing["operator_id"]):
                    return None
                operator = await _fetchone(
                    tx,
                    "UPDATE operators SET role = 'admin', display_name = %s "
                    f" WHERE operator_id = %s RETURNING {OPERATOR_COLUMNS}",
                    (display_name or existing["display_name"], existing["operator_id"]),
                )
            else:
                operator = await _fetchone(
                    tx,
                    "INSERT INTO operators (operator_id, display_name, role, email, created_at) "
                    f"VALUES (%s, %s, 'admin', %s, %s) RETURNING {OPERATOR_COLUMNS}",
                    (str(uuid4()), display_name or display_name_from_email(email), email, now),
                )
            assert operator is not None
            await tx.execute(
                "INSERT INTO auth_accounts (account_id, operator_id, google_sub, email, email_verified, "
                "                            created_at, last_login_at, last_seen_at, is_online) "
                "VALUES (%s, %s, %s, %s, TRUE, %s, %s, %s, TRUE) "
                "ON CONFLICT (operator_id) DO UPDATE SET google_sub = EXCLUDED.google_sub, "
                "    email = EXCLUDED.email, last_login_at = EXCLUDED.last_login_at, "
                "    last_seen_at = EXCLUDED.last_seen_at, is_online = TRUE",
                (str(uuid4()), operator["operator_id"], google_sub, email, now, now, now),
            )
            return dict(operator)

    async def link_account(self, *, google_sub: str, operator_id: str, email: str) -> dict[str, Any] | None:
        async with self._db.transaction() as tx:
            existing = await _fetchone(
                tx, "SELECT operator_id FROM auth_accounts WHERE google_sub = %s FOR UPDATE", (google_sub,)
            )
            if existing is not None:
                if existing["operator_id"] != operator_id:
                    return None
                operator = await _fetchone(
                    tx, f"SELECT {OPERATOR_COLUMNS} FROM operators WHERE operator_id = %s", (operator_id,)
                )
                return dict(operator) if operator else None
            now = _utcnow()
            await tx.execute(
                "INSERT INTO auth_accounts (account_id, operator_id, google_sub, email, email_verified, "
                "                            created_at, last_login_at, last_seen_at, is_online) "
                "VALUES (%s, %s, %s, %s, TRUE, %s, %s, %s, TRUE) "
                "ON CONFLICT (operator_id) DO UPDATE SET google_sub = EXCLUDED.google_sub, "
                "    email = EXCLUDED.email, last_login_at = EXCLUDED.last_login_at, "
                "    last_seen_at = EXCLUDED.last_seen_at, is_online = TRUE",
                (str(uuid4()), operator_id, google_sub, email, now, now, now),
            )
            operator = await _fetchone(
                tx, f"SELECT {OPERATOR_COLUMNS} FROM operators WHERE operator_id = %s", (operator_id,)
            )
        return dict(operator) if operator else None

    async def touch_account(self, *, google_sub: str, email: str) -> None:
        now = _utcnow()
        async with self._db.connection() as conn:
            await conn.execute(
                "UPDATE auth_accounts SET last_login_at = %s, last_seen_at = %s, is_online = TRUE, "
                "       email = %s WHERE google_sub = %s",
                (now, now, email, google_sub),
            )

    # ------------------------------------------------------------------
    # Refresh tokens
    # ------------------------------------------------------------------

    async def create_refresh_token(self, *, token_hash: str, operator_id: str, expires_at: datetime) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                "INSERT INTO auth_refresh_tokens (token_id, operator_id, token_hash, expires_at) "
                "VALUES (%s, %s, %s, %s)",
                (str(uuid4()), operator_id, token_hash, expires_at),
            )

    async def rotate_refresh_token(
        self,
        *,
        old_hash: str,
        new_hash: str,
        new_expires_at: datetime,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Return {status: ok|missing|expired|reuse, operator_id}."""
        at = now or _utcnow()
        async with self._db.transaction() as tx:
            row = await _fetchone(
                tx,
                "SELECT token_id, operator_id, expires_at, revoked_at FROM auth_refresh_tokens "
                " WHERE token_hash = %s FOR UPDATE",
                (old_hash,),
            )
            if row is None:
                return {"status": "missing"}
            if row["revoked_at"] is not None:
                await tx.execute(
                    "UPDATE auth_refresh_tokens SET revoked_at = %s "
                    " WHERE operator_id = %s AND revoked_at IS NULL",
                    (at, row["operator_id"]),
                )
                return {"status": "reuse", "operator_id": row["operator_id"]}
            if row["expires_at"] <= at:
                await tx.execute(
                    "UPDATE auth_refresh_tokens SET revoked_at = %s WHERE token_id = %s",
                    (at, row["token_id"]),
                )
                return {"status": "expired"}
            await tx.execute(
                "UPDATE auth_refresh_tokens SET revoked_at = %s WHERE token_id = %s",
                (at, row["token_id"]),
            )
            await tx.execute(
                "INSERT INTO auth_refresh_tokens (token_id, operator_id, token_hash, expires_at) "
                "VALUES (%s, %s, %s, %s)",
                (str(uuid4()), row["operator_id"], new_hash, new_expires_at),
            )
            return {"status": "ok", "operator_id": row["operator_id"]}

    async def revoke_refresh_token(self, token_hash: str) -> str | None:
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                "UPDATE auth_refresh_tokens SET revoked_at = now() "
                " WHERE token_hash = %s AND revoked_at IS NULL RETURNING operator_id",
                (token_hash,),
            )
        return str(row["operator_id"]) if row else None

    async def purge_credentials(self, operator_id: str) -> dict[str, int]:
        """Delete Google links and refresh tokens, keeping the operator row."""
        async with self._db.transaction() as tx:
            accounts = await _fetchone(
                tx, "SELECT count(*) AS n FROM auth_accounts WHERE operator_id = %s", (operator_id,)
            )
            tokens = await _fetchone(
                tx,
                "SELECT count(*) AS n FROM auth_refresh_tokens WHERE operator_id = %s AND revoked_at IS NULL",
                (operator_id,),
            )
            await tx.execute("DELETE FROM auth_accounts WHERE operator_id = %s", (operator_id,))
            await tx.execute("DELETE FROM auth_refresh_tokens WHERE operator_id = %s", (operator_id,))
        return {"accounts": int(accounts["n"]) if accounts else 0, "tokens": int(tokens["n"]) if tokens else 0}

    async def delete_operator(self, operator_id: str) -> dict[str, Any]:
        """Permanently remove a member but keep history via ON DELETE SET NULL."""
        async with self._db.transaction() as tx:
            target = await _fetchone(
                tx, "SELECT operator_id FROM operators WHERE operator_id = %s FOR UPDATE", (operator_id,)
            )
            if target is None:
                return {"deleted": False, "accounts": 0, "refreshTokens": 0, "invitationsUnlinked": 0}
            accounts = await _fetchone(
                tx, "SELECT count(*) AS n FROM auth_accounts WHERE operator_id = %s", (operator_id,)
            )
            tokens = await _fetchone(
                tx, "SELECT count(*) AS n FROM auth_refresh_tokens WHERE operator_id = %s", (operator_id,)
            )
            unlinked = await _fetchone(
                tx,
                "SELECT count(*) AS n FROM auth_invitations "
                " WHERE invited_by = %s OR accepted_operator_id = %s",
                (operator_id, operator_id),
            )
            await tx.execute(
                "UPDATE auth_invitations SET invited_by = NULL WHERE invited_by = %s", (operator_id,)
            )
            await tx.execute(
                "UPDATE auth_invitations SET accepted_operator_id = NULL WHERE accepted_operator_id = %s",
                (operator_id,),
            )
            await tx.execute("DELETE FROM operators WHERE operator_id = %s", (operator_id,))
        return {
            "deleted": True,
            "accounts": int(accounts["n"]) if accounts else 0,
            "refreshTokens": int(tokens["n"]) if tokens else 0,
            "invitationsUnlinked": int(unlinked["n"]) if unlinked else 0,
        }

    # ------------------------------------------------------------------
    # Invitations
    # ------------------------------------------------------------------

    async def create_invitation(
        self,
        *,
        email: str,
        role: str,
        invited_by: str,
        workspace_id: str,
        token_hash: str,
        expires_at: datetime,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        at = now or _utcnow()
        async with self._db.transaction() as tx:
            # Only one live link per address: a re-invite replaces the old one.
            await tx.execute(
                "UPDATE auth_invitations SET revoked_at = %s "
                " WHERE lower(email) = lower(%s) AND consumed_at IS NULL AND revoked_at IS NULL",
                (at, email),
            )
            row = await _fetchone(
                tx,
                "INSERT INTO auth_invitations (invitation_id, email, role, invited_by, workspace_id, "
                "                               token_hash, created_at, expires_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                f"RETURNING {INVITATION_COLUMNS}",
                (str(uuid4()), email, role, invited_by, workspace_id, token_hash, at, expires_at),
            )
        assert row is not None
        return dict(row)

    async def find_invitation(self, invitation_id: str) -> dict[str, Any] | None:
        try:
            UUID(invitation_id)
        except ValueError:
            return None
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn, f"SELECT {INVITATION_COLUMNS} FROM auth_invitations WHERE invitation_id = %s",
                (invitation_id,),
            )
        return dict(row) if row else None

    async def list_invitations(self, limit: int = 200) -> list[dict[str, Any]]:
        async with self._db.connection() as conn:
            rows = await _fetchall(
                conn,
                f"SELECT {INVITATION_COLUMNS} FROM auth_invitations ORDER BY created_at DESC LIMIT %s",
                (limit,),
            )
        return [dict(row) for row in rows]

    async def revoke_invitation(self, invitation_id: str) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                "UPDATE auth_invitations SET revoked_at = now() "
                " WHERE invitation_id = %s AND consumed_at IS NULL AND revoked_at IS NULL",
                (invitation_id,),
            )

    async def withdraw_invitation(self, invitation_id: str, at: datetime) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                "UPDATE auth_invitations SET revoked_at = %s "
                " WHERE invitation_id = %s AND consumed_at IS NULL AND revoked_at IS NULL "
                f"RETURNING {INVITATION_COLUMNS}",
                (at, invitation_id),
            )
        return dict(row) if row else None

    async def claim_invitation(
        self, *, token_hash: str, workspace_id: str, now: datetime | None = None
    ) -> dict[str, Any]:
        """Consume a magic link and create the operator atomically.

        Returns {status: ok|invalid|expired|consumed|revoked|email_taken, ...}.
        """
        at = now or _utcnow()
        async with self._db.transaction() as tx:
            row = await _fetchone(
                tx,
                f"SELECT {INVITATION_COLUMNS} FROM auth_invitations WHERE token_hash = %s FOR UPDATE",
                (token_hash,),
            )
            if row is None or str(row["workspace_id"]) != str(workspace_id):
                return {"status": "invalid"}
            if row["consumed_at"] is not None:
                return {"status": "consumed"}
            if row["revoked_at"] is not None:
                return {"status": "revoked"}
            if row["expires_at"] <= at:
                return {"status": "expired"}

            existing = await _fetchone(
                tx, "SELECT operator_id, revoked_at FROM operators WHERE lower(email) = lower(%s)", (row["email"],)
            )
            if existing is not None:
                return {"status": "email_taken"}

            operator = await _fetchone(
                tx,
                "INSERT INTO operators (operator_id, display_name, role, email) "
                f"VALUES (%s, %s, %s, %s) RETURNING {OPERATOR_COLUMNS}",
                (str(uuid4()), display_name_from_email(row["email"]), row["role"], row["email"]),
            )
            assert operator is not None
            await tx.execute(
                "UPDATE auth_invitations SET consumed_at = %s, accepted_operator_id = %s "
                " WHERE invitation_id = %s",
                (at, operator["operator_id"], row["invitation_id"]),
            )
            row = dict(row, consumed_at=at, accepted_operator_id=operator["operator_id"])
        return {"status": "ok", "invitation": dict(row), "operator": dict(operator)}

    # ------------------------------------------------------------------
    # Presence
    # ------------------------------------------------------------------

    async def touch_presence(self, operator_id: str, at: datetime | None = None) -> None:
        at = at or _utcnow()
        async with self._db.connection() as conn:
            await conn.execute(
                "UPDATE auth_accounts SET last_seen_at = %s, is_online = TRUE "
                " WHERE operator_id = %s AND (last_seen_at IS NULL OR last_seen_at < %s)",
                (at, operator_id, at - timedelta(seconds=30)),
            )

    async def set_presence_offline(self, operator_id: str) -> None:
        async with self._db.connection() as conn:
            await conn.execute(
                "UPDATE auth_accounts SET is_online = FALSE WHERE operator_id = %s", (operator_id,)
            )

    async def list_presence(self) -> list[dict[str, Any]]:
        async with self._db.connection() as conn:
            rows = await _fetchall(
                conn,
                "SELECT o.operator_id, o.display_name, o.role, a.last_seen_at, "
                "       COALESCE(a.is_online, FALSE) AS is_online "
                "  FROM operators o LEFT JOIN auth_accounts a ON a.operator_id = o.operator_id "
                " WHERE o.revoked_at IS NULL ORDER BY o.display_name",
            )
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Integration vault
    # ------------------------------------------------------------------

    async def list_vault_entries(self, operator_id: str) -> list[dict[str, Any]]:
        """Connection metadata only: provider, safe label, timestamp. Never the envelope."""
        async with self._db.connection() as conn:
            rows = await _fetchall(
                conn,
                "SELECT provider, scope_label, updated_at FROM auth_vault_secrets "
                " WHERE operator_id = %s",
                (operator_id,),
            )
        return [dict(row) for row in rows]

    async def find_vault_secret(self, operator_id: str, provider: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                "SELECT operator_id, provider, cipher_text, iv, auth_tag, created_at, updated_at "
                "  FROM auth_vault_secrets WHERE operator_id = %s AND provider = %s",
                (operator_id, provider),
            )
        return dict(row) if row else None

    @asynccontextmanager
    async def _session(self, session: AsyncConnection | None) -> AsyncIterator[AsyncConnection]:
        if session is None:
            async with self._db.transaction() as tx:
                yield tx
        else:
            yield session

    async def upsert_vault_secret(
        self,
        *,
        operator_id: str,
        provider: str,
        cipher_text: str,
        iv: str,
        auth_tag: str,
        scope_label: str | None = None,
        at: datetime | None = None,
        session: AsyncConnection | None = None,
    ) -> datetime:
        at = at or _utcnow()
        async with self._session(session) as tx:
            row = await _fetchone(
                tx,
                "INSERT INTO auth_vault_secrets (operator_id, provider, cipher_text, iv, auth_tag, "
                "                                 scope_label, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (operator_id, provider) DO UPDATE "
                "   SET cipher_text = EXCLUDED.cipher_text, iv = EXCLUDED.iv, "
                "       auth_tag = EXCLUDED.auth_tag, scope_label = EXCLUDED.scope_label, "
                "       updated_at = EXCLUDED.updated_at "
                "RETURNING updated_at",
                (operator_id, provider, cipher_text, iv, auth_tag, scope_label, at, at),
            )
        assert row is not None
        return row["updated_at"]

    async def delete_vault_secret(
        self, operator_id: str, provider: str, session: AsyncConnection | None = None
    ) -> bool:
        async with self._session(session) as tx:
            async with tx.cursor() as cur:
                await cur.execute(
                    "DELETE FROM auth_vault_secrets WHERE operator_id = %s AND provider = %s",
                    (operator_id, provider),
                )
                return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Telegram private-account linking
    # ------------------------------------------------------------------

    async def get_telegram_link(self, operator_id: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                "SELECT operator_id, telegram_user_id, telegram_username, bot_username, "
                "       linked_at, updated_at "
                "  FROM telegram_account_links WHERE operator_id = %s",
                (operator_id,),
            )
        return dict(row) if row else None

    async def create_telegram_link_token(
        self,
        *,
        operator_id: str,
        token_hash: str,
        bot_username: str,
        expires_at: datetime,
    ) -> None:
        async with self._db.transaction() as tx:
            await tx.execute(
                "UPDATE telegram_link_tokens "
                "   SET expires_at = now() "
                " WHERE operator_id = %s AND consumed_at IS NULL AND expires_at > now()",
                (operator_id,),
            )
            await tx.execute(
                "INSERT INTO telegram_link_tokens "
                "  (token_hash, operator_id, bot_username, expires_at) "
                "VALUES (%s, %s, %s, %s)",
                (token_hash, operator_id, bot_username, expires_at),
            )

    async def redeem_telegram_link(
        self,
        *,
        operator_id: str,
        token_hash: str,
        bot_username: str,
        telegram_user_id: int,
        telegram_username: str,
    ) -> str:
        bot = normalize_bot(bot_username)
        if not bot:
            return "INVALID"
        async with self._db.transaction() as tx:
            row = await _fetchone(
                tx,
                "SELECT operator_id, bot_username, expires_at, consumed_at "
                "  FROM telegram_link_tokens WHERE token_hash = %s FOR UPDATE",
                (token_hash,),
            )
            if row is None:
                return "INVALID"
            if str(row["operator_id"]) != str(operator_id):
                return "INVALID"
            if str(row["bot_username"]).lower() != bot:
                return "INVALID"
            if row.get("consumed_at") is not None:
                return "USED"
            if row["expires_at"] <= _utcnow():
                return "EXPIRED"
            other = await _fetchone(
                tx,
                "SELECT operator_id FROM telegram_account_links "
                " WHERE telegram_user_id = %s FOR UPDATE",
                (telegram_user_id,),
            )
            if other is not None and str(other["operator_id"]) != str(operator_id):
                return "ALREADY_LINKED"
            await tx.execute(
                "UPDATE telegram_link_tokens SET consumed_at = now() WHERE token_hash = %s",
                (token_hash,),
            )
            await tx.execute(
                "INSERT INTO telegram_account_links "
                "  (operator_id, telegram_user_id, telegram_username, bot_username, linked_at, updated_at) "
                "VALUES (%s, %s, %s, %s, now(), now()) "
                "ON CONFLICT (operator_id) DO UPDATE "
                "   SET telegram_user_id = EXCLUDED.telegram_user_id, "
                "       telegram_username = EXCLUDED.telegram_username, "
                "       bot_username = EXCLUDED.bot_username, "
                "       linked_at = now(), "
                "       updated_at = now()",
                (operator_id, telegram_user_id, telegram_username, normalize_bot(row["bot_username"])),
            )
        return "OK"

    async def refresh_telegram_link_username(
        self,
        *,
        operator_id: str,
        bot_username: str | None,
        telegram_user_id: int,
        telegram_username: str,
    ) -> bool:
        """Keep a linked account's stored username current after a Telegram rename."""
        bot = normalize_bot(bot_username)
        if not bot or not telegram_username:
            return False
        async with self._db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE telegram_account_links "
                    "   SET telegram_username = %s, updated_at = now() "
                    " WHERE operator_id = %s AND telegram_user_id = %s "
                    "   AND lower(bot_username) = %s "
                    "   AND telegram_username <> %s",
                    (
                        telegram_username,
                        operator_id,
                        telegram_user_id,
                        bot,
                        telegram_username,
                    ),
                )
                return cur.rowcount > 0

    async def find_telegram_link_by_username(
        self, bot_username: str, username: str
    ) -> dict[str, Any] | None:
        bot = normalize_bot(bot_username)
        if not bot or not username:
            return None
        async with self._db.connection() as conn:
            row = await _fetchone(
                conn,
                "SELECT l.operator_id, l.telegram_user_id, l.telegram_username, "
                "       l.bot_username, l.linked_at, l.updated_at "
                "  FROM telegram_account_links l "
                "  JOIN operators o ON o.operator_id = l.operator_id "
                " WHERE lower(l.bot_username) = %s AND l.telegram_username = %s "
                "   AND o.revoked_at IS NULL",
                (bot, username.strip().lstrip("@").lower()),
            )
        return dict(row) if row else None

    async def revoke_telegram_link(
        self, operator_id: str, session: AsyncConnection | None = None
    ) -> bool:
        async with self._session(session) as tx:
            async with tx.cursor() as cur:
                await cur.execute(
                    "DELETE FROM telegram_account_links WHERE operator_id = %s",
                    (operator_id,),
                )
                deleted = cur.rowcount > 0
                await cur.execute(
                    "DELETE FROM telegram_link_tokens WHERE operator_id = %s",
                    (operator_id,),
                )
        return deleted


__all__ = [
    "SecurityStore",
    "public_operator",
    "public_invitation",
    "invitation_status",
    "display_name_from_email",
    "bootstrap_allows_root_admin",
    "OPERATOR_COLUMNS",
    "INVITATION_COLUMNS",
]
