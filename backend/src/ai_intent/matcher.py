"""CASE — choose the template that best matches an inbound request.

Deterministic token overlap, not an embedding service: the catalogue is small,
the decision must be reproducible, and a wrong automatic choice is expensive.
A score below the threshold is an explicit NO_MATCH, never the "least bad"
template.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

NO_MATCH = "NO_MATCH"
MATCH_THRESHOLD = 0.2
_WORD = re.compile(r"[a-z0-9]{3,}")
_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "what",
    "have", "must", "should", "will", "case", "workflow", "template", "step",
}


def _tokens(text: str) -> set[str]:
    return {word for word in _WORD.findall((text or "").lower()) if word not in _STOP}


@dataclass(frozen=True, slots=True)
class MatchResult:
    status: str
    template_id: str | None
    template_version: int | None
    source_template_hash: str | None
    confidence: float
    candidates_checked: int
    reason_code: str | None = None

    @property
    def matched(self) -> bool:
        return self.status == "MATCH"

    def confidence_string(self) -> str:
        return f"{self.confidence:.2f}"


def _template_text(template: dict[str, Any]) -> str:
    parts = [str(template.get("name") or "")]
    for step in template.get("steps") or []:
        parts.append(str(step.get("name") or ""))
        parts.append(str(step.get("description") or ""))
        parts.append(str(step.get("type") or ""))
    return " ".join(parts)


def match_templates(request_text: str, templates: Iterable[dict[str, Any]]) -> MatchResult:
    wanted = _tokens(request_text)
    best: tuple[float, dict[str, Any]] | None = None
    checked = 0
    for template in templates:
        checked += 1
        if not template.get("isActive", template.get("is_active", False)):
            continue
        candidate = _tokens(_template_text(template))
        if not candidate:
            continue
        overlap = len(wanted & candidate) / max(1, len(wanted | candidate))
        if best is None or overlap > best[0]:
            best = (overlap, template)

    if best is None or best[0] < MATCH_THRESHOLD:
        return MatchResult(
            status=NO_MATCH,
            template_id=None,
            template_version=None,
            source_template_hash=None,
            confidence=best[0] if best else 0.0,
            candidates_checked=checked,
            reason_code="NO_CONFIDENT_MATCH",
        )

    score, template = best
    return MatchResult(
        status="MATCH",
        template_id=str(template.get("templateId") or template.get("template_id")),
        template_version=int(template.get("version") or 1),
        source_template_hash=str(template.get("templateHash") or template.get("template_hash") or ""),
        confidence=score,
        candidates_checked=checked,
    )


__all__ = ["MatchResult", "match_templates", "NO_MATCH", "MATCH_THRESHOLD"]
