"""CASE — route one inbound message to the workflows that accept it.

Order is fixed and security-first:

1. `IngressGate.authorize` runs inside the existing `standardize_message`
   (via `ingress=`), so an unwhitelisted sender is blocked and audited before
   any template is even considered.
2. Only active templates whose first step is `trigger_email` / `trigger_telegram`
   for this channel are candidates. Before a candidate is started, its selection
   condition is answered against the same normalized message (Phase C). A FALSE
   or unanswerable condition skips that candidate and leaves every other trigger
   candidate in play.
3. `SPECIFIC_WHITELISTED` further narrows a candidate to the configured
   whitelist entry; a sender allowed globally but not for that workflow simply
   skips it (no crash, no run).
4. When **no** trigger template accepts this channel, the message is a free-form
   request: it is handed to the AI Intent flow (`request_flow.start_request`),
   which classifies the text, starts the active APPROVED template it selects, or
   records `AI_TEMPLATE_NO_MATCH` and starts nothing. A channel with a trigger
   template never reaches this step, so a deliberately scoped trigger is not
   bypassed by content matching.

Nothing here parses, normalises, decrypts, matches whitelist rules or
re-implements AI matching/drafting itself.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from uuid import UUID, uuid4

from ..ai_intent.request_flow import ai_decision_of, request_text
from ..ai_intent.selection import (
    NO_SELECTION_MATCH,
    allows_template_selection,
    message_values,
)
from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger, NullAuditLogger
from ..security.models import CurrentUser, Role
from ..security.whitelist import (
    IngressBlocked,
    IngressGate,
    entry_matches_any,
    identifier_hash,
    log_pending_mapping,
)
from ..standardization.adapters.base import StandardizationError
from ..standardization.adapters.gmail import parse_gmail
from ..standardization.service import message_content_hash, standardize_message
from ..standardization.utils import sha256_hex
from . import attachments as inbound_attachments
from .gmail_auth import evaluate_gmail_auth
from ..workflow.config import get_workflow_settings
from ..workflow.errors import WorkflowError
from ..workflow.inbound_attachments import discard_staged_attachments
from ..workflow.schemas import NODE_BY_TYPE, WorkflowStep
from .identity import AI_REQUEST_KEY, instance_id_for

logger = logging.getLogger(__name__)

CHANNEL_TRIGGER = {"GMAIL": "trigger_email", "TELEGRAM": "trigger_telegram"}
ANY_WHITELISTED = "ANY_WHITELISTED"
SPECIFIC_WHITELISTED = "SPECIFIC_WHITELISTED"
# Audit's `Code` contract for a routing reason code.
_REASON_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


def _template_eligible(template: dict[str, Any]) -> bool:
    """Only an active, approved, non-archived template may start.

    The provider query already filters ACTIVE + APPROVED rows; a template dict
    that carries no status is treated as filtered by the caller. An explicit
    non-approved status is refused here as defence in depth.
    """
    if not bool(template.get("isActive", template.get("is_active", False))):
        return False
    if template.get("archivedAt") or template.get("archived_at"):
        return False
    status = template.get("reviewStatus", template.get("review_status"))
    return status is None or str(status).strip().upper() == "APPROVED"


def _routing_reason_code(value: Any) -> str:
    code = str(value or "").strip().upper()
    return code if code and _REASON_CODE.match(code) else "NO_MATCHING_TRIGGER"

# A Telegram username starts with a letter and is never all digits, so a
# username can never pass for a numeric id.
_TELEGRAM_USERNAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,31}$")

TemplateProvider = Callable[[dict[str, Any]], Awaitable[list[dict[str, Any]]]]
StartWorkflow = Callable[..., Awaitable[Any]]
RequestFlow = Callable[..., Awaitable[dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class IngressOutcome:
    blocked: bool
    triggered: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    reason: str | None = None
    # Instance ids this message started, in start order. The ingress claim
    # stores them, so a replay can be traced to the runs it owns. Empty when a
    # double is used or nothing started.
    executions: list[str] = field(default_factory=list)


def _instance_id_of(value: Any) -> str:
    """The instance id from a start result, whatever shape the caller returns.

    `InstanceService.start` answers with `{"instance": {...}, "stepRuns": [...]}`,
    so the id is read from the nested instance first.
    """
    if isinstance(value, dict):
        nested = value.get("instance")
        if isinstance(nested, dict):
            inner = (
                nested.get("instanceId")
                or nested.get("instance_id")
                or nested.get("id")
            )
            if inner:
                return str(inner)
        candidate = (
            value.get("instanceId")
            or value.get("instance_id")
            or value.get("executionId")
            or value.get("id")
        )
        return str(candidate) if candidate else ""
    candidate = getattr(value, "instance_id", None)
    return str(candidate) if candidate else ""


def sender_identities(channel: str, raw: dict[str, Any]) -> tuple[str, ...]:
    """Every identity the whitelist may match for this raw message.

    The first value is the primary identity: the stable one the audit hashes.
    Telegram offers the numeric `from.id` (always present and stable) and, when
    the person has set one, `from.username`. A stored rule may name either, so
    nothing usable is dropped. The username is read from `from` only, never
    from the chat, a bot block or the bot token.

    Gmail has one identity: the parsed sender address.
    """
    if not isinstance(raw, dict):
        return ()
    if channel == "GMAIL":
        try:
            address = parse_gmail(raw).from_addr
        except Exception:
            return ()
        return (address,) if address else ()

    message = raw.get("message")
    if message is None and "message_id" in raw and "chat" in raw:
        message = raw  # bare Message object, no Update envelope
    if not isinstance(message, dict):
        return ()
    sender = message.get("from")
    if not isinstance(sender, dict):
        return ()

    identities: list[str] = []
    user_id = sender.get("id")
    if isinstance(user_id, int) and not isinstance(user_id, bool) and user_id > 0:
        identities.append(str(user_id))

    username = sender.get("username")
    if isinstance(username, str):
        handle = username.strip().lstrip("@").lower()
        if _TELEGRAM_USERNAME_RE.match(handle):
            identities.append(handle)
    return tuple(identities)


class IngressDispatcher:
    def __init__(
        self,
        *,
        workspace_id: str,
        gate: IngressGate,
        templates: TemplateProvider,
        start_workflow: StartWorkflow,
        start_request: RequestFlow | None = None,
        existing_workflow: Callable[[str], Awaitable[Any]] | None = None,
        audit: AuditLogger | None = None,
        gmail_auth_required: bool = False,
        template_selector: Any | None = None,
    ) -> None:
        self._workspace_id = workspace_id
        self._gate = gate
        self._templates = templates
        self._start = start_workflow
        self._request_flow = start_request
        # The existing TemplateService, used only to pick one best template
        # when more than one eligible trigger matches. Never a second matcher.
        self._template_selector = template_selector
        # Reads one stored run, used to adopt it when a message is replayed.
        self._existing = existing_workflow
        self._audit = audit or NullAuditLogger()
        self._gmail_auth_required = bool(gmail_auth_required)

    async def handle(
        self,
        *,
        channel: str,
        raw: dict[str, Any],
        operator: dict[str, Any],
        templates: list[dict[str, Any]] | None = None,
        claim_id: str | None = None,
        telegram_token: str | None = None,
    ) -> IngressOutcome:
        """Route one message.

        `claim_id` is the durable claim the worker acquired. It makes the run id
        of each triggered template deterministic, so a replay after a crash
        adopts the existing run instead of starting a second one.

        The worker fetches the active-template list once per polling cycle and
        passes it in; `None` falls back to the provider (tests, one-off calls).
        """
        channel = (channel or "").strip().upper()
        operator_id = str(operator.get("operator_id") or "")
        role = str(operator.get("role") or "operator").upper()
        if channel not in CHANNEL_TRIGGER or not operator_id:
            return IngressOutcome(blocked=False, reason="UNSUPPORTED_CHANNEL")

        identities = sender_identities(channel, raw)
        sender = identities[0] if identities else ""

        # request_ref is hashed: a Telegram source_message_id embeds the chat id,
        # and an IMAP UID is only unique inside one mailbox. The channel and the
        # operator are part of the input so two operators never share a ref.
        raw_id = str(raw.get("update_id") or raw.get("id") or sender or "")
        request_ref = sha256_hex(f"{channel}:{operator_id}:{raw_id}")

        if not sender:
            # No readable sender: fail closed through the same gate, so the block
            # is the catalogued rejection (reason BLOCKED_INVALID_SENDER) and no
            # workflow can start. There is no sender to hash, so the hash is of
            # an empty identifier; no raw content is recorded.
            try:
                await self._gate.authorize(
                    workspace_id=self._workspace_id,
                    operator_id=operator_id,
                    channel=channel,
                    sender_identifier="",
                    request_ref=request_ref,
                )
            except IngressBlocked as blocked:
                return IngressOutcome(blocked=True, reason=blocked.decision.reason_code)
            return IngressOutcome(blocked=True, reason="BLOCKED_INVALID_SENDER")
        try:
            await self._audit.log_event(
                workspace_id=self._workspace_id,
                actor=operator_id,
                role=role,
                action=AuditAction.JOB_RECEIVED.value,
                target=f"ingress:{channel}",
                source=channel,
                outcome="SUCCESS",
                details={
                    "channel": channel,
                    "request_ref": request_ref,
                    "identifier_hash": identifier_hash(channel, sender),
                },
                execution_id=None,
            )
        except Exception:
            # Pattern C: a failed audit write must not change the security path;
            # the gate below still decides, and its own rejection is audited.
            logger.warning("ingress audit write failed action=JOB_RECEIVED")

        if channel == "GMAIL" and self._gmail_auth_required and sender:
            evidence = evaluate_gmail_auth(raw, from_addr=sender)
            if not evidence.ok:
                await self._audit_dkim_rejection(
                    actor=operator_id,
                    role=role,
                    request_ref=request_ref,
                    sender=sender,
                    reason_code=evidence.reason_code,
                )
                return IngressOutcome(blocked=True, reason="BLOCKED_DKIM_SPF_FAILED")

        try:
            message = await standardize_message(
                channel,  # type: ignore[arg-type]
                raw,
                workspace_id=self._workspace_id,
                audit=self._audit,
                ingress=self._gate,
                operator_id=operator_id,
                sender_identifier=sender,
                sender_identifiers=identities,
                request_ref=request_ref,
            )
        except IngressBlocked as blocked:
            return IngressOutcome(blocked=True, reason=blocked.decision.reason_code)
        except StandardizationError as exc:
            return IngressOutcome(blocked=False, reason=exc.code)
        except Exception:
            # The gate already fails closed; anything else escaping here is a
            # defect. Block this message instead of letting the caller continue
            # to trigger evaluation with a message that was never verified.
            logger.warning("ingress standardization failed channel=%s", channel)
            return IngressOutcome(blocked=True, reason="INGRESS_ERROR")

        # Attachments are fetched only after the whitelist gate accepted the
        # message. Gmail already carries the bytes in the raw message; Telegram
        # is asked for its file only now that the sender is authorized. The
        # bytes are staged per run as opaque references; content is never read
        # here, only by the intake step after Gate 1.
        raw_files: list[inbound_attachments.RawAttachment] = []
        try:
            if channel == "GMAIL":
                raw_files = inbound_attachments.gmail_attachments(raw)
            elif channel == "TELEGRAM" and inbound_attachments.has_telegram_attachments(raw):
                raw_files = await inbound_attachments.telegram_attachments(
                    raw, telegram_token
                )
        except inbound_attachments.InboundAttachmentError as exc:
            logger.warning(
                "ingress attachment extraction failed channel=%s code=%s",
                channel,
                exc.code,
            )
            return IngressOutcome(blocked=False, reason=exc.code)

        if templates is None:
            try:
                templates = await self._templates(operator)
            except Exception:
                logger.warning("ingress template lookup failed")
                return IngressOutcome(blocked=False, reason="TEMPLATE_LOOKUP_FAILED")

        triggered: list[str] = []
        skipped: list[str] = []
        executions: list[str] = []
        trigger_candidates = 0
        selection_declined = 0
        selection_evaluated = 0
        # Built once per message: every trigger candidate answers the same
        # source/subject/body. With the flag off no condition is read.
        selection_enabled = get_workflow_settings().selection_conditions_enabled
        selection_values = message_values(message)
        case_input = {
            "subject": message.subject or "",
            "body_text": message.body_text,
            "source": channel,
            "sender": message.sender.id,
            "request_ref": request_ref,
        }
        # Friendly names for the Runs view only, and only when the provider
        # gave one. `sender` stays the exact, usable identifier.
        if message.sender.display_name:
            case_input["sender_name"] = message.sender.display_name
        username = str((message.metadata or {}).get("telegram_username") or "")
        if username:
            case_input["sender_username"] = username
        eligible_triggers: list[dict[str, Any]] = []
        for template in templates:
            trigger = self._trigger_for(template, channel)
            if trigger is None:
                continue
            trigger_candidates += 1
            template_id = str(template.get("templateId") or template.get("template_id") or "")
            if not template_id:
                continue
            if not _template_eligible(template):
                # Inactive, unapproved or archived: never a candidate.
                skipped.append(template_id)
                continue
            if not await self._sender_scope_allows(trigger, channel, identities):
                skipped.append(template_id)
                await self._audit_routing(
                    "WORKFLOW_TRIGGER_SCOPE_SKIPPED",
                    actor=operator_id,
                    role=role,
                    source=channel,
                    target=f"template:{template_id}",
                    details={
                        "channel": channel,
                        "identifier_hash": identifier_hash(channel, sender),
                        "reason_code": "SENDER_NOT_IN_TRIGGER_SCOPE",
                        "request_ref": request_ref,
                    },
                )
                continue
            selection_evaluated += 1
            if not allows_template_selection(
                template, selection_values, enabled=selection_enabled
            ):
                # The condition is FALSE, its field is missing, or it cannot be
                # read: skip this candidate before any instance exists. The
                # remaining trigger candidates are still considered, and content
                # matching is never used as a fallback for a declined trigger.
                selection_declined += 1
                skipped.append(template_id)
                continue
            # Eligible: active, approved, in this sender's trigger scope and
            # past its selection condition. Start is decided after the loop so
            # ONE message can start at most ONE workflow.
            eligible_triggers.append(
                {"template": template, "template_id": template_id}
            )

        ai_no_match_reason: str | None = None
        if eligible_triggers:
            chosen: dict[str, Any] | None = None
            ai_decision: dict[str, Any] | None = None
            if len(eligible_triggers) == 1:
                chosen = eligible_triggers[0]
            else:
                adopted = await self._adopt_existing_trigger(
                    eligible_triggers,
                    claim_id=claim_id,
                    channel=channel,
                    request_ref=request_ref,
                )
                if adopted is not None:
                    triggered.append(adopted["template_id"])
                    executions.append(adopted["instance_id"])
                else:
                    selector = self._template_selector
                    if selector is None:
                        # Never choose the first candidate when matching fails.
                        logger.warning(
                            "ingress.trigger_match_unavailable candidates=%d",
                            len(eligible_triggers),
                        )
                        ai_no_match_reason = "NO_MATCHING_TRIGGER"
                    else:
                        decision_execution_id = (
                            instance_id_for(claim_id, AI_REQUEST_KEY)
                            if claim_id
                            else str(uuid4())
                        )
                        decision = await selector.match_candidates(
                            request_text=request_text(message),
                            templates=[item["template"] for item in eligible_triggers],
                            selection_values=selection_values,
                        )
                        if not decision.get("matched"):
                            await selector.record_no_match(
                                decision, execution_id=decision_execution_id
                            )
                            ai_no_match_reason = _routing_reason_code(
                                decision.get("reason")
                            )
                        else:
                            chosen_id = str(decision.get("templateId") or "")
                            chosen = next(
                                (
                                    item
                                    for item in eligible_triggers
                                    if item["template_id"] == chosen_id
                                ),
                                None,
                            )
                            if chosen is None:
                                fallback = {
                                    **decision,
                                    "matched": False,
                                    "reason": "NO_CONFIDENT_MATCH",
                                }
                                await selector.record_no_match(
                                    fallback, execution_id=decision_execution_id
                                )
                                ai_no_match_reason = "NO_CONFIDENT_MATCH"
                            else:
                                run_id = (
                                    instance_id_for(claim_id, chosen_id)
                                    if claim_id
                                    else None
                                )
                                await selector.record_selected(
                                    decision,
                                    execution_id=run_id or decision_execution_id,
                                )
                                ai_decision = decision
            if chosen is not None:
                template_id, instance_id = await self._start_trigger_candidate(
                    chosen,
                    channel=channel,
                    operator=operator,
                    claim_id=claim_id,
                    request_ref=request_ref,
                    message=message,
                    case_input=case_input,
                    raw_files=raw_files,
                    ai_decision=ai_decision,
                )
                triggered.append(template_id)
                if instance_id:
                    executions.append(instance_id)

        request: dict[str, Any] | None = None
        if trigger_candidates == 0 and self._request_flow is not None:
            # No trigger template accepts this channel: classify the request.
            # `start_request` only sees active APPROVED templates (D2), keeps an
            # AI draft PENDING, and records AI_TEMPLATE_SELECTED /
            # AI_TEMPLATE_NO_MATCH under the id created here, which the run it
            # starts then reuses.
            #
            # The id is derived from the claim, so a replay reuses the run this
            # message already started instead of classifying and starting again.
            request_execution_id = (
                instance_id_for(claim_id, AI_REQUEST_KEY) if claim_id else str(uuid4())
            )
            already = await self._existing_instance(
                request_execution_id,
                template_id=None,
                channel=channel,
                request_ref=request_ref,
            )
            if already is not None:
                request = {
                    "status": "STARTED",
                    "executionId": str(already["instanceId"]),
                    "instanceId": str(already["instanceId"]),
                    "templateId": already.get("templateId"),
                }
            else:
                staged = None
                try:
                    request_kwargs: dict[str, Any] = {
                        "message": message,
                        "user": self._current_user(operator),
                        "execution_id": request_execution_id,
                        # The run records its own JOB_RECEIVED with this ref and the
                        # hash Standardization already logged, so the sealed
                        # provenance objective resolves to this request.
                        "request_ref": request_ref,
                        "std_message_output_hash": message_content_hash(message),
                    }
                    if raw_files:
                        staged = await asyncio.to_thread(
                            inbound_attachments.stage_attachments, raw_files
                        )
                        request_kwargs["attachments"] = staged
                    request = await self._request_flow(**request_kwargs)
                    if staged and str(request.get("status") or "") != "STARTED":
                        await asyncio.to_thread(discard_staged_attachments, staged)
                except WorkflowError as exc:
                    if staged:
                        await asyncio.to_thread(discard_staged_attachments, staged)
                    adopted = await self._adopt_after_conflict(
                        exc,
                        instance_id=request_execution_id,
                        template_id=None,
                        channel=channel,
                        request_ref=request_ref,
                    )
                    if adopted is None:
                        raise
                    request = {
                        "status": "STARTED",
                        "executionId": str(adopted["instanceId"]),
                        "instanceId": str(adopted["instanceId"]),
                        "templateId": adopted.get("templateId"),
                    }
                except Exception:
                    if staged:
                        await asyncio.to_thread(discard_staged_attachments, staged)
                    raise
            if request.get("status") == "STARTED":
                matched_template = str(request.get("templateId") or "")
                if matched_template:
                    triggered.append(matched_template)
                request_instance = _instance_id_of(request)
                if request_instance:
                    executions.append(request_instance)

        if not triggered:
            # A trigger that the selection condition declined gives a more exact
            # reason than "no trigger at all", but only when every candidate that
            # reached the condition was declined. A candidate that passed the
            # condition and was then refused by the engine is not a selection
            # rejection, so the ordinary reason code is kept.
            await self._audit_routing(
                "WORKFLOW_TRIGGER_NO_MATCH",
                actor=operator_id,
                role=role,
                source=channel,
                target=f"ingress:{channel}",
                details={
                    "channel": channel,
                    "identifier_hash": identifier_hash(channel, sender),
                    "reason_code": (
                        NO_SELECTION_MATCH
                        if selection_declined
                        and selection_declined == selection_evaluated
                        else (ai_no_match_reason or "NO_MATCHING_TRIGGER")
                    ),
                    "request_ref": request_ref,
                },
            )
        reason = (
            "NO_MATCH"
            if not triggered and (request is not None or ai_no_match_reason is not None)
            else None
        )
        return IngressOutcome(
            blocked=False,
            triggered=triggered,
            skipped=skipped,
            reason=reason,
            executions=executions,
        )

    async def _adopt_existing_trigger(
        self,
        candidates: list[dict[str, Any]],
        *,
        claim_id: str | None,
        channel: str,
        request_ref: str,
    ) -> dict[str, str] | None:
        """Adopt the one run a replayed claim already owns, before matching."""
        if not claim_id or self._existing is None:
            return None
        for candidate in candidates:
            template_id = str(candidate["template_id"])
            run_id = instance_id_for(claim_id, template_id)
            existing = await self._existing_instance(
                run_id,
                template_id=template_id,
                channel=channel,
                request_ref=request_ref,
            )
            if existing is not None:
                return {
                    "template_id": template_id,
                    "instance_id": str(existing["instanceId"]),
                }
        return None

    async def _start_trigger_candidate(
        self,
        candidate: dict[str, Any],
        *,
        channel: str,
        operator: dict[str, Any],
        claim_id: str | None,
        request_ref: str,
        message: Any,
        case_input: dict[str, Any],
        raw_files: list[inbound_attachments.RawAttachment],
        ai_decision: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """Start the one selected trigger template; stage files only now."""
        template_id = str(candidate["template_id"])
        # One claim and one template own one run: the same message always
        # resolves to the same execution id.
        run_id = instance_id_for(claim_id, template_id) if claim_id else None
        start_kwargs: dict[str, Any] = {
            "template_id": template_id,
            "case_input": case_input,
            "user": self._current_user(operator),
            "source": channel,
            "request_ref": request_ref,
            # Same value as MESSAGE_STANDARDIZED.output_hash, so the run
            # can record which standardized message it acted on.
            "std_message_output_hash": message_content_hash(message),
        }
        if ai_decision is not None:
            start_kwargs["ai_template_id"] = template_id
            start_kwargs["ai_decision"] = ai_decision_of(ai_decision)
        if run_id is not None:
            start_kwargs["instance_id"] = run_id
        staged: list[dict[str, Any]] | None = None
        if raw_files:
            staged = await asyncio.to_thread(
                inbound_attachments.stage_attachments, raw_files
            )
            start_kwargs["attachments"] = staged
        try:
            started = await self._start(**start_kwargs)
        except WorkflowError as exc:
            if staged:
                await asyncio.to_thread(discard_staged_attachments, staged)
            # An expected duplicate-id conflict is the replay: adopt the run
            # the first attempt created. Any other start failure propagates
            # so the worker retries and never marks the claim handled.
            adopted = await self._adopt_after_conflict(
                exc,
                instance_id=run_id,
                template_id=template_id,
                channel=channel,
                request_ref=request_ref,
            )
            if adopted is None:
                raise
            return template_id, str(adopted["instanceId"])
        except Exception:
            if staged:
                await asyncio.to_thread(discard_staged_attachments, staged)
            raise
        return template_id, _instance_id_of(started)

    async def _existing_instance(
        self,
        instance_id: str | None,
        *,
        template_id: str | None,
        channel: str,
        request_ref: str,
    ) -> dict[str, Any] | None:
        """The stored run that already owns this message, when it is safe to adopt.

        Adoption is verified, never assumed: the id, the template (when it is
        known), the channel and the stored request reference must all agree. A
        run that cannot be matched is not reused.
        """
        if not instance_id or self._existing is None:
            return None
        try:
            detail = await self._existing(instance_id)
        except Exception:
            logger.warning("ingress existing instance lookup failed")
            return None
        instance = detail.get("instance") if isinstance(detail, dict) else None
        if not isinstance(instance, dict):
            return None
        if str(instance.get("instanceId") or "") != str(instance_id):
            return None
        if template_id is not None and str(instance.get("templateId") or "") != template_id:
            return None
        if str(instance.get("source") or "").upper() != channel:
            return None
        stored = instance.get("input")
        if isinstance(stored, dict):
            stored_ref = stored.get("request_ref")
            if stored_ref not in (None, "") and str(stored_ref) != request_ref:
                return None
        return instance

    async def _adopt_after_conflict(
        self,
        exc: WorkflowError,
        *,
        instance_id: str | None,
        template_id: str | None,
        channel: str,
        request_ref: str,
    ) -> dict[str, Any] | None:
        """Return the existing run only for the expected duplicate-id conflict."""
        if instance_id is None or exc.status_code != 409:
            return None
        details = exc.details if isinstance(exc.details, dict) else {}
        if str(details.get("instanceId") or "") != str(instance_id):
            return None
        return await self._existing_instance(
            instance_id,
            template_id=template_id,
            channel=channel,
            request_ref=request_ref,
        )

    async def _audit_dkim_rejection(
        self,
        *,
        actor: str,
        role: str,
        request_ref: str,
        sender: str,
        reason_code: str,
    ) -> None:
        """Audit a DKIM/SPF failure without storing the sender address."""
        details = {
            "channel": "GMAIL",
            "reason_code": reason_code,
            "identifier_hash": identifier_hash("GMAIL", sender),
            "request_ref": request_ref,
        }
        try:
            await self._audit.log_event(
                workspace_id=self._workspace_id,
                actor=actor,
                role=role,
                action=AuditAction.INGRESS_REJECTED_DKIM_FAIL.value,
                target="ingress:GMAIL",
                source="GMAIL",
                outcome="FAILURE",
                details=details,
                execution_id=None,
            )
        except Exception:
            logger.warning(
                "ingress audit write failed action=INGRESS_REJECTED_DKIM_FAIL"
            )

    async def _audit_routing(
        self,
        action_value: str,
        *,
        actor: str,
        role: str,
        source: str,
        target: str,
        details: dict[str, Any],
    ) -> None:
        """Persist a routing event when the catalogue has it, else log the gap.

        Both trigger actions are catalogued (`WorkflowTriggerDetails`); the
        fallback stays for this module's own event and any future action, so no
        caller change is needed when an action is added to the catalogue.
        """
        try:
            action = AuditAction(action_value)
        except ValueError:
            log_pending_mapping(
                action_value,
                actor=actor,
                role=role,
                source=source,
                target=target,
                workspace_id=self._workspace_id,
                correlation_id=details.get("request_ref"),
                details=details,
            )
            return
        try:
            await self._audit.log_event(
                workspace_id=self._workspace_id,
                actor=actor,
                role=role,
                action=action.value,
                target=target,
                source=source,
                outcome="SUCCESS",
                details=details,
                execution_id=None,
            )
        except Exception:
            logger.warning("ingress audit write failed action=%s", action_value)

    @staticmethod
    def _trigger_for(template: dict[str, Any], channel: str) -> dict[str, Any] | None:
        steps = template.get("steps") or []
        if not steps or not isinstance(steps[0], dict):
            return None
        first = steps[0]
        if first.get("type") != CHANNEL_TRIGGER[channel]:
            return None
        try:
            config = WorkflowStep.model_validate(first).effective_config()
        except Exception:
            node = NODE_BY_TYPE.get(str(first.get("type")))
            config = dict(node.defaults) if node else {}
            config.update(first.get("config") or {})
        return {"step": first, "config": config}

    async def _sender_scope_allows(
        self, trigger: dict[str, Any], channel: str, identities: tuple[str, ...]
    ) -> bool:
        config = trigger["config"]
        scope = str(config.get("senderScope") or ANY_WHITELISTED).upper()
        if scope != SPECIFIC_WHITELISTED:
            return True
        entry_id = str(config.get("whitelistEntryId") or "").strip()
        if not entry_id:
            return False
        entry = await self._gate.store.get(entry_id, self._workspace_id)
        if entry is None or str(entry.get("channel") or "").upper() != channel:
            return False
        return entry_matches_any(entry, channel, identities)

    def _current_user(self, operator: dict[str, Any]) -> CurrentUser:
        try:
            role = Role(str(operator.get("role") or "operator"))
        except ValueError:
            role = Role.OPERATOR
        return CurrentUser(
            user_id=str(operator["operator_id"]),
            role=role,
            workspace_id=UUID(self._workspace_id),
            email=str(operator.get("email") or ""),
            display_name=str(operator.get("display_name") or "CASE member"),
        )


__all__ = [
    "ANY_WHITELISTED",
    "CHANNEL_TRIGGER",
    "IngressDispatcher",
    "IngressOutcome",
    "SPECIFIC_WHITELISTED",
    "sender_identities",
]