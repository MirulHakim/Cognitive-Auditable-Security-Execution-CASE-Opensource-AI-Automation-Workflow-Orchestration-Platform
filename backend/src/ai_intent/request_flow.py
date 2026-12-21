"""CASE — turn one standardized inbound message into a workflow decision/run.

Ingress owns delivery (Gmail/Telegram → `standardize_message`) and calls
`start_request` with the execution id it already logged `JOB_RECEIVED` under.
Classification and the run it starts share that id, which is also the LangGraph
`thread_id` and the audit `execution_id` (UNIFICATION_PLAN §S3).

D2: after NO_MATCH an operator may draft a template and pass it as
`draft_template_id`; it runs once under Gate 1 and stays PENDING, so it is not
offered to later requests until it is approved.

With `auto_draft` (inbound Gmail/Telegram requests), a NO_MATCH drafts that
template straight away instead of waiting for an operator: the same extraction,
the same catalogue/business-rule validation, the same run-once rule. The run
still stops at Gate 1, where the approver reads why no template fitted, why
the draft does, and any details the AI thinks the request is missing. When a
draft cannot be made (the request is too short, the model is down, or the draft
fails validation), the request stays a plain NO_MATCH and the operator can
still draft it by hand.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol
from uuid import UUID, uuid4

import anyio

from ..audit.catalogue import AuditAction
from ..audit.port import AuditLogger, NullAuditLogger, ProvenanceSealer
from ..security.models import CurrentUser
from ..standardization.schemas import StandardMessage
from ..workflow.config import get_workflow_settings
from ..workflow.document_engine import DocumentError, remove_stored_file, store_file
from ..workflow.errors import WorkflowError, conflict, not_found
from .document_request import (
    AMBIGUOUS_FORMAT_MESSAGE,
    DocumentRequest,
    SUPPORTED_DOCUMENT_FORMATS,
    SUPPORTED_FORMATS_QUESTION,
    UNSUPPORTED_FORMAT_MESSAGE,
    build_document_draft,
    document_source_attachment_names,
    explicit_document_formats,
    input_document_format,
    parse_document_request,
    parse_format_choice,
    refers_to_source_document,
    resolve_requested_format,
)
from .extraction import MIN_REQUEST_CHARS, ExtractionError, extract_request
from .llm import LlmUnavailable
from .matcher import EXPLANATION_LIMIT
from .selection import audit_source, message_values
from .template_fill import (
    TemplateFillError,
    inspect_template_bytes,
    looks_like_referenced_template_fill,
    looks_like_template_fill,
    missing_question,
    resolve_referenced_template,
    validate_attached_template_metadata,
)
from .spreadsheet import (
    SpreadsheetRequest,
    build_spreadsheet_draft,
    parse_spreadsheet_request,
    spreadsheet_source_attachment_names,
)

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids an import cycle
    from ..storage.database import Database
    from ..workflow.instance_service import InstanceService
    from ..workflow.template_service import TemplateService
    from .llm import LlmClient

DRAFT_EXPLANATION = "The AI drafted these steps for this request."

logger = logging.getLogger(__name__)

# Attachment metadata is enough context for an attachment-only request. Keep the
# list bounded so many files cannot crowd out the message in a model prompt.
MAX_REQUEST_ATTACHMENTS = 10


def _attachment_value(item: Any, *names: str) -> Any:
    if isinstance(item, Mapping):
        for name in names:
            value = item.get(name)
            if value not in (None, ""):
                return value
        return None
    for name in names:
        value = getattr(item, name, None)
        if value not in (None, ""):
            return value
    return None


def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def attachment_lines(message: StandardMessage) -> list[str]:
    """One metadata line per attachment; content is never read here."""
    raw = getattr(message, "attachments", None) or []
    try:
        items = list(raw)
    except TypeError:
        return []
    lines: list[str] = []
    for item in items[:MAX_REQUEST_ATTACHMENTS]:
        name = _one_line(_attachment_value(item, "filename", "fileName")) or "attachment"
        mime = (
            _one_line(_attachment_value(item, "mime_type", "mimeType"))
            or "application/octet-stream"
        )
        size = _attachment_value(item, "size_bytes", "bytes", "size")
        try:
            size_text = f"{int(size)} bytes"
        except (TypeError, ValueError):
            size_text = "size unknown"
        lines.append(f"- {name} ({mime}, {size_text})")
    if len(items) > MAX_REQUEST_ATTACHMENTS:
        lines.append(
            f"- ... and {len(items) - MAX_REQUEST_ATTACHMENTS} more attachment(s)"
        )
    return lines


def request_text(message: StandardMessage) -> str:
    """The request as the AI reads it: subject, body and attachment metadata.

    File names and types are part of the standardized message, so they are safe
    to use before Gate 1. File bytes are not read here.
    """
    main = "\n".join(
        part for part in ((message.subject or ""), (message.body_text or "")) if part.strip()
    ).strip()
    lines = attachment_lines(message)
    if not lines:
        return main
    attachment_block = "Attachments:\n" + "\n".join(lines)
    return f"{main}\n\n{attachment_block}" if main else attachment_block


def case_input(message: StandardMessage) -> dict[str, Any]:
    """The `input` a run is instantiated with (stored in our DB, never in audit)."""
    source = audit_source(message)
    sender_obj = getattr(message, "sender", None)
    sender = str(getattr(sender_obj, "id", "") or "")
    display_name = str(getattr(sender_obj, "display_name", "") or "")
    metadata = getattr(message, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    username = str(metadata.get("telegram_username") or "")
    result: dict[str, Any] = {
        "subject": (message.subject or "")[:500],
        "message": (message.body_text or "")[:4000],
        "source": source,
    }
    if sender:
        result["sender"] = sender
    if display_name:
        result["sender_name"] = display_name
    if username:
        result["sender_username"] = username
    if source == "TELEGRAM":
        chat_id = str(metadata.get("telegram_chat_id") or "").strip()
        if not chat_id and sender:
            chat_id = sender[3:] if sender.lower().startswith("tg:") else sender
        if chat_id:
            result["telegram_chat_id"] = chat_id
    return result


def ai_decision_of(decision: Mapping[str, Any]) -> dict[str, Any]:
    """What Gate 1 shows about the AI's choice: how sure it was and why.

    Stored on the run (workflow_instances.ai_decision), never in the audit log.
    """
    return {
        "confidence": str(decision.get("confidence") or "0.00"),
        "explanation": decision.get("explanation"),
        "intentLabel": decision.get("intentLabel"),
        "method": decision.get("method"),
        # C4.4: the reason the matcher refused, so the run view can name it.
        # A matched decision has no reason, so the key stays null.
        "reasonCode": decision.get("reason"),
        # C-SAM-P2 follow-up: the model's own estimate and the keyword
        # similarity are separate evidence. Neither is a calibrated probability,
        # and the run view labels them separately.
        "confidenceBasis": decision.get("confidenceBasis"),
        "modelConfidence": decision.get("modelConfidence"),
        "lexicalSimilarity": decision.get("lexicalSimilarity"),
        "matchedTerms": decision.get("matchedTerms"),
        "ambiguous": bool(decision.get("ambiguous")),
        # Set only when keyword matching decided because the model call raised
        # LlmUnavailable (e.g. OLLAMA_TIMEOUT, OLLAMA_UNAVAILABLE). Null when
        # the AI answered.
        "fallbackReason": decision.get("fallbackReason"),
        # Evidence-based confidence only: lead of the chosen template over the
        # next best candidate. Null on the keyword path and on model refusals.
        "scoreMargin": decision.get("scoreMargin"),
        # Gate 1 near-tie warning detail (display only, never audit).
        "marginCompetitorId": decision.get("marginCompetitorId"),
        "marginCompetitorName": decision.get("marginCompetitorName"),
        "marginCompetitorScore": decision.get("marginCompetitorScore"),
        "marginTiedOthers": decision.get("marginTiedOthers"),
    }


def draft_prompt(text: str, facts: Mapping[str, str]) -> str:
    """The drafting prompt: the request plus only the facts it states."""
    fact_lines = "\n".join(f"- {field}: {value}" for field, value in facts.items()) or "- none"
    return (
        f"{text.strip()}\n\n"
        "Facts extracted from the request (use only these; invent nothing else):\n"
        f"{fact_lines}"
    )


def _short(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())[:EXPLANATION_LIMIT].strip()
    return text or None


MISSING_DETAILS_LIMIT = 10


class AutoDraft(NamedTuple):
    """A request draft made on NO_MATCH, and what Gate 1 shows about it."""

    template: dict[str, Any]
    facts: dict[str, str]
    reason: Any
    # What the AI thinks the request does not say, and the question it would
    # ask the sender. Shown at Gate 1; the approver decides what to do.
    missing: list[str]
    question: str | None
    # Grounded structured payload for the existing custom document compiler.
    payload: dict[str, Any] | None = None
    # Reserved run-input key the payload is stored under. XLSX keeps its
    # existing key; other formats use the generic custom-document key.
    payload_key: str = "_xlsx_payload"


def drafted_decision_of(
    decision: Mapping[str, Any],
    template: Mapping[str, Any],
    reason: Any,
    *,
    missing: Sequence[str] = (),
    question: str | None = None,
) -> dict[str, Any]:
    """Gate 1 for an AI draft: why no template fitted, and why this draft does.

    `confidence` is kept as the matcher reported it; on a no-match the model's
    confidence is how sure it is that nothing fits, so the dashboard does not
    show it as a match score.
    """
    return {
        **ai_decision_of(decision),
        "method": "LLM",
        "drafted": True,
        "noMatchExplanation": decision.get("explanation"),
        "explanation": _short(reason) or DRAFT_EXPLANATION,
        "draftName": template.get("name"),
        "missingDetails": [
            item for item in (_short(value) for value in missing) if item
        ][:MISSING_DETAILS_LIMIT],
        "clarificationQuestion": _short(question),
    }


def required_fields(steps: Sequence[Mapping[str, Any]]) -> list[str]:
    """The case fields a template's validation steps check, in order, once each."""
    wanted: list[str] = []
    for step in steps:
        if step.get("type") != "validation":
            continue
        for name in (step.get("config") or {}).get("requiredFields") or []:
            name = str(name).strip()
            if name and name not in wanted:
                wanted.append(name)
    return wanted


