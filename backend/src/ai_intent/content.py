"""CASE — generate the body of a document from case data.

The fallback is deterministic: if Ollama is down, a document step still produces
a readable file from the case fields, and the run records that no AI text was
used. That keeps an execution from failing merely because a model is offline.
"""

from __future__ import annotations

from typing import Any

from .llm import LlmClient, LlmUnavailable
from .untrusted import UNTRUSTED_DATA_SYSTEM, wrap_document


def fallback_body(*, title: str, case_input: dict[str, str], ai_output: str | None) -> str:
    lines = [title.strip() or "Case report", ""]
    if case_input:
        lines.append("Case details")
        for key, value in case_input.items():
            lines.append(f"- {key}: {value}")
        lines.append("")
    if ai_output:
        lines.append("Analysis")
        lines.append(ai_output.strip())
    return "\n".join(lines).strip()


async def generate_body(
    *,
    title: str,
    case_input: dict[str, str],
    instruction: str | None,
    llm: LlmClient,
    ai_output: str | None = None,
) -> dict[str, Any]:
    prompt = (
        f"Write the body of a formal case document titled {title!r}. "
        "Use only the facts below; do not invent names, amounts or dates. "
        "Do not state that anything was approved or decided by a person; "
        "the workflow gates record those decisions.\n\n"
        f"Case details:\n{wrap_document(str(case_input))}\n\n"
        + (f"Previous AI analysis:\n{wrap_document(ai_output)}\n\n" if ai_output else "")
        + (f"Instruction: {instruction}\n\n" if instruction else "")
        + "Return plain text with short paragraphs."
    )
    try:
        body = (
            await llm.generate_text(
                prompt, system=UNTRUSTED_DATA_SYSTEM, temperature=0.2
            )
            or ""
        ).strip()
        if not body:
            # A blank answer is not usable content; degrade like an outage so the
            # run still produces a readable document and audit records usedAi=false.
            raise LlmUnavailable("OLLAMA_EMPTY_RESPONSE")
        return {"body": body, "usedAi": True, "model": llm.model_name}
    except LlmUnavailable:
        return {
            "body": fallback_body(title=title, case_input=case_input, ai_output=ai_output),
            "usedAi": False,
            "model": None,
        }


__all__ = ["generate_body", "fallback_body"]
