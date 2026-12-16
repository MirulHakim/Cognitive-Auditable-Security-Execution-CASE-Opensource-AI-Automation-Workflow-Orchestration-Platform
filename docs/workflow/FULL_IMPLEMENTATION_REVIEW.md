# CASE Workflow Module — Full Implementation Review

**Status:** historical snapshot, written 2026-12-13 against `419a51c5`. The body below is
unchanged, and later work is not covered.  
**Date written:** 2026-12-13  
**Reviewed commit:** `419a51c5` (at the time, the same tree as `origin/develop`)  
**Current HEAD:** `49c4a5be` — feat(ai-intent): harden Ollama context and response handling
(2026-12-14)  
**Branch:** `feature/ai-intent-2`  
**Current tree:** uncommitted work is present (P2 remediation and the single-file intake
change); nothing is staged or committed for it.  
**Review type:** read-only, whole implementation at the reviewed commit  
**Code changed by this review:** none

This document reviews the implementation at the reviewed commit. It marks each area as **IMPLEMENTED**, **PENDING**, **NOT IMPLEMENTED** or **BLOCKED**, and lists the evidence for each status.

---

## 1. Snapshot at review time

| Item | State |
|---|---|
| Working tree | Clean, except one untracked runtime image: `backend/src/document_generators/attachments/73b2a9d3e8da4407a2fd711282aa27a9.jpeg` |
| Local branch vs `origin/develop` | Same commit (`419a51c5`); 0 ahead, 0 behind |
| Local branch vs `origin/feature/ai-intent-2` | 8 commits ahead; the remote feature branch is stale |
| Permanent Delete commit | `33dcceea`, merged by `8e27f1ad` (PR #66) |
| Newer merged work | Gate 2 recipient choice (`d92dda2b`), document naming/preview (`ff208bb5`), merged by `419a51c5` (PR #68) |
| Migrations in tree | `001`–`020`; numbers `016` and `017` are each used twice |
| Local development database | 22 migration rows, applied through `020_workflow_template_permanent_delete.sql` (read-only check) |
| Git operations performed | None; nothing staged, committed, pushed or reset |

The earlier task reports said the work was uncommitted and migrations `018`–`020` were not applied. That is **no longer true**. The work is committed and merged, and the local database has the migrations.

Work after `419a51c5` — the P2 remediation and the single-file intake change — is on
`49c4a5be` plus the current working tree. This review does not cover it, so read every
"IMPLEMENTED" line as a statement about `419a51c5` only.

---

## 2. Checks run for this review

### 2.1 Backend

| Command | Result |
|---|---|
| `pytest tests/workflow tests/audit tests/security -q` | **1102 passed, 1 failed**, 4 warnings, 156.85 s |
| The failing test alone | **1 passed**, 1.62 s |
| Full suite: `pytest tests -q` | **1697 passed, 0 failed**, 4 warnings, 127.71 s |

Failing test in the subset run:

```text
tests/workflow/integration/test_auto_draft.py::test_a_later_request_that_matches_the_draft_passes_its_validation
src/workflow/start_guard.py:85: WorkflowError
This operator already has an active run of this workflow.
```

The same test passes alone and passes in the full suite. The failure depends on test order or shared database state. It is a **test isolation problem**, not a reproducible product failure in the full suite. It still needs a fix so that the focused suite is trustworthy.

### 2.2 Dashboard

| Command | Result |
|---|---|
| `npx vitest run` | **21 files, 177 tests passed** |
| `npx tsc -b` | exit 0 |
| `npm run build` | exit 0, 90 modules; one chunk of 665.27 kB (gzip 165.04 kB) |

The 665.27 kB chunk keeps the existing Vite chunk-size warning.

### 2.3 Repository hygiene

| Command | Result |
|---|---|
| `git diff --check` | clean (exit 0) |

---

## 3. Implemented

### 3.1 Permanent Delete — complete

**Status: IMPLEMENTED and tested.**

| Layer | Implementation | Evidence |
|---|---|---|
| Route | `DELETE /api/templates/{id}/permanent` | `backend/src/workflow/routes.py` |
| Permission | `template:delete`, server-enforced | `routes.py`, `backend/src/security/models.py` |
| Service | `TemplateService.permanent_delete()` | `template_service.py` |
| Repository | `permanent_delete(lineage_id)`, `lock_lineage_rows()`, `active_executions()` | `template_repo.py` |
| Migration | `020_workflow_template_permanent_delete.sql` | historical ids, nullable live reference, `ON DELETE SET NULL`, narrow grant |
| Audit | `TEMPLATE_DELETED` with `template_id`, `lineage_id`, `reason_code` | `backend/src/audit/catalogue.py` |
| Dashboard | `permanentDeleteTemplate()` client call, menu action, separate destructive confirmation | `dashboard/src/api/client.ts`, `WorkflowsView.tsx`, `WorkflowTable.tsx` |
| Tests | 11 integration tests plus route success/403 tests and dashboard confirmation tests | `test_template_permanent_delete.py`, `test_api_routes.py`, `WorkflowsView.permanentDelete.test.tsx` |

Behaviour verified by code reading and tests:

- One deletion removes **all versions of one lineage**; a different lineage with the same name is not touched.
- The operation is one transaction: lifecycle lock, lineage row locks, active-run check, audit write, physical delete.
- Active (`RUNNING` or `PAUSED`) runs return 409 and are unchanged.
- Completed, failed, rejected and cancelled runs do not block deletion.
- Archived workflows follow the same rule.
- Execution rows remain. `template_id` becomes `NULL`; `historical_template_id` and `template_lineage_id` keep the original identity.
- Step runs, checkpoints, generated documents, attachments and Audit rows are kept.
- A repeated delete returns 404.
- A caller without `template:delete` gets 403. Admin and Operator have the permission; Auditor does not.

### 3.2 Stable workflow identity and versioning — complete

**Status: IMPLEMENTED.**

- `workflow_templates.lineage_id` (migration `019`) is the logical workflow identity.
- Existing rows each received their own id; same-name rows were never merged.
- `create_version` inherits the source lineage and adds `version + 1`.
- The dashboard groups the list by `lineageId` and opens the highest version.
- Approved templates stay immutable (decision D6). A change creates a new `PENDING` version.
- Drafts are edited in place; a rejected draft returns to review.

### 3.3 Archive — complete

**Status: IMPLEMENTED.**

- Migration `018` adds `archived_at` and `archived_by`.
- Archive sets the whole lineage archived and inactive, but deletes nothing.
- Archived workflows are shown in a separate view.
- Archive blocks start, edit, approve, reject, activate, version and soft deactivation; Permanent Delete remains available for an archived workflow.

### 3.4 Start Node and duplicate-start guard — implemented, decisions pending

**Status: IMPLEMENTED; owner decisions PENDING.**

- `POST /api/instances` requires `workflow:start`.
- `start_guard.py` accepts one active manual run per operator per template version.
- It uses a transaction-scoped advisory lock, the active-run lookup and the insert in one transaction.
- A refused start returns 409 with the active instance id and status, and writes no audit event and no state change.
- The editor has a Start action for an approved, active, saved workflow, and shows the 409 conflict.

The Security, Audit and Workflow decisions for this design are still **PENDING**. See section 5.

### 3.5 Execution engine and crash safety — complete

**Status: IMPLEMENTED.**

- Two fixed engine gates, Gate 1 and Gate 2, are never template steps.
- Sequential step execution, PostgreSQL checkpoints, restart recovery, pause at gates and intake, resume, cancel and failure handling are present.
- Run leases and checkpoint fencing were added by migrations `016_workflow_run_leases.sql` and `017_workflow_checkpoint_fence.sql`, with `lease_repo.py` and `fenced_saver.py`.
- A closed run records one terminal event; cancel and failure cannot both win.
- Template hash checks protect Gate 1 approval against a modified working copy.

### 3.6 AI intent and selection conditions — implemented, flag off

**Status: IMPLEMENTED; not active by default.**

- Matching uses only active, `APPROVED` templates, with strict JSON and a token-score fallback.
- AI drafting, clarification, one-run use and `PENDING` state are present.
- Selection conditions (`logic_condition` with `mode = "selection"`) have a shared safe evaluator, structural rules, pre-match enforcement and trigger-first enforcement.
- Selection is gated by `SELECTION_CONDITIONS_ENABLED`, default **off**.
- A change to the flag needs an application restart because the setting is cached.

### 3.7 OCR, OOXML and untrusted intake — complete

**Status: IMPLEMENTED.**

- Image header checks, pixel caps, decompression-bomb handling, bounded upscaling and stable error codes.
- Document and sender text are wrapped in a single untrusted-data boundary before any model prompt.
- OOXML (`.docx`, `.xlsx`) readers have tests; OCR reliability, language handling and low-confidence reporting are covered.
- Tesseract 5.4.0 is installed locally. The `msa` language pack is absent and returns `OCR_LANGUAGE_UNAVAILABLE` by design.

### 3.8 Documents — complete, one audit gap

**Status: IMPLEMENTED; one audit gap PENDING.**

- Generated documents now get request-specific names: AI title when present, otherwise the request text, with a user `filenamePattern` taking priority.
- Names are sanitised and length-limited.
- Documents view supports preview and delete.
- Preview reads the document without writing an audit row.
- Delete removes the row and file and calls `DOCUMENT_DELETED`.
- Download, upload, test generation and generation failure are audited.
- **Gap:** `DOCUMENT_DELETED` is not in the Audit catalogue, so the delete leaves **no audit row**; the route only writes a `audit.mapping_pending` warning. See section 4.1.

### 3.9 Gate 2 recipient choice — complete

**Status: IMPLEMENTED.**

- Gate 2 can show and accept a human-chosen recipient.
- The reviewer's choice overrides the AI suggestion and is checked against the whitelist.
- Audit records `destination_mode` (`AI_DECIDED` / `MANUAL` / `MIXED`) and `recipient_changed_by_human`.
- Raw recipient addresses are not written to Audit; a hash is used.
- Tests: `test_recipient_choice.py` (174 lines) and `RunDetail.test.tsx`.

### 3.10 Delivery ledger — backend complete, UI absent

**Status: IMPLEMENTED (backend); NOT IMPLEMENTED (dashboard).**

- Durable `workflow_deliveries` ledger with stable id, atomic claim, bounded retries.
- States: `PENDING`, `ATTEMPTING`, `DELIVERED`, `FAILED`, `UNCERTAIN`.
- API: `GET /api/instances/{id}/deliveries` and a resolve route.
- Delivery stays simulated when no integration credential is configured.
- The dashboard has a Gate 2 delivery preview but **no ledger panel** for delivery outcomes.

### 3.11 Audit and security — complete for Permanent Delete

**Status: IMPLEMENTED.**

- `TEMPLATE_DELETED` is in the action enum, event-type map, required details map and tests.
- `docs/audit/README.md` and `docs/audit/AUDIT_MODULE_PLAN.md` list the action and its three details.
- `template:delete` is in the permission matrix and tests.
- Audit rows are append-only and hash-chained; the permanent delete writes inside the delete transaction.

### 3.12 Dashboard — complete for the reviewed workflows

**Status: IMPLEMENTED.**

- Workflow list grouped by lineage, archived view, review panel, version history.
- Editor create/version/start/archive states.
- Distinct confirmation dialogs: deactivate, archive, permanent delete.
- Permanent Delete copy states that definitions are removed and history is kept, and that it cannot be undone through the interface.
- Runs view, Gate 1/Gate 2 decisions, intake upload, documents preview/download/delete.
- Permission-gated actions; Auditor sees no mutation controls.
- 177 dashboard tests pass; typecheck and production build pass.

### 3.13 Documentation and approvals — created, one metadata gap

**Status: IMPLEMENTED (records exist).**

- `WORKFLOW_PERMANENT_DELETE_APPROVAL.md` records the approved contracts.
- `PHASE3A_OWNER_DECISIONS.md` records the open Start Node decisions.
- `WORKFLOW_EDITING_HANDOVER.md` explains lineage, versioning and the D6 limit.
- `AUDIT_HANDOVER_DOCUMENT_ACTIONS.md` describes the missing document audit actions.

The Permanent Delete approval record has no owner names, dates or original decision references. The file says they were "not supplied" and must not be invented, which is correct, but the record is incomplete for a formal audit.

---

## 4. Pending

"Pending" means the code exists but an action, approval or verification is still missing.

### 4.1 P1 — Generated document delete writes no Audit row

**Status: PENDING (audit gap).**

- `backend/src/workflow/document_routes.py` calls `DOCUMENT_DELETED`.
- `backend/src/audit/catalogue.py` has no `DOCUMENT_DELETED` action.
- The fallback `_audit` catches the `ValueError` and calls `log_pending_mapping`.
- Result: the delete succeeds, the file and row are removed, and no `audit_events` row is written.
- No test mentions `DOCUMENT_DELETED`.
- The exact fix is already written in `docs/workflow/AUDIT_HANDOVER_DOCUMENT_ACTIONS.md` section 2. The Audit module is owned by another team, so the catalogue change is theirs to apply.

**Risk:** an operator can delete a generated document with no audit evidence. This conflicts with the module's audit-completeness goal.

### 4.2 P1 — Focused test suite is order-dependent

**Status: PENDING (test isolation).**

- `tests/workflow tests/audit tests/security` gives 1 failed / 1102 passed.
- The failing test passes alone and in the full suite.
- The error comes from the duplicate-start guard, so an earlier test likely leaves an active run for the same operator and template, or the fixtures share an operator id.
- The product behaviour may be correct; the test setup is not isolated.

**Action:** make the operator or template unique per test, or clean active runs in the fixture. Do not weaken the guard to make the test pass.

### 4.3 P1 — Start Node owner decisions

**Status: PENDING (approvals).**

`docs/workflow/PHASE3A_OWNER_DECISIONS.md` records these as pending with no named approval:

| Decision | Owner | State |
|---|---|---|
| Duplicate-start predicate and advisory-lock design | Security | PENDING |
| No audit event on a refused duplicate start | Audit | PENDING |
| `web_form` → `WEB_FORM` source mapping | Audit | PENDING |
| Stale `RUNNING` keeps blocking until cancelled | Workflow | PENDING |
| Start action stays in the editor header | Workflow | PENDING |
| Manual Start and case input | Workflow | PENDING |
| Partial unique index on active manual runs | Workflow + database | PENDING |

The database investigation found 0 duplicate active groups, so the index is possible. No migration or index was created.

### 4.4 P1 — Permanent Delete approval metadata

**Status: PENDING (documentation).**

The record is approved by user confirmation, but it has no named Workflow, Audit, Security or Database owner, no approval dates and no decision references. These are explicitly marked "not supplied". They must be collected, not guessed.

### 4.5 P2 — Document preview is not audited

**Status: PENDING (optional).**

- `GET /api/documents/generated/{id}/preview` returns document text and writes no audit row.
- Download is audited, so preview is the same kind of read.
- The proposed action is `DOCUMENT_PREVIEWED`; it needs catalogue, detail-model and route changes. No preview text or file name may be logged.

### 4.6 P2 — Duplicate migration numbers

**Status: PENDING (hygiene).**

The migrations directory contains:

```text
016_instance_ai_decision.sql
016_workflow_run_leases.sql
017_instance_working_copy_revision.sql
017_workflow_checkpoint_fence.sql
```

The runner sorts by filename, so the order is deterministic today. Both shared numbers were already applied to the local database. Renaming applied migrations is unsafe because `schema_migrations` stores the filename. Record the exception and continue from `021`; do not renumber files that are already applied.

### 4.7 P2 — Delivery ledger has no dashboard panel

**Status: PENDING (UI).**

The backend API exists, but `dashboard/src` has no call to `/deliveries`. Operators cannot see `DELIVERED`, `FAILED` or `UNCERTAIN` rows outside the Audit trail.

### 4.8 P2 — Manual pause is not available

**Status: PENDING / partial by design.**

Runs pause only at Gate 1, Gate 2 and file intake. There is no `POST /pause` route and no pause button. The runs screen offers cancel and gate responses. Treat this as a product gap, not a bug, until a Workflow owner asks for manual pause.

### 4.9 P2 — Stale documentation

**Status: PENDING (documentation).**

Several documents still describe an older state:

- `PROGRESS.md` says the backend suite is 1158 tests and migrations stop at 014.
- `WORKFLOW_EDITING_HANDOVER.md` says migration 018 has not been applied to the development database; it has.
- The same documents say the work is uncommitted; it is committed and merged.
- `PROGRESS.md` says there are no duplicate migration numbers; there are.

The review document is the current source for these facts. The old documents should be corrected or marked historical.

### 4.10 P3 — Repository cleanup

**Status: PENDING (owner approval).**

- Unreferenced dashboard files: `api/nodes.ts`, `lib/nodeCatalog.ts`, `StepNode.tsx`, `NodeSettingsFields.tsx`, `AIGeneratorChatModal.tsx`.
- Duplicate `DocumentError` classes in `document_engine.py` and `documents.py`.
- Tracked dependency trees `venv/` and `.venv/`.
- Root artifacts and deleted guides that are still tracked.
- One untracked runtime attachment in `backend/src/document_generators/attachments/`.

### 4.11 P3 — Live integrations are not verified

**Status: PENDING (environment).**

| Capability | State |
|---|---|
| Gmail live send | Not verified; tests use mocks/simulation |
| Telegram live send | Not verified; tests use mocks/simulation |
| Google sign-in | Needs the external gateway; no authenticated UI flow in a stock setup |
| Live Ollama generation | Not verified in this review |
| Tesseract OCR | Installed locally (`eng`, `osd`); `msa` absent |
| WeasyPrint | Native libraries absent; PDF uses the ReportLab fallback |

### 4.12 P3 — Dashboard bundle size

**Status: PENDING (performance).**

The production build emits one 665.27 kB chunk and the Vite warning. This is not a correctness issue.

---

## 5. Not implemented or blocked

| Item | Status | Reason |
|---|---|---|
| Edit an approved template in place | **BLOCKED** | Decision D6 makes approved templates immutable. `PUT` returns 409; a change creates a new version. Tests enforce this. |
| Replace or delete one old version while keeping the lineage | **NOT IMPLEMENTED** | Only Permanent Delete of the whole lineage exists. Editing history is not a supported operation. |
| Restore an archived workflow | **NOT IMPLEMENTED** | Migration 018 defines archive as one-way for now; a restore route needs a Workflow and Audit decision. |
| `web_form` → `WEB_FORM` source mapping | **BLOCKED** | Pending Audit owner approval; it changes an audit-visible source and one test. |
| Partial unique index on active manual runs | **NOT IMPLEMENTED** | Pending Workflow and database owner approval; no migration written. |
| Selection conditions active by default | **NOT IMPLEMENTED (intentional)** | Implemented behind `SELECTION_CONDITIONS_ENABLED`, default off. |
| Manual pause | **NOT IMPLEMENTED** | No route and no UI. |
| Delivery ledger dashboard panel | **NOT IMPLEMENTED** | Backend API exists; no UI caller. |
| `DOCUMENT_DELETED` audit action | **NOT IMPLEMENTED (Audit owner)** | Route calls it; catalogue rejects it; no row is written. |
| `DOCUMENT_PREVIEWED` audit action | **NOT IMPLEMENTED (optional)** | Preview is unaudited. |
| Notification backend | **NOT IMPLEMENTED by design** | Notification steps are simulated; the dashboard derives notices from runs and templates. |
| Authentication without the external gateway | **NOT IMPLEMENTED in this environment** | The stock dashboard cannot complete a real sign-in; earlier browser checks used locally minted sessions. |

---

## 6. Code review findings

### 6.1 Strengths of the Permanent Delete implementation

1. **Lock order is consistent.** Every lifecycle write takes the lineage advisory lock first, then row locks. Start takes the same lineage lock and re-reads the template, so start and delete serialize in one order.
2. **The delete is atomic with its audit row.** Both use the same transaction; a failure removes neither.
3. **The delete is correctly scoped.** `DELETE ... WHERE lineage_id = %s` cannot touch another same-name lineage.
4. **History is preserved by design.** Only the live FK is cleared. Historical ids are `NOT NULL` and backfilled.
5. **The privilege is narrow.** The migration grants `DELETE` only on `workflow_templates`; execution and Audit tables get none.
6. **Failure contracts are right.** 403 for permission, 404 for missing or repeated delete, 409 for active runs, 200 with a result body for success.
7. **Tests cover the hard cases.** Lineage scope, same-name isolation, archived workflows, paused/intake/running blocking, completed/failed history, documents, attachments, step runs, checkpoints, audit, repeat delete and races.
8. **The UI confirmation is distinct.** It names the workflow, says every version is removed, says history stays, and says it cannot be undone through the interface.

### 6.2 Findings

| # | Severity | Finding | Action |
|---|---|---|---|
| 1 | **High** | Generated document delete writes no audit row because `DOCUMENT_DELETED` is absent from the catalogue. | Audit owner adds the action and details; add a test that asserts one row. |
| 2 | **Medium** | The focused backend suite fails one auto-draft test because of order or shared state; the full suite passes. | Isolate the test data. Do not change the start guard. |
| 3 | **Medium** | Duplicate migration numbers `016` and `017`. The runner is deterministic but the naming is ambiguous. | Keep the applied files; start the next migration at `021`; record the exception. |
| 4 | **Medium** | The approval record for Permanent Delete has no owner names, dates or references. | Collect them through the normal approval process; leave "not supplied" until then. |
| 5 | **Medium** | `PROGRESS.md` and the editing handover are stale about test counts, migration state and commit state. | Correct them or mark them historical. |
| 6 | **Low** | Document preview is unaudited. | Add `DOCUMENT_PREVIEWED` if the Audit owner agrees; never log text or file name. |
| 7 | **Low** | No dashboard for the delivery ledger. | Add a run-level deliveries panel when a UI owner asks for it. |
| 8 | **Low** | Two `DocumentError` classes and dead dashboard files. | Remove or unify with owner approval. |
| 9 | **Low** | 665.27 kB production chunk. | Split the bundle in a separate performance task. |
| 10 | **Info** | `selectionConditions` and `selectionConditionsConfigured` report the same runtime value. | Known and accepted; the "configured but not enforced" state is no longer reachable. |

### 6.3 Review limits

- I did not change any code, test, migration, data or Git state.
- I did not repeat the earlier browser walkthrough. The earlier permanent-delete browser evidence exists, but this review did not re-run it.
- I did not call Gmail, Telegram, Google, Ollama or Tesseract for a live end-to-end run.
- I did not apply or roll back any migration. The migration state above is a read-only query.
- I did not review the Audit module's internals beyond the catalogue, permission and persistence contracts used by the Workflow Module.

---

## 7. Overall assessment

| Area | Status |
|---|---|
| Permanent Delete end-to-end | **COMPLETE** |
| Template lineage, archive and versioning | **COMPLETE** |
| Start Node duplicate guard | **COMPLETE, approvals pending** |
| Execution engine, recovery, leases and fencing | **COMPLETE** |
| AI intent and selection conditions | **COMPLETE, flag off** |
| OCR/OOXML intake hardening | **COMPLETE** |
| Documents (naming, preview, delete) | **COMPLETE, delete audit missing** |
| Gate 2 recipient choice | **COMPLETE** |
| Delivery ledger backend | **COMPLETE** |
| Delivery ledger dashboard | **NOT IMPLEMENTED** |
| Audit completeness for documents | **PENDING** |
| Formal owner approvals | **PENDING** |
| Live provider verification | **PENDING** |
| Repository cleanup | **PENDING** |

The Workflow Module is functional and the Permanent Delete feature is complete. It is not "done" for release because one user action (generated document delete) has no audit evidence, the focused test suite is not deterministic, and several owner decisions and approvals are still open.
