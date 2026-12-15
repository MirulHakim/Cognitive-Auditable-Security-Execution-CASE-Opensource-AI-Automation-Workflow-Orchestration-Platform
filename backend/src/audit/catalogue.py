"""
CASE — Audit & Transparency Layer
Event catalogue (AUDIT_MODULE_PLAN.md §7)

Location: src/audit/catalogue.py

- AuditAction        : every action other modules may log; anything else is rejected
- EVENT_TYPES        : action -> event_type
- REQUIRED_DETAILS   : action -> Pydantic model of the details keys it must carry
- forbidden keys     : names that must never appear in details (rule 5)
- FINAL_STATUSES     : values of EXECUTION_CLOSED.final_status
- REQUIRED_PRIOR_GATE: gate-order rules checked by verify_lineage (Phase 4)

New actions can be added here without changing the hashing algorithm.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from typing import Annotated, Any, Literal, Optional, Union, get_args

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

from .schemas import HASH_PATTERN, AuditEventTypeEnum, FinalStatus

#list of all actions that can be logged in the audit trail. 
#each action is associated with an event type and may have required details that must be provided when logging the action. 
#contoh nak guna nanti: AuditAction.JOB_RECEIVED, AuditAction.MESSAGE_STANDARDIZED, AuditAction.AI_TEMPLATE_SELECTED, AuditAction.GATE1_APPROVED, AuditAction.EXECUTION_STARTED, AuditAction.DOCUMENT_GENERATED, AuditAction.INTEGRATION_CONNECTED, AuditAction.ACCESS_FORBIDDEN, AuditAction.AUDIT_INTEGRITY_VERIFIED
class AuditAction(str, Enum):
    # Ingress - amirul
    JOB_RECEIVED = "JOB_RECEIVED"
    INGRESS_REJECTED_NOT_WHITELISTED = "INGRESS_REJECTED_NOT_WHITELISTED"
    INGRESS_REJECTED_DKIM_FAIL = "INGRESS_REJECTED_DKIM_FAIL"
    # Ingress workflow-trigger routing (dispatcher.py) - amirul
    WORKFLOW_TRIGGER_SCOPE_SKIPPED = "WORKFLOW_TRIGGER_SCOPE_SKIPPED"  # sender passed the gate, not this template's scope
    WORKFLOW_TRIGGER_NO_MATCH = "WORKFLOW_TRIGGER_NO_MATCH"            # whitelisted message, no template triggered
    # Ingress listener (worker.py) - amirul
    INGRESS_POLL_FAILED = "INGRESS_POLL_FAILED"  # a poll or credential read failed; no message was read
    # Standardization - ain
    MESSAGE_STANDARDIZED = "MESSAGE_STANDARDIZED"
    STANDARDIZATION_FAILED = "STANDARDIZATION_FAILED"
    DATA_STANDARDIZED = "DATA_STANDARDIZED"  # reserved for future resources; not emitted in the MVP
    # AI - samantha
    AI_TEMPLATE_SELECTED = "AI_TEMPLATE_SELECTED"
    AI_TEMPLATE_NO_MATCH = "AI_TEMPLATE_NO_MATCH"
    AI_TEMPLATE_DRAFTED = "AI_TEMPLATE_DRAFTED"
    AI_CONTENT_GENERATED = "AI_CONTENT_GENERATED"
    # Template - samantha
    TEMPLATE_MANUALLY_SELECTED = "TEMPLATE_MANUALLY_SELECTED"
    TEMPLATE_REQUESTED = "TEMPLATE_REQUESTED"
    TEMPLATE_CREATED = "TEMPLATE_CREATED"
    TEMPLATE_DEACTIVATED = "TEMPLATE_DEACTIVATED"
    TEMPLATE_DELETED = "TEMPLATE_DELETED"  # permanent delete of one workflow lineage
    # Template review and edits (unification plan D1, D6) - samantha
    TEMPLATE_APPROVED = "TEMPLATE_APPROVED"
    TEMPLATE_REJECTED = "TEMPLATE_REJECTED"
    TEMPLATE_UPDATED = "TEMPLATE_UPDATED"        # draft edited in place (never an approved template)
    TEMPLATE_ACTIVATED = "TEMPLATE_ACTIVATED"    # re-activation only; approval already activates
    EXECUTION_TEMPLATE_MODIFIED = "EXECUTION_TEMPLATE_MODIFIED"
    REQUEST_UNSUPPORTED = "REQUEST_UNSUPPORTED"
    TEMPLATE_INSTANTIATED = "TEMPLATE_INSTANTIATED"
    EXECUTION_TEMPLATE_MODIFY_REJECTED = "EXECUTION_TEMPLATE_MODIFY_REJECTED"
    # Gates - samantha
    GATE1_SUBMITTED = "GATE1_SUBMITTED"
    GATE1_APPROVED = "GATE1_APPROVED"
    GATE1_REJECTED = "GATE1_REJECTED"
    GATE2_APPROVED = "GATE2_APPROVED"
    GATE2_REJECTED = "GATE2_REJECTED"
    # Execution - amirul
    EXECUTION_STARTED = "EXECUTION_STARTED"
    EXECUTION_FAILED = "EXECUTION_FAILED"
    EXECUTION_CANCELLED = "EXECUTION_CANCELLED"  # a person stopped it (D5); then EXECUTION_CLOSED with CANCELLED
    EXECUTION_CLOSED = "EXECUTION_CLOSED"
    ATTACHMENT_EXTRACTED = "ATTACHMENT_EXTRACTED"
    ATTACHMENT_UPLOADED = "ATTACHMENT_UPLOADED"  # file stored for a terminal Gmail/Telegram node
    # Output - samantha
    DOCUMENT_GENERATED = "DOCUMENT_GENERATED"
    JOB_DELIVERED = "JOB_DELIVERED"
    # Document library (document_routes.py) - amirul
    DOCUMENT_TEMPLATE_UPLOADED = "DOCUMENT_TEMPLATE_UPLOADED"
    DOCUMENT_TEMPLATE_DELETED = "DOCUMENT_TEMPLATE_DELETED"
    DOCUMENT_DOWNLOADED = "DOCUMENT_DOWNLOADED"
    DOCUMENT_DELETED = "DOCUMENT_DELETED"  # generated document removed from the library
    DOCUMENT_PREVIEWED = "DOCUMENT_PREVIEWED"  # generated document read on screen
    DOCUMENT_GENERATION_FAILED = "DOCUMENT_GENERATION_FAILED"
    # Integrations - amirul 
    INTEGRATION_CONNECTED = "INTEGRATION_CONNECTED"
    INTEGRATION_DISCONNECTED = "INTEGRATION_DISCONNECTED"
    # Security - amirul
    ACCESS_FORBIDDEN = "ACCESS_FORBIDDEN"
    AUTH_FAILED = "AUTH_FAILED"
    WHITELIST_ADDED = "WHITELIST_ADDED"
    WHITELIST_REMOVED = "WHITELIST_REMOVED"
    # Authentication and operator lifecycle (security/) - amirul
    ROOT_ADMIN_INITIALIZED = "ROOT_ADMIN_INITIALIZED"
    AUTHENTICATION_SUCCESS = "AUTHENTICATION_SUCCESS"
    AUTHENTICATION_LOGOUT = "AUTHENTICATION_LOGOUT"
    OPERATOR_INVITED = "OPERATOR_INVITED"
    OPERATOR_INVITATION_WITHDRAWN = "OPERATOR_INVITATION_WITHDRAWN"
    INVITATION_ACCEPTED = "INVITATION_ACCEPTED"
    OPERATOR_REVOKED = "OPERATOR_REVOKED"
    OPERATOR_ROLE_CHANGED = "OPERATOR_ROLE_CHANGED"
    OPERATOR_PROFILE_UPDATED = "OPERATOR_PROFILE_UPDATED"
    # Workspace setup wizard and later settings edits (security/workspace.py) - amirul
    WORKSPACE_SETTINGS_UPDATED = "WORKSPACE_SETTINGS_UPDATED"
    # Audit - ain
    AUDIT_INTEGRITY_VERIFIED = "AUDIT_INTEGRITY_VERIFIED"
    AUDIT_INTEGRITY_FAILED = "AUDIT_INTEGRITY_FAILED"
    LINEAGE_VERIFIED = "LINEAGE_VERIFIED"
    LINEAGE_VERIFICATION_FAILED = "LINEAGE_VERIFICATION_FAILED"
    AUDIT_EXPORTED = "AUDIT_EXPORTED"
    PROVENANCE_RECORDED = "PROVENANCE_RECORDED"


A = AuditAction
T = AuditEventTypeEnum

#will map the action into event type
EVENT_TYPES: Mapping[AuditAction, AuditEventTypeEnum] = {
    A.JOB_RECEIVED: T.SYSTEM_ACTION,
    A.INGRESS_REJECTED_NOT_WHITELISTED: T.SECURITY_EVENT,
    A.INGRESS_REJECTED_DKIM_FAIL: T.SECURITY_EVENT,
    A.WORKFLOW_TRIGGER_SCOPE_SKIPPED: T.SECURITY_EVENT,
    A.WORKFLOW_TRIGGER_NO_MATCH: T.SYSTEM_ACTION,
    A.INGRESS_POLL_FAILED: T.SYSTEM_ACTION,
    A.MESSAGE_STANDARDIZED: T.SYSTEM_ACTION,
    A.STANDARDIZATION_FAILED: T.SYSTEM_ACTION,
    A.DATA_STANDARDIZED: T.SYSTEM_ACTION,
    A.AI_TEMPLATE_SELECTED: T.AI_DECISION,
    A.AI_TEMPLATE_NO_MATCH: T.AI_DECISION,  
    A.AI_TEMPLATE_DRAFTED: T.AI_DECISION,
    A.AI_CONTENT_GENERATED: T.AI_DECISION,
    A.TEMPLATE_MANUALLY_SELECTED: T.USER_ACTION,
    A.TEMPLATE_REQUESTED: T.USER_ACTION,
    A.TEMPLATE_CREATED: T.USER_ACTION,
    A.TEMPLATE_DEACTIVATED: T.USER_ACTION,
    A.TEMPLATE_DELETED: T.USER_ACTION,
    A.TEMPLATE_APPROVED: T.USER_ACTION,
    A.TEMPLATE_REJECTED: T.USER_ACTION,
    A.TEMPLATE_UPDATED: T.USER_ACTION,
    A.TEMPLATE_ACTIVATED: T.USER_ACTION,
    A.EXECUTION_TEMPLATE_MODIFIED: T.USER_ACTION,
    A.REQUEST_UNSUPPORTED: T.USER_ACTION,
    A.TEMPLATE_INSTANTIATED: T.SYSTEM_ACTION,
    A.EXECUTION_TEMPLATE_MODIFY_REJECTED: T.SECURITY_EVENT,
    A.GATE1_SUBMITTED: T.STATE_CHANGE,
    A.GATE1_APPROVED: T.APPROVAL_GATE,
    A.GATE1_REJECTED: T.APPROVAL_GATE,
    A.GATE2_APPROVED: T.APPROVAL_GATE,
    A.GATE2_REJECTED: T.APPROVAL_GATE,
    A.EXECUTION_STARTED: T.STATE_CHANGE,
    A.EXECUTION_FAILED: T.STATE_CHANGE,
    A.EXECUTION_CANCELLED: T.USER_ACTION,
    A.EXECUTION_CLOSED: T.STATE_CHANGE,
    A.ATTACHMENT_EXTRACTED: T.SYSTEM_ACTION,
    A.ATTACHMENT_UPLOADED: T.USER_ACTION,
    A.DOCUMENT_GENERATED: T.SYSTEM_ACTION,
    A.JOB_DELIVERED: T.SYSTEM_ACTION,
    A.DOCUMENT_TEMPLATE_UPLOADED: T.USER_ACTION,
    A.DOCUMENT_TEMPLATE_DELETED: T.USER_ACTION,
    A.DOCUMENT_DOWNLOADED: T.USER_ACTION,
    A.DOCUMENT_DELETED: T.USER_ACTION,
    A.DOCUMENT_PREVIEWED: T.USER_ACTION,
    A.DOCUMENT_GENERATION_FAILED: T.SYSTEM_ACTION,
    A.INTEGRATION_CONNECTED: T.USER_ACTION,
    A.INTEGRATION_DISCONNECTED: T.USER_ACTION,
    A.ACCESS_FORBIDDEN: T.SECURITY_EVENT,
    A.AUTH_FAILED: T.SECURITY_EVENT,
    A.WHITELIST_ADDED: T.SECURITY_EVENT,
    A.WHITELIST_REMOVED: T.SECURITY_EVENT,
    A.ROOT_ADMIN_INITIALIZED: T.SECURITY_EVENT,
    A.AUTHENTICATION_SUCCESS: T.SECURITY_EVENT,
    A.AUTHENTICATION_LOGOUT: T.SECURITY_EVENT,
    A.OPERATOR_INVITED: T.SECURITY_EVENT,
    A.OPERATOR_INVITATION_WITHDRAWN: T.SECURITY_EVENT,
    A.INVITATION_ACCEPTED: T.SECURITY_EVENT,
    A.OPERATOR_REVOKED: T.SECURITY_EVENT,
    A.OPERATOR_ROLE_CHANGED: T.SECURITY_EVENT,
    A.OPERATOR_PROFILE_UPDATED: T.USER_ACTION,
    A.WORKSPACE_SETTINGS_UPDATED: T.SECURITY_EVENT,
    A.AUDIT_INTEGRITY_VERIFIED: T.INTEGRITY_EVENT,
    A.AUDIT_INTEGRITY_FAILED: T.INTEGRITY_EVENT,
    A.LINEAGE_VERIFIED: T.INTEGRITY_EVENT,
    A.LINEAGE_VERIFICATION_FAILED: T.INTEGRITY_EVENT,
    A.AUDIT_EXPORTED: T.INTEGRITY_EVENT,
    A.PROVENANCE_RECORDED: T.INTEGRITY_EVENT,
}

#final status: end of execution, either success or failure.
#The list itself lives in schemas.py (the provenance record uses it too), so it is written only once.
FINAL_STATUSES: tuple[str, ...] = get_args(FinalStatus)

# Gate order (§3 rule 12, §8.5 check 7): each action may appear only after the
# named gate approval for the same request. Used by verify_lineage in Phase 4.
#map A to B. meaning tht A can only be logged after B has been logged for the same request. B MUST RUN FIRST.
REQUIRED_PRIOR_GATE: Mapping[AuditAction, AuditAction] = {
    A.EXECUTION_STARTED: A.GATE1_APPROVED,
    A.ATTACHMENT_EXTRACTED: A.GATE1_APPROVED,
    A.AI_CONTENT_GENERATED: A.GATE1_APPROVED,
    A.DOCUMENT_GENERATED: A.GATE1_APPROVED,
    A.JOB_DELIVERED: A.GATE2_APPROVED,
}


# ---------------------------------------------------------------------------
# Forbidden details keys (rule 5): whole-key match plus secret-like suffixes,
# both case-insensitive. Whole-key, not substring, so required keys such as
# `content_hash` and `prompt_hash` stay valid.
# ---------------------------------------------------------------------------
#list keys yang forbidden untuk dimasukkan ke dalam details of audit event
FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "body", "body_text", "content", "raw", "prompt", "prompt_text",
    "password", "token", "secret", "api_key", "credentials",
})
#list suffixes yang forbidden untuk dimasukkan ke dalam details of audit event
#contoh: if key is "user_password" or "api_key", it will be forbidden
FORBIDDEN_SUFFIXES: tuple[str, ...] = ("_token", "_secret", "_password", "_api_key", "_credentials")


def is_forbidden_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in FORBIDDEN_KEYS or lowered.endswith(FORBIDDEN_SUFFIXES)


def find_forbidden_keys(value: Any, path: str = "$") -> list[str]:
    """Paths of every forbidden key, searched through nested dicts and lists."""
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            child = f"{path}.{key}"
            if isinstance(key, str) and is_forbidden_key(key):
                found.append(child)
            found.extend(find_forbidden_keys(item, child))
    elif isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            found.extend(find_forbidden_keys(item, f"{path}[{i}]"))
    return found


# ---------------------------------------------------------------------------
# Required details, one model per action (§7). Strict: "5" is not 5 and True
# is not 1. Extra keys are allowed; they are still checked for forbidden keys
# and size. The models only validate - the stored details are what the caller
# sent, so no defaults are ever added to the hashed record.
# ---------------------------------------------------------------------------
#determine type of data, its length, and its format for each required details of an action.
Hash = Annotated[StrictStr, Field(pattern=HASH_PATTERN)]
Count = Annotated[StrictInt, Field(ge=0)]
Id = Annotated[StrictStr, Field(min_length=1, max_length=128)]
Label = Annotated[StrictStr, Field(min_length=1, max_length=128)]
Code = Annotated[StrictStr, Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")]
FieldName = Annotated[StrictStr, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_.]{0,127}$")]
DecimalString = Annotated[StrictStr, Field(pattern=r"^\d+(\.\d+)?$")]
# The template version format belongs to the template store (§12.2 #4), so both are accepted as-is.
Version = Union[Annotated[StrictStr, Field(min_length=1, max_length=64)], Annotated[StrictInt, Field(ge=0)]]
# Details hold plain JSON strings, and strict mode does not accept a string for an Enum field.
SourceName = Literal["GMAIL", "TELEGRAM", "WEB_FORM", "WEB_APP", "SYSTEM", "REST_API", "JSON_FILE", "EMAIL_SERVICE"]

#classes here are to determine the required details for each action. 
#The required details for each action are defined as attributes of the corresponding class, with their types and constraints specified using Pydantic's Field and Annotated types.

class _Details(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)


class MessageStandardizedDetails(_Details):
    adapter: Label
    schema_: Label = Field(alias="schema")
    input_hash: Hash
    output_hash: Hash
    body_truncated: StrictBool
    attachment_count: Count


class StandardizationFailedDetails(_Details):
    stage: Literal["message", "resource"]
    source: SourceName
    code: Code
    error_fields: list[FieldName]
    channel: Optional[Label] = None


class AiTemplateSelectedDetails(_Details):
    template_id: Id
    template_version: Version
    source_template_hash: Hash
    confidence: DecimalString


class AiTemplateNoMatchDetails(_Details):
    candidates_checked: Count
    reason_code: Code


class TemplateManuallySelectedDetails(_Details):
    ai_template_id: Optional[Id]  # required key; null after NO_MATCH
    template_id: Id
    template_version: Version
    source_template_hash: Hash


class TemplateRequestedDetails(_Details):
    prompt_hash: Hash


class AiTemplateDraftedDetails(_Details):
    template_id: Id
    template_version: Version
    template_hash: Hash
    prompt_hash: Hash


class TemplateCreatedDetails(_Details):
    template_id: Id
    template_version: Version
    template_hash: Hash
    origin: Literal["MANUAL", "AI_DRAFTED"]
    based_on_version: Optional[Version] = None  # only for a new version of an approved template (D6)


class TemplateDeactivatedDetails(_Details):
    template_id: Id
    template_version: Version
    reason_code: Code


# Permanent delete of one full lineage. The actor is the event's actor; the
# deleted content is never copied into the audit record.
class TemplateDeletedDetails(_Details):
    template_id: Id
    lineage_id: Id
    reason_code: Code


# self_approved: True when the approver also created the template. Allowed (D1), but always recorded.
class TemplateApprovedDetails(_Details):
    template_id: Id
    template_version: Version
    template_hash: Hash
    self_approved: StrictBool


# reason_code, not the reviewer's comment text: comments may contain personal data (rule 5).
class TemplateRejectedDetails(_Details):
    template_id: Id
    template_version: Version
    reason_code: Code
    comment_hash: Optional[Hash] = None


# Draft edits only (D6). Field names only in changed_fields, never the values.
class TemplateUpdatedDetails(_Details):
    template_id: Id
    template_version: Version
    previous_hash: Hash
    template_hash: Hash
    changed_fields: list[FieldName]


class TemplateActivatedDetails(_Details):
    template_id: Id
    template_version: Version


class TemplateInstantiatedDetails(_Details):
    template_id: Id
    template_version: Version
    working_copy_id: Id
    revision: Count
    content_hash: Hash


class ExecutionTemplateModifiedDetails(_Details):
    working_copy_id: Id
    revision: Count
    previous_hash: Hash
    content_hash: Hash
    changed_fields: list[FieldName]

#to know which version of the template is approved or rejected
#we need to store the revision number and the hash of the approved template.
class Gate1ApprovedDetails(_Details):
    revision: Count
    approved_template_hash: Hash
    comment_hash: Optional[Hash] = None


class Gate1RejectedDetails(_Details):
    revision: Count
    comment_hash: Optional[Hash] = None


class Gate2DecisionDetails(_Details):
    document_hash: Hash
    comment_hash: Optional[Hash] = None


class ExecutionStartedDetails(_Details):
    approved_template_hash: Hash
    executed_template_hash: Hash


class AttachmentExtractedDetails(_Details):
    attachment_count: Count
    file_hashes: list[Hash]
    extracted_chars: Count


class ExecutionCancelledDetails(_Details):
    reason_code: Code


class ExecutionClosedDetails(_Details):
    final_status: FinalStatus


class IntegrationDetails(_Details):
    integration_id: Id
    channel: Literal["GMAIL", "TELEGRAM"]
    scope_label: Label


# Whitelist and ingress (security/whitelist.py, ingress/dispatcher.py). Senders appear only as
# identifier_hash (SHA-256 of the normalised address or chat id), never in raw form.
class WhitelistChangeDetails(_Details):
    scope: Literal["WORKSPACE", "PERSONAL"]
    channel: Literal["GMAIL", "TELEGRAM"]
    match_type: Literal["EXACT", "DOMAIN"]
    identifier_hash: Hash


# channel is plain text: the gate also rejects unknown or empty channels (BLOCKED_INVALID_CHANNEL).
# matched_scope is sent as null on a block, so it must accept None.
class IngressRejectedNotWhitelistedDetails(_Details):
    channel: Annotated[StrictStr, Field(max_length=64)]
    reason_code: Code
    identifier_hash: Hash
    matched_scope: Optional[StrictStr] = None


class WorkflowTriggerDetails(_Details):
    channel: Label
    identifier_hash: Hash
    reason_code: Code
    request_ref: Hash  # already hashed by the dispatcher (a Telegram id embeds the chat id)


# The settings this action covers. A closed list, not FieldName: these values
# include an API key and an app password, and a key such as "sk_abc123" would
# pass the FieldName pattern if a caller sent a value by mistake.
WorkspaceSettingName = Literal[
    "workspace_name", "ollama_base_url", "ollama_model", "ollama_api_key",
    "smtp_user", "smtp_app_password",
]


class WorkspaceSettingsUpdatedDetails(_Details):
    section: Literal["SETUP", "SETTINGS"]  # first-run wizard, or a later edit
    changed_fields: Annotated[list[WorkspaceSettingName], Field(min_length=1)]  # names only, never values


class IngressPollFailedDetails(_Details):
    # Only the channel and a stable code: never the mailbox, the token or the
    # exception text (an IMAP reply can echo the address).
    channel: Literal["GMAIL", "TELEGRAM"]
    error_code: Code


class AttachmentUploadedDetails(_Details):
    attachment_id: Id
    mime_type: Label
    size_bytes: Count


class DocumentTemplateDeletedDetails(_Details):
    template_id: Id
    scope: Label
    format: Label


# document_routes.py sends different keys on success and on failure, so only the
# keys both carry are required (success adds template_id, format, placeholder_count;
# failure adds error_code).
class DocumentTemplateUploadedDetails(_Details):
    scope: Label
    size_bytes: Count


# A template download carries template_id, a generated one document_id (+ template_id or null).
class DocumentDownloadedDetails(_Details):
    scope: Label
    format: Label
    size_bytes: Count


# One generated document removed by a person. The file name may hold a request
# subject, so it is never part of the details.
class DocumentDeletedDetails(_Details):
    document_id: Id
    template_id: Optional[Id]  # required key; null when the document had no template
    scope: Label
    format: Label
    size_bytes: Count


# Same safe metadata as delete. The preview text and file name are never logged.
class DocumentPreviewedDetails(DocumentDeletedDetails):
    pass


class DocumentGenerationFailedDetails(_Details):
    template_id: Id
    error_code: Code


class AuditIntegrityVerifiedDetails(_Details):
    verification_id: Id
    events_checked: Count
    head_seq: Count
    head_hash: Hash


class AuditIntegrityFailedDetails(AuditIntegrityVerifiedDetails):
    broken_at_seq: Count


class ProvenanceRecordedDetails(_Details):
    provenance_id: Id
    event_count: Count
    lineage_hash: Hash
    record_hash: Hash


#Actions not listed here take free-form details (still checked for forbidden keys and size).
#nak determine which details class to use for each action
#the caller can validate the details before logging the event.
REQUIRED_DETAILS: Mapping[AuditAction, type[BaseModel]] = {
    A.MESSAGE_STANDARDIZED: MessageStandardizedDetails,
    A.STANDARDIZATION_FAILED: StandardizationFailedDetails,
    A.AI_TEMPLATE_SELECTED: AiTemplateSelectedDetails,
    A.AI_TEMPLATE_NO_MATCH: AiTemplateNoMatchDetails,
    A.TEMPLATE_MANUALLY_SELECTED: TemplateManuallySelectedDetails,
    A.TEMPLATE_REQUESTED: TemplateRequestedDetails,
    A.AI_TEMPLATE_DRAFTED: AiTemplateDraftedDetails,
    A.TEMPLATE_CREATED: TemplateCreatedDetails,
    A.TEMPLATE_DEACTIVATED: TemplateDeactivatedDetails,
    A.TEMPLATE_DELETED: TemplateDeletedDetails,
    A.TEMPLATE_APPROVED: TemplateApprovedDetails,
    A.TEMPLATE_REJECTED: TemplateRejectedDetails,
    A.TEMPLATE_UPDATED: TemplateUpdatedDetails,
    A.TEMPLATE_ACTIVATED: TemplateActivatedDetails,
    A.TEMPLATE_INSTANTIATED: TemplateInstantiatedDetails,
    A.EXECUTION_TEMPLATE_MODIFIED: ExecutionTemplateModifiedDetails,
    A.GATE1_APPROVED: Gate1ApprovedDetails,
    A.GATE1_REJECTED: Gate1RejectedDetails,
    A.GATE2_APPROVED: Gate2DecisionDetails,
    A.GATE2_REJECTED: Gate2DecisionDetails,
    A.EXECUTION_STARTED: ExecutionStartedDetails,
    A.ATTACHMENT_EXTRACTED: AttachmentExtractedDetails,
    A.EXECUTION_CANCELLED: ExecutionCancelledDetails,
    A.EXECUTION_CLOSED: ExecutionClosedDetails,
    A.INTEGRATION_CONNECTED: IntegrationDetails,
    A.INTEGRATION_DISCONNECTED: IntegrationDetails,
    A.WHITELIST_ADDED: WhitelistChangeDetails,
    A.WHITELIST_REMOVED: WhitelistChangeDetails,
    A.INGRESS_REJECTED_NOT_WHITELISTED: IngressRejectedNotWhitelistedDetails,
    A.WORKFLOW_TRIGGER_SCOPE_SKIPPED: WorkflowTriggerDetails,
    A.WORKFLOW_TRIGGER_NO_MATCH: WorkflowTriggerDetails,
    A.INGRESS_POLL_FAILED: IngressPollFailedDetails,
    A.WORKSPACE_SETTINGS_UPDATED: WorkspaceSettingsUpdatedDetails,
    A.ATTACHMENT_UPLOADED: AttachmentUploadedDetails,
    A.DOCUMENT_TEMPLATE_DELETED: DocumentTemplateDeletedDetails,
    A.DOCUMENT_TEMPLATE_UPLOADED: DocumentTemplateUploadedDetails,
    A.DOCUMENT_DOWNLOADED: DocumentDownloadedDetails,
    A.DOCUMENT_DELETED: DocumentDeletedDetails,
    A.DOCUMENT_PREVIEWED: DocumentPreviewedDetails,
    A.DOCUMENT_GENERATION_FAILED: DocumentGenerationFailedDetails,
    A.AUDIT_INTEGRITY_VERIFIED: AuditIntegrityVerifiedDetails,
    A.AUDIT_INTEGRITY_FAILED: AuditIntegrityFailedDetails,
    A.PROVENANCE_RECORDED: ProvenanceRecordedDetails,
}

del A, T

__all__ = [
    "AuditAction", "EVENT_TYPES", "FINAL_STATUSES", "REQUIRED_PRIOR_GATE",
    "FORBIDDEN_KEYS", "FORBIDDEN_SUFFIXES", "is_forbidden_key", "find_forbidden_keys",
    "REQUIRED_DETAILS",
]
