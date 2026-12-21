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

from ..ai_intent.template_fill import (
    TEMPLATE_FILL_MARKER,
    looks_like_referenced_template_fill,
    looks_like_template_fill,
    resolve_referenced_template,
)
from ..ai_intent.document_request import (
    AMBIGUOUS_FORMAT_MESSAGE,
    SUPPORTED_FORMATS_QUESTION,
    UNSUPPORTED_FORMAT_MESSAGE,
    document_source_attachment_names,
    input_document_format,
    parse_document_request,
    parse_format_change,
    parse_format_choice,
    with_selected_format,
)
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
from .clarifications import (
    DEFAULT_CLARIFICATION_QUESTION,
    PendingClarifications,
    maybe_await,
)
from .identity import AI_REQUEST_KEY, instance_id_for

logger = logging.getLogger(__name__)

CHANNEL_TRIGGER = {"GMAIL": "trigger_email", "TELEGRAM": "trigger_telegram"}
ANY_WHITELISTED = "ANY_WHITELISTED"
SPECIFIC_WHITELISTED = "SPECIFIC_WHITELISTED"
TRIGGER_MODE_SINGLE_BEST = "SINGLE_BEST"
TRIGGER_MODE_MULTI = "MULTI"
_TRIGGER_REASON_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_CANCEL_COMMANDS = frozenset({"/cancel", "/reset"})
_NEW_REQUEST_PATTERN = re.compile(
    r"\b(?:create|make|generate|build|produce|prepare|export|save|write|draft|compile)\b"
    r".*\b(?:report|document|file|presentation|spreadsheet|workbook|worksheet|"
    r"letter|invoice|proposal|resume|cv)\b",
    re.I,
)
_SOURCE_NEW_REQUEST_PATTERN = re.compile(
    r"\b(?:summari[sz]e|convert|extract|translate)\b"
    r".*\b(?:this|attached|uploaded|provided)\b",
    re.I,
)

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
    # A clarification question for the sender. The worker sends it when the
    # dispatcher did not already have a Telegram token; success is recorded
    # only after the provider accepts the reply.
    clarification: str | None = None
    reply_chat_id: str | None = None
    # The verified whitelisted Gmail sender, for a clarification reply. Never
    # set before the ingress gate accepted the message.
    reply_email: str | None = None
    replied: bool = False


def _step_value(step: Any, name: str, default: Any = None) -> Any:
    if isinstance(step, dict):
        return step.get(name, default)
    return getattr(step, name, default)


