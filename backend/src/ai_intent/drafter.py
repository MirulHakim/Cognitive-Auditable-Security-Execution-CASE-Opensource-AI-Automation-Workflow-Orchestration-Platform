"""CASE — draft a workflow template from a natural-language request.

The model sees only the allowed node vocabulary and must answer strict JSON.
Its answer is untrusted: the caller validates the shape and business rules
before anything is stored. Approval gates are not part of the vocabulary, so a
model cannot put one in a template even if it tries (UNIFICATION_PLAN D7).

Phase 5 fix A: every generated step must carry the settings its node type
needs to execute, not just the settings the editor would show as defaults.
`repair_draft` gives the model one chance to complete its own draft; it never
invents a recipient, endpoint, template id or other operational value.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .concepts import tokenise
from .llm import LlmClient, LlmUnavailable

# Generate with AI runs on a cold model more often than matching does: the
# model must load before it can answer. Measured on qwen3.5:9b: a cold 7-step
# draft took 30.8 s and a warm one about 20 s. The 60 s matching timeout leaves
# little room, so each draft call gets its own, longer bound.
DEFAULT_DRAFT_TIMEOUT_SECONDS = 120.0


def _draft_timeout(llm: Any) -> float:
    """The drafting bound: the configured draft timeout, else the default."""
    settings = getattr(llm, "settings", None)
    value = getattr(settings, "draft_timeout_seconds", None)
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    return DEFAULT_DRAFT_TIMEOUT_SECONDS

# C4.2: a drafted purpose must come from the user's own words. These words are
# too generic to prove that: any workflow description contains them.
_PURPOSE_GENERIC = {
    "workflow", "template", "draft", "request", "requests", "case", "cases",
    "process", "handle", "handles", "manage", "manages", "automate", "automated",
    "system", "incoming", "user", "users", "person", "people", "step", "steps",
    "task", "tasks", "create", "make", "help", "support", "using", "use", "based",
    "this", "that", "will", "must", "should", "then", "with", "from", "into",
    "each", "every", "when", "what", "which", "their", "they", "them", "and",
}


def _purpose_tokens(text: str) -> set[str]:
    """Meaningful words, with the shared bilingual concept expansion applied.

    Concept expansion lets a valid paraphrase (``time off`` and ``vacation`` for
    ``leave``) pass the grounding check. It does not prove meaning; it only stops
    a small vocabulary difference from discarding a honest purpose.
    """
    return tokenise(text) - _PURPOSE_GENERIC


def grounded_purpose(purpose: str | None, prompt: str) -> bool:
    """Is this purpose built from the user's supplied information?

    At least two meaningful words (or one word of five or more letters) must
    also appear in the request, after the shared concept expansion. A model that
    invents a purpose when the request is thin then fails this check, and the
    caller stores no purpose instead of a made-up one. This is a concept-level
    check, not a semantic proof.
    """
    if not purpose:
        return False
    shared = _purpose_tokens(purpose) & _purpose_tokens(prompt)
    return len(shared) >= 2 or any(len(token) >= 5 for token in shared)

CLARIFY_QUESTION = (
    "Could you describe the case this workflow handles, what must be checked or approved "
    "(and by whom), and what document or message should come out of it? If a person must "
    "upload a PDF or image for the AI to read, say so too."
)

# A Malay request gets its clarification in Malay; the model understands both
# languages, and so does the fallback question asked before any model call.
CLARIFY_QUESTION_MS = (
    "Boleh terangkan kes yang perlu dikendalikan oleh aliran kerja ini, apa yang perlu "
    "disemak atau diluluskan (dan oleh siapa), dan dokumen atau mesej apa yang perlu "
    "dihasilkan? Jika seseorang perlu memuat naik PDF atau imej untuk saya baca, "
    "nyatakan juga."
)

_MALAY_MARKERS = {
    "saya", "anda", "kami", "kita", "adalah", "tidak", "untuk", "dengan",
    "dari", "pada", "yang", "ini", "itu", "akan", "telah", "atau", "dan",
    "kerana", "sebab", "mohon", "memohon", "permohonan", "aduan", "cuti",
    "invois", "bayaran", "kelulusan", "laporan", "penyelenggaraan",
    "kerosakan", "rosak", "jalan", "pekerja", "kakitangan", "surat",
    "dokumen", "minggu", "bulan", "tahun", "pembekal", "pelanggan",
}


def clarify_question(prompt: str) -> str:
    """Ask in the request's language: Malay for a Malay request, else English."""
    words = set(re.findall(r"[a-z]+", (prompt or "").lower()))
    return CLARIFY_QUESTION_MS if words & _MALAY_MARKERS else CLARIFY_QUESTION

SYSTEM = (
    "You are AI Thinker. You design audited workflows. The request may be written "
    "in English or Malay (Bahasa Melayu); understand either and write every name, "
    "description and config value in English. Answer with JSON only, no prose. "
    "Every step must carry the complete settings its node type needs to execute."
)

