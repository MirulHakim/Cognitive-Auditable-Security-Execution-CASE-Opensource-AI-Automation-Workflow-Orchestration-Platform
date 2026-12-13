# Audit handover: document delete and preview events

**Status:** open. The code that needs these actions is already shipped; the
audit catalogue is not changed. The audit module is owned by the audit team, so
this note lists the exact change for them to apply.

Written 13 December 2026.

## 1. What is already recorded (checked)

| Feature | Audit event | Details kept | Verified by |
| --- | --- | --- | --- |
| Auto-named generated document | `DOCUMENT_GENERATED` | `document_id`, `template_id`, `scope`, `format`, `bytes`, `size_bytes`, `document_hash`, `placeholder_count`, `naming_mode` (`AUTO` / `PATTERN`) | `backend/tests/workflow/integration/test_custom_document_generation.py` |
| Document template upload | `DOCUMENT_TEMPLATE_UPLOADED` | `template_id`, `scope`, `format`, `size_bytes`, `placeholder_count` | `backend/tests/workflow/test_document_engine.py` |
| Test generation | `DOCUMENT_GENERATED` | same safe metadata | `document_routes.py` |
| Document download | `DOCUMENT_DOWNLOADED` | `document_id` or `template_id`, `scope`, `format`, `size_bytes` | `document_routes.py` |
| Gate 2 recipient pick | `GATE2_APPROVED` | `document_hash`, `delivery_count`, `destination_mode`, `recipient_changed_by_human` | `instance_service.py` |
| Delivery | `JOB_DELIVERED` | `channel`, `mode`, `destination_mode`, `recipient_hash`, `attachment_count` | `instance_service.py` |
| Template approve / reject | `TEMPLATE_APPROVED` / `TEMPLATE_REJECTED` | template id, version, hash, `reason_code`, `comment_hash` | `template_service.py` |

No raw file name, recipient address or request text is written to these rows.

## 2. Gap: generated document deletion is not recorded

`DELETE /api/documents/generated/{document_id}` already calls the audit logger
with `DOCUMENT_DELETED` (`backend/src/workflow/document_routes.py`, function
`delete_generated_document`). The audit layer rejects an action that is not in
the catalogue, so the call falls into `_audit`'s fallback and only writes a log
warning:

```
audit.mapping_pending action=DOCUMENT_DELETED ...
```

No `audit_events` row is written. That is why the Documents view delete leaves
nothing in the trail.

### 2.1 Change needed in `backend/src/audit/catalogue.py`

Four small additions, next to the existing document library entries:

1. **Enum member**, after `DOCUMENT_DOWNLOADED` (line ~83):

```python
    DOCUMENT_DELETED = "DOCUMENT_DELETED"
```

2. **Event type**, after `A.DOCUMENT_DOWNLOADED` in `EVENT_TYPES` (line ~160):

```python
    A.DOCUMENT_DELETED: T.USER_ACTION,
```

3. **Details model**, next to `DocumentDownloadedDetails` (line ~487):

```python
# One generated document removed by a person. The file name may hold a request
# subject, so it is never part of the details.
class DocumentDeletedDetails(_Details):
    document_id: Id
    template_id: Optional[Id]  # null when the document had no template
    scope: Label
    format: Label
    size_bytes: Count
```

4. **Required details map**, after `A.DOCUMENT_DOWNLOADED` (line ~556):

```python
    A.DOCUMENT_DELETED: DocumentDeletedDetails,
```

`document_routes.py` already sends exactly those five keys, so no route change
is needed for delete.

### 2.2 Tests that must change with the catalogue

`backend/tests/audit/test_catalogue.py` checks the catalogue against a copied
plan table:

- `PLAN_ACTIONS` must gain `"DOCUMENT_DELETED": "USER_ACTION"`.
- `PLAN_REQUIRED_KEYS` may gain `"DOCUMENT_DELETED": {"document_id", "template_id", "scope", "format", "size_bytes"}` if the audit owner wants a required-key check.

`tests/audit/test_catalogue.py` asserts that `AuditAction`, `EVENT_TYPES` and
`PLAN_ACTIONS` have the same members, so all three edits must land together.

## 3. Optional gap: document preview is not recorded

`GET /api/documents/generated/{document_id}/preview` returns the document text
to the browser. It writes no audit row. Download is recorded, so a preview is
the same kind of read and can be treated the same way.

To record it:

1. Add `DOCUMENT_PREVIEWED = "DOCUMENT_PREVIEWED"` to `AuditAction`.
2. Add `A.DOCUMENT_PREVIEWED: T.USER_ACTION` to `EVENT_TYPES`.
3. Add a details model like the delete one (`document_id`, `template_id`,
   `scope`, `format`, `size_bytes`). No preview text, ever.
4. Add it to `REQUIRED_DETAILS`.
5. The preview payload does not carry `template_id`, `scope` or `size_bytes`
   today. Add them in `DocumentService.preview_generated` (they are already on
   the row it reads):

```python
        return {
            "documentId": document_id,
            "name": row.get("name"),
            "templateId": str(row["template_id"]) if row.get("template_id") else None,
            "scope": row.get("scope"),
            "sizeBytes": int(row.get("size_bytes") or 0),
            **result,
        }
```

6. In `document_routes.py`, give `preview_generated_document` the audit
   dependency and call `_audit` after a successful read:

```python
async def preview_generated_document(
    document_id: str,
    user: CurrentUser = Depends(require_permission(READ_DOCUMENTS)),
    audit: AuditLogger = Depends(get_audit),
    context: WorkflowContext = Depends(get_workflow_context),
):
    try:
        preview = await context.document_service.preview_generated(document_id, user)
    except DocumentError as exc:
        raise WorkflowError(exc.status_code, exc.code, exc.message) from None
    await _audit(
        audit,
        user,
        "DOCUMENT_PREVIEWED",
        target=f"generated_document:{document_id}",
        details={
            "document_id": document_id,
            "template_id": preview.get("templateId"),
            "scope": preview["scope"],
            "format": preview["format"],
            "size_bytes": preview["sizeBytes"],
        },
    )
    return _payload({"preview": preview})
```

Never log `name` or `text`; both can hold request content.

## 4. Documentation that belongs to the audit owner

`docs/audit/README.md`, section "Library actions", lists:

- `DOCUMENT_TEMPLATE_DELETED` (template id, scope, format)
- `DOCUMENT_DOWNLOADED`
- `DOCUMENT_GENERATION_FAILED`

New rows are needed there for `DOCUMENT_DELETED` (and `DOCUMENT_PREVIEWED` if
added). This file is read-only for us, so it is left for the audit owner.

## 5. How to verify after the catalogue change

```bash
cd backend
./.venv/Scripts/python.exe -m pytest tests/audit tests/workflow/test_document_library_actions.py -q
```

Then delete one generated document in the app and check the row:

```sql
SELECT action, target_type, target_id, details
  FROM audit_events
 WHERE action = 'DOCUMENT_DELETED'
 ORDER BY seq DESC
 LIMIT 5;
```

Expected: one row with target `generated_document:<id>`, and details holding
only `document_id`, `template_id`, `scope`, `format`, `size_bytes`.

The chain check must still pass, because a new row is an ordinary append:

```bash
curl -s -X POST http://127.0.0.1:8000/api/audit/verify
```

## 6. Current behaviour until this lands

- Delete: succeeds for the person, row and file removed, **no audit row**.
- The backend log contains one `audit.mapping_pending action=DOCUMENT_DELETED`
  line per delete, which is the signal that the catalogue entry is missing.
- Nothing else in the recent work has a missing audit path.
