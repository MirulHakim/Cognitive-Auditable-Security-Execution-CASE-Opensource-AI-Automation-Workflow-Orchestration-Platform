"""CASE — Workspace setup and runtime settings.

The first admin finishes configuration in the browser: workspace identity, the
Ollama endpoint/model and (optionally) the platform SMTP mailbox. This module
owns that contract and the runtime projection the AI client and mailer read.

Secrets are never stored or returned in plaintext:

* encryption/decryption is the single AES-256-GCM implementation in
  ``security/vault.py`` (``SecretVault.seal`` / ``unseal``), bound to this
  workspace with ``workspace_aad``;
* the SMTP credential is proven with the same Gmail STARTTLS + ``login()``
  helper the integration vault uses (``security/verification.py``) before it is
  sealed.

The decrypted projection lives only in process memory (``WorkspaceRuntime``),
is refreshed at startup and after every write, and is never serialised.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx
from psycopg import AsyncConnection
from psycopg.rows import dict_row

from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger, NullAuditLogger
from ..storage.database import Database
from .config import SecuritySettings
from .models import CurrentUser
from .vault import SealedSecret, SecretVault, VaultError, workspace_aad
from .verification import (
    CredentialVerificationError,
    mask_email,
    verify_gmail_app_password,
)

logger = logging.getLogger(__name__)

DEFAULT_WORKSPACE_NAME = "CASE Workspace"
DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "qwen3.5:9b"
DEFAULT_SMTP_HOST = "smtp.gmail.com"
DEFAULT_SMTP_PORT = 587
OLLAMA_TEST_TIMEOUT_SECONDS = 5.0

WORKSPACE_COLUMNS = (
    "workspace_id, workspace_name, ollama_base_url, ollama_model, "
    "ollama_cipher_text, ollama_iv, ollama_auth_tag, "
    "smtp_host, smtp_port, smtp_user, smtp_cipher_text, smtp_iv, smtp_auth_tag, "
    "setup_completed, updated_at"
)


class WorkspaceError(Exception):
    """A stable, user-safe setup failure rendered by the shared envelope."""

    def __init__(
        self, status_code: int, code: str, message: str, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


# ---------------------------------------------------------------------------
# Runtime projection (in-memory only)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WorkspaceRuntime:
    workspace_name: str
    ollama_base_url: str
    ollama_model: str
    ollama_api_key: str | None
    smtp_host: str
    smtp_port: int
    smtp_user: str | None
    smtp_password: str | None

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_user and self.smtp_password and self.smtp_host)


def _env_defaults() -> WorkspaceRuntime:
    return WorkspaceRuntime(
        workspace_name=DEFAULT_WORKSPACE_NAME,
        ollama_base_url=(os.getenv("OLLAMA_BASE_URL") or DEFAULT_OLLAMA_BASE_URL).rstrip("/"),
        ollama_model=(os.getenv("OLLAMA_MODEL") or DEFAULT_OLLAMA_MODEL).strip(),
        ollama_api_key=None,
        smtp_host=(os.getenv("SMTP_HOST") or DEFAULT_SMTP_HOST).strip(),
        smtp_port=int(os.getenv("SMTP_PORT") or DEFAULT_SMTP_PORT),
        smtp_user=None,
        smtp_password=None,
    )


_runtime: WorkspaceRuntime | None = None


def get_runtime() -> WorkspaceRuntime:
    """The process-wide projection; env defaults until the database row loads."""
    global _runtime
    if _runtime is None:
        _runtime = _env_defaults()
    return _runtime


def set_runtime(runtime: WorkspaceRuntime) -> None:
    global _runtime
    _runtime = runtime


def reset_runtime() -> None:
    """Test helper: drop the cached projection back to the env defaults."""
    global _runtime
    _runtime = None


# ---------------------------------------------------------------------------
# Records and validation
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WorkspaceRecord:
    workspace_id: str
    workspace_name: str
    ollama_base_url: str
    ollama_model: str
    ollama_cipher_text: str | None = None
    ollama_iv: str | None = None
    ollama_auth_tag: str | None = None
    smtp_host: str = DEFAULT_SMTP_HOST
    smtp_port: int = DEFAULT_SMTP_PORT
    smtp_user: str | None = None
    smtp_cipher_text: str | None = None
    smtp_iv: str | None = None
    smtp_auth_tag: str | None = None
    setup_completed: bool = False
    updated_at: datetime | None = None


def record_from_row(row: dict[str, Any]) -> WorkspaceRecord:
    return WorkspaceRecord(
        workspace_id=str(row["workspace_id"]),
        workspace_name=row["workspace_name"],
        ollama_base_url=row["ollama_base_url"],
        ollama_model=row["ollama_model"],
        ollama_cipher_text=row.get("ollama_cipher_text"),
        ollama_iv=row.get("ollama_iv"),
        ollama_auth_tag=row.get("ollama_auth_tag"),
        smtp_host=row.get("smtp_host") or DEFAULT_SMTP_HOST,
        smtp_port=int(row.get("smtp_port") or DEFAULT_SMTP_PORT),
        smtp_user=row.get("smtp_user"),
        smtp_cipher_text=row.get("smtp_cipher_text"),
        smtp_iv=row.get("smtp_iv"),
        smtp_auth_tag=row.get("smtp_auth_tag"),
        setup_completed=bool(row.get("setup_completed")),
        updated_at=row.get("updated_at"),
    )


def normalize_base_url(raw: str) -> str:
    """Only http(s) URLs with a host are accepted; no query or fragment."""
    value = (raw or "").strip()
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise WorkspaceError(
            422,
            "INVALID_OLLAMA_URL",
            "Enter a full Ollama URL starting with http:// or https://.",
        )
    if parsed.query or parsed.fragment:
        raise WorkspaceError(
            422, "INVALID_OLLAMA_URL", "The Ollama URL cannot contain a query or fragment."
        )
    path = parsed.path.rstrip("/")
    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))


def _clean_model(raw: str) -> str:
    model = (raw or "").strip()
    if not model:
        raise WorkspaceError(422, "INVALID_OLLAMA_MODEL", "Choose or enter an Ollama model.")
    if len(model) > 120:
        raise WorkspaceError(422, "INVALID_OLLAMA_MODEL", "The model name is too long.")
    return model


def _clean_name(raw: str) -> str:
    name = (raw or "").strip()
    if not name:
        raise WorkspaceError(
            422, "INVALID_WORKSPACE_NAME", "Enter a name for this workspace."
        )
    if len(name) > 120:
        raise WorkspaceError(
            422, "INVALID_WORKSPACE_NAME", "Workspace names are limited to 120 characters."
        )
    return name


def _password_from_envelope(plaintext: str | None) -> str | None:
    """The sealed SMTP plaintext is the vault's JSON {email, app_password}."""
    if not plaintext:
        return None
    try:
        payload = json.loads(plaintext)
    except (TypeError, ValueError):
        return plaintext
    if isinstance(payload, dict) and isinstance(payload.get("app_password"), str):
        return payload["app_password"]
    return plaintext


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