async def template_facts(
    *,
    templates: "TemplateService",
    llm: "LlmClient",
    template_id: str,
    text: str,
    has_attachments: bool = False,
) -> dict[str, str]:
    """Facts for the fields a matched template checks, read from this request.

    A template the AI drafted for an earlier request names the fields that
    request stated; a later request that matches it must have them read from
    its own text, or its validation step can never pass. Only values the
    request states are returned; a field it does not give stays absent and the
    validation step reports it. Any failure here returns no facts: the run
    still starts, exactly as it would have without this lookup.
    """
    try:
        template = await templates.get(template_id)
    except WorkflowError:
        return {}
    wanted = required_fields(template.get("steps") or [])
    if not wanted or (
        len((text or "").strip()) < MIN_REQUEST_CHARS and not has_attachments
    ):
        return {}
    try:
        extraction = await extract_request(text, llm, wanted_fields=wanted)
    except ExtractionError as exc:
        logger.info("request.template_facts.skipped reason=%s", exc.code)
        return {}
    except LlmUnavailable as exc:
        logger.info("request.template_facts.skipped reason=%s", exc.reason_code)
        return {}
    return extraction.fields()


async def _generate_grounded_draft(
    templates: Any,
    draft: dict[str, Any],
    prompt: str,
    user: CurrentUser,
    execution_id: str,
) -> dict[str, Any] | None:
    """Save a grounded draft, with compatibility for the original service contract."""
    try:
        generate_grounded = getattr(templates, "generate_ai_draft", None)
        if generate_grounded is not None:
            return await generate_grounded(
                draft, prompt, user, execution_id=execution_id
            )
        return await templates.generate(
            prompt,
            user,
            execution_id=execution_id,
            operator_requested=False,
        )
    except WorkflowError as exc:
        logger.info("request.auto_draft.skipped reason=%s", exc.code)
        return None


def _document_owns_request(
    document: DocumentRequest | None,
    spreadsheet: SpreadsheetRequest,
    document_source: bool = False,
) -> bool:
    """True when a document request outranks spreadsheet parsing."""
    if document is None or not document.intent:
        return False
    if document_source and document.format in SUPPORTED_DOCUMENT_FORMATS:
        return True
    if not document.complete or document.payload is None:
        return False
    if document.format != "XLSX":
        return True
    return not (spreadsheet.intent and spreadsheet.complete)


