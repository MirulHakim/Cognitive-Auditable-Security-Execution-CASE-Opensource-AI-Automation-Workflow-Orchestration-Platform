"""CASE — background ingress workers.

Built once inside the FastAPI lifespan. Each cycle decrypts one operator's
credential just in time, takes that mailbox's lease, reads the next page from
the saved cursor, and hands every message to `IngressDispatcher` (which enforces
the whitelist gate).

Reliability (migration 015):

* Every provider message is identified by a stable id (RFC 5322 Message-ID for
  Gmail, `update_id` for Telegram) and claimed in `ingress_message_claims`
  before it is dispatched. A replay finds the claim and does nothing, so one
  email can never create a second run, even after a restart or a double
  delivery.
* The claim is completed only after the dispatcher returned. A handler failure
  marks it FAILED and leaves the cursor in place, so the message is retried next
  cycle; after the last attempt it is DEAD_LETTER and the cursor moves past it,
  so one poisoned message cannot wedge the mailbox.
* Only the lease holder polls a mailbox; a second process waits until the lease
  expires. Cursors are keyed by mailbox/bot identity, so a changed credential
  never inherits the old mailbox's position.

Fault isolation: one operator is processed inside its own timeout and try/except,
so an expired token, a hung IMAP login or a poisoned message can only fail that
operator for that cycle — the remaining operators and the other channel keep
running.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from dataclasses import dataclass, field
from typing import Any, Callable

from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger
from ..security.services import VaultService
from ..security.store import SecurityStore
from ..security.telegram_links import (
    TelegramLinkService,
    normalize_telegram_username,
)
from ..security.whitelist import IngressGate, WhitelistStore, log_pending_mapping
from ..standardization.utils import sha256_hex
from ..storage.database import Database
from .attachments import has_telegram_attachments
from .clarifications import DatabaseClarifications
from .config import IngressSettings
from .dispatcher import (
    IngressDispatcher,
    IngressOutcome,
    TemplateProvider,
    telegram_chat_id,
)
from .identity import account_key, message_identity
from .sources import fetch_gmail_messages, fetch_telegram_updates, gmail_latest_uid
from .state import (
    CLAIM_DEAD_LETTER,
    STATUS_ACTIVE,
    STATUS_ERROR,
    STATUS_UNAUTHORIZED,
    ClaimStore,
    CursorStore,
    IngressOperatorStore,
    LeaseStore,
)

logger = logging.getLogger(__name__)

def _operator_timeout_seconds(default: int = 120) -> int:
    try:
        value = int(os.getenv("INGRESS_OPERATOR_TIMEOUT_SECONDS", str(default)))
    except ValueError:
        return default
    return value if 10 <= value <= 600 else default


# A single operator may not hold the cycle longer than this. IMAP runs in a
# worker thread and cannot be interrupted, but the loop stops waiting for it.
# An unmatched request may need several AI calls (classify, read the request,
# draft a template, one repair), so the default leaves room for them; override
# with INGRESS_OPERATOR_TIMEOUT_SECONDS (10-600).
OPERATOR_TIMEOUT_SECONDS = _operator_timeout_seconds()

# Catalogued in src/audit/catalogue.py (SYSTEM_ACTION, required details
# {channel, error_code}). A runtime built without an AuditService still writes
# the same PII-free fields to the application log.
INGRESS_POLL_FAILED = "INGRESS_POLL_FAILED"


def _process_owner() -> str:
    """A stable name for this process, used only in the lease row."""
    return f"{socket.gethostname()}:{os.getpid()}"


@dataclass(frozen=True, slots=True)
class IngressRuntime:
    workspace_id: str
    settings: IngressSettings
    vault: VaultService
    dispatcher: IngressDispatcher
    templates: TemplateProvider
    cursors: CursorStore
    operators: IngressOperatorStore
    # Shared AuditService. Optional so a unit test can build the runtime
    # without one; the server always passes it.
    audit: AuditLogger | None = None
    claims: ClaimStore | None = None
    leases: LeaseStore | None = None
    owner: str = ""
    # (operator_id, channel) -> error code of the last recorded failure. A poll
    # that keeps failing the same way is audited once, not every cycle (a broken
    # Telegram token would otherwise write a row every few seconds). Memory only:
    # a restart records a still-broken credential once more.
    failures: dict[tuple[str, str], str] = field(default_factory=dict)
    links: SecurityStore | None = None


def build_ingress_runtime(
    *,
    database: Database,
    vault: VaultService,
    audit: AuditLogger,
    templates: TemplateProvider,
    start_workflow: Callable[..., Any],
    start_request: Callable[..., Any] | None = None,
    existing_workflow: Callable[[str], Any] | None = None,
    workspace_id: str,
    settings: IngressSettings,
    documents: Any | None = None,
    template_selector: Any | None = None,
) -> IngressRuntime:
    gate = IngressGate(WhitelistStore(database), audit=audit, workspace_id=workspace_id)
    dispatcher = IngressDispatcher(
        workspace_id=workspace_id,
        gate=gate,
        templates=templates,
        start_workflow=start_workflow,
        start_request=start_request,
        existing_workflow=existing_workflow,
        audit=audit,
        gmail_auth_required=settings.gmail_auth_required,
        documents=documents,
        template_selector=template_selector,
        pending_clarifications=DatabaseClarifications(
            database,
            ttl_seconds=settings.clarification_ttl_seconds,
            max_entries=settings.clarification_max_entries,
        ),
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
        claims=ClaimStore(
            database,
            stale_seconds=settings.claim_stale_seconds,
            max_attempts=settings.max_claim_attempts,
        ),
        leases=LeaseStore(database, ttl_seconds=settings.lease_seconds),
        owner=_process_owner(),
        links=SecurityStore(database),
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


async def _record_health(
    runtime: IngressRuntime,
    *,
    operator_id: str,
    channel: str,
    account: str,
    status: str,
    error_code: str | None = None,
    polled: bool = False,
) -> None:
    """Persist the listener state. Never raises into the poll loop."""
    if runtime.cursors is None:
        return
    try:
        await runtime.cursors.record_health(
            operator_id,
            channel,
            account,
            status=status,
            error_code=error_code,
            polled=polled,
        )
    except Exception:
        logger.warning("ingress health write failed channel=%s", channel)


async def _claim_message(
    runtime: IngressRuntime,
    *,
    operator: dict[str, Any],
    channel: str,
    account: str,
    raw: dict[str, Any],
):
    """Claim one message; None means "do not dispatch it now"."""
    if runtime.claims is None:
        return None
    operator_id = str(operator.get("operator_id") or "")
    identity = message_identity(channel, raw)
    request_ref = sha256_hex(f"{channel}:{operator_id}:{identity.key}")
    return await runtime.claims.acquire(
        workspace_id=runtime.workspace_id,
        operator_id=operator_id,
        channel=channel,
        account_key=account,
        message_key=identity.key,
        message_kind=identity.kind,
        request_ref=request_ref,
    )


async def _dispatch_claimed(
    runtime: IngressRuntime,
    *,
    operator: dict[str, Any],
    channel: str,
    account: str,
    raw: dict[str, Any],
    templates: list[dict[str, Any]],
    telegram_token: str | None = None,
) -> bool:
    """Dispatch one claimed message; return True when the cursor may move on.

    The claim is completed only after `handle` returned. A raised handler marks
    the claim FAILED and keeps the cursor, so the retry is real; a dead-letter
    (last attempt) lets the mailbox continue.
    """
    operator_id = str(operator.get("operator_id") or "")
    claim = await _claim_message(
        runtime,
        operator=operator,
        channel=channel,
        account=account,
        raw=raw,
    )
    if claim is not None and not claim.acquired:
        if claim.busy:
            # Another worker is inside this message. Leave the cursor so this
            # process looks again after that claim finishes.
            logger.info("ingress message busy channel=%s", channel)
            return False
        # COMPLETED or DEAD_LETTER: already handled, safe to move past.
        return True

    outcome: IngressOutcome | None = None
    try:
        dispatch_kwargs: dict[str, Any] = {
            "channel": channel,
            "raw": raw,
            "operator": operator,
            "templates": templates,
            # The claim is the message's identity: the dispatcher derives one
            # deterministic run per template from it, so a replay adopts the run
            # the first attempt created instead of starting a second one.
            "claim_id": claim.claim_id if claim is not None else None,
        }
        # The decrypted bot token is handed over only for a message that
        # actually carries a Telegram file. Text-only messages keep the exact
        # call shape older test doubles and callers expect.
        if (
            channel == "TELEGRAM"
            and telegram_token
            and has_telegram_attachments(raw)
        ):
            dispatch_kwargs["telegram_token"] = telegram_token
        outcome = await runtime.dispatcher.handle(**dispatch_kwargs)
        # A clarification question is a real Telegram reply. Send it before
        # completing the claim; a provider failure leaves the claim retryable
        # and the pending context intact.
        if (
            channel == "TELEGRAM"
            and telegram_token
            and outcome is not None
            and outcome.clarification
            and not outcome.replied
        ):
            reply_chat = outcome.reply_chat_id or telegram_chat_id(channel, raw)
            if reply_chat:
                from ..integrations.telegram import send_telegram

                await send_telegram(
                    secret=telegram_token,
                    chat_id=str(reply_chat),
                    text=outcome.clarification,
                )
        # Gmail clarification replies go only to the verified whitelisted sender
        # of this message, through the shared SMTP provider and vault.
        elif (
            channel == "GMAIL"
            and outcome is not None
            and outcome.clarification
            and outcome.reply_email
            and not outcome.replied
        ):
            from ..integrations.gmail import send_gmail

            try:
                gmail_secret = await runtime.vault.decrypt_secret(
                    str(operator.get("operator_id") or ""), "gmail"
                )
            except Exception:
                gmail_secret = None
            if not gmail_secret:
                raise RuntimeError("GMAIL_REPLY_CREDENTIAL_MISSING")
            await send_gmail(
                secret=gmail_secret,
                recipient=str(outcome.reply_email),
                subject="CASE needs a few details",
                body=str(outcome.clarification),
            )
    except Exception:
        logger.warning("ingress message failed channel=%s", channel)
        if claim is not None and claim.claim_id:
            status = await runtime.claims.fail(  # type: ignore[union-attr]
                claim.claim_id,
                error_code="HANDLER_FAILED",
                attempts=claim.attempts,
            )
            if status is None:
                # Taken over by a newer worker: never touch its claim.
                logger.warning(
                    "ingress claim was taken over before failure channel=%s", channel
                )
                return False
            await _record_health(
                runtime,
                operator_id=operator_id,
                channel=channel,
                account=account,
                status=STATUS_ERROR,
                error_code="HANDLER_FAILED",
                polled=True,
            )
            return status == CLAIM_DEAD_LETTER
        return True

    if claim is not None and claim.claim_id:
        completed = await runtime.claims.complete(  # type: ignore[union-attr]
            claim.claim_id,
            execution_ids=list(outcome.executions) if outcome else [],
            std_message_output_hash=None,
            outcome_code=(outcome.reason or "HANDLED") if outcome else "HANDLED",
            attempts=claim.attempts,
        )
        if not completed:
            # A newer worker owns this message now. Keep the cursor in front of
            # it so this process never reports a message it did not own.
            logger.warning(
                "ingress claim was taken over before completion channel=%s", channel
            )
            return False
    await _record_health(
        runtime,
        operator_id=operator_id,
        channel=channel,
        account=account,
        status=STATUS_ACTIVE,
        polled=True,
    )
    return True


def _telegram_private_sender(raw: dict[str, Any]) -> dict[str, Any] | None:
    message = raw.get("message") if isinstance(raw, dict) else None
    if not isinstance(message, dict):
        return None
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    sender = message.get("from") if isinstance(message.get("from"), dict) else {}
    if chat.get("type") != "private" or not sender.get("id") or sender.get("is_bot"):
        return None
    return {
        "chat_id": chat.get("id") or sender.get("id"),
        "user_id": sender.get("id"),
        "username": normalize_telegram_username(sender.get("username")),
        "text": str(message.get("text") or "").strip(),
    }


async def _telegram_link_reply(token: str, chat_id: Any, text: str) -> None:
    try:
        from ..integrations.telegram import send_telegram

        await send_telegram(secret=token, chat_id=str(chat_id), text=text)
    except Exception:
        logger.info("telegram link confirmation could not be delivered")


async def _handle_telegram_link_update(
    runtime: IngressRuntime,
    *,
    operator_id: str,
    label: str | None,
    raw: dict[str, Any],
    token: str,
) -> bool:
    sender = _telegram_private_sender(raw)
    if sender is None:
        return False
    command, _, supplied = sender["text"].partition(" ")
    if command.lower() != "/start":
        return False
    supplied = supplied.strip()
    if not supplied:
        await _telegram_link_reply(
            token,
            sender["chat_id"],
            "Open CASE Integrations and create a Telegram connection link, then open it again.",
        )
        return True
    if runtime.links is None:
        return False
    service = TelegramLinkService(runtime.vault, runtime.links)
    status = await service.redeem_start(
        operator_id=operator_id,
        bot_username=label,
        token=supplied,
        telegram_user_id=sender["user_id"],
        telegram_username=sender["username"],
    )
    if status == "OK":
        reply = (
            f"Linked @{sender['username']} to CASE. You can receive approved "
            "workflow deliveries if an operator authorises you."
        )
    elif status == "USERNAME_REQUIRED":
        reply = "Set a Telegram username in Telegram, then open a new CASE connection link."
    elif status == "ALREADY_LINKED":
        reply = "This Telegram account is already linked to another CASE member."
    else:
        reply = "This CASE connection link is invalid, expired or already used. Create a new link in CASE Integrations."
    await _telegram_link_reply(token, sender["chat_id"], reply)
    return True


async def _refresh_telegram_link_username(
    runtime: IngressRuntime,
    *,
    operator_id: str,
    label: str | None,
    raw: dict[str, Any],
) -> None:
    sender = _telegram_private_sender(raw)
    if sender is None or sender["username"] is None or runtime.links is None:
        return
    try:
        await runtime.links.refresh_telegram_link_username(
            operator_id=operator_id,
            bot_username=label,
            telegram_user_id=int(sender["user_id"]),
            telegram_username=sender["username"],
        )
    except Exception:
        logger.info("telegram linked username refresh failed")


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
        await _record_health(
            runtime,
            operator_id=operator_id,
            channel="TELEGRAM",
            account="",
            status=STATUS_UNAUTHORIZED,
            error_code="CREDENTIAL_UNAVAILABLE",
        )
        return
    if not token:
        return

    label = None
    label_getter = getattr(runtime.vault, "credential_label", None)
    if label_getter is not None:
        try:
            label = await label_getter(operator_id, "telegram")
        except Exception:
            label = None
    account = account_key("TELEGRAM", token)
    if not await _holds_lease(runtime, operator_id=operator_id, channel="TELEGRAM", account=account):
        return
    cursor = await runtime.cursors.get(operator_id, "TELEGRAM", account)
    if cursor <= 0:
        cursor = await runtime.cursors.adopt_legacy(operator_id, "TELEGRAM", account) or cursor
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
        await _record_health(
            runtime,
            operator_id=operator_id,
            channel="TELEGRAM",
            account=account,
            status=STATUS_ERROR,
            error_code=_error_code(exc, "TELEGRAM_POLL_FAILED"),
            polled=True,
        )
        return
    _poll_succeeded(runtime, operator, "TELEGRAM")

    await _record_health(
        runtime,
        operator_id=operator_id,
        channel="TELEGRAM",
        account=account,
        status=STATUS_ACTIVE,
        polled=True,
    )
    for update in updates:
        await _refresh_telegram_link_username(
            runtime, operator_id=operator_id, label=label, raw=update
        )
        handled_by_link = await _handle_telegram_link_update(
            runtime, operator_id=operator_id, label=label, raw=update, token=token
        )
        if not handled_by_link and not await _dispatch_claimed(
            runtime,
            operator=operator,
            channel="TELEGRAM",
            account=account,
            raw=update,
            templates=templates,
            telegram_token=token,
        ):
            # Not handled yet (busy or retryable): stop here so the cursor stays
            # in front of this update and the next cycle tries it again.
            break
        try:
            next_cursor = max(cursor, int(update.get("update_id") or 0) + 1)
        except (TypeError, ValueError):
            continue
        if next_cursor != cursor:
            # Persist per message: a crash never re-triggers what was handled.
            await runtime.cursors.set(operator_id, "TELEGRAM", next_cursor, account)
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
        await _record_health(
            runtime,
            operator_id=operator_id,
            channel="GMAIL",
            account="",
            status=STATUS_UNAUTHORIZED,
            error_code="CREDENTIAL_UNAVAILABLE",
        )
        return
    if not secret:
        return

    settings = runtime.settings
    account = account_key("GMAIL", secret)
    if not await _holds_lease(runtime, operator_id=operator_id, channel="GMAIL", account=account):
        return
    cursor = await runtime.cursors.get(operator_id, "GMAIL", account)
    if cursor <= 0:
        cursor = await runtime.cursors.adopt_legacy(operator_id, "GMAIL", account) or cursor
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
            await _record_health(
                runtime,
                operator_id=operator_id,
                channel="GMAIL",
                account=account,
                status=STATUS_ERROR,
                error_code=_error_code(exc, "IMAP_BASELINE_FAILED"),
                polled=True,
            )
            return
        _poll_succeeded(runtime, operator, "GMAIL")
        if baseline:
            await runtime.cursors.set(operator_id, "GMAIL", baseline, account)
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
        await _record_health(
            runtime,
            operator_id=operator_id,
            channel="GMAIL",
            account=account,
            status=STATUS_ERROR,
            error_code=_error_code(exc, "IMAP_POLL_FAILED"),
            polled=True,
        )
        return
    _poll_succeeded(runtime, operator, "GMAIL")

    await _record_health(
        runtime,
        operator_id=operator_id,
        channel="GMAIL",
        account=account,
        status=STATUS_ACTIVE,
        polled=True,
    )
    for uid, raw in messages:
        if not await _dispatch_claimed(
            runtime,
            operator=operator,
            channel="GMAIL",
            account=account,
            raw=raw,
            templates=templates,
        ):
            # A retryable failure or a concurrent claim: keep this UID in front
            # of the cursor so the next cycle handles it.
            break
        next_cursor = max(cursor, int(uid))
        if next_cursor != cursor:
            await runtime.cursors.set(operator_id, "GMAIL", next_cursor, account)
            cursor = next_cursor


async def _holds_lease(
    runtime: IngressRuntime, *, operator_id: str, channel: str, account: str
) -> bool:
    """True when this process is the only poller of this mailbox/bot.

    The lease is renewed every cycle and allowed to expire after it (never
    released on the happy path), so a second process takes over only when this
    one stops polling for a full lease period.
    """
    if runtime.leases is None:
        return True
    try:
        token = await runtime.leases.acquire(
            workspace_id=runtime.workspace_id,
            operator_id=operator_id,
            channel=channel,
            account_key=account,
            owner=runtime.owner,
        )
    except Exception:
        # A lease write failure must not stop ingestion that already worked
        # before migration 015; the claim row still blocks duplicates.
        logger.warning("ingress lease unavailable channel=%s", channel)
        return True
    if token is None:
        logger.info("ingress mailbox is polled by another process channel=%s", channel)
        await _record_health(
            runtime,
            operator_id=operator_id,
            channel=channel,
            account=account,
            status=STATUS_ACTIVE,
            polled=False,
        )
        return False
    return True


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
