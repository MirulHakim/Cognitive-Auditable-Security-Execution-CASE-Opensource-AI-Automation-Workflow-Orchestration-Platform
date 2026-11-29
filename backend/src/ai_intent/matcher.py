"""CASE — choose the template that best matches an inbound request.

Two stages (UNIFICATION_PLAN §S3):

* the model picks one candidate with strict JSON over the id/name/step list;
* a deterministic token-overlap score answers when the model is unreachable,
  returns an id that is not in the list, or is not configured at all.

Only active templates are candidates, and a weak score is an explicit NO_MATCH,
never the "least bad" template.

`confidence` is always a string (``"0.87"``): Audit rejects floats.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Iterable

from .llm import LlmClient, LlmUnavailable

logger = logging.getLogger(__name__)

MATCH = "MATCH"
NO_MATCH = "NO_MATCH"
MATCH_THRESHOLD = 0.2
LLM_METHOD = "LLM"
TOKEN_METHOD = "TOKENS"

MATCH_SYSTEM = "You route incoming cases to workflow templates. Answer with JSON only, no prose."

_WORD = re.compile(r"[a-z0-9]{3,}")
_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "what",
    "have", "must", "should", "will", "case", "workflow", "template", "step",
}
_CONFIDENCE = re.compile(r"^\d(?:\.\d{1,4})?$")
_REASON = re.compile(r"[^A-Z0-9_]")


def _tokens(text: str) -> set[str]:
    return {word for word in _WORD.findall((text or "").lower()) if word not in _STOP}


@dataclass(frozen=True, slots=True)
class MatchResult:
    status: str
    template_id: str | None
    template_version: int | None
    source_template_hash: str | None
    confidence: str
    candidates_checked: int
    reason_code: str | None = None
    intent_label: str | None = None
    method: str = TOKEN_METHOD

    @property
    def matched(self) -> bool:
        return self.status == MATCH

    def confidence_string(self) -> str:
        """Audit's `confidence` field is a decimal string, never a float."""
        return self.confidence


def _template_id(template: dict[str, Any]) -> str:
    return str(template.get("templateId") or template.get("template_id") or "")


def _is_active(template: dict[str, Any]) -> bool:
    return bool(template.get("isActive", template.get("is_active", False)))


def _template_text(template: dict[str, Any]) -> str:
    parts = [str(template.get("name") or "")]
    for step in template.get("steps") or []:
        parts.append(str(step.get("name") or ""))
        parts.append(str(step.get("description") or ""))
        parts.append(str(step.get("type") or ""))
    return " ".join(parts)


def _confidence_string(value: Any, fallback: str) -> str:
    """Normalise a model answer to two decimals inside [0, 1]."""
    try:
        if isinstance(value, bool) or value is None:
            return fallback
        if isinstance(value, str):
            if not _CONFIDENCE.match(value.strip()):
                return fallback
            number = float(value.strip())
        elif isinstance(value, (int, float)):
            number = float(value)
        else:
            return fallback
    except (TypeError, ValueError):
        return fallback
    if number != number or not 0.0 <= number <= 1.0:  # NaN or out of range
        return fallback
    return f"{number:.2f}"


def _reason_code(value: Any) -> str:
    code = _REASON.sub("_", str(value or "").upper())[:40].strip("_")
    return code or "NO_CONFIDENT_MATCH"


def match_tokens(request_text: str, templates: Iterable[dict[str, Any]]) -> MatchResult:
    """Deterministic overlap score. Also the fallback when the model is unusable."""
    wanted = _tokens(request_text)
    candidates = [item for item in templates if _is_active(item)]
    best: tuple[float, dict[str, Any]] | None = None
    for template in candidates:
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
            confidence=f"{best[0] if best else 0.0:.2f}",
            candidates_checked=len(candidates),
            reason_code="NO_CONFIDENT_MATCH",
            method=TOKEN_METHOD,
        )

    score, template = best
    return MatchResult(
        status=MATCH,
        template_id=_template_id(template),
        template_version=int(template.get("version") or 1),
        source_template_hash=str(template.get("templateHash") or template.get("template_hash") or ""),
        confidence=f"{score:.2f}",
        candidates_checked=len(candidates),
        method=TOKEN_METHOD,
    )


def build_match_prompt(request_text: str, templates: list[dict[str, Any]]) -> str:
    catalogue = [
        {
            "id": _template_id(template),
            "name": str(template.get("name") or ""),
            "version": int(template.get("version") or 1),
            "steps": [
                str(step.get("name") or step.get("type") or "")
                for step in (template.get("steps") or [])[:12]
            ],
        }
        for template in templates
    ]
    return f"""Pick the one template that handles this request.

Return JSON:
{{"templateId": "<id from the list>" | null, "confidence": 0.87, "intentLabel": "<short label>"}}
Use templateId null when none of them is a good fit.

Templates:
{json.dumps(catalogue, indent=1, ensure_ascii=False)}

Request:
{(request_text or "").strip()[:4000]}"""


async def match_template(
    request_text: str,
    templates: Iterable[dict[str, Any]],
    llm: LlmClient | None = None,
) -> MatchResult:
    """Ask the model to choose; fall back to token overlap when that is unsafe."""
    candidates = [item for item in templates if _is_active(item)]
    baseline = match_tokens(request_text, candidates)
    if llm is None or not candidates:
        return baseline

    try:
        raw = await llm.generate_json(
            build_match_prompt(request_text, candidates),
            system=MATCH_SYSTEM,
            temperature=0.0,
        )
    except LlmUnavailable as exc:
        logger.info("template.match.fallback reason=%s", exc.reason_code)
        return baseline

    if not isinstance(raw, dict):
        return baseline

    intent = raw.get("intentLabel") or raw.get("intent_label")
    intent_label = str(intent).strip()[:80] or None if intent else None
    chosen_id = raw.get("templateId", raw.get("template_id"))

    if chosen_id in (None, "", "null"):
        return MatchResult(
            status=NO_MATCH,
            template_id=None,
            template_version=None,
            source_template_hash=None,
            confidence=_confidence_string(raw.get("confidence"), baseline.confidence),
            candidates_checked=len(candidates),
            reason_code=_reason_code(raw.get("reasonCode") or raw.get("reason_code")),
            intent_label=intent_label,
            method=LLM_METHOD,
        )

    chosen = next((item for item in candidates if _template_id(item) == str(chosen_id)), None)
    if chosen is None:
        # An id outside the candidate list is a hallucination, not a decision.
        logger.warning("template.match.unknown_id fallback=TOKENS")
        return baseline

    return MatchResult(
        status=MATCH,
        template_id=_template_id(chosen),
        template_version=int(chosen.get("version") or 1),
        source_template_hash=str(chosen.get("templateHash") or chosen.get("template_hash") or ""),
        confidence=_confidence_string(raw.get("confidence"), baseline.confidence),
        candidates_checked=len(candidates),
        intent_label=intent_label,
        method=LLM_METHOD,
    )


# Kept for callers that only want the offline score.
match_templates = match_tokens

__all__ = [
    "MatchResult",
    "match_template",
    "match_templates",
    "match_tokens",
    "build_match_prompt",
    "NO_MATCH",
    "MATCH",
    "MATCH_THRESHOLD",
]