def _apply_resolved_format(
    run_input: dict[str, Any],
    document: DocumentRequest | None,
    template_format: str | None = None,
) -> None:
    """Store the one resolved output format in the run input."""
    if not (
        (document is not None and (document.intent or document.format))
        or template_format
        or run_input.get("_document_format")
    ):
        return
    resolution = resolve_requested_format(
        current_formats=(
            [document.format]
            if document is not None and document.intent and document.format
            else []
        ),
        confirmed_format=run_input.get("_document_format"),
        template_format=template_format,
    )
    if resolution.format and not resolution.needs_clarification:
        run_input["_document_format"] = resolution.format


async def auto_draft(
    *,
    templates: "TemplateService",
    llm: "LlmClient | None",
    text: str,
    user: CurrentUser,
    execution_id: str,
    has_attachments: bool = False,
    source: str | None = None,
    spreadsheet: SpreadsheetRequest | None = None,
    spreadsheet_attachment: bool = False,
    document: DocumentRequest | None = None,
    document_source: bool = False,
) -> AutoDraft | None:
    """Draft a PENDING template for one unmatched request, or None.

    None means no draft could be made: the request is too short to read, the
    model is unreachable or answered badly, or the draft failed validation. The
    caller then keeps the plain NO_MATCH, which an operator can still draft by
    hand.

    Details the AI thinks are missing do not stop the draft: the sender cannot
    be asked from here, and the run waits at Gate 1 anyway, so the approver sees
    the missing details and the AI's question there and decides.
    """
    if len((text or "").strip()) < MIN_REQUEST_CHARS and not has_attachments:
        # Nothing to read (e.g. Telegram's "/start"): never draft from it.
        logger.info("request.auto_draft.skipped reason=TOO_SHORT")
        return None
    if spreadsheet is None:
        spreadsheet = parse_spreadsheet_request(text)
    # A document parser may own a complete request that the older spreadsheet
    # parser left incomplete (for example, named worksheets with no explicit
    # columns). The document branch below then builds the grounded draft.
    document_owns_request = _document_owns_request(
        document, spreadsheet, document_source
    )
    if spreadsheet.intent and not document_owns_request:
        if spreadsheet_attachment:
            facts = {"spreadsheet_format": "XLSX"}
            draft = build_spreadsheet_draft(
                spreadsheet, source=source, from_attachment=True
            )
            payload = None
        else:
            if not spreadsheet.complete or spreadsheet.payload is None:
                logger.info("request.auto_draft.skipped reason=NEEDS_CLARIFICATION")
                return None
            facts = {
                "spreadsheet_format": "XLSX",
                "spreadsheet_sheets": ", ".join(spreadsheet.sheet_names),
            }
            draft = build_spreadsheet_draft(spreadsheet, source=source)
            payload = spreadsheet.payload
        prompt = draft_prompt(text, facts)
        generated = await _generate_grounded_draft(
            templates, draft, prompt, user, execution_id
        )
        if generated is None:
            return None
        template = generated["template"]
        if template.get("reviewStatus") != "PENDING" or template.get("isActive"):
            logger.warning("request.auto_draft.refused reason=NOT_PENDING")
            return None
        return AutoDraft(
            template=template,
            facts=facts,
            reason=generated.get("reason"),
            missing=[],
            question=None,
            payload=payload,
        )
    if document is not None and document.intent:
        if document_source:
            if document.format not in SUPPORTED_DOCUMENT_FORMATS:
                logger.info("request.auto_draft.skipped reason=NEEDS_CLARIFICATION")
                return None
            fmt = str(document.format or "")
            facts = {
                "document_format": fmt,
                "document_title": str(document.title or ""),
            }
            draft = build_document_draft(
                document, source=source, from_attachment=True
            )
            prompt = draft_prompt(text, facts)
            generated = await _generate_grounded_draft(
                templates, draft, prompt, user, execution_id
            )
            if generated is None:
                return None
            template = generated["template"]
            if template.get("reviewStatus") != "PENDING" or template.get("isActive"):
                logger.warning("request.auto_draft.refused reason=NOT_PENDING")
                return None
            return AutoDraft(
                template=template,
                facts=facts,
                reason=generated.get("reason"),
                missing=[],
                question=None,
                payload=None,
                payload_key="_document_payload",
            )
        if not document.complete or document.payload is None:
            logger.info("request.auto_draft.skipped reason=NEEDS_CLARIFICATION")
            return None
        fmt = str(document.format or "")
        facts = {
            "document_format": fmt,
            "document_title": str(document.title or ""),
        }
        draft = build_document_draft(document, source=source)
        prompt = draft_prompt(text, facts)
        generated = await _generate_grounded_draft(
            templates, draft, prompt, user, execution_id
        )
        if generated is None:
            return None
        template = generated["template"]
        if template.get("reviewStatus") != "PENDING" or template.get("isActive"):
            logger.warning("request.auto_draft.refused reason=NOT_PENDING")
            return None
        return AutoDraft(
            template=template,
            facts=facts,
            reason=generated.get("reason"),
            missing=[],
            question=None,
            payload=document.payload,
            payload_key="_document_payload",
        )
    try:
        extraction = await extract_request(text, llm)
    except ExtractionError as exc:
        logger.info("request.auto_draft.skipped reason=%s", exc.code)
        return None
    except LlmUnavailable as exc:
        logger.info("request.auto_draft.skipped reason=%s", exc.reason_code)
        return None

    facts = extraction.fields()
    try:
        # Nobody asked for this draft: no TEMPLATE_REQUESTED, so the sealed
        # provenance reads AI_DRAFTED_NEW, not OPERATOR_REQUESTED_NEW.
        generated = await templates.generate(
            draft_prompt(text, facts),
            user,
            execution_id=execution_id,
            operator_requested=False,
        )
    except WorkflowError as exc:
        logger.info("request.auto_draft.skipped reason=%s", exc.code)
        return None
    if generated.get("needsClarification"):
        logger.info("request.auto_draft.skipped reason=NEEDS_CLARIFICATION")
        return None

    template = generated["template"]
    if template.get("reviewStatus") != "PENDING" or template.get("isActive"):
        # Defence in depth: a request draft never skips human review.
        logger.warning("request.auto_draft.refused reason=NOT_PENDING")
        return None
    return AutoDraft(
        template=template,
        facts=facts,
        reason=generated.get("reason"),
        missing=list(extraction.missingFields),
        question=extraction.clarificationQuestion if extraction.needs_clarification else None,
    )