CONFIG_RULES = (
    "Every step must include a non-empty \"config\" holding the settings its node "
    "type needs; an empty config is never executable. Requirements per type:\n"
    "- llm_agent / agent_react: \"instruction\" saying what the AI must do for this "
    "case (required).\n"
    "- document: \"title\" and \"outputFormat\" (DOCX, XLSX, PDF, JSON, HTML, CSV or PPTX).\n"
    "- intake: \"acceptedFileTypes\".\n"
    "- notification: \"channel\" (email or telegram).\n"
    "- logic_condition: \"expression\".\n"
    "- db_query: \"table\" and \"filterColumn\".\n"
    "- document_reader: \"instruction\".\n"
    "- http_request: \"endpoint\" only when the request states the address; "
    "otherwise do not use this node.\n"
    "- gmail / telegram: \"recipientMode\" (manual or ai). In manual mode also "
    "give the \"emailRecipient\" (or \"telegramChatId\") the request states; if "
    "the request states none, use \"ai\" and never invent one.\n"
    "Never invent a recipient, endpoint, template id, credential or other "
    "operational value. Never add an approval or decision gate as a step. "
    "Validation Check and Human Review are not supported workflow steps: never "
    "generate them or any alias such as validation_check, check_details, "
    "human_review or review. If the request requires either one, do not replace "
    "it silently. Return needsClarification with a clear explanation that the "
    "step is no longer supported, and ask how the user wants to proceed using "
    "supported steps. Gate 1 and Gate 2 still require human approval."
)


def build_prompt(prompt: str, catalogue: list[dict[str, str]]) -> str:
    return f"""Allowed node types:
{json.dumps(catalogue, indent=1)}

Return either
{{"needsClarification": true, "question": "..."}}
when the request is too vague to design from, or
{{"name": "...", "purpose": "<one sentence: what this workflow is designed to accomplish>", "reason": "<one or two sentences>", "steps": [{{"id": "step-1", "name": "...", "type": "<allowed type>", "description": "...", "config": {{"instruction": "..."}}}}]}}.
"purpose" says what the workflow is for and which kind of request it handles.
Build it only from facts in the request; never invent a purpose. If the request
does not say enough, ask for clarification instead.
"reason" tells the person approving the run why these steps handle the request.
Write it in English and never copy names, emails, phone numbers or amounts into it.

The request may be in English or Malay (Bahasa Melayu).

Rules: use only the allowed node types above; never add an approval or decision
gate as a step (the two approval gates are built into the engine); a trigger may
only be first and at most one; gmail/telegram must be last. Validation Check and
Human Review are removed and are not supported steps; if the request needs one,
return needsClarification and explain the limitation instead of generating it or
silently replacing it. Use only case details the request actually states;
never invent a name, amount, date, recipient, endpoint or template id.

{CONFIG_RULES}

Request: {prompt.strip()}"""


def build_repair_prompt(
    prompt: str, draft: dict[str, Any], issues: list[dict[str, Any]]
) -> str:
    problems = "\n".join(
        f"- {issue.get('rule')}: {issue.get('message')} (step: {issue.get('stepId') or '?'})"
        for issue in issues
    )
    return f"""Your draft workflow cannot execute yet:
{json.dumps(draft, indent=1)}

Problems found:
{problems}

{CONFIG_RULES}

Fix only these problems. Keep every valid step, name, purpose and description,
use only case details the request states, and answer with the same JSON shape:
{{"name": "...", "purpose": "...", "steps": [{{"id": "...", "name": "...", "type": "<allowed type>",
"description": "...", "config": {{}}}}]}}.
Keep the purpose only if the request still supports it; otherwise ask for
clarification instead of inventing one.

Request: {prompt.strip()}"""


async def draft_template(
    prompt: str, catalogue: list[dict[str, str]], llm: LlmClient
) -> tuple[dict[str, Any] | None, str | None]:
    """Return (draft, question). Exactly one is None.

    Raises LlmUnavailable when the model could not be reached.
    """
    raw = await llm.generate_json(
        build_prompt(prompt, catalogue),
        system=SYSTEM,
        temperature=0.1,
        timeout_seconds=_draft_timeout(llm),
    )
    if not isinstance(raw, dict):
        raise LlmUnavailable("OLLAMA_INVALID_JSON")
    if raw.get("needsClarification") is True:
        return None, str(raw.get("question") or CLARIFY_QUESTION)
    if "steps" not in raw or "name" not in raw:
        raise LlmUnavailable("OLLAMA_INVALID_JSON")
    draft: dict[str, Any] = {"name": raw["name"], "steps": raw["steps"]}
    if isinstance(raw.get("purpose"), str):
        # Validated and grounding-checked by TemplateService.generate.
        draft["purpose"] = raw["purpose"]
    if isinstance(raw.get("reason"), str):
        # Shown at Gate 1 only; the template itself is built from name + steps.
        draft["reason"] = raw["reason"]
    return draft, None


async def repair_draft(
    prompt: str,
    draft: dict[str, Any],
    issues: list[dict[str, Any]],
    llm: LlmClient,
) -> dict[str, Any] | None:
    """Ask the model once to complete its own draft; never fill in its blanks.

    Returns the corrected draft, or None when the model still answers with a
    clarification or something that is not a template.
    """
    raw = await llm.generate_json(
        build_repair_prompt(prompt, draft, issues),
        system=SYSTEM,
        temperature=0.0,
        timeout_seconds=_draft_timeout(llm),
    )
    if not isinstance(raw, dict) or raw.get("needsClarification") is True:
        return None
    if "name" not in raw or "steps" not in raw:
        return None
    repaired: dict[str, Any] = {"name": raw["name"], "steps": raw["steps"]}
    if isinstance(raw.get("purpose"), str):
        repaired["purpose"] = raw["purpose"]
    return repaired


__all__ = [
    "draft_template",
    "repair_draft",
    "build_prompt",
    "build_repair_prompt",
    "clarify_question",
    "grounded_purpose",
    "CLARIFY_QUESTION",
    "CLARIFY_QUESTION_MS",
    "DEFAULT_DRAFT_TIMEOUT_SECONDS",
    "SYSTEM",
    "CONFIG_RULES",
]
