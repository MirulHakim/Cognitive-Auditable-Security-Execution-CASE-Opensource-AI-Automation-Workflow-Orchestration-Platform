# Audit-owner handoff — three uncatalogued Workflow actions

**Status:** open request to the Audit Module owner. No file under `backend/src/audit/` or
`docs/audit/` was modified by the Workflow Module.
**Date:** 2026-12-04
**Related:** `docs/workflow/PROGRESS.md` §6, `docs/workflow/CLEANUP_INVENTORY.md`

## 1. Why this handoff exists

Three Workflow events are emitted through `src/security/whitelist.py::log_pending_mapping`
because their action names are not in `src/audit/catalogue.py`. That helper writes a
structured **application log line** (`audit.mapping_pending …`) and returns. It does not
persist an `audit_events` row, so these events are not hash-chained, not sealed into
provenance and not visible in `GET /api/v1/audit/events`.

The callers already build the final payload (safe ids/hashes/counts only) and already
handle both outcomes:

* if the action is catalogued, they call `AuditLogger.log_event(...)` normally;
* if not, they fall back to the log line and continue without failing the request.

Adding the three actions to the catalogue therefore requires **no Workflow code change**.

## 2. Actions requested

| Action | Caller | When | Target | Details currently sent |
|---|---|---|---|---|
| `WORKFLOW_TRIGGER_SCOPE_SKIPPED` | `backend/src/ingress/dispatcher.py`, `_audit_routing` | An active trigger template matches the channel but its whitelist entry does not include this sender | `template:<template_id>` | `channel` (`GMAIL`/`TELEGRAM`), `identifier_hash` (SHA-256 of the sender), `reason_code` (`SENDER_NOT_IN_TRIGGER_SCOPE`), `request_ref` |
| `WORKFLOW_TRIGGER_NO_MATCH` | same | No trigger template accepted the channel and the AI request flow started no run (or the channel had no trigger candidates at all) | `ingress:<channel>` | `channel`, `identifier_hash`, `reason_code` (`NO_MATCHING_TRIGGER`), `request_ref` |
| `ATTACHMENT_UPLOADED` | `backend/src/workflow/routes.py`, `upload_attachment` | A document is stored for a Gmail/Telegram terminal step | `attachment:<stored_id>` | `attachment_id`, `mime_type`, `size_bytes` |

All three use `outcome="SUCCESS"`, `source` = the channel for ingress and `WEB_APP` for the
attachment, the acting operator as `actor`, and the operator's audit role. None carries a
sender address, message body, prompt, document content or float.

## 3. Proposed catalogue additions (owner to approve and implement)

Names match the strings the callers already use. Proposed detail models follow the
existing strict `_Details` pattern (`extra="allow"`, `strict=True`):

```python
class WorkflowTriggerSkippedDetails(_Details):
    channel: SourceName                      # GMAIL | TELEGRAM | ...
    identifier_hash: Hash                    # sha256 hex, never the raw sender
    reason_code: Code                        # SENDER_NOT_IN_TRIGGER_SCOPE
    request_ref: Optional[Id] = None


class WorkflowTriggerNoMatchDetails(_Details):
    channel: SourceName
    identifier_hash: Hash
    reason_code: Code                        # NO_MATCHING_TRIGGER
    request_ref: Optional[Id] = None


class AttachmentUploadedDetails(_Details):
    attachment_id: Id
    mime_type: Label                         # application/pdf, ...
    size_bytes: Count                        # integer bytes, never a float
```

and in `REQUIRED_DETAILS`:

```python
A.WORKFLOW_TRIGGER_SCOPE_SKIPPED: WorkflowTriggerSkippedDetails,
A.WORKFLOW_TRIGGER_NO_MATCH: WorkflowTriggerNoMatchDetails,
A.ATTACHMENT_UPLOADED: AttachmentUploadedDetails,
```

plus the three enum members on `AuditAction`. If the Audit owner prefers different action
names or schemas, the only change needed in Workflow is the three string literals/targets;
the decision belongs to the audit owner.

## 4. What requires audit-owner approval

1. The new `AuditAction` members (they become part of the frozen catalogue).
2. The `REQUIRED_DETAILS` models and their field types/limits.
3. Any change to the allowed `source`/`target`/`outcome` values for these events.
4. The tests that prove the new events validate and persist.

No database migration is proposed here: the audit schema stores the action as text on the
existing `audit_events` row. If the Audit owner's design requires a constraint/enumeration
change, that migration and its approval are theirs.

## 5. Acceptance checks for the audit owner

- `AuditAction("WORKFLOW_TRIGGER_SCOPE_SKIPPED")` and the other two construct successfully.
- A valid details payload passes `REQUIRED_DETAILS[...]`; a payload missing a field, using
  a raw sender instead of `identifier_hash`, or using a float `size_bytes` is rejected.
- `AuditService.log_event` persists the event and it appears in the audit read API and the
  hash chain, with the existing gate/provenance rules unchanged.
- The Workflow tests that currently assert the warning fallback
  (`backend/tests/ingress/test_ingress.py::…` around `ATTACHMENT_UPLOADED`) are updated by
  the Workflow owner to assert the persisted event after the catalogue lands.

## 6. If the request is declined

Keep the structured application log as the accepted diagnostic, record the gap in the
module risk register, and do not invent a second audit table or bypass `AuditLogger`.
The routing decision itself still leaves its normal `EXECUTION_*`/`AI_TEMPLATE_*` evidence
where a run actually starts.