async def _template_document_support(templates: Any, template_id: str) -> tuple[str, str | None]:
    """Return (kind, format) for the first Document node in a matched template.

    kind is "custom" (CUSTOM_FORMAT), "managed" (a stored template) or "legacy"
    (the old inline builder), with None when the template has no Document node
    at all.  A matched template without a generator must not be allowed to
    complete an explicit document request without producing a file.
    """
    getter = getattr(templates, "get", None)
    if getter is None:
        return "none", None
    try:
        template = await getter(template_id)
    except Exception:
        return "none", None
    if not isinstance(template, Mapping):
        return "none", None
    for step in template.get("steps") or []:
        if isinstance(step, Mapping):
            step_type = step.get("type")
            config = step.get("config") or {}
        else:
            step_type = getattr(step, "type", None)
            config = getattr(step, "config", None) or {}
        if step_type != "document" or not isinstance(config, Mapping):
            continue
        reference = str(config.get("templateId") or "").strip()
        if reference == "CUSTOM_FORMAT":
            fmt = str(config.get("outputFormat") or "").strip().upper() or None
            return "custom", fmt
        if reference:
            return "managed", None
        return "legacy", str(config.get("templateFormat") or "PDF").strip().upper() or "PDF"
    return "none", None


async def _start_template_fill_workflow(
    *,
    filled: dict[str, Any],
    templates: Any,
    instances: Any,
    message: StandardMessage,
    user: CurrentUser,
    run_id: str,
    source: str,
    text: str,
    request_ref: str | None,
    std_message_output_hash: str | None,
    input_override: dict[str, str] | None,
    attachments: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Store a private fill copy when allowed and start the PENDING draft flow.

    An attached template stays in the opaque staging store until the document
    step after Gate 1 reads it. Only a referenced managed-library template is
    copied here, because its bytes are library data, not request attachments.
    """
    fill_format = str(filled["format"])
    source_kind = str(filled.get("source") or "ATTACHED_TEMPLATE")
    file_name = str(filled["fileName"])
    deferred_attachment = bool(filled.get("deferred"))
    storage_path = ""
    if not deferred_attachment:
        try:
            storage_path = await anyio.to_thread.run_sync(
                lambda: store_file(
                    kind="templates",
                    workspace_id=str(user.workspace_id),
                    fmt=fill_format,
                    data=filled["data"],
                )
            )
        except DocumentError as exc:
            return {
                "status": "UNSUPPORTED",
                "executionId": run_id,
                "reason": exc.code,
                "message": exc.message,
                "error": {"code": exc.code, "message": exc.message},
            }

    def _fail(reason: str, message: str) -> dict[str, Any]:
        if storage_path:
            remove_stored_file(storage_path)
        return {
            "status": "UNSUPPORTED",
            "executionId": run_id,
            "reason": reason,
            "message": message,
            "error": {"code": reason, "message": message},
        }

    stem = Path(file_name).stem
    fill_request = DocumentRequest(
        intent=True,
        complete=True,
        format=fill_format,
        title=stem[:80],
    )
    draft = build_document_draft(fill_request, source=source)
    draft["name"] = f"Fill {stem}"[:120]
    mode_text = (
        "referenced" if source_kind != "ATTACHED_TEMPLATE" else "supplied"
    )
    draft["purpose"] = (
        f"Fill the {mode_text} {fill_format} template with the user's confirmed "
        "details and return the completed document."
    )
    try:
        generated = await _generate_grounded_draft(
            templates,
            draft,
            draft_prompt(text, {"document_format": fill_format}),
            user,
            run_id,
        )
    except Exception:
        if storage_path:
            remove_stored_file(storage_path)
        raise
    if generated is None:
        return _fail(
            "TEMPLATE_FILL_FAILED",
            "I could not prepare the template filling workflow. Please try again.",
        )
    template = generated["template"]
    if template.get("reviewStatus") != "PENDING" or template.get("isActive"):
        return _fail(
            "TEMPLATE_FILL_FAILED",
            "The template filling workflow could not be prepared safely.",
        )
    run_input = dict(input_override or case_input(message))
    run_input["_document_format"] = fill_format
    if deferred_attachment:
        run_input["_runtime_template"] = {
            "format": fill_format,
            "originalFilename": file_name,
            "deferred": True,
            "stagingRef": filled["stagingRef"],
            "requestText": filled.get("text") or "",
            "source": source_kind,
            "sourceTemplateId": filled.get("sourceTemplateId"),
            "workflowTemplateId": filled.get("workflowTemplateId"),
        }
    else:
        run_input["_runtime_template"] = {
            "format": fill_format,
            "storagePath": storage_path,
            "originalFilename": file_name,
            "schema": filled["schema"],
            "payload": filled["payload"],
            "usedAi": bool(filled.get("usedAi")),
            "model": filled.get("model"),
            "purpose": filled.get("purpose") or "",
            "fileHash": filled.get("fileHash"),
            "extractedChars": filled.get("extractedChars"),
            "managedRuntimeCopy": True,
            "source": source_kind,
            "sourceTemplateId": filled.get("sourceTemplateId"),
            "workflowTemplateId": filled.get("workflowTemplateId"),
        }
    template_id = str(template["templateId"])
    ai_decision = drafted_decision_of(
        {
            "matched": False,
            "reason": "NO_MATCH",
            "explanation": f"The request fills a {mode_text} template.",
            "confidence": "0.00",
        },
        template,
        generated.get("reason"),
    )
    start_kwargs: dict[str, Any] = {
        "template_id": template_id,
        "case_input": run_input,
        "user": user,
        "run_once": True,
        "source": source,
        "ai_template_id": None,
        "instance_id": run_id,
        "request_ref": request_ref,
        "std_message_output_hash": std_message_output_hash,
        "ai_decision": ai_decision,
    }
    if attachments:
        start_kwargs["attachments"] = attachments
    try:
        detail = await instances.start(**start_kwargs)
    except BaseException:
        if storage_path:
            remove_stored_file(storage_path)
        raise
    return {
        "status": "STARTED",
        "executionId": run_id,
        "templateId": template_id,
        "runOnce": True,
        "drafted": True,
        "fillMode": (
            "REFERENCED_TEMPLATE"
            if source_kind != "ATTACHED_TEMPLATE"
            else "ATTACHED_TEMPLATE"
        ),
        "format": fill_format,
        "sourceTemplateId": filled.get("sourceTemplateId"),
        "instance": detail,
    }


def _template_fill_error(run_id: str, exc: TemplateFillError) -> dict[str, Any]:
    return {
        "status": "UNSUPPORTED",
        "executionId": run_id,
        "reason": exc.code,
        "message": exc.message,
        "error": {"code": exc.code, "message": exc.message},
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
    request_ref: str | None = None,
    std_message_output_hash: str | None = None,
    request_llm: "LlmClient | None" = None,
    attachments: list[dict[str, Any]] | None = None,
    documents: Any | None = None,
) -> dict[str, Any]:
    """Classify the request, then start the matching (or drafted) template.

    Returns ``{"status": "NO_MATCH" | "STARTED", ...}``. The audit decision is
    written before a run exists, so a NO_MATCH leaves no instance behind.

    `request_ref` and `std_message_output_hash` are the ingress request's hashed
    reference and the hash Standardization logged for this message. They are
    forwarded to the run, whose own JOB_RECEIVED carries them, so the sealed
    provenance objective resolves to the originating request. A web-app call
    passes neither; nothing is hashed here to fill them in.

    `request_llm` lets the flow read the request itself (inbound requests):
    a NO_MATCH is drafted, and the draft runs once and waits at Gate 1 like a
    hand-made draft; a MATCH gets the fields its template validates read from
    this request. Without it, a NO_MATCH starts nothing and a MATCH starts with
    the plain case input.
    """
    # Validate the id before any audit write: an AI decision recorded under an
    # id that cannot be an execution id would be an orphan in the chain.
    if execution_id:
        try:
            run_id = str(UUID(str(execution_id)))
        except (TypeError, ValueError):
            raise ValueError("execution_id must be a UUID") from None
    else:
        run_id = str(uuid4())
    source = audit_source(message)
    # Built once: the request text includes attachment metadata so an
    # attachment-only message is not treated as empty. Selection values still
    # carry only the message's own source, subject and body.
    text = request_text(message)
    has_attachments = bool(attachment_lines(message))
    # A document request is read from the subject/body, never from attachment
    # metadata: an attached "invoice.pdf" is a source file, not a request to
    # generate a PDF.
    document_text = "\n".join(
        part
        for part in ((message.subject or ""), (message.body_text or ""))
        if part.strip()
    )
    attachment_items = list(attachments or []) or list(
        getattr(message, "attachments", ()) or []
    )
    source_input_format = input_document_format(attachment_items)
    metadata = getattr(message, "metadata", None)
    metadata = dict(metadata) if isinstance(metadata, Mapping) else {}
    document = parse_document_request(document_text)
    # Universal template filling: a supplied attachment or an existing
    # accessible template reference is validated and understood with the shared
    # document engine and AI client. Missing fields stay in the normal ingress
    # clarification loop; once complete, a private runtime copy travels into a
    # run-once PENDING workflow and is filled only after Gate 1.
    filled: dict[str, Any] | None = None
    if (
        request_llm is not None
        and attachments
        and looks_like_template_fill(document_text, attachments)
    ):
        try:
            metadata = validate_attached_template_metadata(attachments)
        except TemplateFillError as exc:
            return _template_fill_error(run_id, exc)
        if metadata is not None:
            # Keep the request attachment behind Gate 1. The approved workflow's
            # document step loads, analyses and fills it after approval.
            filled = {**metadata, "deferred": True, "text": text}
    elif (
        request_llm is not None
        and not attachments
        and documents is not None
        and looks_like_referenced_template_fill(document_text)
    ):
        reference: dict[str, Any] | None = None
        try:
            reference = await resolve_referenced_template(
                text=text,
                documents=documents,
                templates=templates,
                llm=request_llm,
                user=user,
            )
        except Exception:
            logger.info("request.template_fill.reference_lookup_failed")
            reference = None
        if reference is not None:
            template_id_ref = str(reference.get("templateId") or "")
            try:
                reader = getattr(documents, "read_template_bytes", None)
                if not callable(reader):
                    raise DocumentError(
                        "TEMPLATE_SOURCE_UNAVAILABLE",
                        "The referenced template is not available.",
                        404,
                    )
                _row, data = await reader(template_id_ref, user)
            except DocumentError as exc:
                return {
                    "status": "UNSUPPORTED",
                    "executionId": run_id,
                    "reason": exc.code,
                    "message": exc.message,
                    "error": {"code": exc.code, "message": exc.message},
                }
            except Exception:
                message = "The referenced template is no longer available."
                return {
                    "status": "UNSUPPORTED",
                    "executionId": run_id,
                    "reason": "TEMPLATE_SOURCE_UNAVAILABLE",
                    "message": message,
                    "error": {
                        "code": "TEMPLATE_SOURCE_UNAVAILABLE",
                        "message": message,
                    },
                }
            try:
                filled = await inspect_template_bytes(
                    fmt=str(reference.get("format") or ""),
                    file_name=str(reference.get("fileName") or "template"),
                    data=data,
                    text=text,
                    llm=request_llm,
                    source=str(reference.get("source") or "MANAGED_TEMPLATE"),
                    source_template_id=template_id_ref,
                    workflow_template_id=reference.get("workflowTemplateId"),
                )
            except TemplateFillError as exc:
                return _template_fill_error(run_id, exc)
    if filled:
        if filled.get("missing"):
            question = missing_question(filled["missing"])
            return {
                "status": "CLARIFICATION",
                "executionId": run_id,
                "reason": "TEMPLATE_FILL_CLARIFICATION",
                "question": question,
                "format": filled.get("format"),
            }
        return await _start_template_fill_workflow(
            filled=filled,
            templates=templates,
            instances=instances,
            message=message,
            user=user,
            run_id=run_id,
            source=source,
            text=text,
            request_ref=request_ref,
            std_message_output_hash=std_message_output_hash,
            input_override=input_override,
            attachments=attachments,
        )
    form_output_raw = str(metadata.get("requested_output") or "").strip()[:100]
    if form_output_raw:
        form_status, form_format = parse_format_choice(form_output_raw)
        body_explicit = explicit_document_formats(document_text)
        if form_format:
            if body_explicit and (
                len(body_explicit) > 1 or form_format not in body_explicit
            ):
                question = AMBIGUOUS_FORMAT_MESSAGE
                return {
                    "status": "CLARIFICATION",
                    "executionId": run_id,
                    "reason": "DOCUMENT_FORMAT_AMBIGUOUS",
                    "question": question,
                    "error": {
                        "code": "DOCUMENT_FORMAT_AMBIGUOUS",
                        "message": question,
                    },
                }
            if not body_explicit:
                applied = (
                    f"{document_text}\nGenerate a {form_format} document."
                    if document_text
                    else f"Generate a {form_format} document."
                )
                document = parse_document_request(applied)
        elif form_status == "unsupported":
            return {
                "status": "UNSUPPORTED",
                "executionId": run_id,
                "reason": "UNSUPPORTED_DOCUMENT_FORMAT",
                "error": {
                    "code": "UNSUPPORTED_DOCUMENT_FORMAT",
                    "message": UNSUPPORTED_FORMAT_MESSAGE,
                },
                "message": UNSUPPORTED_FORMAT_MESSAGE,
            }
        elif form_status == "ambiguous":
            question = AMBIGUOUS_FORMAT_MESSAGE
            return {
                "status": "CLARIFICATION",
                "executionId": run_id,
                "reason": "DOCUMENT_FORMAT_AMBIGUOUS",
                "question": question,
                "error": {"code": "DOCUMENT_FORMAT_AMBIGUOUS", "message": question},
            }
        elif form_status == "invalid" and not body_explicit:
            return {
                "status": "CLARIFICATION",
                "executionId": run_id,
                "reason": "DOCUMENT_FORMAT_REQUIRED",
                "question": SUPPORTED_FORMATS_QUESTION,
                "error": {
                    "code": "DOCUMENT_FORMAT_REQUIRED",
                    "message": SUPPORTED_FORMATS_QUESTION,
                },
            }
    spreadsheet = parse_spreadsheet_request(document_text)
    source_files = spreadsheet_source_attachment_names(
        getattr(message, "attachments", ())
    )
    document_source_files = document_source_attachment_names(attachment_items)
    use_spreadsheet_attachment = (
        bool(source_files)
        and spreadsheet.intent
        and not spreadsheet.complete
        and (not document.intent or document.format == "XLSX")
    )
    allow_attachment_flow = bool(
        use_spreadsheet_attachment
        and document.intent
        and document.format == "XLSX"
        and not document.complete
    )
    source_document_request = bool(
        document_source_files
        and document.intent
        and document.format in SUPPORTED_DOCUMENT_FORMATS
        and refers_to_source_document(document_text)
        and not allow_attachment_flow
    )
    if (
        not document_text.strip()
        and document_source_files
        and not spreadsheet.intent
        and not document.intent
    ):
        question = (
            "What would you like me to do with the attached file? "
            "Tell me the instruction and the output format."
        )
        return {
            "status": "CLARIFICATION",
            "executionId": run_id,
            "reason": "CLARIFICATION_REQUIRED",
            "question": question,
        }
    if (
        not document.intent
        and document_source_files
        and refers_to_source_document(document_text)
    ):
        return {
            "status": "CLARIFICATION",
            "executionId": run_id,
            "reason": "DOCUMENT_FORMAT_REQUIRED",
            "question": SUPPORTED_FORMATS_QUESTION,
            "error": {
                "code": "DOCUMENT_FORMAT_REQUIRED",
                "message": SUPPORTED_FORMATS_QUESTION,
            },
        }
    # Explicit format detection runs before LLM template selection. A bare or
    # missing-content request must ask for content, not be hijacked by a matched
    # workflow that has no document generator.
    if document.intent:
        if document.error_code == "UNSUPPORTED_DOCUMENT_FORMAT":
            message = document.question or UNSUPPORTED_FORMAT_MESSAGE
            return {
                "status": "UNSUPPORTED",
                "executionId": run_id,
                "reason": document.error_code,
                "error": {"code": document.error_code, "message": message},
                "message": message,
            }
        if (
            (not document.complete or document.payload is None)
            and not allow_attachment_flow
            and not source_document_request
        ):
            question = document.question
            if (
                document.format == "XLSX"
                and spreadsheet.intent
                and spreadsheet.question
            ):
                question = spreadsheet.question
            return {
                "status": "CLARIFICATION",
                "executionId": run_id,
                "reason": "CLARIFICATION_REQUIRED",
                "question": question,
                "format": document.format,
                "error": (
                    {"code": document.error_code, "message": question}
                    if document.error_code
                    else None
                ),
            }
    if (
        spreadsheet.intent
        and not spreadsheet.complete
        and not use_spreadsheet_attachment
        and not document.intent
    ):
        return {
            "status": "CLARIFICATION",
            "executionId": run_id,
            "reason": "CLARIFICATION_REQUIRED",
            "question": spreadsheet.question,
            "format": "XLSX",
        }
    defer_selection_audit = False
    if source_document_request:
        # The request reads an attached source file. A template selected by
        # text may not read that file or place intake before generation, so the
        # source-aware draft owns this route.
        decision = {
            "matched": False,
            "reason": "NO_SOURCE_DOCUMENT_TEMPLATE",
            "explanation": "The request uses an attached source document.",
            "confidence": "0.00",
            "candidatesChecked": 0,
        }
    else:
        defer_selection_audit = bool(document.intent and document.format)
        select_kwargs: dict[str, Any] = {
            "execution_id": run_id,
            "selection_values": message_values(message),
        }
        # A format conflict or a missing Document step can refuse a matched
        # template. Defer its success audit event until the caller accepts the
        # match; otherwise the request carries AI_TEMPLATE_SELECTED and cannot
        # be rejected or closed.
        if defer_selection_audit:
            select_kwargs["defer_selected_audit"] = True
        decision = await templates.select(text, user, **select_kwargs)
    run_input: dict[str, Any] = dict(input_override or case_input(message))
    if source_input_format and "_input_document_format" not in run_input:
        run_input["_input_document_format"] = source_input_format
    ai_decision: dict[str, Any] | None = None
    drafted = False
    matched = bool(decision.get("matched"))
    matched_kind = "none"
    matched_format: str | None = None
    if matched:
        matched_template_id = str(decision["templateId"])
        if document.intent:
            matched_kind, matched_format = await _template_document_support(
                templates, matched_template_id
            )
            if matched_kind == "none":
                # A template with no Document step cannot satisfy an explicit
                # document request. Fall back to the grounded document draft
                # instead of completing an LLM-only workflow without a file.
                decision = {
                    **decision,
                    "matched": False,
                    "templateId": None,
                    "reason": "NO_DOCUMENT_STEP",
                    "explanation": (
                        "The matched template does not contain a document step."
                    ),
                }
                matched = False
                if defer_selection_audit:
                    await templates.record_no_match(decision, execution_id=run_id)
            elif (
                document.format
                and matched_format
                and matched_format != document.format
            ):
                message = (
                    f"The selected template produces {matched_format}, but the request "
                    f"asked for {document.format}. Choose a {document.format} template "
                    "or custom format."
                )
                return {
                    "status": "UNSUPPORTED",
                    "executionId": run_id,
                    "reason": "DOCUMENT_FORMAT_CONFLICT",
                    "error": {"code": "DOCUMENT_FORMAT_CONFLICT", "message": message},
                    "message": message,
                }
    if matched and defer_selection_audit:
        await templates.record_selected(decision, execution_id=run_id)
    if not matched:
        if draft_template_id is None and (
            request_llm is not None or spreadsheet.intent or document.intent
        ):
            made = await auto_draft(
                templates=templates,
                llm=request_llm,
                text=text,
                user=user,
                execution_id=run_id,
                has_attachments=has_attachments,
                source=source,
                spreadsheet=spreadsheet,
                spreadsheet_attachment=use_spreadsheet_attachment,
                document=document,
                document_source=source_document_request,
            )
            if made is not None:
                draft_template_id = str(made.template["templateId"])
                # Each grounded fact is also a run input field, as for a
                # hand-made draft, so a drafted validation step can execute.
                # The message's own subject, body and source always win over a
                # fact the model named the same way.
                run_input = {**made.facts, **run_input}
                if made.payload is not None:
                    run_input[made.payload_key] = made.payload
                _apply_resolved_format(run_input, document)
                if (
                    document.intent
                    and document.complete
                    and document.format == "XLSX"
                    and document.payload is not None
                    and not source_document_request
                ):
                    run_input["_document_payload"] = document.payload
                ai_decision = drafted_decision_of(
                    decision,
                    made.template,
                    made.reason,
                    missing=made.missing,
                    question=made.question,
                )
                drafted = True
        if draft_template_id is None:
            return {
                "status": "NO_MATCH",
                "executionId": run_id,
                "reason": decision.get("reason"),
                "explanation": decision.get("explanation"),
                "candidatesChecked": decision.get("candidatesChecked"),
            }
        template_id = draft_template_id
        run_once = True
    else:
        template_id = str(decision["templateId"])
        run_once = False
        ai_decision = ai_decision_of(decision)
        _apply_resolved_format(run_input, document, matched_format)
        if document.intent and document.format:
            if (
                document.complete
                and document.payload is not None
                and matched_kind == "custom"
                and (not matched_format or matched_format == document.format)
                and not source_document_request
            ):
                run_input["_document_payload"] = document.payload
        if spreadsheet.intent and spreadsheet.complete and spreadsheet.payload is not None:
            run_input["_xlsx_payload"] = spreadsheet.payload
        if request_llm is not None and input_override is None:
            facts = await template_facts(
                templates=templates,
                llm=request_llm,
                template_id=template_id,
                text=text,
                has_attachments=has_attachments,
            )
            # The message's own subject, body and source always win over a
            # fact the model named the same way.
            run_input = {**facts, **run_input}

    start_kwargs: dict[str, Any] = {
        "template_id": template_id,
        "case_input": run_input,
        "user": user,
        "run_once": run_once,
        "source": source,
        "ai_template_id": decision.get("templateId") if decision.get("matched") else None,
        "instance_id": run_id,
        "request_ref": request_ref,
        "std_message_output_hash": std_message_output_hash,
        "ai_decision": ai_decision,
    }
    if attachments:
        start_kwargs["attachments"] = attachments
    detail = await instances.start(**start_kwargs)
    response: dict[str, Any] = {
        "status": "STARTED",
        "executionId": run_id,
        "templateId": template_id,
        "runOnce": run_once,
        "drafted": drafted,
        "instance": detail,
    }
    if document.intent and document.format:
        response["format"] = document.format
    return response


_REASON_CODE = re.compile(r"[^A-Z0-9_]")


def _reason_code(value: str | None) -> str:
    """A short machine code for the audit details, never the operator's text."""
    code = _REASON_CODE.sub("_", str(value or "").upper())[:60].strip("_")
    if not code or not code[0].isalpha():
        return "NO_TEMPLATE"
    return code


# The actions a request may already carry and still be rejected: it was received
# (and perhaps classified) but no run ever started. A request that carries
# anything else owns an execution, and closing it here would put a second
# terminal event in its lineage, which Audit refuses to seal.
PRE_EXECUTION_ACTIONS = frozenset(
    {
        "JOB_RECEIVED",
        "MESSAGE_STANDARDIZED",
        "STANDARDIZATION_FAILED",
        "DATA_STANDARDIZED",
        "AI_TEMPLATE_NO_MATCH",
    }
)

# The key Audit takes around every audit write in a workspace
# (src/audit/repository.py::PostgresAuditRepository.append). Holding the same
# key makes "was this request rejected already?" and the refusal one step, on
# PostgreSQL rather than in a Python flag, so no migration is needed.
WORKSPACE_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0))"


