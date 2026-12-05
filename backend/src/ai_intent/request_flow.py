"""CASE — turn one standardized inbound message into a workflow decision/run.

Ingress owns delivery (Gmail/Telegram → `standardize_message`) and calls
`start_request` with the execution id it already logged `JOB_RECEIVED` under.
Classification and the run it starts share that id, which is also the LangGraph
`thread_id` and the audit `execution_id` (UNIFICATION_PLAN §S3).

D2: after NO_MATCH an operator may draft a template and pass it as
`draft_template_id`; it runs once under Gate 1 and stays PENDING, so it is not
offered to later requests until it is approved.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger, NullAuditLogger, ProvenanceSealer
from ..security.models import CurrentUser
from ..standardization.schemas import StandardMessage
from ..workflow.config import get_workflow_settings

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids an import cycle
    from ..workflow.instance_service import InstanceService
    from ..workflow.template_service import TemplateService

logger = logging.getLogger(__name__)

SOURCE_LABELS = {
    "gmail": "GMAIL",
    "telegram": "TELEGRAM",
    "web_form": "WEB_APP",
    "web": "WEB_APP",
    "api": "WEB_APP",
}


def audit_source(message: StandardMessage) -> str:
    """Map a StandardMessage source to the audit `source` vocabulary."""
    raw = getattr(message.source, "value", message.source)
    return SOURCE_LABELS.get(str(raw).lower(), "WEB_APP")


def request_text(message: StandardMessage) -> str:
    return "\n".join(
        part for part in ((message.subject or ""), (message.body_text or "")) if part.strip()
    ).strip()


def case_input(message: StandardMessage) -> dict[str, str]:
    """The `input` a run is instantiated with (stored in our DB, never in audit)."""
    return {
        "subject": (message.subject or "")[:500],
        "message": (message.body_text or "")[:4000],
        "source": audit_source(message),
    }


async def start_request(
    *,
    templates: "TemplateService",
    instances: "InstanceService",
    message: StandardMessage,
    user: CurrentUser,
    execution_id: str | None = None,
    draft_template_id: str | None = None,
    input_override: dict[str, str] | None = None,
    request_ref: str | None = None,
    std_message_output_hash: str | None = None,
) -> dict[str, Any]:
    """Classify the request, then start the matching (or drafted) template.

    Returns ``{"status": "NO_MATCH" | "STARTED", ...}``. The audit decision is
    written before a run exists, so a NO_MATCH leaves no instance behind.

    `request_ref` and `std_message_output_hash` are the ingress request's hashed
    reference and the hash Standardization logged for this message. They are
    forwarded to the run, whose own JOB_RECEIVED carries them, so the sealed
    provenance objective resolves to the originating request. A web-app call
    passes neither; nothing is hashed here to fill them in.
    """
    # Validate the id before any audit write: an AI decision recorded under an
    # id that cannot be an execution id would be an orphan in the chain.
    if execution_id:
        try:
            run_id = str(UUID(str(execution_id)))
        except (TypeError, ValueError):
            raise ValueError("execution_id must be a UUID") from None
    else:
        run_id = str(uuid4())
    source = audit_source(message)
    decision = await templates.select(request_text(message), user, execution_id=run_id)
    if not decision.get("matched"):
        if draft_template_id is None:
            return {
                "status": "NO_MATCH",
                "executionId": run_id,
                "reason": decision.get("reason"),
                "candidatesChecked": decision.get("candidatesChecked"),
            }
        template_id = draft_template_id
        run_once = True
    else:
        template_id = str(decision["templateId"])
        run_once = False

    detail = await instances.start(
        template_id=template_id,
        case_input=input_override or case_input(message),
        user=user,
        run_once=run_once,
        source=source,
        ai_template_id=decision.get("templateId") if decision.get("matched") else None,
        instance_id=run_id,
        request_ref=request_ref,
        std_message_output_hash=std_message_output_hash,
    )
    return {
        "status": "STARTED",
        "executionId": run_id,
        "templateId": template_id,
        "runOnce": run_once,
        "instance": detail,
    }


async def start_draft(
    *,
    instances: "InstanceService",
    template_id: str,
    case_input: dict[str, str],
    user: CurrentUser,
    execution_id: str,
    source: str = "WEB_APP",
) -> dict[str, Any]:
    """Run an operator-requested draft once, for this request only (D2).

    The run keeps the request's own `execution_id`: AI classification, the
    prompt draft and the instantiated copy share one lineage, and the run-once
    instance id is that same id, so a second request can never run this draft.

    This path is dashboard-originated (`WEB_APP`): it has no ingress request_ref
    and no standardized-message hash to pass, and neither is invented here. The
    run's provenance objective resolves its source from the run's own events.
    """
    try:
        run_id = str(UUID(str(execution_id)))
    except (TypeError, ValueError):
        raise ValueError("execution_id must be a UUID") from None

    detail = await instances.start(
        template_id=template_id,
        case_input=case_input,
        user=user,
        run_once=True,
        source=source,
        ai_template_id=template_id,
        instance_id=run_id,
    )
    return {
        "status": "STARTED",
        "executionId": run_id,
        "templateId": template_id,
        "runOnce": True,
        "instance": detail,
    }


_REASON_CODE = re.compile(r"[^A-Z0-9_]")


def _reason_code(value: str | None) -> str:
    """A short machine code for the audit details, never the operator's text."""
    code = _REASON_CODE.sub("_", str(value or "").upper())[:60].strip("_")
    if not code or not code[0].isalpha():
        return "NO_TEMPLATE"
    return code


