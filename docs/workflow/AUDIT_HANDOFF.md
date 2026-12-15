# Audit-owner handoff — three uncatalogued Workflow actions

> **Resolved (December 2026). No action needed.** All three actions are in
> `backend/src/audit/catalogue.py` with event types and required-details models:
> `WORKFLOW_TRIGGER_SCOPE_SKIPPED`, `WORKFLOW_TRIGGER_NO_MATCH` (`WorkflowTriggerDetails`) and
> `ATTACHMENT_UPLOADED` (`AttachmentUploadedDetails`). They are persisted and hash-chained, and
> the `log_pending_mapping` fallback at the call sites has been removed. The fallback test
> (`backend/tests/ingress/test_ingress.py`) now asserts the persisted event. The text below is
> kept as the original request, for history.

**Status (original):** open request to the Audit Module owner. No file under `backend/src/audit/` or
`docs/audit/` was modified by the Workflow Module.
**Date:** 2026-12-04 · updated at the final pre-merge review, 2026-12-05
**Related:** `docs/workflow/PROGRESS.md` §6, `docs/workflow/CLEANUP_INVENTORY.md`

## 0. Current position (final pre-merge review, 2026-12-05)

As of this review all three action names below are still **absent** from
`backend/src/audit/catalogue.py`. Each of these events is therefore **not persisted and not
hash-chained**: it exists only as the structured application log line written by
`backend/src/security/whitelist.py::log_pending_mapping` (line 399), it is not sealed into
provenance, and it does not appear in `GET /api/v1/audit/events`. Only the actions that are
already in the catalogue are persisted and chained; the Workflow Module does not claim that
every Workflow action is recorded in the audit chain.

**Reference basis:** the line numbers below refer to this branch's HEAD (`1ea4f60`). At the
final review `origin/develop` had advanced six commits past the merged base `16bfd4fe`
(through `6fe62e52`), including changes to `backend/src/ingress/dispatcher.py`; that work is
**not merged into this branch**, so the numbers may shift when it is.

## 1. Why this handoff exists

Three Workflow events are emitted through `src/security/whitelist.py::log_pending_mapping`
because their action names are not in `src/audit/catalogue.py`. That helper writes a
structured **application log line** (`audit.mapping_pending …`) and returns; it does not
persist an `audit_events` row, so the events are not hash-chained, not sealed into
provenance and not visible in `GET /api/v1/audit/events`.

The callers already build the final payload (safe ids/hashes/counts only) and already
handle both outcomes:

* if the action is catalogued, they call `AuditLogger.log_event(...)` normally;
* if not, they fall back to the log line and continue without failing the request.

Adding the three actions to the catalogue therefore requires **no Workflow code change**.

## 2. The three actions

### 2.1 `WORKFLOW_TRIGGER_SCOPE_SKIPPED`

* **Emitted at:** `backend/src/ingress/dispatcher.py:195` (`await self._audit_routing(`),
  action literal at line 196; called from the trigger loop when an active trigger template
  matches the channel but its whitelist entry does not include this sender.
* **Business purpose:** record that a trigger template was deliberately skipped because the
  sender is outside its scope, instead of silently dropping the message.
* **When it occurs:** during inbound routing, before any run starts, once per skipped template.
* **Target:** `template:<template_id>`; **source:** the channel (`GMAIL` / `TELEGRAM`).
* **Context sent:** `actor` = the operator handling the message, `role` = that operator's
  audit role, `workspace_id` = `dispatcher._workspace_id`, `correlation_id` = `request_ref`,
  `execution_id` = `None` (no run exists yet), `outcome` = `SUCCESS` on the catalogued path.
* **Details already sent by the caller:**
  `channel` (str), `identifier_hash` (SHA-256 of the sender, never the address),
  `reason_code` = `SENDER_NOT_IN_TRIGGER_SCOPE` (str), `request_ref` (str).

### 2.2 `WORKFLOW_TRIGGER_NO_MATCH`

* **Emitted at:** `backend/src/ingress/dispatcher.py:244` (`await self._audit_routing(`),
  action literal at line 245; after routing when no trigger started a run (no template
  accepted the channel, or the AI request flow started no run).
* **Business purpose:** explain why an inbound message produced no workflow run, so an operator
  can see that routing was evaluated rather than lost.
* **When it occurs:** at the end of inbound routing, only when nothing was triggered.
* **Target:** `ingress:<channel>`; **source:** the channel (`GMAIL` / `TELEGRAM`).
* **Context sent:** `actor`, `role`, `workspace_id`, `correlation_id` = `request_ref`,
  `execution_id` = `None`, `outcome` = `SUCCESS` on the catalogued path.
