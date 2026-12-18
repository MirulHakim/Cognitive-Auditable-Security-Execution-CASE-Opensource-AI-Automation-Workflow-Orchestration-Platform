"""CASE — deterministic handlers for automatic workflow steps.

Every handler returns a `step_runs` event. Nothing here decides gates: the
graph owns those. Intake is handled by the graph because it pauses; the rest run
between Gate 1 and Gate 2.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from ..ai_intent.content import generate_body
from ..ai_intent.file_reader import FileReadError, read_upload
from ..ai_intent.llm import LlmClient, LlmUnavailable
from ..ai_intent.untrusted import UNTRUSTED_DATA_SYSTEM, wrap_document
from ..standardization.utils import sha256_hex
from .conditions import ConditionInvalid, evaluate_condition
from .config import get_workflow_settings
from .document_engine import DocumentError
from .document_service import DocumentService
from .documents import DocumentError as LegacyDocumentError
from .documents import generate_document as generate_legacy_document
from .schemas import FILE_TYPES

QueryRunner = Callable[[str, str, str, int], Awaitable[list[dict[str, Any]]]]


def _automatic_delivery_contract(state: dict[str, Any], current_step: dict[str, Any]) -> str:
    """Prompt the last AI node to provide the selected automatic send fields."""
    steps = state.get("steps") or []
    try:
        current_index = int(state.get("cursor") or 0)
    except (TypeError, ValueError):
        return ""
    terminal_indexes = [
        index
        for index, step in enumerate(steps)
        if step.get("type") in {"gmail", "telegram"}
        and str((step.get("config") or {}).get("recipientMode") or "manual").lower() == "ai"
    ]
    if not terminal_indexes:
        return ""

    automatic_channels = {str(steps[index].get("type")) for index in terminal_indexes}
    ai_indexes = [
        index
        for index in range(min(terminal_indexes))
        if steps[index].get("type") in {"llm_agent", "agent_react"}
    ]
    if (
        not ai_indexes
        or ai_indexes[-1] != current_index
        or current_step.get("type") not in {"llm_agent", "agent_react"}
    ):
        return ""

    fields = []
    if "gmail" in automatic_channels:
        fields.extend(['"to": "email address", "subject": "subject", "body": "message text for the recipient"'])
    if "telegram" in automatic_channels:
        fields.extend(['"text": "Telegram message text or document caption"'])
    return (
        "\n\nAutomatic delivery handoff: this is the last AI step before an automatic send. "
        "Return one JSON object containing the relevant fields below, with no Markdown fences:\n"
        "{" + ", ".join(fields) + "}\n"
        "Use only recipient addresses explicitly supported by the case data or prior steps for Gmail; "
        "never guess or invent a destination. If no destination is present, leave its value empty. "
        "For Telegram, the workflow resolves the authorised recipient from its configured chat id or whitelist; "
        "do not invent or output a chat_id. "
        "Put the approved deliverable/message text in body/text and include a concise subject for Gmail. "
        "The workflow's generated Document-step files will be attached automatically after the reviewer approves."
    )

class StepFailure(Exception):
    """A deterministic step failure.

    `fields` names the configured case fields that caused the failure (for a
    validation step, the ones that are missing). It holds field *names*, never
    their values, so it is safe to return to the caller.
    """

    def __init__(self, code: str, message: str, fields: list[str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.fields = list(fields) if fields else None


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


def _requested_document_format(case_input: dict[str, Any], config: dict[str, Any]) -> str:
    return (
        str(case_input.get("_document_format") or "").strip().upper()
        or str(config.get("outputFormat") or "").strip().upper()
    )


def _lookup(step: dict[str, Any], key: str, default: Any = None) -> Any:
    if key in step and step[key] is not None:
        return step[key]
    return _config(step).get(key, default)


_MISSING = object()


def _resolve_field(case_input: dict[str, Any], field: str) -> Any:
    """The value of a configured field, or `_MISSING`.

    The complete literal key wins, because the intake step stores its reading
    as one dotted key such as `intake.intake-1`. Only when that key does not
    exist is the name treated as a dotted path into nested mappings.
    """
    if field in case_input:
        return case_input[field]
    value: Any = case_input
    parts = field.split(".")
    if len(parts) < 2:
        return _MISSING
    for part in parts:
        if not isinstance(value, dict) or part not in value:
            return _MISSING
        value = value[part]
    return value


def _field_present(value: Any) -> bool:
    """None, blank text and empty containers are missing; everything else is not."""
    if value is _MISSING or value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set)):
        return bool(value)
    return True


def _input_text(state: dict[str, Any]) -> str:
    payload = json.dumps(state.get("input") or {}, ensure_ascii=False, indent=1)
    return payload[:20_000]


def _analysis_text(text: str) -> str:
    """Use an automatic-send JSON answer's prose, not its envelope, in documents.

    The final AI step may answer with the delivery JSON. A Document step after
    it should still receive readable analysis (the body/text it wrote), never
    the machine-readable wrapper.
    """
    stripped = (text or "").strip()
    start = stripped.find("{")
    if start < 0:
        return stripped
    try:
        payload = json.loads(stripped[start:])
    except ValueError:
        return stripped
    if not isinstance(payload, dict):
        return stripped
    keys = {str(key).strip().lower() for key in payload}
    if not keys & {"to", "chat_id", "text", "body", "subject"}:
        return stripped
    body = payload.get("body") or payload.get("text")
    return str(body).strip() if body else stripped[:start].strip()


def _condition(expression: str, case_input: dict[str, Any]) -> bool:
    """The engine's IF/ELSE evaluation, unchanged.

    The grammar and the comparisons live in `conditions.py` so the selection
    filter can share them. The engine keeps its long-standing policy: a missing
    field is `None`, so `!=` is true and `==` is false. Selection uses the same
    function with `fail_closed=True`; that policy is not used here.
    """
    try:
        return evaluate_condition(expression, case_input)
    except ConditionInvalid:
        raise StepFailure(
            "CONDITION_INVALID", "The condition could not be understood."
        ) from None


def evaluate_case_condition(expression: str, case_input: dict[str, Any]) -> bool:
    """The engine's IF/ELSE evaluation, for a branching step.

    Same policy as the informational condition: a missing field is `None`, so
    `==` is false and `!=` is true. An unreadable expression raises StepFailure
    (`CONDITION_INVALID`) and fails the run instead of guessing a path.
    """
    return _condition(expression, case_input)


async def execute_step(
    step: dict[str, Any],
    state: dict[str, Any],
    *,
    llm: LlmClient,
    query_runner: QueryRunner | None = None,
    document_service: DocumentService | None = None,
) -> dict[str, Any]:
    step_type = step["type"]
    config = _config(step)
    case_input = dict(state.get("input") or {})

    if step_type == "review":
        return _event(step, "COMPLETED", {"note": "Review step executed."})

    if step_type == "validation":
        required = [str(item) for item in (config.get("requiredFields") or [])]
        missing = [
            field
            for field in required
            if not _field_present(_resolve_field(case_input, field))
        ]
        if missing:
            raise StepFailure(
                "VALIDATION_FAILED",
                f"Required case details are missing: {', '.join(missing)}.",
                fields=missing,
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
                f"Instruction: {instruction}\n\nCase data:\n{wrap_document(_input_text(state))}"
                f"{_automatic_delivery_contract(state, step)}\n\nAnswer:",
                system=UNTRUSTED_DATA_SYSTEM,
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
        template_id = str(config.get("templateId") or "").strip()
        requested_format = _requested_document_format(case_input, config)
        if template_id and template_id != "CUSTOM_FORMAT":
            if document_service is None:
                raise StepFailure(
                    "DOCUMENT_SERVICE_UNAVAILABLE",
                    "The document library is not available for this step.",
                )
            try:
                document = await document_service.generate_for_workflow(
                    template_id=template_id,
                    state=state,
                    output_scope=str(config.get("outputScope") or "PERSONAL"),
                    # Empty means AUTO: the service names the file from this
                    # request, and the step name is only the fallback stem.
                    filename_pattern=str(config.get("filenamePattern") or ""),
                    fallback_name=str(step.get("name") or "document"),
                    instructions=str(config.get("instructions") or "") or None,
                    requested_format=requested_format or None,
                )
            except DocumentError as exc:
                raise StepFailure(exc.code, exc.message) from None
            return _event(
                step,
                "COMPLETED",
                {
                    **document,
                    "document_id": document["id"],
                    "template_id": template_id,
                    "size_bytes": document["sizeBytes"],
                },
            )

        if template_id == "CUSTOM_FORMAT":
            if document_service is None:
                raise StepFailure(
                    "DOCUMENT_SERVICE_UNAVAILABLE",
                    "The document library is not available for this step.",
                )
            try:
                document = await document_service.generate_custom_for_workflow(
                    state=state,
                    output_format=requested_format,
                    output_scope=str(config.get("outputScope") or "PERSONAL"),
                    filename_pattern=str(config.get("filenamePattern") or ""),
                    fallback_name=str(step.get("name") or "document"),
                    instructions=str(config.get("instructions") or "") or None,
                )
            except DocumentError as exc:
                raise StepFailure(exc.code, exc.message) from None
            return _event(
                step,
                "COMPLETED",
                {
                    **document,
                    "document_id": document["id"],
                    "template_id": None,
                    "size_bytes": document["sizeBytes"],
                },
            )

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
        ai_output = _analysis_text(ai_output) if ai_output else None
        generated = await generate_body(
            title=title,
            case_input=case_input,
            instruction=config.get("instruction"),
            llm=llm,
            ai_output=ai_output,
        )
        template_format = str(config.get("templateFormat") or "PDF").strip().upper()
        if requested_format and requested_format != template_format:
            raise StepFailure(
                "DOCUMENT_FORMAT_CONFLICT",
                f"The request asked for {requested_format}, not {template_format}.",
            )
        try:
            document = await generate_legacy_document(
                instance_id=state["instanceId"],
                step_id=step["id"],
                title=title,
                body=generated["body"],
                template_format=template_format,
            )
        except (DocumentError, LegacyDocumentError) as exc:
            # document_engine and the legacy builder each define DocumentError;
            # both must reach the run as their own failure code.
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
        # Gate 1 is step 1, so a template step at cursor n is step n + 2, and
        # the total counts both gates.
        "stepNumber": state["cursor"] + 2,
        "totalSteps": len(state["steps"]) + 2,
        "step": step,
        "acceptedFileTypes": step.get("acceptedFileTypes")
        or config.get("acceptedFileTypes")
        or list(FILE_TYPES),
        "instruction": config.get("instruction") or step.get("instruction"),
    }


# The step result keeps a bounded copy of the reading. The full text still
# reaches the next step through the run input; this cap only limits what the
# Runs window stores and shows, so it must be reported, never silent.
TEXT_PREVIEW_CHARS = 4000


def attachment_event(step: dict[str, Any], submission: dict[str, Any]) -> dict[str, Any]:
    text = str(submission.get("text") or "")
    preview = text[:TEXT_PREVIEW_CHARS]
    return _event(
        step,
        "COMPLETED",
        {
            "fileName": submission.get("fileName"),
            "mimeType": submission.get("mimeType"),
            "bytes": submission.get("bytes", 0),
            "method": submission.get("method"),
            "chars": submission.get("chars", 0),
            "text": preview,
            "aiSummary": submission.get("aiSummary"),
            "fileHash": submission.get("fileHash"),
            "fileHashes": submission.get("fileHashes"),
            "attachmentCount": int(submission.get("attachmentCount") or 0),
            "source": submission.get("source"),
            "factCount": int(submission.get("factCount") or 0),
            "extractionStatus": submission.get("extractionStatus") or "SKIPPED",
            # How the file was read. Stored on the step run so the Runs window
            # can show it; never added to the audit event.
            "pages": submission.get("pages"),
            "totalChars": submission.get("totalChars"),
            "truncated": bool(submission.get("truncated")),
            "language": submission.get("language"),
            "languagesRequested": submission.get("languagesRequested"),
            "languageFallback": submission.get("languageFallback"),
            "confidence": submission.get("confidence"),
            "lowConfidence": submission.get("lowConfidence"),
        },
        by=submission.get("by"),
    )


AI_TEXT_STEP_TYPES = ("llm_agent", "agent_react")
AI_CONTENT_STEP_TYPES = AI_TEXT_STEP_TYPES + ("document",)


def ai_content_details(event: dict[str, Any]) -> dict[str, Any] | None:
    """Audit details for AI-written text: hashes and counts, never the text.

    `llm_agent`/`agent_react` expose their answer as `text`; a `document` step
    exposes only a hash and a length - `bodyHash`/`bodyChars` for the legacy
    body, `payloadHash`/`payloadChars` for the data a templated or custom
    document was compiled from - so its content never travels through the audit
    path. Returns None when this event did not produce AI content (the degraded
    path sets `usedAi` false), so the caller logs nothing instead of an empty
    event.
    """
    step_type = event.get("stepType")
    if step_type not in AI_CONTENT_STEP_TYPES or event.get("status") != "COMPLETED":
        return None
    payload = dict(event.get("result") or {})
    if not payload.get("usedAi"):
        return None
    if step_type == "document":
        output_hash = payload.get("bodyHash") or payload.get("payloadHash")
        output_chars = payload.get("bodyChars")
        if output_chars is None:
            output_chars = payload.get("payloadChars")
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
    "evaluate_case_condition",
    "intake_payload",
    "attachment_event",
    "ai_content_details",
    "AI_TEXT_STEP_TYPES",
    "AI_CONTENT_STEP_TYPES",
    "StepFailure",
    "file_hash",
    "QueryRunner",
]