class ExecutionLedger(Protocol):
    """The read-only Audit surface a durable rejection needs.

    Both methods belong to `AuditRepository` (src/audit/repository.py), which
    AuditService exposes as `repository`. Workflow only reads through them;
    Audit stays the owner of every write and of the connection pool.
    """

    async def list_execution_events(
        self, workspace_id: UUID, execution_id: str
    ) -> Sequence[Any]: ...

    async def get_provenance(self, workspace_id: UUID, execution_id: str) -> Any | None: ...


def _action(event: Any) -> str:
    return str(getattr(event, "action", "") or "")


def _details(event: Any) -> dict[str, Any]:
    details = getattr(event, "details", None)
    return dict(details) if isinstance(details, Mapping) else {}


async def _settled(
    ledger: ExecutionLedger, workspace_id: UUID, run_id: str
) -> dict[str, Any] | None:
    """Read this request's lineage; None means "the refusal is not recorded yet".

    404 for an id this workspace never received (no events at all), 409 for a
    request that is closed for another reason, already marked unsupported, or
    already owns a run. A repeated rejection answers exactly what the first one
    answered, without writing an event or sealing anything.
    """
    events = list(await ledger.list_execution_events(workspace_id, run_id))
    if not events:
        raise not_found(
            f"Request {run_id} was not received by this workspace.",
            {"executionId": run_id},
        )
    actions = [_action(event) for event in events]
    if "EXECUTION_CLOSED" in actions:
        closed = next(
            event for event in reversed(events) if _action(event) == "EXECUTION_CLOSED"
        )
        final_status = str(_details(closed).get("final_status") or "")
        if final_status != "UNSUPPORTED":
            # Never reinterpret a decision that went another way.
            raise conflict(
                f"This request is already closed as {final_status or 'UNKNOWN'}.",
                {"executionId": run_id, "finalStatus": final_status},
            )
        rejected = next(
            (event for event in events if _action(event) == "REQUEST_UNSUPPORTED"), None
        )
        provenance = await ledger.get_provenance(workspace_id, run_id)
        return {
            "status": "UNSUPPORTED",
            "executionId": run_id,
            "reason": str(_details(rejected).get("reason_code") or "NO_TEMPLATE"),
            "sealed": provenance is not None,
        }
    if "REQUEST_UNSUPPORTED" in actions:
        # The close never survived: a second marker would fork the lineage.
        raise conflict(
            "This request is already marked unsupported but was not closed.",
            {"executionId": run_id},
        )
    unexpected = [action for action in actions if action not in PRE_EXECUTION_ACTIONS]
    if unexpected:
        raise conflict(
            "This request already started a run; rejecting it would close it twice.",
            {"executionId": run_id, "actions": unexpected[:5]},
        )
    return None


