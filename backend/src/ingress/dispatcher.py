"""CASE — route one inbound message to the workflows that accept it.

Order is fixed and security-first:

1. `IngressGate.authorize` runs inside the existing `standardize_message`
   (via `ingress=`), so an unwhitelisted sender is blocked and audited before
   any template is even considered.
2. Only active templates whose first step is `trigger_email` / `trigger_telegram`
   for this channel are candidates.
3. `SPECIFIC_WHITELISTED` further narrows a candidate to the configured
   whitelist entry; a sender allowed globally but not for that workflow simply
   skips it (no crash, no run).

Nothing here parses, normalises, decrypts or matches whitelist rules itself.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from uuid import UUID

from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger, NullAuditLogger
from ..security.models import CurrentUser, Role
from ..security.whitelist import (
    IngressBlocked,
    IngressGate,
    entry_matches_sender,
    identifier_hash,
    log_pending_mapping,
)
from ..standardization.adapters.base import StandardizationError
from ..standardization.adapters.gmail import parse_gmail
from ..standardization.service import message_content_hash, standardize_message
from ..standardization.utils import sha256_hex
from ..workflow.schemas import NODE_BY_TYPE, WorkflowStep

logger = logging.getLogger(__name__)

CHANNEL_TRIGGER = {"GMAIL": "trigger_email", "TELEGRAM": "trigger_telegram"}
ANY_WHITELISTED = "ANY_WHITELISTED"
SPECIFIC_WHITELISTED = "SPECIFIC_WHITELISTED"

TemplateProvider = Callable[[dict[str, Any]], Awaitable[list[dict[str, Any]]]]
StartWorkflow = Callable[..., Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class IngressOutcome:
    blocked: bool
    triggered: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    reason: str | None = None


def sender_identifier(channel: str, raw: dict[str, Any]) -> str:
    """The canonical sender the whitelist evaluates (email, or numeric Telegram id).

    Telegram uses the numeric `from.id`, matching the adapter's stable identity
    and the whitelist's exact telegram rules (a username is optional and can
    change).
    """
    if not isinstance(raw, dict):
        return ""
    if channel == "GMAIL":
        try:
            return parse_gmail(raw).from_addr
        except Exception:
            return ""
    message = raw.get("message")
    if message is None and "message_id" in raw and "chat" in raw:
        message = raw
    sender = (message or {}).get("from") or {}
    value = sender.get("id") if isinstance(sender, dict) else None
    return str(value) if value not in (None, "") else ""


class IngressDispatcher:
    def __init__(
        self,
        *,
        workspace_id: str,
        gate: IngressGate,
        templates: TemplateProvider,
        start_workflow: StartWorkflow,
        audit: AuditLogger | None = None,
    ) -> None:
        self._workspace_id = workspace_id
        self._gate = gate
        self._templates = templates
        self._start = start_workflow
        self._audit = audit or NullAuditLogger()

    async def handle(
        self,
        *,
        channel: str,
        raw: dict[str, Any],
        operator: dict[str, Any],
        templates: list[dict[str, Any]] | None = None,
    ) -> IngressOutcome:
        """Route one message.

        The worker fetches the active-template list once per polling cycle and
        passes it in; `None` falls back to the provider (tests, one-off calls).
        """
        channel = (channel or "").strip().upper()
        operator_id = str(operator.get("operator_id") or "")
        role = str(operator.get("role") or "operator").upper()
        if channel not in CHANNEL_TRIGGER or not operator_id:
            return IngressOutcome(blocked=False, reason="UNSUPPORTED_CHANNEL")

        sender = sender_identifier(channel, raw)
        if not sender:
            return IngressOutcome(blocked=True, reason="BLOCKED_INVALID_SENDER")

        # request_ref is hashed: a Telegram source_message_id embeds the chat id.
        request_ref = sha256_hex(str(raw.get("update_id") or raw.get("id") or sender))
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

        try:
            message = await standardize_message(
                channel,  # type: ignore[arg-type]
                raw,
                workspace_id=self._workspace_id,
                audit=self._audit,
                ingress=self._gate,
                operator_id=operator_id,
                sender_identifier=sender,
                request_ref=request_ref,
            )
        except IngressBlocked as blocked:
            return IngressOutcome(blocked=True, reason=blocked.decision.reason_code)
        except StandardizationError as exc:
            return IngressOutcome(blocked=False, reason=exc.code)

        if templates is None:
            try:
                templates = await self._templates(operator)
            except Exception:
                logger.warning("ingress template lookup failed")
                return IngressOutcome(blocked=False, reason="TEMPLATE_LOOKUP_FAILED")

        triggered: list[str] = []
        skipped: list[str] = []
        case_input = {
            "subject": message.subject or "",
            "body_text": message.body_text,
            "source": channel,
            "sender": message.sender.id,
            "request_ref": request_ref,
        }
        for template in templates:
            trigger = self._trigger_for(template, channel)
            if trigger is None:
                continue
            template_id = str(template.get("templateId") or template.get("template_id") or "")
            if not template_id:
                continue
            if not await self._sender_scope_allows(trigger, channel, sender):
                skipped.append(template_id)
                await self._audit_routing(
                    "WORKFLOW_TRIGGER_SCOPE_SKIPPED",  # TODO(audit-catalogue)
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
            try:
                await self._start(
                    template_id=template_id,
                    case_input=case_input,
                    user=self._current_user(operator),
                    source=channel,
                    request_ref=request_ref,
                    # Same value as MESSAGE_STANDARDIZED.output_hash, so the run
                    # can record which standardized message it acted on.
                    std_message_output_hash=message_content_hash(message),
                )
            except Exception:
                logger.warning("ingress workflow start failed template=%s", template_id)
                skipped.append(template_id)
                continue
            triggered.append(template_id)

        if not triggered:
            await self._audit_routing(
                "WORKFLOW_TRIGGER_NO_MATCH",  # TODO(audit-catalogue)
                actor=operator_id,
                role=role,
                source=channel,
                target=f"ingress:{channel}",
                details={
                    "channel": channel,
                    "identifier_hash": identifier_hash(channel, sender),
                    "reason_code": "NO_MATCHING_TRIGGER",
                    "request_ref": request_ref,
                },
            )
        return IngressOutcome(blocked=False, triggered=triggered, skipped=skipped)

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

        The TODO actions are not in `src/audit/catalogue.py` yet. Once the Audit
        owner adds them, this method starts persisting them with no caller
        change; until then the structured fallback keeps the evidence in the
        application log instead of inventing a parallel audit store.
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
        self, trigger: dict[str, Any], channel: str, sender: str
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
        return entry_matches_sender(entry, channel, sender)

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
    "sender_identifier",
]