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
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ..security.models import CurrentUser
from ..standardization.schemas import StandardMessage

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
) -> dict[str, Any]:
    """Classify the request, then start the matching (or drafted) template.

    Returns ``{"status": "NO_MATCH" | "STARTED", ...}``. The audit decision is
    written before a run exists, so a NO_MATCH leaves no instance behind.
    """
    run_id = str(execution_id or uuid4())
    source = audit_source(message)
    decision = await templates.select(
        request_text(message), user, execution_id=run_id, source=source
    )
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
    )
    return {
        "status": "STARTED",
        "executionId": run_id,
        "templateId": template_id,
        "runOnce": run_once,
        "instance": detail,
    }


__all__ = ["start_request", "audit_source", "request_text", "case_input"]