async def _record_rejection(
    *,
    auditor: AuditLogger,
    user: CurrentUser,
    workspace_id: str,
    run_id: str,
    code: str,
    source: str,
    session: Any = None,
) -> None:
    """Write the one terminal pair (REQUEST_UNSUPPORTED, EXECUTION_CLOSED).

    With a `session` both rows join the caller's transaction, so they are
    committed together or not at all.
    """
    await auditor.log_event(
        workspace_id=workspace_id,
        actor=user.user_id,
        role=user.audit_role,
        action=AuditAction.REQUEST_UNSUPPORTED.value,
        target=f"execution:{run_id}",
        source=source,
        outcome="SUCCESS",
        details={"reason_code": code},
        execution_id=run_id,
        session=session,
    )
    await auditor.log_event(
        workspace_id=workspace_id,
        actor=user.user_id,
        role=user.audit_role,
        action=AuditAction.EXECUTION_CLOSED.value,
        target=f"execution:{run_id}",
        source=source,
        outcome="SUCCESS",
        details={"final_status": "UNSUPPORTED"},
        execution_id=run_id,
        session=session,
    )


async def _seal_rejection(
    sealer: ProvenanceSealer | None, workspace_id: str, run_id: str
) -> bool:
    """Seal the closed request once; a sealing failure is reported, not raised."""
    sealed = False
    if sealer is not None:
        try:
            await sealer.seal_provenance(workspace_id, run_id)
            sealed = True
        except Exception:
            logger.warning("provenance seal failed execution=%s", run_id)
    return sealed