class WorkspaceStore:
    def __init__(self, database: Database) -> None:
        self._db = database

    def transaction(self):
        """One BEGIN ... COMMIT for the settings row and its audit event (Pattern A)."""
        return self._db.transaction()

    async def get(self, workspace_id: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    f"SELECT {WORKSPACE_COLUMNS} FROM workspace_settings WHERE workspace_id = %s",
                    (workspace_id,),
                )
                row = await cur.fetchone()
        return dict(row) if row else None

    async def upsert(
        self, record: WorkspaceRecord, session: AsyncConnection | None = None
    ) -> dict[str, Any]:
        async def _run(tx: AsyncConnection) -> dict[str, Any]:
            async with tx.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "INSERT INTO workspace_settings ("
                    "  workspace_id, workspace_name, ollama_base_url, ollama_model, "
                    "  ollama_cipher_text, ollama_iv, ollama_auth_tag, "
                    "  smtp_host, smtp_port, smtp_user, smtp_cipher_text, smtp_iv, smtp_auth_tag, "
                    "  setup_completed"
                    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (workspace_id) DO UPDATE SET "
                    "  workspace_name = EXCLUDED.workspace_name, "
                    "  ollama_base_url = EXCLUDED.ollama_base_url, "
                    "  ollama_model = EXCLUDED.ollama_model, "
                    "  ollama_cipher_text = EXCLUDED.ollama_cipher_text, "
                    "  ollama_iv = EXCLUDED.ollama_iv, "
                    "  ollama_auth_tag = EXCLUDED.ollama_auth_tag, "
                    "  smtp_host = EXCLUDED.smtp_host, "
                    "  smtp_port = EXCLUDED.smtp_port, "
                    "  smtp_user = EXCLUDED.smtp_user, "
                    "  smtp_cipher_text = EXCLUDED.smtp_cipher_text, "
                    "  smtp_iv = EXCLUDED.smtp_iv, "
                    "  smtp_auth_tag = EXCLUDED.smtp_auth_tag, "
                    "  setup_completed = EXCLUDED.setup_completed, "
                    "  updated_at = NOW() "
                    f"RETURNING {WORKSPACE_COLUMNS}",
                    (
                        record.workspace_id,
                        record.workspace_name,
                        record.ollama_base_url,
                        record.ollama_model,
                        record.ollama_cipher_text,
                        record.ollama_iv,
                        record.ollama_auth_tag,
                        record.smtp_host,
                        record.smtp_port,
                        record.smtp_user,
                        record.smtp_cipher_text,
                        record.smtp_iv,
                        record.smtp_auth_tag,
                        record.setup_completed,
                    ),
                )
                row = await cur.fetchone()
            assert row is not None
            return dict(row)

        if session is not None:
            return await _run(session)
        async with self._db.transaction() as tx:
            return await _run(tx)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class WorkspaceSettingsService:
    def __init__(
        self,
        settings: SecuritySettings,
        store: WorkspaceStore,
        audit: AuditLogger | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.audit = audit or NullAuditLogger()
        self.workspace_id = str(settings.workspace_id)

    async def _save(
        self,
        record: WorkspaceRecord,
        *,
        user: CurrentUser,
        section: str,
        changed_fields: list[str],
    ) -> dict[str, Any]:
        """Persist the row and its audit event in one transaction (Pattern A).

        If the audit write fails the settings change is rolled back, so no
        change can exist without its record. Only setting names are recorded,
        never their values: the list includes an API key and an app password.
        Nothing changed means nothing to record.
        """
        async with self.store.transaction() as tx:
            saved = await self.store.upsert(record, session=tx)
            if changed_fields:
                await self.audit.log_event(
                    workspace_id=self.workspace_id,
                    actor=user.user_id,
                    role=user.audit_role,
                    action=AuditAction.WORKSPACE_SETTINGS_UPDATED.value,
                    target=f"workspace:{self.workspace_id}",
                    source="WEB_APP",
                    outcome="SUCCESS",
                    details={"section": section, "changed_fields": changed_fields},
                    execution_id=None,
                    session=tx,
                )
        return saved

    # -- crypto -------------------------------------------------------

    def _cipher(self) -> SecretVault:
        if not self.settings.vault_master_key:
            raise WorkspaceError(
                503,
                "VAULT_NOT_CONFIGURED",
                "VAULT_MASTER_KEY is not configured, so secrets cannot be encrypted.",
            )
        try:
            return SecretVault(self.settings.vault_master_key)
        except VaultError as exc:
            raise WorkspaceError(503, "VAULT_NOT_CONFIGURED", str(exc)) from None

    def _seal(self, plaintext: str, purpose: str) -> SealedSecret:
        return self._cipher().seal(
            plaintext, aad=workspace_aad(self.workspace_id, purpose)
        )

    def _unseal(
        self, cipher_text: str | None, iv: str | None, auth_tag: str | None, purpose: str
    ) -> str | None:
        if not (cipher_text and iv and auth_tag):
            return None
        try:
            return self._cipher().unseal(
                SealedSecret(cipher_text=cipher_text, iv=iv, auth_tag=auth_tag),
                aad=workspace_aad(self.workspace_id, purpose),
            )
        except (VaultError, WorkspaceError):
            # A rotated master key must not take the whole app down; the admin
            # can re-enter the secret from Workspace Settings.
            logger.warning("workspace.settings secret could not be decrypted purpose=%s", purpose)
            return None

    # -- reads --------------------------------------------------------

    async def status(self) -> dict[str, Any]:
        row = await self.store.get(self.workspace_id)
        if row is None:
            runtime = get_runtime()
            return {
                "setupCompleted": False,
                "workspaceId": self.workspace_id,
                "workspaceName": runtime.workspace_name,
                "ollamaBaseUrl": runtime.ollama_base_url,
                "ollamaModel": runtime.ollama_model,
                "ollamaHasToken": False,
                "smtpConfigured": False,
                "smtpUserMasked": None,
            }
        record = record_from_row(row)
        return self._public_status(record)

    def _public_status(self, record: WorkspaceRecord) -> dict[str, Any]:
        return {
            "setupCompleted": record.setup_completed,
            "workspaceId": record.workspace_id,
            "workspaceName": record.workspace_name,
            "ollamaBaseUrl": record.ollama_base_url,
            "ollamaModel": record.ollama_model,
            "ollamaHasToken": bool(record.ollama_cipher_text),
            "smtpConfigured": bool(record.smtp_user and record.smtp_cipher_text),
            "smtpUserMasked": mask_email(record.smtp_user) if record.smtp_user else None,
        }

    async def load_runtime(self) -> WorkspaceRuntime:
        """Project the persisted row into memory at startup."""
        row = await self.store.get(self.workspace_id)
        if row is None:
            runtime = get_runtime()
            return runtime
        runtime = self._runtime_from(record_from_row(row))
        set_runtime(runtime)
        return runtime

    def _runtime_from(self, record: WorkspaceRecord) -> WorkspaceRuntime:
        token = self._unseal(
            record.ollama_cipher_text, record.ollama_iv, record.ollama_auth_tag, "ollama"
        )
        smtp_secret = self._unseal(
            record.smtp_cipher_text, record.smtp_iv, record.smtp_auth_tag, "smtp"
        )
        return WorkspaceRuntime(
            workspace_name=record.workspace_name,
            ollama_base_url=record.ollama_base_url,
            ollama_model=record.ollama_model,
            ollama_api_key=token,
            smtp_host=record.smtp_host,
            smtp_port=record.smtp_port,
            smtp_user=record.smtp_user,
            smtp_password=_password_from_envelope(smtp_secret),
        )

    # -- Ollama -------------------------------------------------------

    async def test_ollama(self, *, base_url: str, api_key: str | None = None) -> dict[str, Any]:
        url = normalize_base_url(base_url)
        token = (api_key or "").strip() or None
        if token is None:
            existing = await self.store.get(self.workspace_id)
            if existing is not None:
                record = record_from_row(existing)
                token = self._unseal(
                    record.ollama_cipher_text,
                    record.ollama_iv,
                    record.ollama_auth_tag,
                    "ollama",
                )

        headers = {"accept": "application/json"}
        if token:
            headers["authorization"] = f"Bearer {token}"
        try:
            async with httpx.AsyncClient(timeout=OLLAMA_TEST_TIMEOUT_SECONDS) as client:
                response = await client.get(f"{url}/api/tags", headers=headers)
        except Exception:
            raise WorkspaceError(
                502,
                "OLLAMA_UNREACHABLE",
                f"Could not reach Ollama at {url}. Check the URL and that the service is running.",
            ) from None

        if response.status_code >= 400:
            raise WorkspaceError(
                502,
                "OLLAMA_UNREACHABLE",
                f"Ollama answered with HTTP {response.status_code} at {url}.",
            )
        try:
            payload = response.json()
        except ValueError:
            raise WorkspaceError(
                502, "OLLAMA_UNREACHABLE", "Ollama returned a response that was not JSON."
            ) from None

        items = payload.get("models") if isinstance(payload, dict) else None
        models: list[str] = []
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                name = item.get("name") or item.get("model")
                if isinstance(name, str) and name.strip() and name.strip() not in models:
                    models.append(name.strip())
        return {"ok": True, "models": models}

    # -- writes -------------------------------------------------------

    async def complete(
        self,
        *,
        user: CurrentUser,
        workspace_name: str,
        ollama_base_url: str,
        ollama_model: str,
        ollama_api_key: str | None = None,
        smtp_user: str | None = None,
        smtp_app_password: str | None = None,
        skip_smtp: bool = False,
    ) -> dict[str, Any]:
        existing_row = await self.store.get(self.workspace_id)
        existing = record_from_row(existing_row) if existing_row else None

        name = _clean_name(workspace_name)
        base_url = normalize_base_url(ollama_base_url)
        model = _clean_model(ollama_model)

        record = WorkspaceRecord(
            workspace_id=self.workspace_id,
            workspace_name=name,
            ollama_base_url=base_url,
            ollama_model=model,
            setup_completed=True,
        )
        if existing is not None:
            record = replace(
                record,
                ollama_cipher_text=existing.ollama_cipher_text,
                ollama_iv=existing.ollama_iv,
                ollama_auth_tag=existing.ollama_auth_tag,
            )

        # The wizard always sets these three; the secrets only when entered.
        changed = ["workspace_name", "ollama_base_url", "ollama_model"]

        token = (ollama_api_key or "").strip()
        if token:
            sealed = self._seal(token, "ollama")
            record = replace(
                record,
                ollama_cipher_text=sealed.cipher_text,
                ollama_iv=sealed.iv,
                ollama_auth_tag=sealed.auth_tag,
            )
            changed.append("ollama_api_key")

        if not skip_smtp:
            smtp_value = (smtp_user or "").strip()
            password_value = (smtp_app_password or "").strip()
            if smtp_value or password_value:
                if not (smtp_value and password_value):
                    raise WorkspaceError(
                        422,
                        "SMTP_CREDENTIALS_INCOMPLETE",
                        "Enter both the platform email address and its app password, or skip SMTP.",
                    )
                verified = await self._verify_smtp(smtp_value, password_value)
                sealed = self._seal(verified.secret, "smtp")
                record = replace(
                    record,
                    smtp_host=DEFAULT_SMTP_HOST,
                    smtp_port=DEFAULT_SMTP_PORT,
                    smtp_user=smtp_value.lower(),
                    smtp_cipher_text=sealed.cipher_text,
                    smtp_iv=sealed.iv,
                    smtp_auth_tag=sealed.auth_tag,
                )
                changed += ["smtp_user", "smtp_app_password"]

        saved = await self._save(record, user=user, section="SETUP", changed_fields=changed)
        saved_record = record_from_row(saved)
        set_runtime(self._runtime_from(saved_record))
        return self._public_status(saved_record)

    async def update(
        self,
        *,
        user: CurrentUser,
        workspace_name: str | None = None,
        ollama_base_url: str | None = None,
        ollama_model: str | None = None,
        ollama_api_key: str | None = None,
        smtp_user: str | None = None,
        smtp_app_password: str | None = None,
    ) -> dict[str, Any]:
        row = await self.store.get(self.workspace_id)
        if row is None:
            raise WorkspaceError(
                409, "SETUP_NOT_COMPLETED", "Finish the setup wizard before editing settings."
            )
        current = record_from_row(row)

        updated = current
        if workspace_name is not None:
            updated = replace(updated, workspace_name=_clean_name(workspace_name))
        if ollama_base_url is not None:
            updated = replace(updated, ollama_base_url=normalize_base_url(ollama_base_url))
        if ollama_model is not None:
            updated = replace(updated, ollama_model=_clean_model(ollama_model))

        # Only what actually changed: re-sending the same name is not a change.
        changed = [
            name
            for name in ("workspace_name", "ollama_base_url", "ollama_model")
            if getattr(updated, name) != getattr(current, name)
        ]

        token = (ollama_api_key or "").strip()
        if token:
            sealed = self._seal(token, "ollama")
            updated = replace(
                updated,
                ollama_cipher_text=sealed.cipher_text,
                ollama_iv=sealed.iv,
                ollama_auth_tag=sealed.auth_tag,
            )
            # A secret is never decrypted just to compare it: entered = changed.
            changed.append("ollama_api_key")

        smtp_value = (smtp_user or "").strip()
        password_value = (smtp_app_password or "").strip()
        if smtp_value or password_value:
            if not (smtp_value and password_value):
                raise WorkspaceError(
                    422,
                    "SMTP_CREDENTIALS_INCOMPLETE",
                    "Enter both the platform email address and its app password.",
                )
            verified = await self._verify_smtp(smtp_value, password_value)
            sealed = self._seal(verified.secret, "smtp")
            updated = replace(
                updated,
                smtp_host=DEFAULT_SMTP_HOST,
                smtp_port=DEFAULT_SMTP_PORT,
                smtp_user=smtp_value.lower(),
                smtp_cipher_text=sealed.cipher_text,
                smtp_iv=sealed.iv,
                smtp_auth_tag=sealed.auth_tag,
            )
            if updated.smtp_user != current.smtp_user:
                changed.append("smtp_user")
            changed.append("smtp_app_password")

        saved = await self._save(
            replace(updated, updated_at=None),
            user=user,
            section="SETTINGS",
            changed_fields=changed,
        )
        saved_record = record_from_row(saved)
        set_runtime(self._runtime_from(saved_record))
        return self._public_status(saved_record)

    async def _verify_smtp(self, smtp_user: str, app_password: str) -> Any:
        try:
            return await verify_gmail_app_password(smtp_user, app_password)
        except CredentialVerificationError as exc:
            raise WorkspaceError(400, exc.code, exc.message) from None


__all__ = [
    "DEFAULT_OLLAMA_BASE_URL",
    "DEFAULT_OLLAMA_MODEL",
    "DEFAULT_SMTP_HOST",
    "DEFAULT_SMTP_PORT",
    "DEFAULT_WORKSPACE_NAME",
    "WorkspaceError",
    "WorkspaceRecord",
    "WorkspaceRuntime",
    "WorkspaceSettingsService",
    "WorkspaceStore",
    "get_runtime",
    "normalize_base_url",
    "record_from_row",
    "reset_runtime",
    "set_runtime",
    "workspace_aad",
]
