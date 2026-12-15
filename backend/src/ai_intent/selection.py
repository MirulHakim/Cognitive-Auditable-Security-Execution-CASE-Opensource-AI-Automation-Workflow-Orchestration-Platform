"""CASE — does this incoming message belong to a workflow template?

A selection condition is a `logic_condition` step with `config.mode = "selection"`.
It is answered *before* a run exists, so it may only read what the normalized
message already carries: `source`, `subject` and `body`. There is no case data
and no extraction at this point.

The grammar and the comparisons live in ``workflow/conditions.py``; this module
only prepares the values, finds the expression, and applies the selection
policy: a missing field or an unreadable expression declines the candidate
instead of quietly accepting it.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

from ..standardization.schemas import StandardMessage

logger = logging.getLogger(__name__)

SELECTION_MODE = "selection"
#: An existing audit reason code value (AI_TEMPLATE_NO_MATCH.reason_code).
NO_SELECTION_MATCH = "NO_SELECTION_MATCH"

# The same limits the run's own `case_input` uses (request_flow.case_input), so a
# condition reads exactly what the case stores.
MAX_SUBJECT_CHARS = 500
MAX_BODY_CHARS = 4000

# The audit `source` vocabulary. The run's stored input uses the same labels, so
# `source == 'WEB_APP'` in a selection condition means what an operator sees.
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


def message_values(message: StandardMessage) -> dict[str, str]:
    """The three fields a selection condition may read, from the real message.

    Only fields the message actually has: nothing is inferred, and a missing
    subject or body stays an empty string so ``fail_closed`` can refuse it.
    """
    return {
        "source": audit_source(message),
        "subject": (getattr(message, "subject", None) or "")[:MAX_SUBJECT_CHARS],
        "body": (getattr(message, "body_text", None) or "")[:MAX_BODY_CHARS],
    }


def selection_expression(template: dict[str, Any]) -> str | None:
    """The template's selection expression, or None when it has no condition.

    Business rules allow at most one such step per template; the first is read
    so a legacy row with more than one still gets a stable answer.
    """
    for step in template.get("steps") or []:
        if step.get("type") != "logic_condition":
            continue
        config = step.get("config") or {}
        if str(config.get("mode") or "").strip() != SELECTION_MODE:
            continue
        return str(config.get("expression") or "")
    return None


def passes_selection(template: dict[str, Any], values: dict[str, str]) -> bool:
    """True when the candidate may be offered to the matcher.

    A missing field, an unreadable expression, or any unexpected evaluator error
    declines the candidate. A template with no selection condition is eligible,
    exactly as it is today.
    """
    expression = selection_expression(template)
    if expression is None:
        return True
    # Imported here, not at module level: `workflow/__init__` imports the
    # template service, which imports this module, so a module-level import of
    # `workflow.conditions` would make the two packages circular.
    from ..workflow.conditions import (
        ConditionFieldMissing,
        ConditionInvalid,
        evaluate_condition,
    )

    try:
        return evaluate_condition(expression, values, fail_closed=True)
    except (ConditionFieldMissing, ConditionInvalid):
        return False
    except Exception:  # pragma: no cover - defensive: one candidate must not crash the request
        logger.warning(
            "template.selection.evaluate_failed template=%s",
            template.get("templateId") or template.get("template_id") or "",
        )
        return False


def allows_template_selection(
    template: dict[str, Any], values: dict[str, str], *, enabled: bool
) -> bool:
    """One flag-aware decision for every caller of a selection condition.

    Content-based selection (Phase B) filters the candidate list through
    ``filter_candidates``. Trigger-first routing asks about one candidate at a
    time. Both end in ``passes_selection``, so the two paths cannot disagree.

    With the feature flag off the condition is not read: the candidate stays
    eligible, exactly as trigger routing worked before Phase C. A FALSE
    condition, a missing field, an unreadable expression and an unexpected
    evaluator error all decline the candidate inside ``passes_selection``.
    """
    if not enabled:
        return True
    return passes_selection(template, values)


def selection_order(templates: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deterministic order when the filter is on: newest first, then by id.

    Two stable sorts, because `createdAt` is an ISO string: sorting by id first
    and then by date keeps the id order as the tie-breaker.
    """
    ordered = sorted(templates, key=lambda item: str(item.get("templateId") or ""))
    ordered.sort(key=lambda item: str(item.get("createdAt") or ""), reverse=True)
    return ordered


def filter_candidates(
    templates: Iterable[dict[str, Any]], values: dict[str, str]
) -> tuple[list[dict[str, Any]], int]:
    """Split eligible candidates from declined ones.

    The same `values` mapping is reused for every candidate: it is built once
    per request, never once per template.
    """
    kept: list[dict[str, Any]] = []
    declined = 0
    for template in templates:
        if passes_selection(template, values):
            kept.append(template)
        else:
            declined += 1
    return kept, declined


__all__ = [
    "SELECTION_MODE",
    "NO_SELECTION_MATCH",
    "SOURCE_LABELS",
    "audit_source",
    "message_values",
    "selection_expression",
    "passes_selection",
    "allows_template_selection",
    "selection_order",
    "filter_candidates",
]