async def reject_request(
    *,
    user: CurrentUser,
    execution_id: str,
    audit: AuditLogger | None = None,
    sealer: ProvenanceSealer | None = None,
    source: str = "WEB_APP",
    reason_code: str = "NO_TEMPLATE",
    ledger: ExecutionLedger | None = None,
    db: Database | None = None,
) -> dict[str, Any]:
    """Close a request that classification could not route (audit scenario B).

    The request keeps the `execution_id` it was received under, so its lineage
    is `... AI_TEMPLATE_NO_MATCH -> REQUEST_UNSUPPORTED -> EXECUTION_CLOSED
    (UNSUPPORTED)` and no workflow instance is created.

    `ledger` is the request's own audit lineage (Audit's read-only surface) and
    `db` the shared PostgreSQL pool. Together they make the decision exactly
    once: an id this workspace never received is 404, a request closed for
    another reason is 409, and a repeated rejection returns the first answer
    without a second pair of terminal events. With `db` the check and the pair
    share one transaction under Audit's own per-workspace lock, so two
    concurrent rejections cannot both record them. A repeated rejection only
    seals when the first call's seal left no record (sealing is idempotent), so
    the answer does not depend on which of two concurrent callers sealed it.

    Without a ledger (in-memory doubles) there is no lineage to read, so the
    unguarded path is used; the HTTP route always passes the ledger.
    """
    try:
        run_id = str(UUID(str(execution_id)))
    except (TypeError, ValueError):
        raise ValueError("execution_id must be a UUID") from None

    auditor = audit or NullAuditLogger()
    workspace_id = str(get_workflow_settings().workspace_id)
    code = _reason_code(reason_code)

    if ledger is None:
        await _record_rejection(
            auditor=auditor,
            user=user,
            workspace_id=workspace_id,
            run_id=run_id,
            code=code,
            source=source,
        )
        return {
            "status": "UNSUPPORTED",
            "executionId": run_id,
            "reason": code,
            "sealed": await _seal_rejection(sealer, workspace_id, run_id),
        }

    # A closed request never reopens, so this unlocked read may settle the call
    # (a repeat) without taking the lock at all.
    settled = await _settled(ledger, UUID(workspace_id), run_id)
    if settled is None:
        if db is None:
            await _record_rejection(
                auditor=auditor,
                user=user,
                workspace_id=workspace_id,
                run_id=run_id,
                code=code,
                source=source,
            )
        else:
            async with db.transaction() as tx:
                # The same key Audit's append takes: no other audit write in
                # this workspace can commit between our check and our pair.
                await tx.execute(WORKSPACE_LOCK, (workspace_id,))
                settled = await _settled(ledger, UUID(workspace_id), run_id)
                if settled is None:
                    await _record_rejection(
                        auditor=auditor,
                        user=user,
                        workspace_id=workspace_id,
                        run_id=run_id,
                        code=code,
                        source=source,
                        session=tx,
                    )

    if settled is not None:
        # A repeat writes no event. It only completes a provenance record the
        # first call could not write (sealing is idempotent), and it does so
        # after the lock is released: sealing takes Audit's own transaction.
        if not settled["sealed"]:
            settled["sealed"] = await _seal_rejection(sealer, workspace_id, run_id)
        return settled

    return {
        "status": "UNSUPPORTED",
        "executionId": run_id,
        "reason": code,
        "sealed": await _seal_rejection(sealer, workspace_id, run_id),
    }


__all__ = [
    "start_request",
    "reject_request",
    "audit_source",
    "request_text",
    "case_input",
    "ExecutionLedger",
    "PRE_EXECUTION_ACTIONS",
]
