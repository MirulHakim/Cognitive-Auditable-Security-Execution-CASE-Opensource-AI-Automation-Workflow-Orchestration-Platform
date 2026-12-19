"""CASE — run orchestration: gates, intake, cancellation, delivery, close.

Audit patterns (UNIFICATION_PLAN §6):

* Pattern A — the row and its audit event share one transaction:
  TEMPLATE_MANUALLY_SELECTED and TEMPLATE_INSTANTIATED at start.
* Pattern B — log first, then resume the graph, so a failed audit write stops
  the run before it moves: GATE1_*, GATE2_*, EXECUTION_STARTED,
  ATTACHMENT_EXTRACTED, EXECUTION_CANCELLED.
* Completion logs EXECUTION_CLOSED and immediately seals provenance.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

from psycopg import errors as pg_errors

from ..ai_intent.extraction import ExtractionError, extract_request
from ..ai_intent.llm import LlmClient, LlmUnavailable
from ..ai_intent.file_reader import FileReadError, read_upload
from ..ai_intent.untrusted import UNTRUSTED_DATA_SYSTEM, wrap_document
from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger, NullAuditLogger
from ..integrations import DeliveryService
from ..security.models import CurrentUser
from ..security.services import VaultService
from ..security.store import SecurityStore
from ..security.whitelist import IngressDecision, WhitelistStore, evaluate_ingress
from ..standardization.utils import sha256_hex
from ..storage.database import Database
from .config import get_workflow_settings
from .document_engine import remove_stored_file
from .documents import resolve_document
from .engine import WorkflowEngine
from .errors import OwnershipLost, WorkflowError, conflict, not_found, unprocessable
from .fenced_saver import is_fence_error, lease_token
from .inbound_attachments import discard_staged_attachments
from .instance_repo import InstanceRepo, instance_to_json
from .lease_repo import LeaseHeartbeat, LeaseRepo, LeaseToken
from .outbound import (
    DeliveryError,
    build_delivery_snapshot,
    delivery_type,
    latest_ai_text,
    resolve_plan,
)
from .rules import validate_business_rules
from .schemas import (
    FILE_TYPES,
    QUERYABLE_TABLES,
    QUERY_COLUMNS,
    TERMINAL_TYPES,
    StartInstanceRequest,
    WorkflowStep,
    normalise_steps,
    step_to_json,
)
from .start_guard import refuse_active_manual_start
from .steps import ai_content_details, attachment_event, file_hash, intake_payload
from .template_repo import TemplateRepo
from .template_service import compute_template_hash

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = {"COMPLETED", "REJECTED", "CANCELLED", "FAILED"}
GATE_STEPS = {"gate_1", "gate_2"}
# Sealing is idempotent in Audit (an already sealed request returns its
# existing record), so a short retry cannot write a second record.
SEAL_ATTEMPTS = 3
SEAL_RETRY_DELAY_SECONDS = 0.2


def template_executable(template: dict[str, Any], *, run_once: bool = False) -> bool:
    """Whether this template may run now.

    D2: a template drafted for one request runs once under Gate 1 and stays
    PENDING (inactive) until it is approved, so later requests cannot pick it.
    """
    if template.get("reviewStatus") == "APPROVED" and template.get("isActive"):
        return True
    return bool(
        run_once
        and template.get("origin") == "AI_DRAFTED"
        and template.get("reviewStatus") == "PENDING"
    )


def working_copy_changes(
    before: list[dict[str, Any]], after: list[dict[str, Any]]
) -> list[str]:
    """What kind of change an edit made, as field *names* for the audit record.

    Never a step's content: only whether steps were added, removed, reordered
    or had their settings changed.
    """
    old = {str(step.get("id")): step for step in before}
    new = {str(step.get("id")): step for step in after}
    changes: list[str] = []
    if set(new) - set(old):
        changes.append("steps.added")
    if set(old) - set(new):
        changes.append("steps.removed")
    common = [step_id for step_id in new if step_id in old]
    old_order = [step_id for step_id in old if step_id in new]
    if common != old_order:
        changes.append("steps.order")

    def content(step: dict[str, Any]) -> Any:
        # Canvas wires and positions are layout, not behaviour.
        config = {key: value for key, value in (step.get("config") or {}).items() if key != "__outgoing"}
        return {key: value for key, value in step.items() if key not in {"position", "config"}} | {"config": config}

    if any(content(old[step_id]) != content(new[step_id]) for step_id in common):
        changes.append("steps.settings")
    return changes or ["steps.layout"]


def _working_copy_hash(steps: list[dict[str, Any]]) -> str:
    """Canonical hash of this run's executable working copy.

    The optional template purpose belongs to the template hash used for
    matching and template immutability. A run snapshot stores only steps, so
    Gate 1 approval and execution hash those same steps with the same rules.
    """
    return compute_template_hash(steps)


def execution_id_of(value: str) -> str:
    """Normalise the id Ingress supplied; it becomes the instance and thread id."""
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError):
        raise unprocessable(
            "The request id is not a valid execution id.", {"executionId": str(value)}
        ) from None


@asynccontextmanager
async def _no_transaction():
    """Stand-in for `Database.transaction()` when the service has no database.

    Only the in-memory fakes in the existing test suites build it that way.
    """
    yield None


class InstanceService:
    def __init__(
        self,
        database: Database,
        templates: TemplateRepo,
        instances: InstanceRepo,
        engine: WorkflowEngine,
        llm: LlmClient,
        vault: VaultService | None = None,
        audit: AuditLogger | None = None,
        leases: LeaseRepo | None = None,
        fence_enabled: bool | None = None,
    ) -> None:
        self._db = database
        self._templates = templates
        self._instances = instances
        self._engine = engine
        self._llm = llm
        self._vault = vault
        self._audit = audit or NullAuditLogger()
        self._telegram_links = (
            SecurityStore(database)
            if database is not None and hasattr(database, "connection")
            else None
        )
        # Gate 2 destinations are checked with the same layered evaluator the
        # ingress gate uses: workspace rules, then the reviewer's own rules.
        self._whitelist = WhitelistStore(database)
        self.settings = get_workflow_settings()
        self._leases = leases
        # Phase 1: the fence is on only when the app says so AND a lease
        # repository was wired in. There is no silent unfenced path behind a
        # `leases=None` default: flag-off keeps the pre-Phase-1 behaviour.
        self._fence = bool(fence_enabled) and leases is not None
        self._heartbeat_seconds = max(1, int(self.settings.heartbeat_seconds))
        # One reconciliation transaction may renew the lease for at most this
        # long. Config validation keeps it inside the lease TTL, and
        # LeaseRepo.renew clamps it again, so a stuck reconcile cannot hold a
        # run longer than one ordinary lease.
        self._reconcile_seconds = max(1, int(self.settings.reconciliation_seconds))
        # Last seal outcome per execution, reported by detail(). Audit remains
        # the owner of the record itself; this only mirrors its status so the
        # caller can see a run that closed without a provenance record.
        self._seal_status: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Audit / helpers
    # ------------------------------------------------------------------

    async def _log(
        self,
        *,
        user: CurrentUser,
        action: AuditAction,
        instance_id: str,
        details: dict[str, Any],
        session: Any = None,
        outcome: str = "SUCCESS",
        source: str = "WEB_APP",
        actor: str | None = None,
        role: str | None = None,
    ) -> None:
        await self._audit.log_event(
            workspace_id=str(self.settings.workspace_id),
            actor=actor or user.user_id,
            role=role or user.audit_role,
            action=action.value,
            target=f"instance:{instance_id}",
            source=source,
            outcome=outcome,
            details=details,
            execution_id=instance_id,
            session=session,
        )

    # ------------------------------------------------------------------
    # Lease helpers (Phase 1)
    # ------------------------------------------------------------------

    async def _take_over(self, instance_id: str) -> LeaseToken | None:
        """Claim the run for this process; refuse a run someone else owns."""
        if not self._fence:
            return None
        assert self._leases is not None
        token = await self._leases.takeover(instance_id)
        if token is None:
            raise conflict(
                "Another worker is executing this workflow. Try again when it has finished.",
                {"instanceId": instance_id},
            )
        return token

    async def _verify_owner(
        self, instance_id: str, token: LeaseToken | None, session: Any
    ) -> None:
        if token is None or not self._fence:
            return
        assert self._leases is not None
        await self._leases.verify(instance_id, token, session=session)

    async def _release_quietly(
        self, instance_id: str, token: LeaseToken | None, reason: str
    ) -> None:
        if token is None or not self._fence:
            return
        assert self._leases is not None
        try:
            await self._leases.release(instance_id, token, reason)
        except Exception:
            logger.warning(
                "workflow lease release failed instance=%s reason=%s",
                instance_id,
                reason,
                exc_info=True,
            )

    async def _engine_then_reconcile(
        self,
        *,
        instance_id: str,
        token: LeaseToken | None,
        call: Any,
        user: CurrentUser,
        existing: set[tuple[str, str]],
        failure_code: str,
    ) -> dict[str, Any]:
        """Run one engine call, stop the heartbeat, then reconcile.

        The order is fixed (Phase 1):

        1. the lease is already held by the caller: `start` acquired generation
           1 with the run, `respond`/`submit_intake` took over the released
           lease in the transaction that also claimed the pause;
        2. the heartbeat starts;
        3. the engine runs under the lease token, so every checkpoint write
           carries this generation and owner;
        4. the heartbeat stops and is awaited immediately after the engine call
           returns, before any reconciliation SQL runs, so no beat can contend
           with the reconciliation transaction;
        5. `_reconcile` locks the run, verifies the lease, renews it for a
           bounded window, and writes step rows, audit rows, the status change
           and the release in one transaction;
        6. after that commit `detail()` reads the instance and `_reconcile`
           seals provenance through the Audit port.

        A worker whose heartbeat reported a lost lease does not reconcile: the
        engine may have finished, but this process no longer owns the run, so
        the current owner (or Phase 2 recovery) decides the outcome.
        """
        heartbeat = (
            LeaseHeartbeat(self._leases, instance_id, token, self._heartbeat_seconds)
            if token is not None and self._leases is not None
            else None
        )
        if heartbeat is not None:
            await heartbeat.start()
        try:
            try:
                with lease_token(token):
                    result = await call()
            finally:
                # Stop and await the beat before reconciliation starts. This is
                # what keeps heartbeat updates and reconciliation from racing.
                if heartbeat is not None:
                    await heartbeat.stop()
        except OwnershipLost:
            # Another generation owns this run now. Write nothing, close
            # nothing: the current owner decides the outcome.
            return await self.detail(instance_id, user=user)
        except Exception as exc:
            if is_fence_error(exc):
                return await self.detail(instance_id, user=user)
            logger.exception(
                "workflow engine call failed instance=%s code=%s",
                instance_id,
                failure_code,
            )
            await self._fail_instance(
                instance_id, user, failure_code, token=token
            )
            return await self.detail(instance_id, user=user)

        if heartbeat is not None and heartbeat.lost:
            logger.warning(
                "workflow lease lost during execution; not reconciling instance=%s",
                instance_id,
            )
            return await self.detail(instance_id, user=user)

        try:
            return await self._reconcile(instance_id, result, user, existing, token)
        except OwnershipLost:
            return await self.detail(instance_id, user=user)
        except Exception as exc:
            if is_fence_error(exc):
                return await self.detail(instance_id, user=user)
            logger.exception(
                "workflow reconcile failed instance=%s code=%s",
                instance_id,
                failure_code,
            )
            await self._fail_instance(
                instance_id, user, failure_code, token=token
            )
            return await self.detail(instance_id, user=user)

    @staticmethod
    def _as_ownership_lost(exc: BaseException) -> OwnershipLost:
        if isinstance(exc, OwnershipLost):
            return exc
        return OwnershipLost(
            "This worker no longer owns the execution.",
            {"code": getattr(exc, "sqlstate", "") or ""},
        )

    async def _seal(self, instance_id: str) -> dict[str, Any]:
        """Seal one closed request and report whether Audit accepted it.

        The run's outcome never changes because sealing failed: a finished,
        rejected or cancelled request stays exactly that. A failed seal is
        retried a few times (safe because Audit's seal is idempotent) and the
        result is mirrored for detail(), so a caller can see that the request
        closed without a provenance record instead of assuming it has one.
        """
        workspace_id = str(self.settings.workspace_id)
        error: str | None = None
        for attempt in range(1, SEAL_ATTEMPTS + 1):
            try:
                record = await self._audit.seal_provenance(workspace_id, instance_id)
            except Exception as exc:
                error = type(exc).__name__
                logger.warning(
                    "provenance seal failed instance=%s attempt=%s/%s error=%s",
                    instance_id,
                    attempt,
                    SEAL_ATTEMPTS,
                    error,
                )
                if attempt < SEAL_ATTEMPTS:
                    await asyncio.sleep(SEAL_RETRY_DELAY_SECONDS * attempt)
                continue
            provenance_id = getattr(record, "provenance_id", None)
            status: dict[str, Any] = {
                "status": "SEALED",
                "attempts": attempt,
                "provenanceId": str(provenance_id) if provenance_id else None,
            }
            self._seal_status[instance_id] = status
            return status
        status = {
            "status": "FAILED",
            "attempts": SEAL_ATTEMPTS,
            "error": error,
            "detail": "The run is closed but has no provenance record yet.",
        }
        self._seal_status[instance_id] = status
        return status

    async def _latest_document_hash(self, instance_id: str) -> str:
        for run in reversed(await self._instances.step_runs(instance_id)):
            if run["stepType"] == "document" and run["result"].get("documentHash"):
                return str(run["result"]["documentHash"])
        instance = await self._instances.get(instance_id)
        return sha256_hex({"input": (instance or {}).get("input") or {}})

    def _comment_hash(self, comments: str | None) -> str | None:
        return sha256_hex(comments.strip()) if comments and comments.strip() else None

    @staticmethod
    def _destination_mode(payload: dict[str, Any]) -> str:
        """Audit vocabulary for who chose the destination.

        Delivery already resolved this (a Gate 2 reviewer overrides it), so its
        answer wins; `recipientMode` is the fallback for older rows.
        """
        decided = str(payload.get("destinationMode") or "").strip().upper()
        if decided in {"MANUAL", "AI_DECIDED", "WHITELIST"}:
            return decided
        mode = str(payload.get("recipientMode") or "manual").strip().lower()
        return "AI_DECIDED" if mode == "ai" else "MANUAL"

    async def _extract_facts(self, text: str) -> tuple[dict[str, str], str]:
        """Read grounded facts from the intake text; never fail the upload.

        Only facts the extractor could find in the text itself are kept, so a
        validation step can still refuse a detail the document never stated.
        """
        try:
            extraction = await extract_request(text, self._llm)
        except (LlmUnavailable, ExtractionError):
            return {}, "FAILED"
        facts = {fact.field: fact.value for fact in extraction.facts}
        return facts, "EXTRACTED" if facts else "NO_FACTS"

    async def _query_runner(self, table: str, column: str, value: str, limit: int) -> list[dict[str, Any]]:
        if table not in QUERYABLE_TABLES:
            raise ValueError("table not allowed")
        columns = QUERY_COLUMNS[table]
        allowed_columns = {part.strip() for part in columns.split(",")}
        if column not in allowed_columns:
            raise ValueError("column not allowed")
        limit = max(1, min(int(limit or 10), 50))
        sql = f"SELECT {columns} FROM {table}"  # noqa: S608 - both parts come from constants
        params: list[Any] = []
        if value != "":
            sql += f" WHERE {column}::text = %s"
            params.append(value)
        sql += " LIMIT %s"
        params.append(limit)
        async with self._db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, params)
                rows = await cur.fetchall()
                names = [item.name for item in cur.description or []]
        return [dict(zip(names, row)) for row in rows]

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    async def list(self, filters: dict[str, str]) -> list[dict[str, Any]]:
        return await self._instances.list(filters)

    async def exists(self, instance_id: str) -> bool:
        """True when this request already owns a run.

        A request-specific draft uses the request's `execution_id` as its run-once
        instance id (D2), so an existing row means the request was already
        handled: no second draft may be generated for it.
        """
        return await self._instances.get(instance_id) is not None

    async def detail(
        self, instance_id: str, *, user: CurrentUser | None = None
    ) -> dict[str, Any]:
        instance = await self._instances.get(instance_id)
        if instance is None:
            raise not_found(f"Workflow instance {instance_id} not found.")
        runs = await self._instances.step_runs(instance_id)
        pending = self.pending_gate(instance)
        if pending and pending.get("kind") == "approval" and pending["step"]["id"] == "gate_2":
            # The reviewer must see exactly where the approved result will go,
            # and whether the whitelist and the Gmail account allow it, before
            # deciding.
            telegram_allowed: tuple[str, ...] = ()
            if user is not None and any(
                step.get("type") == "telegram" for step in instance.get("steps") or []
            ):
                telegram_allowed = await self._telegram_whitelisted_recipients(user)
            previews = self._delivery_preview(
                instance, runs, authorised_telegram=telegram_allowed
            )
            pending["deliveries"] = previews
            if user is not None:
                await self._mark_delivery_allowed(previews, user, instance)
                channels = {item.get("channel") for item in previews}
                for channel, provider, key in (
                    ("GMAIL", "gmail", "account"),
                    ("TELEGRAM", "telegram", "telegramAccount"),
                ):
                    if channel not in channels:
                        continue
                    state = await self._account_state(instance, user, provider)
                    if state is not None:
                        pending[key] = {"channel": channel, "state": state}
        return {
            "instance": instance,
            "stepRuns": runs,
            "pendingApproval": pending,
            "provenance": self._seal_status.get(instance_id) or {
                "status": "UNKNOWN",
                "detail": "Sealing is recorded by the Audit module; this process has not sealed it.",
            },
        }

    @staticmethod
    def _delivery_preview(
        instance: dict[str, Any],
        runs: list[dict[str, Any]],
        *,
        authorised_telegram: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        """Resolve every terminal step the same way delivery will.

        Pure: it reads the stored step config, the case input and the latest AI
        answer, and never touches the vault or the network.
        """
        steps = [
            step
            for step in (instance.get("steps") or [])
            if step.get("type") in TERMINAL_TYPES
        ]
        events = [
            {
                "stepType": run.get("stepType"),
                "status": run.get("status"),
                "result": run.get("result") or {},
            }
            for run in runs
        ]
        ai_text = latest_ai_text(events)
        case_input = dict(instance.get("input") or {})

        previews: list[dict[str, Any]] = []
        for step in steps:
            channel = "GMAIL" if step.get("type") == "gmail" else "TELEGRAM"
            mode = str((step.get("config") or {}).get("recipientMode") or "manual")
            try:
                plan = resolve_plan(
                    step,
                    case_input=case_input,
                    ai_text=ai_text,
                    prior_events=events,
                    authorised_telegram=authorised_telegram,
                )
            except DeliveryError as exc:
                previews.append(
                    {
                        "stepId": str(step.get("id")),
                        "channel": channel,
                        "mode": mode,
                        "resolved": False,
                        "error": exc.message,
                        "reasonCode": exc.code,
                    }
                )
                continue
            previews.append(
                {
                    "stepId": str(step.get("id")),
                    "channel": plan.channel,
                    "mode": plan.mode,
                    "resolved": True,
                    # What the send will use if the reviewer keeps this choice.
                    "suggestedRecipient": plan.recipient,
                    "recipient": plan.recipient,
                    "subject": plan.subject,
                    "bodyPreview": plan.body[:600],
                    "attachments": [item.name for item in plan.attachments],
                    "workflowDeliverables": [name for _, name, _, _ in plan.deliverables],
                    "recipientSource": plan.recipient_source,
                    "destinationMode": plan.destination_mode,
                    "destinationType": plan.destination_type,
                    "resolvedDestination": None,
                    "deliveryType": delivery_type(plan),
                    "executionId": str(instance.get("instanceId") or ""),
                    "templateId": str(instance.get("templateId") or ""),
                }
            )
        return previews

    async def _mark_delivery_allowed(
        self,
        previews: list[dict[str, Any]],
        user: CurrentUser,
        instance: dict[str, Any],
    ) -> None:
        """Record, for the Gate 2 preview, whether each destination is allowed.

        This uses the same evaluator and the same reviewer rules as the approval
        path, which stays the real gate. It only lets a person see a block before
        they click, instead of an error after. A Telegram destination also gets
        the same getChat check the approval runs.
        """
        for preview in previews:
            if not preview.get("resolved") or not preview.get("recipient"):
                continue
            decided = await self._destination_decision(
                str(preview["channel"]), str(preview["recipient"]), user
            )
            preview["allowed"] = decided.allowed
            preview["reasonCode"] = None if decided.allowed else decided.reason_code
            if decided.allowed and preview.get("channel") == "TELEGRAM":
                try:
                    preview["resolvedDestination"] = await self._validate_telegram_destination(
                        instance,
                        user,
                        str(preview["recipient"]),
                        str(preview.get("destinationType") or ""),
                    )
                except DeliveryError as exc:
                    preview["resolvedDestination"] = None
                    preview["allowed"] = False
                    preview["reasonCode"] = exc.code
                    preview["error"] = exc.message

    async def _validate_telegram_destination(
        self,
        instance: dict[str, Any],
        user: CurrentUser,
        destination: str,
        destination_type: str,
    ) -> dict[str, Any] | None:
        """Validate a Telegram destination with the run operator's bot token."""
        if destination_type not in {"USERNAME", "NUMERIC"}:
            return None
        operator_id = str(instance.get("createdBy") or user.user_id)
        if self._vault is None or not getattr(self._vault, "configured", True):
            raise DeliveryError(
                "TELEGRAM_BOT_REQUIRED",
                "Connect a Telegram bot for the operator who started this run before approving a Telegram destination.",
            )
        return await DeliveryService(
            self._vault, telegram_links=self._telegram_links
        ).validate_telegram_destination(
            operator_id=operator_id,
            destination=destination,
            destination_type=destination_type,
        )

    async def _telegram_whitelisted_recipients(
        self, user: CurrentUser
    ) -> tuple[str, ...]:
        """The whitelisted Telegram identifiers this reviewer may send to.

        Uses the same layered lookup as the Gate 2 check: workspace rules, then
        only this operator's personal rules. Both numeric chat ids and usernames
        are kept; the resolver applies the numeric-id preference and Gate 2
        validates any Telegram destination with getChat. Order is deterministic
        and duplicate values are collapsed, so resolution never guesses between
        two contacts.
        """
        if self._whitelist is None or self._db is None:
            return ()
        rows = await self._whitelist.matching_rules(
            str(self.settings.workspace_id), user.user_id, "TELEGRAM"
        )
        values: list[str] = []
        seen: set[str] = set()
        for row in rows:
            if str(row.get("match_type") or "").upper() != "EXACT":
                continue
            value = str(row.get("identifier_value") or "").strip()
            key = value.casefold()
            if not value or key in seen:
                continue
            seen.add(key)
            values.append(value)
        return tuple(values)

    async def _destination_decision(
        self, channel: str, destination: str, user: CurrentUser
    ) -> IngressDecision:
        """Ask the layered whitelist about one destination, as this person.

        The Gate 2 preview and the approval use this one call, so they can never
        disagree about who is asking or which rules apply.
        """
        return await evaluate_ingress(
            store=self._whitelist,
            workspace_id=str(self.settings.workspace_id),
            operator_id=user.user_id,
            channel=channel,
            sender_identifier=destination,
        )

    async def _review_delivery_choices(
        self,
        instance_id: str,
        requested: dict[str, str],
        user: CurrentUser,
    ) -> tuple[
        dict[str, str],
        dict[str, str],
        dict[str, dict[str, Any]],
        dict[str, Any],
    ]:
        """Check every Gate 2 destination, chosen or already resolved.

        The send uses the reviewer's pick when there is one, otherwise the
        destination the template configured or the AI answered. Both go through
        the same layered whitelist as the ingress gate (workspace rules, then
        the reviewer's own rules). An unknown step or an unlisted destination is
        refused: the run never guesses a destination and never silently drops
        the choice. An empty or unresolvable destination is not blocked here; the
        delivery step reports its own precise failure code.

        Returns the cleaned reviewer choices, the system-resolved recipients
        (for the engine to use without asking the AI for them), and the audit
        summary of the modes.
        """
        instance = await self._instances.get(instance_id)
        if instance is None:
            raise not_found(f"Workflow instance {instance_id} not found.")
        if instance.get("status") != "PAUSED" or instance.get("currentStep") != "gate_2":
            raise conflict(
                "Delivery choices can only be made at Gate 2.",
                {"instanceStatus": instance.get("status")},
            )

        terminal = {
            str(step.get("id")): step
            for step in instance.get("steps") or []
            if step.get("type") in TERMINAL_TYPES
        }
        unknown = sorted(set(requested) - set(terminal))
        if unknown:
            raise unprocessable(
                "That step is not a delivery step of this run.",
                {"stepIds": unknown},
            )

        if any(step.get("type") == "gmail" for step in terminal.values()):
            await self._require_connected_gmail(instance, user)

        runs = await self._instances.step_runs(instance_id)
        events = [
            {
                "stepType": run.get("stepType"),
                "status": run.get("status"),
                "result": run.get("result") or {},
            }
            for run in runs
        ]
        ai_text = latest_ai_text(events)
        case_input = dict(instance.get("input") or {})

        telegram_allowed: tuple[str, ...] = ()
        if any(step.get("type") == "telegram" for step in terminal.values()):
            telegram_allowed = await self._telegram_whitelisted_recipients(user)

        cleaned: dict[str, str] = {}
        resolved: dict[str, str] = {}
        snapshots: dict[str, dict[str, Any]] = {}
        modes: list[str] = []
        changed = False
        for step_id, step in terminal.items():
            configured = str(
                (step.get("config") or {}).get("recipientMode") or "manual"
            ).strip().lower()
            chosen = requested.get(step_id)
            channel = "GMAIL" if step.get("type") == "gmail" else "TELEGRAM"
            plan = None
            try:
                plan = resolve_plan(
                    step,
                    case_input=case_input,
                    ai_text=ai_text,
                    prior_events=events,
                    authorised_telegram=telegram_allowed,
                )
                suggestion = plan.recipient
            except DeliveryError:
                suggestion = ""

            # The reviewer's pick wins; otherwise the configured, whitelist or
            # AI-resolved address goes out. Both are checked, so neither can
            # bypass the list. An empty or unresolvable destination is never
            # blocked here.
            destination = chosen or suggestion
            if destination:
                decided = await self._destination_decision(channel, destination, user)
                if not decided.allowed:
                    if chosen:
                        source = "REVIEWER"
                    elif plan is not None and plan.recipient_source == "WHITELIST":
                        source = "WHITELIST"
                    elif plan is not None and plan.recipient_source == "AI":
                        source = "AI"
                    else:
                        source = "TEMPLATE"
                    raise unprocessable(
                        "This recipient is not on the workspace or personal whitelist.",
                        {"stepId": step_id, "reasonCode": decided.reason_code, "source": source},
                    )

            if chosen is None:
                final_plan = plan
                if (
                    channel == "TELEGRAM"
                    and final_plan is None
                    and len(telegram_allowed) > 1
                ):
                    raise unprocessable(
                        "More than one authorised Telegram recipient is available. "
                        "Select one at Gate 2 before approving.",
                        {
                            "stepId": step_id,
                            "reasonCode": "TELEGRAM_RECIPIENT_MISSING",
                            "source": "WHITELIST",
                        },
                    )
                if (
                    plan is not None
                    and plan.recipient
                    and plan.recipient_source == "WHITELIST"
                ):
                    resolved[step_id] = plan.recipient
                    modes.append("WHITELIST")
                else:
                    modes.append("AI_DECIDED" if configured == "ai" else "MANUAL")
            else:
                modes.append("MANUAL")
                try:
                    final_plan = resolve_plan(
                        step,
                        case_input=case_input,
                        ai_text=ai_text,
                        prior_events=events,
                        recipient_choice=chosen,
                        authorised_telegram=telegram_allowed,
                    )
                except DeliveryError as exc:
                    raise unprocessable(
                        exc.message,
                        {"stepId": step_id, "reasonCode": exc.code, "source": "REVIEWER"},
                    ) from None
                # Compare canonical destinations so a bare Telegram username
                # and its @username form do not count as a change.
                same = (
                    final_plan.recipient.lower() == suggestion.lower()
                    if channel == "GMAIL"
                    else final_plan.recipient == suggestion
                )
                changed = changed or (not suggestion) or (not same)
                cleaned[step_id] = final_plan.recipient

            if channel == "TELEGRAM":
                if final_plan is not None:
                    resolved_destination = None
                    if final_plan.destination_type in {"USERNAME", "NUMERIC"}:
                        try:
                            resolved_destination = await self._validate_telegram_destination(
                                instance,
                                user,
                                final_plan.recipient,
                                final_plan.destination_type,
                            )
                        except DeliveryError as exc:
                            if chosen is not None:
                                source = "REVIEWER"
                            elif final_plan.recipient_source == "WHITELIST":
                                source = "WHITELIST"
                            elif final_plan.recipient_source == "AI":
                                source = "AI"
                            else:
                                source = "TEMPLATE"
                            raise unprocessable(
                                exc.message,
                                {
                                    "stepId": step_id,
                                    "reasonCode": exc.code,
                                    "source": source,
                                },
                            ) from None
                    try:
                        snapshots[step_id] = build_delivery_snapshot(
                            final_plan,
                            instance_id=instance_id,
                            step_id=step_id,
                            resolved_destination=resolved_destination,
                        )
                    except DeliveryError as exc:
                        raise unprocessable(
                            exc.message,
                            {
                                "stepId": step_id,
                                "reasonCode": exc.code,
                                "source": "TEMPLATE",
                            },
                        ) from None
                else:
                    # Gate 2 may approve a run whose recipient is missing; the
                    # delivery step then reports its precise error. This sentinel
                    # is explicit so a later change cannot treat it as approved.
                    snapshots[step_id] = {
                        "approved": True,
                        "resolved": False,
                        "instanceId": instance_id,
                        "stepId": step_id,
                        "provider": "telegram",
                        "channel": "TELEGRAM",
                        "deliveryType": "UNRESOLVED",
                    }

        summary: dict[str, Any] = {}
        if modes:
            summary = {
                "delivery_count": len(modes),
                "destination_mode": modes[0] if len(set(modes)) == 1 else "MIXED",
                "recipient_changed_by_human": changed,
            }
        if snapshots:
            # Hashes only: enough to establish what was presented and agreed
            # without putting the recipient or message into the audit trail.
            summary["delivery_snapshots"] = [
                {
                    "step_id": step_id,
                    "channel": snapshot.get("channel"),
                    "resolved": bool(snapshot.get("resolved")),
                    "destination_type": snapshot.get("destinationType"),
                    "resolved_destination_hash": snapshot.get("resolvedDestinationHash"),
                    "delivery_type": snapshot.get("deliveryType"),
                    "recipient_hash": snapshot.get("recipientHash"),
                    "subject_hash": snapshot.get("subjectHash"),
                    "body_hash": snapshot.get("bodyHash"),
                    "attachment_hashes": list(snapshot.get("attachmentHashes") or []),
                    "attachment_count": int(snapshot.get("attachmentCount") or 0),
                    "snapshot_hash": snapshot.get("snapshotHash"),
                }
                for step_id, snapshot in snapshots.items()
            ]
        return cleaned, resolved, snapshots, summary

    async def _account_state(
        self, instance: dict[str, Any], user: CurrentUser, provider: str
    ) -> str | None:
        """Prove the run sender's credential, or None when no vault is set.

        The approval and the preview call this one helper, so the preview can
        never show a different account state from the one the gate will use.
        The preview also uses the same cached Integrations check, so a rejected
        credential or provider outage is visible before approval. Without a
        configured vault the delivery stays simulated: nothing to connect, no
        state to report.
        """
        vault = self._vault
        if vault is None or not getattr(vault, "configured", False):
            return None
        operator_id = str(instance.get("createdBy") or user.user_id)
        return await vault.check_connection(operator_id, provider)

    async def _require_connected_gmail(
        self, instance: dict[str, Any], user: CurrentUser
    ) -> None:
        """Refuse Gate 2 unless the run's sender has a working Gmail credential.

        A send uses the credential of the operator who started the run, so the
        answer is knowable before the approval. A stored row is not enough: the
        vault proves the app password with the provider, and caches that proof
        briefly.
        """
        outcome = await self._account_state(instance, user, "gmail")
        if outcome is None or outcome == "OK":
            return
        if outcome == "UNREACHABLE":
            raise unprocessable(
                "CASE could not reach Gmail to confirm the account for the operator "
                "who started this run. Try again in a moment.",
                {"channel": "GMAIL", "reason": "UNREACHABLE"},
            )
        if outcome == "MISSING":
            raise unprocessable(
                "The operator who started this run has no connected Gmail account. "
                "Connect Gmail in Integrations before this step can send.",
                {"channel": "GMAIL", "reason": "NOT_CONNECTED"},
            )
        raise unprocessable(
            "Gmail rejected the stored app password for the operator who started "
            "this run. Reconnect Gmail in Integrations, then try again.",
            {"channel": "GMAIL", "reason": "CREDENTIAL_REJECTED"},
        )

    def pending_gate(self, instance: dict[str, Any]) -> dict[str, Any] | None:
        if instance.get("status") != "PAUSED":
            return None
        current = instance.get("currentStep")
        steps = instance.get("steps") or []
        if not current:
            return None
        if current in GATE_STEPS:
            gate = 1 if current == "gate_1" else 2
            # Both gates take a step position: gate 1 is step 1, then each
            # template step, then gate 2 right after the cursor. Gate 2 is not
            # always last, because a terminal step can come before a later
            # non-terminal step.
            total = len(steps) + 2
            pending: dict[str, Any] = {
                "kind": "approval",
                "instanceId": instance["instanceId"],
                "stepNumber": (
                    1 if gate == 1 else int(instance["cursorIndex"] or 0) + 2
                ),
                "totalSteps": total,
                "step": {
                    "id": current,
                    "name": "Approval gate 1" if gate == 1 else "Approval gate 2",
                    "type": "approval",
                    "description": (
                        "A person must approve the plan before any step runs."
                        if gate == 1
                        else "A person must approve the result before it is delivered."
                    ),
                    "config": {},
                },
            }
            if gate == 1 and instance.get("aiDecision"):
                # The approver sees why the AI chose this template and how sure it was.
                pending["aiDecision"] = instance["aiDecision"]
            return pending
        step = next((item for item in steps if item.get("id") == current), None)
        if step is None:
            return None
        if step.get("type") == "intake":
            payload = intake_payload(
                {"instanceId": instance["instanceId"], "cursor": int(instance["cursorIndex"]), "steps": steps},
                step,
            )
            return {
                "kind": "intake",
                "instanceId": instance["instanceId"],
                # Gate 1 comes before step 1, so an intake pause at index n is
                # step n + 2, and the total counts both gates.
                "stepNumber": int(instance["cursorIndex"]) + 2,
                "totalSteps": len(steps) + 2,
                "step": step,
                "acceptedFileTypes": payload["acceptedFileTypes"],
                "instruction": payload["instruction"],
            }
        return None

    # ------------------------------------------------------------------
    # Start
    # ------------------------------------------------------------------

    async def start(
        self,
        *,
        template_id: str,
        case_input: dict[str, str] | None,
        user: CurrentUser,
        run_once: bool = False,
        source: str = "WEB_APP",
        ai_template_id: str | None = None,
        instance_id: str | None = None,
        request_ref: str | None = None,
        std_message_output_hash: str | None = None,
        ai_decision: dict[str, Any] | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """`ai_decision` is why the AI chose (or drafted) this template, shown at
        Gate 1: confidence, explanation, intentLabel, method. Stored on the run
        only; the audit log keeps its own codes and never the explanation."""
        template = await self._templates.get(template_id)
        if template is None:
            raise not_found(f"Template {template_id} not found.")
        if template.get("archivedAt"):
            # Archive keeps every existing run readable; it only stops new ones.
            raise conflict(
                "This workflow is archived and cannot be started.",
                {"templateId": template["templateId"], "archived": True},
            )
        if not template_executable(template, run_once=run_once):
            raise conflict(
                "Only templates that are APPROVED and active can be executed.",
                {"reviewStatus": template["reviewStatus"], "isActive": template["isActive"]},
            )
        if instance_id is not None:
            instance_id = execution_id_of(instance_id)
        if run_once:
            # D2: a draft runs once, for the request it was drafted for, and only
            # for the operator who asked for it. Without the request's execution
            # id there is no lineage to attribute that single run to.
            if instance_id is None:
                raise unprocessable(
                    "A run-once execution needs the requesting execution id.",
                    {"executionId": None},
                )
            if template.get("createdBy") != user.user_id:
                raise conflict(
                    "Only the operator who drafted this template can run it once.",
                    {"templateId": template["templateId"]},
                )

        steps = [step_to_json(item) for item in template["steps"]]
        source_hash = template.get("templateHash") or compute_template_hash(
            steps, template.get("purpose")
        )
        working_copy_hash = _working_copy_hash(steps)

        async with self._db.transaction() as tx:
            if tx is not None:
                # Permanent delete takes the same lineage advisory lock. Locking
                # here, then re-reading the row, means a start either creates its
                # run before deletion is allowed or sees that the template is
                # gone/archived and refuses.
                await self._templates.lock_versions(
                    template["lineageId"], session=tx
                )
                current = await self._templates.get(
                    template_id, session=tx, for_update=True
                )
                if current is None:
                    raise not_found(f"Template {template_id} not found.")
                if current.get("archivedAt"):
                    raise conflict(
                        "This workflow is archived and cannot be started.",
                        {"templateId": current["templateId"], "archived": True},
                    )
                if not template_executable(current, run_once=run_once):
                    raise conflict(
                        "Only templates that are APPROVED and active can be executed.",
                        {
                            "reviewStatus": current["reviewStatus"],
                            "isActive": current["isActive"],
                        },
                    )
                template = current
                steps = [step_to_json(item) for item in template["steps"]]
                source_hash = template.get("templateHash") or compute_template_hash(
                    steps, template.get("purpose")
                )
                working_copy_hash = _working_copy_hash(steps)
            if source == "WEB_APP" and tx is not None:
                # Start Node design revision 4 §2/§4: one active manual run per
                # operator per template. The advisory lock, the lookup and the
                # insert share this transaction. It has no run_once exemption,
                # because `runOnce` is client-supplied (§3). Fakes pass tx=None
                # and are never the concurrency proof.
                await refuse_active_manual_start(
                    tx, template_id=template["templateId"], created_by=user.user_id
                )
            try:
                instance = await self._instances.create(
                    template_id=template["templateId"],
                    historical_template_id=template["templateId"],
                    template_lineage_id=template["lineageId"],
                    template_name=template["name"],
                    template_version=template["version"],
                    steps=steps,
                    input_data=dict(case_input or {}),
                    created_by=user.user_id,
                    approved_template_hash=working_copy_hash,
                    executed_template_hash=working_copy_hash,
                    source=source,
                    instance_id=instance_id,
                    ai_decision=ai_decision,
                    session=tx,
                )
            except pg_errors.UniqueViolation:
                # F5: the execution id is already taken (a retried ingress
                # delivery, or two requests at once). The existing run is never
                # overwritten; the caller gets a conflict, not a 500.
                raise conflict(
                    "This execution id is already in use. The existing run was not changed.",
                    {"instanceId": instance_id},
                ) from None
            # Phase 1: the run and its generation-1 lease are created in one
            # transaction, so a run can never exist without an owner.
            token = (
                await self._leases.acquire_new(instance["instanceId"], session=tx)
                if self._fence
                else None
            )
            if source != "WEB_APP" and request_ref:
                # Ingress already logged JOB_RECEIVED before the run existed
                # (execution_id=None). This copy carries the run's id, so the
                # sealed provenance record gets its Objective (source, request_ref
                # and the standardized message's hash).
                received: dict[str, Any] = {"channel": source, "request_ref": request_ref}
                if std_message_output_hash:
                    received["std_message_output_hash"] = std_message_output_hash
                await self._log(
                    user=user,
                    action=AuditAction.JOB_RECEIVED,
                    instance_id=instance["instanceId"],
                    details=received,
                    session=tx,
                    source=source,
                )
            # Provenance: an operator picking a template is OPERATOR_SWITCHED.
            # When the AI selected it (or this is a request's own draft), the AI
            # events already carry that decision, so logging a manual selection
            # here would wrongly attribute the run to the operator.
            if ai_template_id is None and not run_once:
                await self._log(
                    user=user,
                    action=AuditAction.TEMPLATE_MANUALLY_SELECTED,
                    instance_id=instance["instanceId"],
                    source=source,
                    details={
                        "ai_template_id": ai_template_id,
                        "template_id": template["templateId"],
                        "template_version": template["version"],
                        "source_template_hash": source_hash,
                    },
                    session=tx,
                )
            await self._log(
                user=user,
                action=AuditAction.TEMPLATE_INSTANTIATED,
                instance_id=instance["instanceId"],
                details={
                    "template_id": template["templateId"],
                    "template_version": template["version"],
                    "working_copy_id": instance["instanceId"],
                    "revision": 0,
                    "content_hash": working_copy_hash,
                },
                source=source,
                session=tx,
            )

        # Pattern B: Gate 1 is not "submitted" until the audit row exists.
        await self._log(
            user=user,
            action=AuditAction.GATE1_SUBMITTED,
            instance_id=instance["instanceId"],
            source=source,
            details={
                "revision": 0,
                "template_id": template["templateId"],
                "template_version": template["version"],
            },
        )

        state = {
            "instanceId": instance["instanceId"],
            "operatorId": user.user_id,
            "operatorRole": user.audit_role,
            "templateName": instance["templateName"],
            "input": instance["input"],
            "steps": steps,
            "cursor": 0,
            "outcome": "RUNNING",
            "finalStatus": None,
            "failureCode": None,
            "events": [],
        }
        if attachments:
            # Opaque staged-file references from Gmail/Telegram travel in the
            # graph state only (never in the instance input row). The intake
            # step reads and consumes them after Gate 1 is approved.
            state["inboundAttachments"] = [dict(item) for item in attachments]
        return await self._engine_then_reconcile(
            instance_id=instance["instanceId"],
            token=token,
            call=lambda: self._engine.start(state),
            user=user,
            existing=set(),
            failure_code="ENGINE_START_FAILED",
        )

    # ------------------------------------------------------------------
    # Edit the working copy (Gate 1 only)
    # ------------------------------------------------------------------

    async def edit_working_copy(
        self,
        instance_id: str,
        *,
        steps: list[WorkflowStep],
        user: CurrentUser,
    ) -> dict[str, Any]:
        """Replace this run's steps while it waits at Gate 1 (UNIFICATION_PLAN §S2).

        Only this run changes; its template does not. Each saved edit is one
        revision, recorded by EXECUTION_TEMPLATE_MODIFIED in the same
        transaction (pattern A) with the previous and new content hashes and
        the kind of change (field names only, never step content). Gate 1 then
        approves that revision and the engine runs exactly these steps. After
        Gate 1 the working copy is locked.
        """
        async with self._db.transaction() as tx:
            instance = await self._instances.get(instance_id, session=tx, for_update=True)
            if instance is None:
                raise not_found(f"Workflow instance {instance_id} not found.")
            if instance["status"] != "PAUSED" or instance.get("currentStep") != "gate_1":
                raise conflict(
                    "The steps can only be edited while the run waits at Gate 1.",
                    {"instanceStatus": instance["status"], "currentStep": instance.get("currentStep")},
                )
            # The same business rules as a template: a working copy may not
            # become something no template is allowed to be.
            issues = validate_business_rules(instance["templateName"], steps)
            if issues:
                raise unprocessable(
                    "The edited steps failed business-rule validation.",
                    {"structural": [], "businessRules": issues},
                )
            edited = normalise_steps(steps)
            previous_hash = _working_copy_hash(instance["steps"])
            content_hash = _working_copy_hash(edited)
            if content_hash == previous_hash:
                # Nothing that runs changed (e.g. nodes were only moved).
                return await self.detail(instance_id)

            revision = int(instance.get("workingCopyRevision") or 0) + 1
            await self._instances.update_working_copy(
                instance_id,
                steps=edited,
                content_hash=content_hash,
                revision=revision,
                session=tx,
            )
            await self._log(
                user=user,
                action=AuditAction.EXECUTION_TEMPLATE_MODIFIED,
                instance_id=instance_id,
                details={
                    "working_copy_id": instance_id,
                    "revision": revision,
                    "previous_hash": previous_hash,
                    "content_hash": content_hash,
                    "changed_fields": working_copy_changes(instance["steps"], edited),
                },
                session=tx,
            )
            # The edited plan is what Gate 1 now waits on.
            await self._log(
                user=user,
                action=AuditAction.GATE1_SUBMITTED,
                instance_id=instance_id,
                details={
                    "revision": revision,
                    "template_id": instance["templateId"],
                    "template_version": instance["templateVersion"],
                },
                session=tx,
            )
        return await self.detail(instance_id)

    # ------------------------------------------------------------------
    # Respond (Gate 1 / Gate 2)
    # ------------------------------------------------------------------

    async def respond(
        self,
        instance_id: str,
        *,
        approved: bool,
        comments: str | None,
        user: CurrentUser,
        deliveries: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        comment_hash = self._comment_hash(comments)
        decision = {"approved": approved, "by": user.user_id, "comments": comments}
        modified = False

        # Gate 2: a reviewer may replace the AI's destination with one from the
        # whitelist. The choice is checked before the decision transaction, so
        # an unlisted address fails without touching the run.
        choices: dict[str, str] = {}
        resolved: dict[str, str] = {}
        snapshots: dict[str, dict[str, Any]] = {}
        choice_summary: dict[str, Any] = {}
        if approved:
            pre = await self._instances.get(instance_id)
            at_gate2 = (
                pre is not None
                and pre.get("status") == "PAUSED"
                and pre.get("currentStep") == "gate_2"
            )
            if at_gate2:
                (
                    choices,
                    resolved,
                    snapshots,
                    choice_summary,
                ) = await self._review_delivery_choices(
                    instance_id, deliveries or {}, user
                )
            elif deliveries:
                raise conflict(
                    "Delivery choices can only be made at Gate 2.",
                    {"instanceStatus": (pre or {}).get("status")},
                )

        # Claim the decision under a row lock. The status change, the step run
        # and the audit rows share one transaction, so two people answering the
        # same gate cannot both resume the graph: the second sees RUNNING.
        async with self._db.transaction() as tx:
            instance = await self._instances.get(instance_id, session=tx, for_update=True)
            if instance is None:
                raise not_found(f"Workflow instance {instance_id} not found.")
            if instance["status"] != "PAUSED":
                raise conflict(
                    f"This workflow is {instance['status']}; only a PAUSED workflow is waiting for a decision.",
                    {"instanceStatus": instance["status"]},
                )
            current = instance.get("currentStep")
            if current not in GATE_STEPS:
                raise conflict(
                    "This workflow is not waiting for an approval decision.",
                    {"instanceStatus": instance["status"], "currentStep": current},
                )
            gate = 1 if current == "gate_1" else 2
            revision = int(instance.get("workingCopyRevision") or 0)

            # Phase 1: claim the run inside this transaction. A refusal rolls
            # back with the transaction, so a rejected request never leaves a
            # bumped generation behind.
            token = (
                await self._leases.takeover(instance_id, session=tx)
                if self._fence and self._leases is not None
                else None
            )
            if self._fence and token is None:
                raise conflict(
                    "Another worker is executing this workflow. Try again when it has finished.",
                    {"instanceId": instance_id},
                )

            if gate == 1 and approved:
                # §S2: the working copy must still be the content Gate 1
                # approves. The row is locked here, so nothing can change it
                # between this check and the resume that follows the commit.
                working_copy_hash = _working_copy_hash(instance["steps"])
                if instance["approvedTemplateHash"] != working_copy_hash:
                    # Only identifiers, hashes and a reason code: never the
                    # template content itself.
                    await self._log(
                        user=user,
                        action=AuditAction.EXECUTION_TEMPLATE_MODIFY_REJECTED,
                        instance_id=instance_id,
                        details={
                            "reason_code": "WORKING_COPY_MODIFIED",
                            "revision": revision,
                            "approved_template_hash": instance["approvedTemplateHash"],
                            "working_copy_hash": working_copy_hash,
                        },
                        outcome="FAILURE",
                        session=tx,
                    )
                    await self._log(
                        user=user,
                        action=AuditAction.EXECUTION_FAILED,
                        instance_id=instance_id,
                        details={"reason_code": "TEMPLATE_MODIFY_REJECTED"},
                        outcome="FAILURE",
                        session=tx,
                    )
                    await self._instances.update(
                        instance_id,
                        status="FAILED",
                        current_step=current,
                        cursor=int(instance["cursorIndex"]),
                        final_status="FAILED",
                        failure_code="TEMPLATE_MODIFY_REJECTED",
                        closed=True,
                        session=tx,
                    )
                    await self._log(
                        user=user,
                        action=AuditAction.EXECUTION_CLOSED,
                        instance_id=instance_id,
                        details={"final_status": "FAILED"},
                        outcome="FAILURE",
                        session=tx,
                    )
                    if token is not None and self._leases is not None:
                        await self._leases.release_owned(
                            instance_id, token, "FAILED", session=tx
                        )
                    modified = True

            if not modified:
                # The executable copy of the decision. Written in the same
                # transaction as the status change, never read back from Audit.
                await self._instances.record_gate_decision(
                    instance_id=instance_id,
                    gate=gate,
                    decision="APPROVED" if approved else "REJECTED",
                    decided_by=user.user_id,
                    decided_by_role=str(getattr(user.role, "value", user.role)),
                    comments=comments,
                    comment_hash=comment_hash,
                    generation=token.generation if token is not None else 1,
                    session=tx,
                )

            if gate == 1 and not modified:
                action = AuditAction.GATE1_APPROVED if approved else AuditAction.GATE1_REJECTED
                # The revision Gate 1 decided on: 0 is the template as
                # instantiated, n is the n-th edit of this run's steps.
                details: dict[str, Any] = {
                    "revision": revision,
                    "approved_template_hash": instance["approvedTemplateHash"],
                }
                if not approved:
                    details = {"revision": revision}
                if comment_hash:
                    details["comment_hash"] = comment_hash
                await self._log(
                    user=user,
                    action=action,
                    instance_id=instance_id,
                    details=details,
                    outcome="SUCCESS" if approved else "FAILURE",
                    session=tx,
                )
                if approved:
                    await self._log(
                        user=user,
                        action=AuditAction.EXECUTION_STARTED,
                        instance_id=instance_id,
                        details={
                            "approved_template_hash": instance["approvedTemplateHash"],
                            "executed_template_hash": instance["executedTemplateHash"],
                        },
                        session=tx,
                    )
            elif gate == 2:
                # Gate 2 only. A refused Gate 1 approval is logged above and
                # must never be recorded as a Gate 2 decision.
                action = AuditAction.GATE2_APPROVED if approved else AuditAction.GATE2_REJECTED
                details = {"document_hash": await self._latest_document_hash(instance_id)}
                if approved:
                    # Where each send goes, and whether a person replaced the
                    # AI's pick. Names and counts only: never the destination.
                    details.update(choice_summary)
                if comment_hash:
                    details["comment_hash"] = comment_hash
                await self._log(
                    user=user,
                    action=action,
                    instance_id=instance_id,
                    details=details,
                    outcome="SUCCESS" if approved else "FAILURE",
                    session=tx,
                )

            if modified:
                # The run is closed and the rejection audited above. Nothing is
                # resumed and no step run is recorded.
                pass
            elif approved:
                await self._instances.update(
                    instance_id,
                    status="RUNNING",
                    current_step=current,
                    cursor=int(instance["cursorIndex"]),
                    session=tx,
                )
            else:
                final_status = "REJECTED_GATE1" if gate == 1 else "REJECTED_GATE2"
                await self._instances.record_step_run(
                    instance_id=instance_id,
                    step_id=current,
                    step_type=current,
                    gate=gate,
                    status="REJECTED",
                    performed_by=user.user_id,
                    result={"comments": comments},
                    session=tx,
                )
                await self._instances.update(
                    instance_id,
                    status="REJECTED",
                    current_step=current,
                    cursor=int(instance["cursorIndex"]),
                    final_status=final_status,
                    closed=True,
                    session=tx,
                )
                await self._log(
                    user=user,
                    action=AuditAction.EXECUTION_CLOSED,
                    instance_id=instance_id,
                    details={"final_status": final_status},
                    session=tx,
                )
                if token is not None and self._leases is not None:
                    await self._leases.release_owned(
                        instance_id, token, final_status, session=tx
                    )

        if modified or not approved:
            await self._discard_runtime_template_copy(instance)

        if modified:
            await self._seal(instance_id)
            raise conflict(
                "The working copy changed after approval; execution was refused.",
                {"instanceId": instance_id, "reasonCode": "WORKING_COPY_MODIFIED"},
            )

        if choices:
            # The engine resumes with this decision, so the deliver step sends
            # to the reviewer's destination instead of the AI's.
            decision["deliveries"] = dict(choices)
        if resolved:
            # Whitelist resolution is system-controlled, not a reviewer change.
            decision["resolvedDeliveries"] = dict(resolved)
        if snapshots:
            # One immutable approval per Telegram terminal step. The engine
            # carries these through the checkpoint and checks them before send.
            decision["deliverySnapshots"] = dict(snapshots)

        if not approved:
            await self._seal(instance_id)
            return await self.detail(instance_id)

        if gate == 1 and revision > 0:
            # The engine's checkpoint still holds the steps it started with;
            # Gate 1 approved the edited working copy, so that is what runs.
            decision["steps"] = list(instance["steps"])

        # Local fencing: the resume runs under this worker's lease token, and a
        # lost lease closes the attempt instead of writing another worker's run.
        existing = await self._instances.step_run_keys(instance_id)
        return await self._engine_then_reconcile(
            instance_id=instance_id,
            token=token,
            call=lambda: self._engine.resume(instance_id, decision),
            user=user,
            existing=existing,
            failure_code="ENGINE_RESUME_FAILED",
        )

    # ------------------------------------------------------------------
    # Intake
    # ------------------------------------------------------------------

    async def submit_intake(
        self,
        instance_id: str,
        *,
        file_name: str,
        mime_type: str,
        data: bytes,
        user: CurrentUser,
    ) -> dict[str, Any]:
        """Read the one document an intake pause is waiting for.

        The file is validated and read before anything is stored. If it fails,
        the run stays paused, so the operator can retry and a partial reading is
        never sent to the next step as if it were complete.
        """
        instance = await self._instances.get(instance_id)
        if instance is None:
            raise not_found(f"Workflow instance {instance_id} not found.")
        if instance["status"] != "PAUSED":
            raise conflict(
                f"This workflow is {instance['status']}; only a PAUSED workflow is waiting for a file.",
                {"instanceStatus": instance["status"]},
            )
        step = next(
            (item for item in instance["steps"] if item.get("id") == instance.get("currentStep")), None
        )
        if step is None or step.get("type") != "intake":
            raise conflict("This workflow is not waiting for a file.", {"instanceStatus": instance["status"]})

        gate = self.pending_gate(instance) or {}
        accepted = gate.get("acceptedFileTypes") or list(FILE_TYPES)
        try:
            # Reading a file is CPU work (unzip, OCR, image decode). It runs
            # off the event loop so one large scan cannot stall every other
            # request.
            reading = await asyncio.to_thread(
                read_upload,
                file_name=file_name,
                mime_type=mime_type,
                data=data,
                accepted=accepted,
            )
        except FileReadError as exc:
            # Keep the reader's status: a bad upload is 4xx, while a missing
            # PDF/OCR dependency is 503. No file is named in the audit trail.
            raise WorkflowError(
                exc.status_code,
                exc.code,
                exc.message,
                {"code": exc.code},
            ) from None
        digest = file_hash(data)

        instruction = gate.get("instruction")
        ai_summary = None
        if instruction:
            try:
                ai_summary = await self._llm.generate_text(
                    f"Instruction: {instruction}\n\n"
                    + wrap_document(str(reading["text"])[:12_000])
                    + "\n\nAnswer:",
                    system=UNTRUSTED_DATA_SYSTEM,
                    temperature=0.2,
                )
            except LlmUnavailable:
                ai_summary = None

        facts, extraction_status = await self._extract_facts(str(reading["text"]))

        submission = {
            **reading,
            "by": user.user_id,
            "fileHash": digest,
            "aiSummary": ai_summary,
            "facts": facts,
            "factCount": len(facts),
            "extractionStatus": extraction_status,
        }

        # Pattern B under a row lock: the attachment event is committed before
        # the graph moves, and the status claim stops a second upload (or a
        # cancel) from racing this one.
        async with self._db.transaction() as tx:
            claimed = await self._instances.get(instance_id, session=tx, for_update=True)
            if claimed is None:
                raise not_found(f"Workflow instance {instance_id} not found.")
            if claimed["status"] != "PAUSED" or claimed.get("currentStep") != step.get("id"):
                raise conflict(
                    f"This workflow is {claimed['status']}; it is no longer waiting for this file.",
                    {"instanceStatus": claimed["status"]},
                )
            token = (
                await self._leases.takeover(instance_id, session=tx)
                if self._fence and self._leases is not None
                else None
            )
            if self._fence and token is None:
                raise conflict(
                    "Another worker is executing this workflow. Try again when it has finished.",
                    {"instanceId": instance_id},
                )
            await self._log(
                user=user,
                action=AuditAction.ATTACHMENT_EXTRACTED,
                instance_id=instance_id,
                details={
                    "attachment_count": 1,
                    "file_hashes": [digest],
                    "extracted_chars": int(reading.get("chars") or 0),
                },
                session=tx,
            )
            if ai_summary:
                # Same AI-content contract as generated documents: hash and length
                # only, never the summary text or the prompt that produced it.
                await self._log(
                    user=user,
                    action=AuditAction.AI_CONTENT_GENERATED,
                    instance_id=instance_id,
                    details={
                        "step_id": str(step.get("id")),
                        "output_hash": sha256_hex(ai_summary),
                        "output_chars": len(ai_summary),
                        "model": self._llm.model_name,
                    },
                    actor=self._llm.model_name,
                    role="AI",
                    source="SYSTEM",
                    session=tx,
                )
            # Grounded facts are stored with the case, but an existing value
            # always wins over one read from the upload.
            merged_input = dict(claimed.get("input") or {})
            for key, value in facts.items():
                if not str(merged_input.get(key) or "").strip():
                    merged_input[key] = value
            await self._instances.update(
                instance_id,
                status="RUNNING",
                current_step=claimed.get("currentStep"),
                cursor=int(claimed["cursorIndex"]),
                input_data=merged_input,
                session=tx,
            )

        existing = await self._instances.step_run_keys(instance_id)
        return await self._engine_then_reconcile(
            instance_id=instance_id,
            token=token,
            call=lambda: self._engine.resume(instance_id, submission),
            user=user,
            existing=existing,
            failure_code="ENGINE_RESUME_FAILED",
        )

    # ------------------------------------------------------------------
    # Cancel / document / failures
    # ------------------------------------------------------------------

    async def _discard_runtime_template_copy(
        self, instance: dict[str, Any] | None
    ) -> None:
        """Remove the private managed copy created for a referenced template."""
        input_data = (instance or {}).get("input")
        if not isinstance(input_data, dict):
            return
        runtime = input_data.get("_runtime_template")
        if not isinstance(runtime, dict) or not runtime.get("managedRuntimeCopy"):
            return
        storage_path = str(runtime.get("storagePath") or "")
        if storage_path:
            await asyncio.to_thread(remove_stored_file, storage_path)

    async def cancel(self, instance_id: str, user: CurrentUser) -> dict[str, Any]:
        # Lock the row for the whole status change: a cancel that lands while an
        # approval is being claimed must win or lose as a whole, never half.
        async with self._db.transaction() as tx:
            instance = await self._instances.get(instance_id, session=tx, for_update=True)
            if instance is None:
                raise not_found(f"Workflow instance {instance_id} not found.")
            if instance["status"] in TERMINAL_STATUSES:
                raise conflict(
                    f"This workflow already finished ({instance['status']}).",
                    {"instanceStatus": instance["status"]},
                )
            async with tx.cursor() as cur:
                await cur.execute(
                    "SELECT 1 FROM workflow_deliveries "
                    " WHERE instance_id = %s AND status = 'ATTEMPTING' LIMIT 1",
                    (instance_id,),
                )
                if await cur.fetchone() is not None:
                    raise conflict(
                        "A delivery is already in progress and cannot be cancelled.",
                        {
                            "instanceId": instance_id,
                            "deliveryInProgress": True,
                        },
                    )
                await cur.execute(
                    "UPDATE workflow_deliveries "
                    "   SET status = 'FAILED', last_error = 'DELIVERY_CANCELLED', "
                    "       updated_at = now() "
                    " WHERE instance_id = %s AND status = 'PENDING'",
                    (instance_id,),
                )
            await self._log(
                user=user,
                action=AuditAction.EXECUTION_CANCELLED,
                instance_id=instance_id,
                details={"reason_code": "OPERATOR_CANCELLED"},
                session=tx,
            )
            await self._instances.update(
                instance_id,
                status="CANCELLED",
                current_step=None,
                cursor=int(instance["cursorIndex"]),
                final_status="CANCELLED",
                closed=True,
                session=tx,
            )
            await self._log(
                user=user,
                action=AuditAction.EXECUTION_CLOSED,
                instance_id=instance_id,
                details={"final_status": "CANCELLED"},
                session=tx,
            )
            # Phase 1: revoke the current generation in the same transaction
            # the status change commits in. Cancellation must work while a
            # worker is executing, so this does not check the generation.
            if self._fence and self._leases is not None:
                await self._leases.revoke(instance_id, "CANCELLED", session=tx)
        await self._discard_runtime_template_copy(instance)
        await self._seal(instance_id)
        return await self.detail(instance_id)

    async def document(self, instance_id: str, step_id: str) -> tuple[Path, str, str]:
        instance = await self._instances.get(instance_id)
        if instance is None:
            raise not_found(f"Workflow instance {instance_id} not found.")
        step = next((item for item in instance["steps"] if item.get("id") == step_id), None)
        if step is None or step.get("type") != "document":
            raise not_found(f"This instance has no document step '{step_id}'.")
        run = await self._instances.step_run(instance_id, step_id)
        result = (run or {}).get("result") or {}
        path = resolve_document(result.get("file"))
        if path is None:
            raise not_found("The generated document file no longer exists on disk.")
        return path, path.name, str(result.get("mimeType") or "application/octet-stream")

    async def _fail_instance(
        self,
        instance_id: str,
        user: CurrentUser,
        reason: str,
        token: LeaseToken | None = None,
    ) -> None:
        # Claim the engine failure under the same row lock cancel uses. The
        # status check, the terminal writes and their audit rows share one
        # transaction, so a failure that lands after a cancellation cannot log
        # EXECUTION_FAILED / EXECUTION_CLOSED or reopen the closed run. Only
        # one terminal EXECUTION_CLOSED is ever written per execution.
        async with self._db.transaction() as tx:
            instance = await self._instances.get(instance_id, session=tx, for_update=True)
            if instance is None or instance.get("closedAt"):
                return
            # Phase 1: a stale worker may never close a run owned by another
            # generation. Returning here writes nothing and does not seal.
            try:
                await self._verify_owner(instance_id, token, tx)
            except OwnershipLost:
                return
            await self._log(
                user=user,
                action=AuditAction.EXECUTION_FAILED,
                instance_id=instance_id,
                details={"reason_code": reason},
                outcome="FAILURE",
                session=tx,
            )
            await self._instances.update(
                instance_id,
                status="FAILED",
                current_step=None,
                cursor=0,
                final_status="FAILED",
                failure_code=reason,
                closed=True,
                if_open=True,
                owned_by=(token.generation, token.owner) if token else None,
                session=tx,
            )
            if token is not None and self._leases is not None:
                await self._leases.release_owned(instance_id, token, "FAILED", session=tx)
            await self._log(
                user=user,
                action=AuditAction.EXECUTION_CLOSED,
                instance_id=instance_id,
                details={"final_status": "FAILED"},
                outcome="FAILURE",
                session=tx,
            )
        await self._discard_runtime_template_copy(instance)
        await self._seal(instance_id)

    # ------------------------------------------------------------------
    # Reconcile graph result with PostgreSQL
    # ------------------------------------------------------------------

    def _reconcile_transaction(self):
        """The reconciliation transaction, or a null context without a database."""
        if self._db is None:
            return _no_transaction()
        return self._db.transaction()

    async def _reconcile(
        self,
        instance_id: str,
        result: dict[str, Any] | None,
        user: CurrentUser,
        existing: set[tuple[str, str]],
        token: LeaseToken | None = None,
    ) -> dict[str, Any]:
        result = result or {}
        interrupt = WorkflowEngine.interrupt_of(result)
        state = {key: value for key, value in result.items() if not key.startswith("__")}
        events = list(state.get("events") or [])
        steps_by_id = {
            str(step.get("id")): step for step in (state.get("steps") or [])
        }

        failure_logged = False
        written = False
        terminal = False

        # Phase 1: ownership, step rows, audit rows and the run status are one
        # transaction. A stale worker fails the ownership check before the
        # first write, and nothing here reads through `detail()` while the
        # transaction is open.
        async with self._reconcile_transaction() as tx:
            live = await self._instances.get(instance_id, session=tx, for_update=True)
            await self._verify_owner(instance_id, token, tx)
            # Renew after ownership is proven and before the first write: the
            # FOR SHARE lock from verify() is still held, so the renewal and the
            # writes share one window. It is bounded, and the release below
            # happens in this same transaction, so the lease never outlives it.
            if token is not None and self._leases is not None and self._fence:
                await self._leases.renew(
                    instance_id,
                    token,
                    seconds=self._reconcile_seconds,
                    session=tx,
                )
            if live is None or live.get("closedAt"):
                # A cancel landed first: a late graph result must not add step,
                # failure or audit rows after the terminal close.
                pass
            else:
                await self._reconcile_events(
                    tx, instance_id, user, events, steps_by_id, existing
                )
                failure_logged = any(
                    str(event.get("status")) == "FAILED" for event in events
                )
                cursor = int(state.get("cursor") or 0)
                if interrupt is not None:
                    kind = interrupt.get("kind")
                    current_step = (
                        f"gate_{int(interrupt.get('gate') or 1)}"
                        if kind == "approval"
                        else str((interrupt.get("step") or {}).get("id") or "")
                    )
                    await self._instances.update(
                        instance_id,
                        status="PAUSED",
                        current_step=current_step or None,
                        cursor=cursor,
                        final_status=None,
                        closed=False,
                        owned_by=(token.generation, token.owner) if token else None,
                        session=tx,
                    )
                    if token is not None and self._leases is not None:
                        await self._leases.release_owned(
                            instance_id, token, "PAUSED", session=tx
                        )
                else:
                    final_status = state.get("finalStatus") or "FAILED"
                    outcome = state.get("outcome") or "FAILED"
                    if final_status == "DELIVERED":
                        status = "COMPLETED"
                    elif final_status.startswith("REJECTED"):
                        status = "REJECTED"
                    else:
                        status = "FAILED"
                    written = await self._instances.update(
                        instance_id,
                        status=status,
                        current_step=None,
                        cursor=cursor,
                        final_status=final_status,
                        failure_code=state.get("failureCode"),
                        closed=True,
                        if_open=True,
                        owned_by=(token.generation, token.owner) if token else None,
                        session=tx,
                    )
                    terminal = written
                    if written and token is not None and self._leases is not None:
                        await self._leases.release_owned(
                            instance_id, token, str(final_status), session=tx
                        )
                    if written and outcome == "FAILED" and not failure_logged:
                        await self._log(
                            user=user,
                            action=AuditAction.EXECUTION_FAILED,
                            instance_id=instance_id,
                            details={
                                "reason_code": str(
                                    state.get("failureCode") or "EXECUTION_FAILED"
                                )
                            },
                            outcome="FAILURE",
                            session=tx,
                        )
                    if written:
                        await self._log(
                            user=user,
                            action=AuditAction.EXECUTION_CLOSED,
                            instance_id=instance_id,
                            details={"final_status": final_status},
                            outcome="SUCCESS" if status == "COMPLETED" else "FAILURE",
                            session=tx,
                        )
        # Committed. Only now is a terminal run safe to drop leftover staged
        # files: if the engine or reconciliation fails or is retried before
        # this commit, the checkpoint replay still needs them.
        if terminal:
            staged = [
                item
                for item in (state.get("inboundAttachments") or [])
                if isinstance(item, dict)
            ]
            if staged:
                await asyncio.to_thread(discard_staged_attachments, staged)
            await self._discard_runtime_template_copy(live)
            await self._seal(instance_id)
        return await self.detail(instance_id, user=user)

    async def _reconcile_events(
        self,
        tx: Any,
        instance_id: str,
        user: CurrentUser,
        events: list[dict[str, Any]],
        steps_by_id: dict[str, dict[str, Any]],
        existing: set[tuple[str, str]],
    ) -> None:
        """Record step rows and their audit events inside the caller's tx."""
        failure_logged = False
        for event in events:
            key = (str(event.get("stepId")), str(event.get("status")))
            gate = event.get("gate")
            if gate is None and str(event.get("stepType")).startswith("gate_"):
                gate = int(str(event["stepType"]).split("_")[1])
            await self._instances.record_step_run(
                instance_id=instance_id,
                step_id=str(event["stepId"]),
                step_type=str(event["stepType"]),
                gate=gate,
                status=str(event["status"]),
                performed_by=event.get("performedBy"),
                result=dict(event.get("result") or {}),
                session=tx,
            )
            if key in existing:
                continue
            # Automatic intake readings from an inbound channel attachment are
            # read by the intake step after Gate 1; the audit event is written
            # here in reconciliation. Hash and length only: file names never
            # reach the audit log.
            if (
                event.get("stepType") == "intake"
                and event.get("status") == "COMPLETED"
            ):
                payload = dict(event.get("result") or {})
                if str(payload.get("source") or "").upper() == "INBOUND":
                    hashes = [
                        str(item)
                        for item in (payload.get("fileHashes") or [])
                        if item
                    ]
                    if not hashes and payload.get("fileHash"):
                        hashes = [str(payload["fileHash"])]
                    chars = payload.get("extractedChars")
                    if chars is None:
                        chars = payload.get("chars") or 0
                    await self._log(
                        user=user,
                        action=AuditAction.ATTACHMENT_EXTRACTED,
                        instance_id=instance_id,
                        details={
                            "attachment_count": int(
                                payload.get("attachmentCount") or len(hashes) or 1
                            ),
                            "file_hashes": hashes,
                            "extracted_chars": int(chars),
                        },
                        session=tx,
                    )
            document_payload = dict(event.get("result") or {})
            if (
                event.get("stepType") == "document"
                and event.get("status") == "COMPLETED"
                and document_payload.get("attachedTemplate")
                and document_payload.get("attachedTemplateHash")
            ):
                await self._log(
                    user=user,
                    action=AuditAction.ATTACHMENT_EXTRACTED,
                    instance_id=instance_id,
                    details={
                        "attachment_count": 1,
                        "file_hashes": [str(document_payload["attachedTemplateHash"])],
                        "extracted_chars": int(
                            document_payload.get("attachedTemplateChars") or 0
                        ),
                    },
                    session=tx,
                )
            ai_details = ai_content_details(event)
            if ai_details is not None:
                # Rule 5: the text itself never reaches Audit, only its hash.
                await self._log(
                    user=user,
                    action=AuditAction.AI_CONTENT_GENERATED,
                    instance_id=instance_id,
                    details=ai_details,
                    actor=self._llm.model_name,
                    role="AI",
                    source="SYSTEM",
                    session=tx,
                )
            # A document step that used AI must log both events: the AI text it
            # wrote, and the file that was produced from it.
            if event.get("stepType") == "document" and event.get("status") == "COMPLETED":
                payload = dict(event.get("result") or {})
                await self._log(
                    user=user,
                    action=AuditAction.DOCUMENT_GENERATED,
                    instance_id=instance_id,
                    details={
                        "step_id": event["stepId"],
                        "document_id": payload.get("documentId")
                        or payload.get("document_id"),
                        "template_id": payload.get("templateId"),
                        "scope": payload.get("scope"),
                        "document_hash": payload.get("documentHash"),
                        "format": payload.get("format"),
                        "bytes": payload.get("bytes")
                        or payload.get("size_bytes"),
                        "size_bytes": payload.get("size_bytes")
                        or payload.get("bytes"),
                        "placeholder_count": payload.get("placeholderCount"),
                        # AUTO or PATTERN only: the file name itself may hold
                        # request subjects, so it never reaches the audit log.
                        "naming_mode": payload.get("namingMode"),
                        "workflow_instance_id": instance_id,
                    },
                    session=tx,
                )
            elif event.get("stepType") in TERMINAL_TYPES and event.get("status") == "COMPLETED":
                payload = dict(event.get("result") or {})
                recipient_hash = payload.get("recipientHash")
                delivered_details: dict[str, Any] = {
                    "channel": payload.get("channel"),
                    "delivered": bool(payload.get("delivered")),
                    "mode": payload.get("mode", "simulated"),
                    # Who chose the destination: a person or the AI.
                    "destination_mode": self._destination_mode(payload),
                    # `recipient_hash` is kept for provenance compatibility;
                    # both keys carry the same SHA-256, never the address.
                    "recipient_hash": recipient_hash,
                    "identifier_hash": recipient_hash,
                    "recipient_changed_by_human": bool(
                        payload.get("recipientChangedByHuman")
                    ),
                    "attachment_count": int(payload.get("attachmentCount") or 0),
                    "attachment_ids": [
                        str(item) for item in (payload.get("attachmentIds") or [])
                    ],
                }
                if "integrityVerified" in payload:
                    delivered_details["integrity_verified"] = bool(
                        payload.get("integrityVerified")
                    )
                if payload.get("snapshotHash"):
                    delivered_details["snapshot_hash"] = payload.get("snapshotHash")
                await self._log(
                    user=user,
                    action=AuditAction.JOB_DELIVERED,
                    instance_id=instance_id,
                    details=delivered_details,
                    session=tx,
                )
            elif event.get("status") == "FAILED" and not failure_logged:
                # One failed step, one EXECUTION_FAILED row. The run-level
                # failure below must not repeat it.
                failure_logged = True
                failed_result = dict(event.get("result") or {})
                reason = str(failed_result.get("reason") or "STEP_FAILED")
                details: dict[str, Any] = {"reason_code": reason}
                step_type = str(event.get("stepType"))
                if step_type in TERMINAL_TYPES:
                    step = steps_by_id.get(str(event.get("stepId"))) or {}
                    config = dict(step.get("config") or {})
                    details.update(
                        {
                            "channel": "GMAIL" if step_type == "gmail" else "TELEGRAM",
                            "destination_mode": self._destination_mode(
                                {"recipientMode": config.get("recipientMode")}
                            ),
                            "error_code": reason,
                            "phase": "DELIVERY",
                        }
                    )
                    if "integrityVerified" in failed_result:
                        details["integrity_verified"] = bool(
                            failed_result["integrityVerified"]
                        )
                elif step_type == "document":
                    step = steps_by_id.get(str(event.get("stepId"))) or {}
                    config = dict(step.get("config") or {})
                    details.update(
                        {
                            "template_id": config.get("templateId") or None,
                            "scope": config.get("outputScope") or "PERSONAL",
                            "format": config.get("outputFormat") or None,
                            "error_code": reason,
                            "phase": "DOCUMENT_GENERATION",
                        }
                    )
                await self._log(
                    user=user,
                    action=AuditAction.EXECUTION_FAILED,
                    instance_id=instance_id,
                    details=details,
                    outcome="FAILURE",
                    session=tx,
                )


__all__ = ["InstanceService"]
