"""
CASE — Data Standardization & Normalization Layer
Service (Step 4)

Location: src/standardization/service.py

The only two functions other modules should call. They dispatch to the right
adapter (Step 3), then emit exactly one audit event (see §8 of the spec) on
success or failure. Both are async because the audit port is async (§7.1).

No AI in this module. Everything here is deterministic Python.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Literal, Optional, Sequence, Union

from pydantic import ValidationError

from .adapters import gmail, json_file, rest_api, telegram, web_form
from .adapters.base import FieldMapping, ResourceInfo, StandardizationError, build_record_set
from src.audit.port import AuditLogger, NullAuditLogger
from .schemas import SCHEMA_VERSION, ResourceType, StandardMessage, StandardRecord, StandardRecordSet
from .utils import sha256_hex

if TYPE_CHECKING:  # avoids importing the security package at module load
    from ..security.whitelist import IngressGate

# Adapter label recorded in audit details (§8). EMAIL_SERVICE reuses the Gmail
# parser, so it shares the Gmail adapter's label.
_ADAPTER_NAME = {
    "GMAIL": "gmail_adapter v1",
    "TELEGRAM": "telegram_adapter v1",
    "WEB_FORM": "web_form_adapter v1",
    "REST_API": "rest_api_adapter v1",
    "JSON_FILE": "json_file_adapter v1",
    "EMAIL_SERVICE": "gmail_adapter v1",
}

_ACTOR = "system"
_ROLE = "SYSTEM"

# Sources the Audit module accepts from this module. Anything else (an
# unsupported channel or resource type) is recorded as SYSTEM, with the
# name in details["channel"].
_AUDIT_SOURCES = frozenset({"GMAIL", "TELEGRAM", "WEB_FORM", *(rt.value for rt in ResourceType)})

_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_MAX_ERROR_FIELDS = 20


def message_content_hash(msg: StandardMessage) -> str:
    """Hash of a StandardMessage's content, for audit provenance.

    Excludes message_id (a fresh random UUID per call) and standardized_at
    (wall-clock). Without this, standardizing the same raw payload twice
    would never produce the same output_hash, which would make output_hash
    useless for proving the AI saw identical data (§8's lineage-linking use).
    """
    return sha256_hex(msg.model_dump(mode="json", exclude={"message_id", "standardized_at"}))


def _record_set_content_hash(rs: StandardRecordSet) -> str:
    """Same reasoning as message_content_hash, for StandardRecordSet's
    record_set_id and fetched_at."""
    return sha256_hex(rs.model_dump(mode="json", exclude={"record_set_id", "fetched_at"}))


def _message_target(execution_id: Optional[str], workspace_id: str) -> str:
    # Never the source message id: a Gmail Message-ID looks like an email address (rule 5).
    return f"execution:{execution_id}" if execution_id else f"workspace:{workspace_id}"


def _resource_target(execution_id: Optional[str], resource: ResourceInfo) -> str:
    return f"execution:{execution_id}" if execution_id else f"resource:{resource.resource_id}"


def _error_fields(cause: Optional[BaseException]) -> list[str]:
    """Names of the fields that failed validation, never their values.

    Error messages are not recorded: they can echo input (e.g. an invalid
    email address). Only a pydantic ValidationError has field names; any
    other cause gives an empty list and the error `code` says what kind of
    failure it was. Name parts that are not identifier-like (list indexes,
    dict keys taken from the payload) are dropped.
    """
    if not isinstance(cause, ValidationError):
        return []
    fields: list[str] = []
    for err in cause.errors():
        name = ".".join(part for part in err["loc"] if isinstance(part, str) and _FIELD_NAME.fullmatch(part))
        if name and name not in fields:
            fields.append(name)
    return fields[:_MAX_ERROR_FIELDS]


async def _audit_failure(audit: AuditLogger, *, workspace_id: str, execution_id: Optional[str],
                         target: str, stage: Literal["message", "resource"], exc: StandardizationError,
                         cause: Optional[BaseException], request_ref: Optional[str] = None) -> None:
    source = exc.source if exc.source in _AUDIT_SOURCES else "SYSTEM"
    details: dict[str, Any] = {"stage": stage, "source": source, "code": exc.code, "error_fields": _error_fields(cause)}
    if source != exc.source and exc.source:
        details["channel"] = exc.source[:64]
    if request_ref:
        details["request_ref"] = request_ref
    await audit.log_event(
        workspace_id=workspace_id, actor=_ACTOR, role=_ROLE,
        action="STANDARDIZATION_FAILED",
        target=target, source=source, outcome="FAILURE",
        details=details,
        execution_id=execution_id or None,
    )


async def standardize_message(
    channel: Literal["GMAIL", "TELEGRAM", "WEB_FORM"],
    raw: dict,
    *,
    workspace_id: str,
    execution_id: Optional[str] = None,
    verified: bool = False,
    user_email: Optional[str] = None,
    user_name: Optional[str] = None,
    metadata: Optional[dict] = None,
    audit: Optional[AuditLogger] = None,
    ingress: Optional["IngressGate"] = None,
    operator_id: Optional[str] = None,
    sender_identifier: Optional[str] = None,
    sender_identifiers: Optional[Sequence[str]] = None,
    request_ref: Optional[str] = None,
) -> StandardMessage:
    """Convert a raw inbound payload into a StandardMessage.

    `verified` is the ingress whitelist/DKIM/SPF result for GMAIL/TELEGRAM.
    `user_email`/`user_name` come from the validated JWT for WEB_FORM.

    When `ingress` is supplied for GMAIL/TELEGRAM, the layered whitelist runs
    first: a blocked sender raises IngressBlocked (after its audit event) and no
    StandardMessage — and therefore no workflow run — is ever produced. An
    allowed sender is marked verified. `operator_id` and `sender_identifier` are
    required in that mode.

    `sender_identifiers` is optional and carries every identity of the sender,
    most stable first (Telegram: numeric id, then username). The whitelist may
    match any of them; `sender_identifier` stays the primary, and the message
    identity the adapter records never changes.
    """
    log = audit or NullAuditLogger()

    if ingress is not None and channel in ("GMAIL", "TELEGRAM"):
        identities = tuple(sender_identifiers or ())
        if not operator_id or (not identities and not sender_identifier):
            raise ValueError(
                "operator_id and sender_identifier are required when ingress is provided"
            )
        await ingress.authorize(
            workspace_id=workspace_id,
            operator_id=operator_id,
            channel=channel,
            sender_identifier=sender_identifier or "",
            sender_identifiers=identities,
            execution_id=execution_id,
            request_ref=request_ref,
        )
        # authorize() raises IngressBlocked on a reject; reaching here is an allow.
        verified = True

    try:
        if channel == "GMAIL":
            msg = gmail.to_message(raw, workspace_id=workspace_id, verified=verified, metadata=metadata)
        elif channel == "TELEGRAM":
            msg = telegram.to_message(raw, workspace_id=workspace_id, verified=verified, metadata=metadata)
        elif channel == "WEB_FORM":
            if not user_email:
                raise StandardizationError(
                    "user_email is required to standardize a WEB_FORM message",
                    code="VALIDATION_ERROR", source="WEB_FORM",
                )
            msg = web_form.to_message(raw, workspace_id=workspace_id, user_email=user_email, user_name=user_name)
        else:
            raise StandardizationError(f"unsupported channel: {channel}", code="UNSUPPORTED_INPUT", source=str(channel))
    except StandardizationError as exc:
        await _audit_failure(log, workspace_id=workspace_id, execution_id=execution_id,
                             target=_message_target(execution_id, workspace_id), stage="message", exc=exc,
                             cause=exc.__cause__, request_ref=request_ref)
        raise
    except ValidationError as exc:
        wrapped = StandardizationError(f"{channel} message failed validation: {exc.errors()[0]['msg']}", source=channel)
        await _audit_failure(log, workspace_id=workspace_id, execution_id=execution_id,
                             target=_message_target(execution_id, workspace_id), stage="message", exc=wrapped,
                             cause=exc, request_ref=request_ref)
        raise wrapped from exc

    details = {
        "adapter": _ADAPTER_NAME[channel],
        "schema": f"StandardMessage {SCHEMA_VERSION}",
        "input_hash": msg.raw_hash,
        "output_hash": message_content_hash(msg),
        "body_truncated": msg.body_truncated,
        "attachment_count": len(msg.attachments),
    }
    if request_ref:
        details["request_ref"] = request_ref
    await log.log_event(
        workspace_id=workspace_id, actor=_ACTOR, role=_ROLE,
        action="MESSAGE_STANDARDIZED",
        target=_message_target(execution_id, workspace_id), source=channel, outcome="SUCCESS",
        details=details,
        execution_id=execution_id or None,
    )
    return msg


def _standardize_email_service(raw: Any, *, resource: ResourceInfo, workspace_id: str,
                               execution_id: str) -> StandardRecordSet:
    """EMAIL_SERVICE: raw is a list of Gmail API messages. A message that
    fails to parse is skipped with a warning rather than failing the whole set."""
    if resource.resource_type is not ResourceType.EMAIL_SERVICE:
        raise StandardizationError(
            f"email_service standardization got a {resource.resource_type.value} resource", source="EMAIL_SERVICE",
        )
    if not isinstance(raw, list):
        raise StandardizationError("EMAIL_SERVICE data must be a list of Gmail messages", source="EMAIL_SERVICE")

    warnings: list[str] = []
    records: list[StandardRecord] = []
    for i, gmail_msg in enumerate(raw):
        try:
            records.append(gmail.to_record(gmail_msg))
        except (StandardizationError, ValidationError) as exc:
            reason = exc.errors()[0]["msg"] if isinstance(exc, ValidationError) else str(exc)
            warnings.append(f"message {i + 1} skipped ({reason})")

    return build_record_set(
        records=records, field_types=gmail.EMAIL_FIELD_TYPES, resource=resource,
        workspace_id=workspace_id, execution_id=execution_id, raw=raw, warnings=warnings,
    )


async def standardize_resource(
    resource: ResourceInfo,
    raw: Any,
    *,
    workspace_id: str,
    execution_id: str,
    mapping: Optional[Union[dict, FieldMapping]] = None,
    audit: Optional[AuditLogger] = None,
) -> StandardRecordSet:
    """Convert data fetched from a resource into a StandardRecordSet.

    Reserved for future resources; not used in the MVP.

    `raw` is: REST_API -> parsed JSON, JSON_FILE -> bytes/str/JSON,
    EMAIL_SERVICE -> list of Gmail API messages.
    `mapping` is required for REST_API, optional for JSON_FILE, unused for EMAIL_SERVICE.
    """
    log = audit or NullAuditLogger()
    source = resource.resource_type.value

    try:
        if resource.resource_type is ResourceType.REST_API:
            if mapping is None:
                raise StandardizationError(
                    f"a field mapping is required to standardize REST_API resource '{resource.resource_name}'",
                    code="MAPPING_INVALID", source="REST_API",
                )
            record_set = rest_api.to_record_set(
                raw, resource=resource, mapping=mapping, workspace_id=workspace_id, execution_id=execution_id,
            )
        elif resource.resource_type is ResourceType.JSON_FILE:
            record_set = json_file.to_record_set(
                raw, resource=resource, workspace_id=workspace_id, execution_id=execution_id, mapping=mapping,
            )
        elif resource.resource_type is ResourceType.EMAIL_SERVICE:
            record_set = _standardize_email_service(
                raw, resource=resource, workspace_id=workspace_id, execution_id=execution_id,
            )
        else:
            raise StandardizationError(f"unsupported resource type: {resource.resource_type}",
                                       code="UNSUPPORTED_INPUT", source=source)
    except StandardizationError as exc:
        await _audit_failure(log, workspace_id=workspace_id, execution_id=execution_id,
                             target=_resource_target(execution_id, resource), stage="resource", exc=exc,
                             cause=exc.__cause__)
        raise
    except ValidationError as exc:
        wrapped = StandardizationError(f"{source} data failed validation: {exc.errors()[0]['msg']}", source=source)
        await _audit_failure(log, workspace_id=workspace_id, execution_id=execution_id,
                             target=_resource_target(execution_id, resource), stage="resource", exc=wrapped,
                             cause=exc)
        raise wrapped from exc

    await log.log_event(
        workspace_id=workspace_id, actor=_ACTOR, role=_ROLE,
        action="DATA_STANDARDIZED",
        target=_resource_target(execution_id, resource), source=source, outcome="SUCCESS",
        details={
            "adapter": _ADAPTER_NAME[source],
            "schema": f"StandardRecordSet {SCHEMA_VERSION}",
            "resource_id": resource.resource_id,
            "resource_type": source,
            "record_count": record_set.record_count,
            "truncated": record_set.truncated,
            "warning_count": len(record_set.warnings),
            "input_hash": record_set.raw_hash,
            "output_hash": _record_set_content_hash(record_set),
        },
        execution_id=execution_id or None,
    )
    return record_set


__all__ = ["standardize_message", "standardize_resource", "message_content_hash"]
