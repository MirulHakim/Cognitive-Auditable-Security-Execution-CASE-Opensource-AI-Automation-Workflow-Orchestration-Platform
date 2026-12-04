"""CASE — draft a workflow template from a natural-language request.

The model sees only the allowed node vocabulary and must answer strict JSON.
Its answer is untrusted: the caller validates the shape and business rules
before anything is stored. Approval gates are not part of the vocabulary, so a
model cannot put one in a template even if it tries (UNIFICATION_PLAN D7).
"""

from __future__ import annotations

import json
import re
from typing import Any

from .llm import LlmClient, LlmUnavailable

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
    "You design audited workflows. The request may be written in English or Malay "
    "(Bahasa Melayu); understand either and write every name, description and "
    "config value in English. Answer with JSON only, no prose."
)


def build_prompt(prompt: str, catalogue: list[dict[str, str]]) -> str:
    return f"""Allowed node types:
{json.dumps(catalogue, indent=1)}

Return either
{{"needsClarification": true, "question": "..."}}
when the request is too vague to design from, or
{{"name": "...", "steps": [{{"id": "step-1", "name": "...", "type": "<allowed type>", "description": "...", "config": {{}}}}]}}.

The request may be in English or Malay (Bahasa Melayu).

Rules: use only the allowed node types above; never add an approval or decision
gate as a step (the two approval gates are built into the engine); a trigger may
only be first and at most one; otherwise the first step must be a review;
gmail/telegram must be last. Use only case details the request actually states;
never invent a name, amount, date or recipient.

Request: {prompt.strip()}"""


async def draft_template(
    prompt: str, catalogue: list[dict[str, str]], llm: LlmClient
) -> tuple[dict[str, Any] | None, str | None]:
    """Return (draft, question). Exactly one is None.

    Raises LlmUnavailable when the model could not be reached.
    """
    raw = await llm.generate_json(build_prompt(prompt, catalogue), system=SYSTEM, temperature=0.1)
    if not isinstance(raw, dict):
        raise LlmUnavailable("OLLAMA_INVALID_JSON")
    if raw.get("needsClarification") is True:
        return None, str(raw.get("question") or CLARIFY_QUESTION)
    if "steps" not in raw or "name" not in raw:
        raise LlmUnavailable("OLLAMA_INVALID_JSON")
    return {"name": raw["name"], "steps": raw["steps"]}, None


__all__ = [
    "draft_template",
    "build_prompt",
    "clarify_question",
    "CLARIFY_QUESTION",
    "CLARIFY_QUESTION_MS",
    "SYSTEM",
]