* **Details already sent by the caller:**
  `channel` (str), `identifier_hash` (SHA-256 of the sender),
  `reason_code` = `NO_MATCHING_TRIGGER` (str), `request_ref` (str).

### 2.3 `ATTACHMENT_UPLOADED`

* **Emitted at:** `backend/src/workflow/routes.py:149` (action literal) in
  `upload_attachment`, after `save_attachment(...)` stored the document (line 140) and before
  the 201 response.
* **Business purpose:** leave evidence that a document was stored for a Gmail/Telegram terminal
  step, with the opaque id, type and size but never the file name or contents.
* **When it occurs:** on each successful attachment upload, before the response is returned.
* **Target:** `attachment:<stored_id>`; **source:** `WEB_APP`.
* **Context sent:** `actor` = `_user.user_id`, `role` = `_user.audit_role`,
  `workspace_id` = `str(_user.workspace_id)`, `correlation_id` = the attachment id,
  `execution_id` = `None`, `outcome` = `SUCCESS` on the catalogued path.
* **Details already sent by the caller:**
  `attachment_id` (str), `mime_type` (str, e.g. `application/pdf`),
  `size_bytes` (int bytes, never a float).

No sender address, message body, prompt, document content or float is carried by any of them.

## 3. Current persistence behaviour (source-verified)

* Both call sites try `AuditAction(action_value)` (registered by the `_audit_routing`
  definition at `dispatcher.py:262`); on `ValueError` they call `log_pending_mapping(...)`
  and continue (`dispatcher.py:280-291`, `routes.py:149-163`). Uploads still succeed and
  routing still completes.
* `log_pending_mapping` (`backend/src/security/whitelist.py:399`) writes
  `audit.mapping_pending …` with the same actor/role/source/target/workspace and correlation
  and returns; it writes no database row and adds nothing to the hash chain.
* Tests that pin the fallback:
  `backend/tests/ingress/test_ingress.py:664` asserts `"ATTACHMENT_UPLOADED" in caplog.text`;
  the following lines assert the opaque id is logged and the file name is not.

## 4. What the Audit owner decides (nothing is decided or invented here)

1. The new `AuditAction` members (they become part of the frozen catalogue).
2. The typed detail schema for each event: which fields, their types, which are required and
   any value limits. §2 lists only the fields the callers already send; no schema is proposed.
3. Any allowed `source` / `target` / `outcome` values for these events.
4. The tests that prove the new events validate, persist and hash-chain.

No database migration is proposed here: the audit schema stores the action as text on the
existing `audit_events` row. If the owner's design needs a constraint or enumeration change,
that migration and its approval are theirs.

## 5. What the Workflow Module will change once the catalogue lands

Nothing at the three call sites: they already try the catalogue first and fall back only on
`ValueError`, so adding the actions makes them persist automatically. The Workflow owner then
updates the fallback test at `backend/tests/ingress/test_ingress.py:664` to assert the
persisted event instead of the log line.

## 6. Acceptance checks for the audit owner

- `AuditAction("WORKFLOW_TRIGGER_SCOPE_SKIPPED")` and the other two construct successfully.
- A valid details payload passes `REQUIRED_DETAILS[...]`; a payload missing a field, using
  a raw sender instead of `identifier_hash`, or using a float `size_bytes` is rejected.
- `AuditService.log_event` persists the event and it appears in the audit read API and the
  hash chain, with the existing gate/provenance rules unchanged.
- The Workflow fallback test above is updated by the Workflow owner to assert the persisted event.

## 7. Questions for the Audit owner

1. Should these three actions be catalogued under exactly these names, or renamed? If renamed,
   the only Workflow change is the three string literals/`target` values.
2. Are the detail fields in §2 acceptable as-is, or should any be typed differently, required
   instead of optional, or bounded?
3. Are `GMAIL`, `TELEGRAM` and `WEB_APP` acceptable `source` values for these events?
4. Should `ATTACHMENT_UPLOADED` carry an `execution_id`/run reference in addition to its
   `correlation_id`?
5. Should the `WORKFLOW_TRIGGER_*` events carry an `execution_id` once a run does start?
   Today they are emitted before any run exists, so `execution_id=None`.
6. Is the structured application log an acceptable interim diagnostic until these actions are
   catalogued?

## 8. If the request is declined

Keep the structured application log as the accepted diagnostic, record the gap in the module risk
register, and do not invent a second audit table or bypass `AuditLogger`. The routing decision
itself still leaves its normal `EXECUTION_*`/`AI_TEMPLATE_*` evidence where a run actually
starts.
