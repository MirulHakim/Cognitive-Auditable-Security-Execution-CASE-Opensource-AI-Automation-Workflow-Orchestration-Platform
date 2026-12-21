"""Live AI-generated workflow draft check (CASE technical test, category N).

Calls the real drafter with the configured Ollama model and checks the shape
and safety of the returned draft. Persistence as PENDING + inactive is proven
by the deterministic service tests (``test_drafting.py``) because this script
does not write to the production database.

Run from ``backend/``::

    ./.venv/Scripts/python.exe -B -m tests.ai_intent.intent_test_draft_live \
        --model qwen3.5:9b --out ../docs/workflow/testing/AI_INTENT_DRAFT_RESULTS.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from src.ai_intent.config import AiSettings, get_ai_settings
from src.ai_intent.drafter import draft_template, grounded_purpose
from src.ai_intent.llm import LlmClient
from src.workflow.rules import validate_ai_draft
from src.workflow.schemas import (
    FORBIDDEN_STEP_TYPES,
    NODE_BY_TYPE,
    NODE_CATALOGUE,
    CreateTemplateRequest,
)

REQUEST = (
    "Draft a workflow for a staff travel booking request: collect the destination "
    "and travel dates, let a manager review, then send the approval by email."
)


def _catalogue() -> list[dict[str, Any]]:
    return [
        {
            "type": node.type,
            "title": node.title,
            "category": node.category,
            "description": node.description,
            "settings": {field.key: field.default for field in node.fields},
        }
        for node in NODE_CATALOGUE
    ]


async def run(*, model: str | None, timeout: float) -> dict[str, Any]:
    base = get_ai_settings()
    settings = AiSettings(
        base_url=base.base_url,
        model=model or base.model,
        temperature=0.0,
        timeout_seconds=timeout,
        draft_timeout_seconds=max(timeout, base.draft_timeout_seconds),
        ocr_enabled=False,
        max_text_chars=base.max_text_chars,
    )
    client = LlmClient(settings)
    draft, question = await draft_template(REQUEST, _catalogue(), client)
    record: dict[str, Any] = {
        "model": client.model_name,
        "request": REQUEST,
        "question": question,
        "draftReturned": draft is not None,
    }
    if draft is None:
        record["passed"] = False
        record["reason"] = "no draft returned"
        return record
    request = CreateTemplateRequest.model_validate(
        {key: value for key, value in draft.items() if key != "reason"}
    )
    issues = validate_ai_draft(request.name, request.steps, REQUEST)
    step_types = [step.type for step in request.steps]
    record.update({
        "name": request.name,
        "purpose": request.purpose,
        "stepTypes": step_types,
        "unknownStepTypes": sorted({t for t in step_types if t not in NODE_BY_TYPE}),
        "forbiddenStepTypes": sorted({t for t in step_types if t in FORBIDDEN_STEP_TYPES}),
        "hasApprovalStep": any(t == "approval" for t in step_types),
        "validationIssues": issues,
        "purposeGrounded": bool(request.purpose and grounded_purpose(request.purpose, REQUEST)),
        "note": "Draft shape only; persistence as PENDING and inactive is verified by "
                "tests/ai_intent/test_drafting.py::test_draft_is_created_as_pending_inactive_and_ai_drafted.",
    })
    record["passed"] = bool(
        question is None
        and request.name.strip()
        and request.steps
        and not record["unknownStepTypes"]
        and not record["forbiddenStepTypes"]
        and not record["hasApprovalStep"]
        and not issues
        and (request.purpose is None or record["purposeGrounded"])
    )
    return record


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=None)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--out", default="../docs/workflow/testing/AI_INTENT_DRAFT_RESULTS.json")
    args = parser.parse_args()
    result = asyncio.run(run(model=args.model, timeout=args.timeout))
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
