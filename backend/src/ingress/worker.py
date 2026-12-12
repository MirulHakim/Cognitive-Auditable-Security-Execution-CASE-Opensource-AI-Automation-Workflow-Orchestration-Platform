"""CASE — background ingress workers.

Built once inside the FastAPI lifespan. Each cycle decrypts one operator's
credential just in time, reads the next page from the saved cursor, and hands
every message to `IngressDispatcher` (which enforces the whitelist gate).
Cursors advance only after a message has been handled, and Gmail starts from the
mailbox's current UID so a first start never replays the whole inbox.

Fault isolation: one operator is processed inside its own timeout and try/except,
so an expired token, a hung IMAP login or a poisoned message can only fail that
operator for that cycle — the remaining operators and the other channel keep
running.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger
from ..security.services import VaultService
from ..security.whitelist import IngressGate, WhitelistStore, log_pending_mapping
from ..storage.database import Database
from .config import IngressSettings
from .dispatcher import IngressDispatcher, TemplateProvider
from .sources import fetch_gmail_messages, fetch_telegram_updates, gmail_latest_uid
from .state import CursorStore, IngressOperatorStore

logger = logging.getLogger(__name__)

# A single operator may not hold the cycle longer than this. IMAP runs in a
# worker thread and cannot be interrupted, but the loop stops waiting for it.
OPERATOR_TIMEOUT_SECONDS = 60

# Catalogued in src/audit/catalogue.py (SYSTEM_ACTION, required details
# {channel, error_code}). A runtime built without an AuditService still writes
# the same PII-free fields to the application log.
INGRESS_POLL_FAILED = "INGRESS_POLL_FAILED"


@dataclass(frozen=True, slots=True)
class IngressRuntime:
    workspace_id: str
    settings: IngressSettings
    vault: VaultService
    dispatcher: IngressDispatcher
    templates: TemplateProvider
    cursors: CursorStore
    operators: IngressOperatorStore
    # The shared AuditService. Optional so a unit test can build the runtime
    # without one; the server always passes it.
    audit: AuditLogger | None = None
    # (operator_id, channel) -> error code of the last recorded failure. A poll
    # that keeps failing the same way is audited once, not every cycle (a broken
    # Telegram token would otherwise write a row every few seconds). Memory only:
    # a restart records a still-broken credential once more.
    failures: dict[tuple[str, str], str] = field(default_factory=dict)


def build_ingress_runtime(
    *,
    database: Database,
    vault: VaultService,
    audit: AuditLogger,
    templates: TemplateProvider,
    start_workflow: Callable[..., Any],
    start_request: Callable[..., Any] | None = None,
    workspace_id: str,
    settings: IngressSettings,
) -> IngressRuntime:
    gate = IngressGate(WhitelistStore(database), audit=audit, workspace_id=workspace_id)
    dispatcher = IngressDispatcher(
        workspace_id=workspace_id,
        gate=gate,
        templates=templates,
        start_workflow=start_workflow,
        start_request=start_request,
        audit=audit,
    )
    return IngressRuntime(
        workspace_id=workspace_id,
        settings=settings,
        vault=vault,
        dispatcher=dispatcher,
        templates=templates,
        cursors=CursorStore(database),
        operators=IngressOperatorStore(database),
        audit=audit,
    )


def _error_code(exc: BaseException, default: str) -> str:
    """A stable code from an `ImapError`; never the exception text."""
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) and code else default


async def _audit_ingress_failure(
    runtime: IngressRuntime,
    *,
    operator: dict[str, Any],
    channel: str,
    error_code: str,
) -> None:
    """Record a poll/credential failure without any mailbox content.

    Only the channel, the operator id and a stable error code are written.
    No address, subject, body or password can reach this call.

    Recorded once per change of state: the same error code again, for the same
    operator and channel, writes nothing (the application log still has every
    attempt). A different code is a new state and is recorded.
    """
    operator_id = str(operator.get("operator_id") or "")
    key = (operator_id, channel)
    if runtime.failures.get(key) == error_code:
        return
    role = str(operator.get("role") or "operator").upper()
    details = {"channel": channel, "error_code": error_code}
    target = f"ingress:{channel}"
    if runtime.audit is None:
        log_pending_mapping(
            INGRESS_POLL_FAILED,
            actor=operator_id,
            role=role,
            source=channel,
            target=target,
            workspace_id=runtime.workspace_id,
            details=details,
        )
        runtime.failures[key] = error_code
        return
    try:
        action = AuditAction(INGRESS_POLL_FAILED)
    except ValueError:
        # Not in the catalogue yet: keep the evidence in the structured log.
        log_pending_mapping(
            INGRESS_POLL_FAILED,
            actor=operator_id,
            role=role,
            source=channel,
            target=target,
            workspace_id=runtime.workspace_id,
            details=details,
        )
        runtime.failures[key] = error_code
        return
    try:
        await runtime.audit.log_event(
            workspace_id=runtime.workspace_id,
            actor=operator_id,
            role=role,
            action=action.value,
            target=target,
            source=channel,
            outcome="FAILURE",
            details=details,
            execution_id=None,
        )
    except Exception:
        # Pattern C: a failed audit write never changes the control flow. The
        # state is not remembered, so the next cycle tries to record it again.
        logger.warning("ingress audit write failed action=%s", INGRESS_POLL_FAILED)
        return
    runtime.failures[key] = error_code


def _poll_succeeded(runtime: IngressRuntime, operator: dict[str, Any], channel: str) -> None:
    """Forget a recorded failure, so the next failure is recorded again."""
    runtime.failures.pop((str(operator.get("operator_id") or ""), channel), None)


async def _telegram_operator(
    runtime: IngressRuntime, operator: dict[str, Any], templates: list[dict[str, Any]]
) -> None:
    operator_id = str(operator["operator_id"])
    try:
        token = await runtime.vault.decrypt_secret(operator_id, "telegram")
    except Exception:
        logger.warning("telegram ingress credential unavailable operator=%s", operator_id)
        await _audit_ingress_failure(
            runtime,
            operator=operator,
            channel="TELEGRAM",
            error_code="CREDENTIAL_UNAVAILABLE",
        )
        return
    if not token:
        return

    cursor = await runtime.cursors.get(operator_id, "TELEGRAM")
    try:
        updates = await fetch_telegram_updates(
            token, offset=cursor, limit=runtime.settings.batch_size
        )
    except Exception as exc:
        logger.warning("telegram ingress poll failed operator=%s", operator_id)
        # The cursor is untouched, so the next cycle asks for the same page.
        await _audit_ingress_failure(
            runtime,
            operator=operator,
            channel="TELEGRAM",
            error_code=_error_code(exc, "TELEGRAM_POLL_FAILED"),
        )
        return
    _poll_succeeded(runtime, operator, "TELEGRAM")

    for update in updates:
        try:
            await runtime.dispatcher.handle(
                channel="TELEGRAM", raw=update, operator=operator, templates=templates
            )
        except Exception:
            # A malformed update must not stop the rest of this operator's page.
            logger.warning("telegram ingress message failed operator=%s", operator_id)
        try:
            next_cursor = max(cursor, int(update.get("update_id") or 0) + 1)
        except (TypeError, ValueError):
            continue
        if next_cursor != cursor:
            # Persist per message: a crash never re-triggers what was handled.
            await runtime.cursors.set(operator_id, "TELEGRAM", next_cursor)
            cursor = next_cursor


async def _gmail_operator(
    runtime: IngressRuntime, operator: dict[str, Any], templates: list[dict[str, Any]]
) -> None:
    operator_id = str(operator["operator_id"])
    try:
        secret = await runtime.vault.decrypt_secret(operator_id, "gmail")
    except Exception:
        logger.warning("gmail ingress credential unavailable operator=%s", operator_id)
        await _audit_ingress_failure(
            runtime,
            operator=operator,
            channel="GMAIL",
            error_code="CREDENTIAL_UNAVAILABLE",
        )
        return
    if not secret:
        return

    settings = runtime.settings
    cursor = await runtime.cursors.get(operator_id, "GMAIL")
    if cursor <= 0:
        # First start: adopt the mailbox as-is so old mail is never replayed.
        try:
            baseline = await gmail_latest_uid(
                secret=secret,
                host=settings.imap_host,
                port=settings.imap_port,
                timeout=float(settings.imap_timeout_seconds),
            )
        except Exception as exc:
            logger.warning("gmail ingress baseline failed operator=%s", operator_id)
            # No baseline means no cursor: the next cycle tries again.
            await _audit_ingress_failure(
                runtime,
                operator=operator,
                channel="GMAIL",
                error_code=_error_code(exc, "IMAP_BASELINE_FAILED"),
            )
            return
        _poll_succeeded(runtime, operator, "GMAIL")
        if baseline:
            await runtime.cursors.set(operator_id, "GMAIL", baseline)
        return

    try:
        messages = await fetch_gmail_messages(
            secret=secret,
            last_uid=cursor,
            host=settings.imap_host,
            port=settings.imap_port,
            limit=settings.batch_size,
            timeout=float(settings.imap_timeout_seconds),
        )
    except Exception as exc:
        logger.warning("gmail ingress poll failed operator=%s", operator_id)
        # The cursor only moves per handled message, so a failed poll replays
        # the same UIDs next cycle and never skips mail.
        await _audit_ingress_failure(
            runtime,
            operator=operator,
            channel="GMAIL",
            error_code=_error_code(exc, "IMAP_POLL_FAILED"),
        )
        return
    _poll_succeeded(runtime, operator, "GMAIL")

    for uid, raw in messages:
        try:
            await runtime.dispatcher.handle(
                channel="GMAIL", raw=raw, operator=operator, templates=templates
            )
        except Exception:
            # The dispatcher audits its own rejection/standardization failures;
            # a message that still raises is poisoned and must not wedge the
            # mailbox, so the cursor moves past it.
            logger.warning("gmail ingress message failed operator=%s", operator_id)
        next_cursor = max(cursor, int(uid))
        if next_cursor != cursor:
            await runtime.cursors.set(operator_id, "GMAIL", next_cursor)
            cursor = next_cursor


async def _run_isolated(
    runtime: IngressRuntime, channel: str, worker: Callable[..., Any]
) -> None:
    """Run one operator's cycle; never let it escape or stall the others."""
    try:
        operators = await runtime.operators.operators_for(channel)
    except Exception:
        logger.warning("%s ingress operator lookup failed", channel.lower())
        return

    if not operators:
        return
    # One lookup per cycle, not one per message: every operator reads the same
    # workspace-wide active-template list.
    try:
        templates = await runtime.templates(operators[0])
    except Exception:
        logger.warning("%s ingress template lookup failed", channel.lower())
        return

    for operator in operators:
        operator_id = str(operator.get("operator_id") or "unknown")
        try:
            await asyncio.wait_for(
                worker(runtime, operator, templates), timeout=OPERATOR_TIMEOUT_SECONDS
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            logger.warning("%s ingress operator timed out operator=%s", channel.lower(), operator_id)
        except Exception:
            logger.warning("%s ingress operator failed operator=%s", channel.lower(), operator_id)


async def _telegram_cycle(runtime: IngressRuntime) -> None:
    await _run_isolated(runtime, "TELEGRAM", _telegram_operator)


async def _gmail_cycle(runtime: IngressRuntime) -> None:
    await _run_isolated(runtime, "GMAIL", _gmail_operator)


async def _loop(runtime: IngressRuntime, channel: str, interval: int) -> None:
    cycle = _telegram_cycle if channel == "TELEGRAM" else _gmail_cycle
    while True:
        try:
            await cycle(runtime)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Never kill the listener on one bad cycle; details stay in logs only.
            logger.warning("%s ingress cycle failed", channel.lower())
        await asyncio.sleep(interval)


def start_ingress_workers(runtime: IngressRuntime) -> list[asyncio.Task[None]]:
    if not runtime.settings.enabled:
        return []
    return [
        asyncio.create_task(
            _loop(runtime, "TELEGRAM", runtime.settings.telegram_interval_seconds),
            name="ingress-telegram",
        ),
        asyncio.create_task(
            _loop(runtime, "GMAIL", runtime.settings.gmail_interval_seconds),
            name="ingress-gmail",
        ),
    ]


async def stop_ingress_workers(tasks: list[asyncio.Task[None]]) -> None:
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


__all__ = [
    "INGRESS_POLL_FAILED",
    "IngressRuntime",
    "OPERATOR_TIMEOUT_SECONDS",
    "build_ingress_runtime",
    "start_ingress_workers",
    "stop_ingress_workers",
]
