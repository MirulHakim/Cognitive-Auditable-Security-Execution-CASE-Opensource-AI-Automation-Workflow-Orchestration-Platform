"""CASE — deterministic handlers for automatic workflow steps.

Every handler returns a `step_runs` event. Nothing here decides gates: the
graph owns those. Intake is handled by the graph because it pauses; the rest run
between Gate 1 and Gate 2.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from ..ai_intent.content import generate_body
from ..ai_intent.file_reader import FileReadError, read_upload
from ..ai_intent.llm import LlmClient, LlmUnavailable
from ..standardization.utils import sha256_hex
from .config import get_workflow_settings
from .documents import DocumentError, generate_document

QueryRunner = Callable[[str, str, str, int], Awaitable[list[dict[str, Any]]]]

_CONDITION = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_.]*)\s*(!=|==|>=|<=|>|<)\s*(.*?)\s*$"
)


class StepFailure(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _event(step: dict[str, Any], status: str, result: dict[str, Any], by: str | None = None) -> dict[str, Any]:
    return {
        "stepId": step["id"],
        "stepType": step["type"],
        "status": status,
        "performedBy": by,
        "result": result,
    }


def _config(step: dict[str, Any]) -> dict[str, Any]:
    return dict(step.get("config") or {})


def _lookup(step: dict[str, Any], key: str, default: Any = None) -> Any:
    if key in step and step[key] is not None:
        return step[key]
    return _config(step).get(key, default)


def _input_text(state: dict[str, Any]) -> str:
    payload = json.dumps(state.get("input") or {}, ensure_ascii=False, indent=1)
    return payload[:20_000]


def _condition(expression: str, case_input: dict[str, Any]) -> bool:
    match = _CONDITION.match(expression or "")
    if not match:
        raise StepFailure("CONDITION_INVALID", "The condition could not be understood.")
    field, operator, raw = match.groups()
    actual = case_input.get(field)
    expected: Any = raw.strip().strip("'\"")
    if isinstance(actual, str):
        actual_value: Any = actual
    else:
        try:
            actual_value = float(actual)
            expected = float(expected)
        except (TypeError, ValueError):
            actual_value = actual
    if operator == "!=":
        return actual_value != expected
    if operator == "==":
        return actual_value == expected
    try:
        left, right = float(actual_value), float(expected)
    except (TypeError, ValueError):
        return False
    return {">": left > right, "<": left < right, ">=": left >= right, "<=": left <= right}[operator]


async def execute_step(
    step: dict[str, Any],
    state: dict[str, Any],
    *,
    llm: LlmClient,
    query_runner: QueryRunner | None = None,
) -> dict[str, Any]:
    step_type = step["type"]
    config = _config(step)
    case_input = dict(state.get("input") or {})

    if step_type == "review":
        return _event(step, "COMPLETED", {"note": "Review step executed."})

    if step_type == "validation":
        required = [str(item) for item in (config.get("requiredFields") or [])]
        missing = [field for field in required if not str(case_input.get(field, "")).strip()]
        if missing:
            raise StepFailure(
                "VALIDATION_FAILED",
                f"Required case details are missing: {', '.join(missing)}.",
            )
        return _event(step, "COMPLETED", {"note": "All required details are present.", "checked": required})

    if step_type == "notification":
        # Deliberately simulated: a template must not send a real message by
        # itself. Delivery is an explicit integration decision.
        return _event(
            step,
            "SIMULATED",
            {
                "channel": config.get("channel") or "email",
                "delivered": False,
                "mode": "simulated",
            },
        )

    if step_type == "logic_condition":
        expression = str(config.get("expression") or "").strip()
        branch = _condition(expression, case_input)
        return _event(step, "COMPLETED", {"branch": "True" if branch else "False", "matched": branch})

    if step_type in {"llm_agent", "agent_react"}:
        instruction = str(config.get("instruction") or "").strip()
        if not instruction:
            raise StepFailure("LLM_INSTRUCTION_MISSING", "This AI step needs an instruction.")
        try:
            text = await llm.generate_text(
                f"Instruction: {instruction}\n\nCase data:\n{_input_text(state)}\n\nAnswer:",
                temperature=float(config.get("temperature") or 0.2),
            )
            return _event(
                step,
                "COMPLETED",
                {"text": text, "model": llm.model_name, "usedAi": True},
            )
        except LlmUnavailable as exc:
            return _event(
                step,
                "COMPLETED",
                {
                    "text": "",
                    "usedAi": False,
                    "degraded": True,
                    "reason": exc.reason_code,
                },
            )

    if step_type == "document":
        title = str(config.get("title") or step.get("name") or "Case document")
        ai_output = next(
            (
                str(event.get("result", {}).get("text"))
                for event in reversed(state.get("events") or [])
                if event.get("stepType") in {"llm_agent", "agent_react"}
                and event.get("result", {}).get("text")
            ),
            None,
        )
        generated = await generate_body(
            title=title,
            case_input=case_input,
            instruction=config.get("instruction"),
            llm=llm,
            ai_output=ai_output,
        )
        try:
            document = await generate_document(
                instance_id=state["instanceId"],
                step_id=step["id"],
                title=title,
                body=generated["body"],
                template_format=str(config.get("templateFormat") or "PDF"),
            )
        except DocumentError as exc:
            raise StepFailure(exc.code, exc.message) from None
        result = document.as_result()
        result.update({"usedAi": generated["usedAi"], "model": generated["model"]})
        if generated["usedAi"]:
            # Only the body's hash and length leave this function; the generated
            # text itself is never stored in the step result or the audit trail.
            body = str(generated["body"])
            result.update({"bodyHash": sha256_hex(body), "bodyChars": len(body)})
        return _event(step, "COMPLETED", result)

    if step_type == "http_request":
        if not get_workflow_settings().allow_http_steps:
            return _event(
                step,
                "SIMULATED",
                {"delivered": False, "mode": "simulated", "reason": "HTTP steps are disabled"},
            )
        endpoint = str(config.get("endpoint") or "")
        if not endpoint.startswith("https://"):
            raise StepFailure("HTTP_ENDPOINT_INVALID", "Only https endpoints are allowed.")
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.request(
                    str(config.get("method") or "POST").upper(),
                    endpoint,
                    json=case_input,
                )
            return _event(step, "COMPLETED", {"statusCode": response.status_code, "bytes": len(response.content)})
        except Exception:
            raise StepFailure("HTTP_REQUEST_FAILED", "The external request failed.") from None

    if step_type == "document_reader":
        folder = Path(str(config.get("folderPath") or "")).resolve()
        root = get_workflow_settings().documents_root.resolve()
        if root not in folder.parents and folder != root:
            raise StepFailure("FOLDER_NOT_ALLOWED", "Only the CASE documents folder can be read.")
        files = [str(item) for item in (config.get("grantedFiles") or [])]
        readings = []
        for name in files[:20]:
            path = (folder / Path(name).name).resolve()
            if path.parent != folder or not path.is_file():
                continue
            try:
                reading = read_upload(
                    file_name=path.name,
                    mime_type="application/pdf" if path.suffix.lower() == ".pdf" else "image/*",
                    data=path.read_bytes(),
                )
                readings.append({"fileName": path.name, "chars": reading["chars"]})
            except FileReadError:
                continue
        if not readings:
            raise StepFailure("NO_READABLE_FILES", "None of the granted files could be read.")
        return _event(step, "COMPLETED", {"files": readings, "count": len(readings)})

    if step_type == "db_query":
        if query_runner is None:
            raise StepFailure("QUERY_UNAVAILABLE", "The database is not available for this step.")
        table = str(config.get("table") or "")
        column = str(config.get("filterColumn") or "")
        value = str(config.get("filterValue") or "")
        limit = int(config.get("limit") or 10)
        rows = await query_runner(table, column, value, limit)
        return _event(step, "COMPLETED", {"rows": rows, "count": len(rows)})

    if step_type in {"trigger_webhook", "trigger_cron", "trigger_email", "trigger_telegram"}:
        return _event(step, "COMPLETED", {"note": "Trigger matched; the run started."})

    if step_type in {"gmail", "telegram"}:
        return _event(
            step,
            "COMPLETED",
            {"channel": step_type, "delivered": False, "mode": "simulated"},
        )

    raise StepFailure("UNSUPPORTED_STEP", f"Step type '{step_type}' has no handler.")


def intake_payload(state: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    config = _config(step)
    return {
        "kind": "intake",
        "instanceId": state["instanceId"],
        "stepNumber": state["cursor"] + 1,
        "totalSteps": len(state["steps"]),
        "step": step,
        "acceptedFileTypes": step.get("acceptedFileTypes")
        or config.get("acceptedFileTypes")
        or ["pdf", "jpg", "jpeg", "png"],
        "instruction": config.get("instruction") or step.get("instruction"),
    }


def attachment_event(step: dict[str, Any], submission: dict[str, Any]) -> dict[str, Any]:
    return _event(
        step,
        "COMPLETED",
        {
            "fileName": submission.get("fileName"),
            "mimeType": submission.get("mimeType"),
            "bytes": submission.get("bytes", 0),
            "method": submission.get("method"),
            "chars": submission.get("chars", 0),
            "text": submission.get("text", "")[:4000],
            "aiSummary": submission.get("aiSummary"),
            "fileHash": submission.get("fileHash"),
        },
        by=submission.get("by"),
    )


AI_TEXT_STEP_TYPES = ("llm_agent", "agent_react")
AI_CONTENT_STEP_TYPES = AI_TEXT_STEP_TYPES + ("document",)


def ai_content_details(event: dict[str, Any]) -> dict[str, Any] | None:
    """Audit details for AI-written text: hashes and counts, never the text.

    `llm_agent`/`agent_react` expose their answer as `text`; a `document` step
    exposes only `bodyHash`/`bodyChars`, so its generated body never travels
    through the audit path. Returns None when this event did not produce AI text
    (the degraded path sets `usedAi` false), so the caller logs nothing instead
    of an empty event.
    """
    step_type = event.get("stepType")
    if step_type not in AI_CONTENT_STEP_TYPES or event.get("status") != "COMPLETED":
        return None
    payload = dict(event.get("result") or {})
    if not payload.get("usedAi"):
        return None
    if step_type == "document":
        output_hash = payload.get("bodyHash")
        output_chars = payload.get("bodyChars")
        if (
            not isinstance(output_hash, str)
            or len(output_hash) != 64
            or not isinstance(output_chars, int)
            or isinstance(output_chars, bool)
            or output_chars < 0
        ):
            return None
    else:
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        output_hash = sha256_hex(text)
        output_chars = len(text)
    details: dict[str, Any] = {
        "step_id": str(event.get("stepId")),
        "output_hash": output_hash,
        "output_chars": output_chars,
    }
    if payload.get("model"):
        details["model"] = str(payload["model"])
    return details


def file_hash(data: bytes) -> str:
    return sha256_hex(data)


__all__ = [
    "execute_step",
    "intake_payload",
    "attachment_event",
    "ai_content_details",
    "AI_TEXT_STEP_TYPES",
    "AI_CONTENT_STEP_TYPES",
    "StepFailure",
    "file_hash",
    "QueryRunner",
]