async def reject_request(
    *,
    user: CurrentUser,
    execution_id: str,
    audit: AuditLogger | None = None,
    sealer: ProvenanceSealer | None = None,
    source: str = "WEB_APP",
    reason_code: str = "NO_TEMPLATE",
) -> dict[str, Any]:
    """Close a request that classification could not route (audit scenario B).

    The request keeps the `execution_id` it was received under, so its lineage
    is `... AI_TEMPLATE_NO_MATCH -> REQUEST_UNSUPPORTED -> EXECUTION_CLOSED
    (UNSUPPORTED)` and no workflow instance is created. Sealing is attempted
    once, straight after closing; a sealing failure is reported, not raised,
    because the decision itself is already recorded.

    Only call this for a request that never started (no TEMPLATE_INSTANTIATED);
    starting a run and rejecting it would put two EXECUTION_CLOSED events in
    the same lineage, which Audit refuses to seal.
    """
    try:
        run_id = str(UUID(str(execution_id)))
    except (TypeError, ValueError):
        raise ValueError("execution_id must be a UUID") from None

    auditor = audit or NullAuditLogger()
    workspace_id = str(get_workflow_settings().workspace_id)
    code = _reason_code(reason_code)

    await auditor.log_event(
        workspace_id=workspace_id,
        actor=user.user_id,
        role=user.audit_role,
        action=AuditAction.REQUEST_UNSUPPORTED.value,
        target=f"execution:{run_id}",
        source=source,
        outcome="SUCCESS",
        details={"reason_code": code},
        execution_id=run_id,
    )
    await auditor.log_event(
        workspace_id=workspace_id,
        actor=user.user_id,
        role=user.audit_role,
        action=AuditAction.EXECUTION_CLOSED.value,
        target=f"execution:{run_id}",
        source=source,
        outcome="SUCCESS",
        details={"final_status": "UNSUPPORTED"},
        execution_id=run_id,
    )

    sealed = False
    if sealer is not None:
        try:
            await sealer.seal_provenance(workspace_id, run_id)
            sealed = True
        except Exception:
            logger.warning("provenance seal failed execution=%s", run_id)
    return {"status": "UNSUPPORTED", "executionId": run_id, "reason": code, "sealed": sealed}


__all__ = [
    "start_request",
    "start_draft",
    "reject_request",
    "audit_source",
    "request_text",
    "case_input",
]