def _template_document_steps(template: dict[str, Any]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for step in template.get("steps") or []:
        if _step_value(step, "type") != "document":
            continue
        config = _step_value(step, "config", {}) or {}
        steps.append(dict(config) if isinstance(config, dict) else {})
    return steps


def _template_can_generate_document(
    template: dict[str, Any], requested_format: str | None
) -> bool:
    """Whether a trigger template can produce the explicitly requested format."""
    requested = str(requested_format or "").strip().upper()
    for config in _template_document_steps(template):
        reference = str(config.get("templateId") or "").strip()
        if reference and reference != "CUSTOM_FORMAT":
            # A managed document template resolves its format in DocumentService.
            return True
        if reference == "CUSTOM_FORMAT":
            fmt = str(config.get("outputFormat") or "").strip().upper()
        else:
            fmt = str(config.get("templateFormat") or "PDF").strip().upper()
        if not fmt or not requested or fmt == requested:
            return True
    return False


def _template_uses_custom_document(template: dict[str, Any]) -> bool:
    return any(
        str(config.get("templateId") or "").strip() == "CUSTOM_FORMAT"
        for config in _template_document_steps(template)
    )


def _template_has_intake(template: dict[str, Any]) -> bool:
    return any(
        _step_value(step, "type") == "intake"
        for step in template.get("steps") or []
    )


def _template_eligible(template: dict[str, Any]) -> bool:
    """Only an active, approved, non-archived template may start."""
    if not bool(template.get("isActive", template.get("is_active", False))):
        return False
    if template.get("archivedAt") or template.get("archived_at"):
        return False
    status = template.get("reviewStatus", template.get("review_status"))
    return status is not None and str(status).strip().upper() == "APPROVED"


def _reason_code(value: Any) -> str:
    code = str(value or "").strip().upper()
    return code if code and _TRIGGER_REASON_CODE.match(code) else "NO_MATCHING_TRIGGER"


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


def is_clarification_cancel(text: str | None) -> bool:
    """True for the Telegram /cancel and /reset commands."""
    parts = str(text or "").strip().split()
    if not parts:
        return False
    return parts[0].lower().split("@", 1)[0] in _CANCEL_COMMANDS


def _asks_for_format(question: str | None) -> bool:
    text = " ".join(str(question or "").split())
    return (
        text in {AMBIGUOUS_FORMAT_MESSAGE, SUPPORTED_FORMATS_QUESTION}
        or text.startswith("More than one document format was requested.")
        or text.startswith("Which format should I generate?")
    )


def _looks_like_new_request(text: str | None) -> bool:
    flat = " ".join(str(text or "").split())
    if not flat:
        return False
    return bool(
        _NEW_REQUEST_PATTERN.search(flat)
        or _SOURCE_NEW_REQUEST_PATTERN.search(flat)
    )


def telegram_chat_id(channel: str, raw: dict[str, Any]) -> str | None:
    """The chat id a reply must go to; sender numeric id as a fallback."""
    if channel != "TELEGRAM" or not isinstance(raw, dict):
        return None
    message = raw.get("message")
    if message is None and "message_id" in raw and "chat" in raw:
        message = raw
    if not isinstance(message, dict):
        return None
    chat = message.get("chat")
    if isinstance(chat, dict) and chat.get("id") not in (None, ""):
        return str(chat["id"])
    sender = message.get("from")
    if isinstance(sender, dict) and sender.get("id") not in (None, ""):
        return str(sender["id"])
    return None


def sender_identities(channel: str, raw: dict[str, Any]) -> tuple[str, ...]:
    """Every identity the whitelist may match for this raw message.

    The first value is the primary identity: the stable one the audit hashes.
    Telegram offers the numeric `from.id` (always present and stable) and, when
    the person has set one, `from.username`. A group, supergroup or channel
    also has its own numeric chat id, which is what a Telegram whitelist rule
    for that chat stores. A stored rule may name any of these, so nothing
    usable is dropped. The username is read from `from` only, never from the
    chat, a bot block or the bot token; a private positive chat id is not added
    because it is the sender's own id.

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

    chat = message.get("chat")
    if isinstance(chat, dict):
        chat_id = chat.get("id")
        chat_type = str(chat.get("type") or "").strip().lower()
        if (
            isinstance(chat_id, int)
            and not isinstance(chat_id, bool)
            and (chat_type in {"group", "supergroup", "channel"} or chat_id < 0)
        ):
            value = str(chat_id)
            if value not in identities:
                identities.append(value)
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
        pending_clarifications: Any | None = None,
        documents: Any | None = None,
        template_selector: Any | None = None,
    ) -> None:
        self._workspace_id = workspace_id
        self._gate = gate
        self._templates = templates
        self._start = start_workflow
        self._request_flow = start_request
        self._documents = documents
        self._template_selector = template_selector
        # Reads one stored run, used to adopt it when a message is replayed.
        self._existing = existing_workflow
        self._audit = audit or NullAuditLogger()
        self._gmail_auth_required = bool(gmail_auth_required)
        # The runtime passes the bounded PostgreSQL store; unit tests default
        # to the bounded in-memory store.
        self._pending = pending_clarifications or PendingClarifications()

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

        chat_id = telegram_chat_id(channel, raw)

        pending_key = (self._workspace_id, operator_id, channel, sender)
        if channel == "TELEGRAM" and is_clarification_cancel(message.body_text):
            cancelled = await maybe_await(self._pending.pop(pending_key))
            if cancelled is not None and cancelled.attachments:
                await asyncio.to_thread(
                    discard_staged_attachments, cancelled.attachments
                )
            acknowledgement = (
                "Cancelled the pending request. Send a new request when ready."
                if cancelled is not None
                else "There is no pending request to cancel."
            )
            replied = await self._reply_to_clarification(
                channel=channel,
                telegram_token=telegram_token,
                chat_id=chat_id,
                question=acknowledgement,
            )
            return IngressOutcome(
                blocked=False,
                reason="CLARIFICATION_CANCELLED",
                clarification=acknowledgement,
                reply_chat_id=chat_id,
                reply_email=sender if channel == "GMAIL" else None,
                replied=replied,
            )
        pending = await maybe_await(self._pending.get(pending_key))
        if pending is not None and pending.origin_ref == request_ref:
            # The same inbound update is being retried after a failed reply.
            # Keep the pending request and return the same question; never
            # merge the original request with itself.
            replied = await self._reply_to_clarification(
                channel=channel,
                telegram_token=telegram_token,
                chat_id=chat_id,
                question=pending.question,
            )
            return IngressOutcome(
                blocked=False,
                reason="CLARIFICATION",
                clarification=pending.question,
                reply_chat_id=chat_id,
                reply_email=sender if channel == "GMAIL" else None,
                replied=replied,
            )
        new_text = (message.body_text or "").strip()
        has_new_attachments = bool(getattr(message, "attachments", None))
        format_question = pending is not None and _asks_for_format(pending.question)
        template_fill_pending = bool(
            pending is not None
            and str(pending.question or "").startswith(TEMPLATE_FILL_MARKER)
        )
        attachment_wait = bool(
            pending is not None
            and pending.attachments
            and not (pending.text or "").strip()
        )
        opens_new_request = False
        format_change: str | None = None
        if pending is not None and not (attachment_wait and not has_new_attachments):
            if template_fill_pending and not has_new_attachments:
                # A reply with missing field values continues the same template
                # request; previously confirmed values stay in the combined text.
                opens_new_request = _looks_like_new_request(new_text)
            elif has_new_attachments:
                opens_new_request = True
            elif format_question:
                opens_new_request = _looks_like_new_request(new_text)
            else:
                changed = parse_format_change(new_text)
                if changed is not None:
                    format_change = changed
                elif parse_document_request(new_text).intent or _looks_like_new_request(new_text):
                    opens_new_request = True
        if opens_new_request and pending is not None:
            removed = await maybe_await(self._pending.pop(pending_key))
            stale = removed.attachments if removed is not None else pending.attachments
            if stale:
                await asyncio.to_thread(discard_staged_attachments, stale)
            pending = None
        continuing = pending is not None
        effective_message = message
        if continuing and pending is not None:
            if format_question:
                status, chosen = parse_format_choice(new_text)
                if status == "supported" and chosen:
                    resolved_text = with_selected_format(pending.text or "", chosen)
                    effective_message = message.model_copy(
                        update={"body_text": resolved_text}
                    )
                else:
                    if status == "unsupported":
                        question = UNSUPPORTED_FORMAT_MESSAGE
                    elif status == "ambiguous":
                        question = AMBIGUOUS_FORMAT_MESSAGE
                    else:
                        question = SUPPORTED_FORMATS_QUESTION
                    replied = await self._reply_to_clarification(
                        channel=channel,
                        telegram_token=telegram_token,
                        chat_id=chat_id,
                        question=question,
                    )
                    return IngressOutcome(
                        blocked=False,
                        reason="CLARIFICATION",
                        clarification=question,
                        reply_chat_id=chat_id,
                        reply_email=sender if channel == "GMAIL" else None,
                        replied=replied,
                    )
            elif format_change is not None:
                # Priority 1: a format change for the same active request
                # updates the authoritative format and keeps the original
                # request content. Keep the stored pending row until the request
                # flow returns, so a transient failure retries from the old row.
                updated_text = with_selected_format(pending.text or "", format_change)
                effective_message = message.model_copy(
                    update={"body_text": updated_text}
                )
            else:
                combined = "\n".join(
                    part
                    for part in ((pending.text or "").strip(), new_text)
                    if part
                )
                effective_message = message.model_copy(update={"body_text": combined})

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
        clarification_question: str | None = None
        clarification_replied = False
        clarification_chat_id: str | None = None
        trigger_candidates = 0
        selection_declined = 0
        selection_evaluated = 0
        # Built once per message: every trigger candidate answers the same
        # source/subject/body. With the flag off no condition is read.
        selection_enabled = get_workflow_settings().selection_conditions_enabled
        selection_values = message_values(message)
        document_text = "\n".join(
            part
            for part in (
                (effective_message.subject or ""),
                (effective_message.body_text or ""),
            )
            if part.strip()
        )
        document_request = parse_document_request(document_text)
        template_fill_attached = bool(
            raw_files and looks_like_template_fill(document_text, raw_files)
        )
        template_fill_referenced = False
        if (
            not continuing
            and not raw_files
            and self._documents is not None
            and looks_like_referenced_template_fill(document_text)
        ):
            try:
                reference = await resolve_referenced_template(
                    text=document_text,
                    documents=self._documents,
                    templates=None,
                    workflow_templates=templates,
                    user=self._current_user(operator),
                )
                template_fill_referenced = reference is not None
            except Exception:
                template_fill_referenced = False
        document_needs_clarification = bool(
            document_request.intent and not document_request.complete
        )
        source_attachment_only = bool(
            not document_text.strip()
            and not continuing
            and document_source_attachment_names(
                getattr(message, "attachments", ())
            )
        )
        case_input = {
            "subject": message.subject or "",
            "body_text": message.body_text,
            "source": channel,
            "sender": message.sender.id,
            "request_ref": request_ref,
        }
        source_attachments = list(getattr(message, "attachments", ()) or [])
        if continuing and pending is not None:
            source_attachments.extend(pending.attachments or [])
        source_input_format = input_document_format(source_attachments)
        if source_input_format:
            case_input["_input_document_format"] = source_input_format
        # Friendly names for the Runs view only, and only when the provider
        # gave one. `sender` stays the exact, usable identifier.
        if message.sender.display_name:
            case_input["sender_name"] = message.sender.display_name
        username = str((message.metadata or {}).get("telegram_username") or "")
        if username:
            case_input["sender_username"] = username
        eligible_triggers: list[dict[str, Any]] = []
        for template in ([] if continuing else templates):
            if template_fill_attached or template_fill_referenced:
                # A supplied or referenced template that the user asked CASE to
                # fill owns the route; do not let a generic intake workflow
                # consume it first.
                template_id = str(template.get("templateId") or template.get("template_id") or "")
                if template_id:
                    skipped.append(template_id)
                continue
            trigger = self._trigger_for(template, channel)
            if trigger is None:
                continue
            template_id = str(template.get("templateId") or template.get("template_id") or "")
            if document_request.intent and (
                document_needs_clarification
                or not _template_can_generate_document(
                    template, document_request.format
                )
            ):
                # An explicit document request owns the route. A bare request
                # must clarify first; a complete request only uses a trigger
                # workflow that actually contains a compatible Document step.
                if template_id:
                    skipped.append(template_id)
                continue
            if source_attachment_only and not _template_has_intake(template):
                # A bare upload has no instruction for a workflow that cannot
                # read the file. Keep it for the request flow so the sender can
                # give the instruction and output format.
                if template_id:
                    skipped.append(template_id)
                continue
            trigger_candidates += 1
            if not template_id:
                continue
            if not _template_eligible(template):
                # Only an active, approved, non-archived template may start.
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
            eligible_triggers.append(
                {
                    "template": template,
                    "template_id": template_id,
                    "trigger": trigger,
                }
            )

        ai_no_match_reason: str | None = None
        if eligible_triggers:
            started_ids, started_executions, ai_no_match_reason = (
                await self._start_trigger_candidates(
                    candidates=eligible_triggers,
                    channel=channel,
                    operator=operator,
                    claim_id=claim_id,
                    request_ref=request_ref,
                    message=effective_message,
                    case_input=case_input,
                    document_request=document_request,
                    raw_files=raw_files,
                    selection_values=selection_values,
                )
            )
            triggered.extend(started_ids)
            executions.extend(started_executions)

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
                staged: list[dict[str, Any]] = []
                try:
                    request_kwargs: dict[str, Any] = {
                        "message": effective_message,
                        "user": self._current_user(operator),
                        "execution_id": request_execution_id,
                        # The run records its own JOB_RECEIVED with this ref and the
                        # hash Standardization already logged, so the sealed
                        # provenance objective resolves to this request.
                        "request_ref": request_ref,
                        "std_message_output_hash": message_content_hash(message),
                    }
                    if continuing and pending is not None and pending.attachments:
                        staged.extend(pending.attachments)
                    if raw_files:
                        new_staged = await asyncio.to_thread(
                            inbound_attachments.stage_attachments, raw_files
                        )
                        staged.extend(new_staged)
                    if staged:
                        request_kwargs["attachments"] = staged
                    request = await self._request_flow(**request_kwargs)
                    request_status = str(request.get("status") or "")
                    if request_status == "CLARIFICATION":
                        question = (
                            str(request.get("question") or "").strip()
                            or DEFAULT_CLARIFICATION_QUESTION
                        )
                        await maybe_await(self._pending.put(
                            pending_key,
                            text=(effective_message.body_text or effective_message.subject or "").strip(),
                            origin_ref=request_ref,
                            question=question,
                            attachments=staged,
                        ))
                        clarification_question = question
                        clarification_chat_id = chat_id
                        clarification_replied = await self._reply_to_clarification(
                            channel=channel,
                            telegram_token=telegram_token,
                            chat_id=chat_id,
                            question=question,
                        )
                    elif request_status == "STARTED":
                        # The started run owns the staged attachments; the
                        # engine reads and discards them after Gate 1 (or on
                        # rejection). Only the clarification context is consumed.
                        if continuing:
                            await maybe_await(self._pending.pop(pending_key))
                    elif request_status == "UNSUPPORTED":
                        # A clear refusal (unsupported or conflicting format)
                        # is sent back as an explanation, never stored as a
                        # pending clarification and never treated as success.
                        message = str(request.get("message") or "").strip()
                        if message:
                            clarification_question = message
                            clarification_chat_id = chat_id
                            clarification_replied = await self._reply_to_clarification(
                                channel=channel,
                                telegram_token=telegram_token,
                                chat_id=chat_id,
                                question=message,
                            )
                        if staged:
                            await asyncio.to_thread(discard_staged_attachments, staged)
                        if continuing:
                            await maybe_await(self._pending.pop(pending_key))
                    else:
                        if staged:
                            await asyncio.to_thread(discard_staged_attachments, staged)
                        if continuing:
                            await maybe_await(self._pending.pop(pending_key))
                except WorkflowError as exc:
                    if staged:
                        await asyncio.to_thread(discard_staged_attachments, staged)
                    if continuing:
                        await maybe_await(self._pending.pop(pending_key))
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
                    # A continuing request still owns its pending row and staged
                    # attachments. Keep them for the worker retry.
                    if staged and not clarification_question and not continuing:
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
        if not triggered and (request is not None or ai_no_match_reason is not None):
            if request is None:
                reason = "NO_MATCH"
            else:
                request_status = request.get("status")
                if request_status == "CLARIFICATION":
                    reason = "CLARIFICATION"
                elif request_status == "UNSUPPORTED":
                    reason = str(request.get("reason") or "UNSUPPORTED_DOCUMENT_FORMAT")
                else:
                    reason = "NO_MATCH"
        else:
            reason = None
        return IngressOutcome(
            blocked=False,
            triggered=triggered,
            skipped=skipped,
            reason=reason,
            executions=executions,
            clarification=clarification_question,
            reply_chat_id=clarification_chat_id,
            reply_email=(
                sender
                if clarification_question and channel == "GMAIL"
                else None
            ),
            replied=clarification_replied,
        )

    async def _start_trigger_candidates(
        self,
        *,
        candidates: list[dict[str, Any]],
        channel: str,
        operator: dict[str, Any],
        claim_id: str | None,
        request_ref: str,
        message: Any,
        case_input: dict[str, Any],
        document_request: Any,
        raw_files: list[inbound_attachments.RawAttachment],
        selection_values: dict[str, str],
    ) -> tuple[list[str], list[str], str | None]:
        """Start explicit fan-out candidates, then the one best match left.

        Gmail keeps its existing fan-out semantics. Telegram defaults to one
        best match across eligible candidates; a Telegram trigger opts into
        fan-out only with `triggerMode = "MULTI"` on its trigger step.
        """
        fanout: list[dict[str, Any]] = []
        single: list[dict[str, Any]] = []
        for candidate in candidates:
            if (
                channel == "TELEGRAM"
                and self._trigger_mode(candidate["trigger"])
                != TRIGGER_MODE_MULTI
            ):
                single.append(candidate)
            else:
                fanout.append(candidate)

        triggered: list[str] = []
        executions: list[str] = []
        for candidate in fanout:
            template_id, instance_id = await self._start_one_trigger(
                candidate,
                channel=channel,
                operator=operator,
                claim_id=claim_id,
                request_ref=request_ref,
                message=message,
                case_input=case_input,
                document_request=document_request,
                raw_files=raw_files,
            )
            triggered.append(template_id)
            if instance_id:
                executions.append(instance_id)

        if not single:
            return triggered, executions, None

        if len(single) == 1:
            template_id, instance_id = await self._start_one_trigger(
                single[0],
                channel=channel,
                operator=operator,
                claim_id=claim_id,
                request_ref=request_ref,
                message=message,
                case_input=case_input,
                document_request=document_request,
                raw_files=raw_files,
            )
            triggered.append(template_id)
            if instance_id:
                executions.append(instance_id)
            return triggered, executions, None

        # Duplicate inbound delivery: adopt the run this claim already owns
        # instead of matching or starting a second run.
        if claim_id:
            for candidate in single:
                run_id = instance_id_for(claim_id, candidate["template_id"])
                existing = await self._existing_instance(
                    run_id,
                    template_id=candidate["template_id"],
                    channel=channel,
                    request_ref=request_ref,
                )
                if existing is not None:
                    triggered.append(candidate["template_id"])
                    executions.append(str(existing["instanceId"]))
                    return triggered, executions, None

        selector = self._template_selector
        if selector is None:
            # Never fall back to an arbitrary first candidate.
            logger.warning(
                "ingress.trigger_match_unavailable candidates=%d", len(single)
            )
            return triggered, executions, "NO_MATCHING_TRIGGER"

        decision_execution_id = (
            instance_id_for(claim_id, AI_REQUEST_KEY) if claim_id else str(uuid4())
        )
        decision = await selector.match_candidates(
            request_text=request_text(message),
            templates=[candidate["template"] for candidate in single],
            selection_values=selection_values,
        )
        if not decision.get("matched"):
            await selector.record_no_match(
                decision, execution_id=decision_execution_id
            )
            return triggered, executions, _reason_code(decision.get("reason"))

        chosen_id = str(decision.get("templateId") or "")
        chosen = next(
            (candidate for candidate in single if candidate["template_id"] == chosen_id),
            None,
        )
        if chosen is None:
            fallback = {**decision, "matched": False, "reason": "NO_CONFIDENT_MATCH"}
            await selector.record_no_match(
                fallback, execution_id=decision_execution_id
            )
            return triggered, executions, "NO_CONFIDENT_MATCH"

        run_id = instance_id_for(claim_id, chosen_id) if claim_id else None
        await selector.record_selected(
            decision, execution_id=run_id or decision_execution_id
        )
        template_id, instance_id = await self._start_one_trigger(
            chosen,
            channel=channel,
            operator=operator,
            claim_id=claim_id,
            request_ref=request_ref,
            message=message,
            case_input=case_input,
            document_request=document_request,
            raw_files=raw_files,
            ai_decision=decision,
        )
        triggered.append(template_id)
        if instance_id:
            executions.append(instance_id)
        return triggered, executions, None

    async def _start_one_trigger(
        self,
        candidate: dict[str, Any],
        *,
        channel: str,
        operator: dict[str, Any],
        claim_id: str | None,
        request_ref: str,
        message: Any,
        case_input: dict[str, Any],
        document_request: Any,
        raw_files: list[inbound_attachments.RawAttachment],
        ai_decision: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        template = candidate["template"]
        template_id = candidate["template_id"]
        # One claim and one template own one run: the same message always
        # resolves to the same execution id.
        run_id = instance_id_for(claim_id, template_id) if claim_id else None
        template_case_input = dict(case_input)
        if document_request.intent and document_request.format:
            template_case_input["_document_format"] = document_request.format
            if (
                document_request.complete
                and document_request.payload is not None
                and _template_uses_custom_document(template)
            ):
                template_case_input["_document_payload"] = document_request.payload
        start_kwargs: dict[str, Any] = {
            "template_id": template_id,
            "case_input": template_case_input,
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

    @staticmethod
    def _trigger_mode(trigger: dict[str, Any]) -> str:
        """Telegram defaults to one best match unless MULTI is explicit."""
        config = trigger.get("config") or {}
        mode = str(config.get("triggerMode") or "").strip().upper()
        return TRIGGER_MODE_MULTI if mode == TRIGGER_MODE_MULTI else TRIGGER_MODE_SINGLE_BEST

    async def _reply_to_clarification(
        self,
        *,
        channel: str,
        telegram_token: str | None,
        chat_id: str | None,
        question: str,
    ) -> bool:
        """Send one Telegram clarification question; a failure is retried."""
        if channel == "TELEGRAM" and telegram_token and chat_id:
            from ..integrations.telegram import send_telegram

            await send_telegram(
                secret=telegram_token, chat_id=str(chat_id), text=question
            )
            return True
        return False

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
        except Exception as exc:
            # A first delivery has no stored run yet, so `detail` raises 404.
            # That is the normal "nothing to adopt" answer, not a failure.
            if not (isinstance(exc, WorkflowError) and exc.status_code == 404):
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
    "is_clarification_cancel",
    "sender_identities",
]