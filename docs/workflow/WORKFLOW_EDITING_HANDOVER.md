# Workflow Editing — Technical Handover

**Module:** Workflow (template store and editor)
**Audience:** another CASE module owner who integrates with workflow templates
**Status:** accurate description of the current working tree on `feature/ai-intent-2`
**Date:** 2026-12-13

> **Read this first.** The change request said: "when a user edits an existing
> workflow, update the current workflow directly instead of creating a new
> version or a separate workflow." The code does **not** do that for an approved
> workflow, and it must not without a Workflow owner decision. Approved
> templates are immutable (UNIFICATION_PLAN decision D6).
>
> What the code does:
> - A draft (PENDING or REJECTED) is updated **in place**: same `template_id`,
>   same version row, no new row.
> - An approved template is **not** overwritten. A change creates version + 1 as
>   a new row under the same **lineage**, exactly as D6 requires.
> - The workflow list now shows one entry per lineage instead of one entry per row,
>   so a new version no longer looks like a separate workflow.
>
> In-place editing of an approved version is **not implemented** and is blocked
> on a lifecycle decision. It is marked as such throughout this document.

---

## 1. Scope and sources inspected

Frontend:
- `dashboard/src/features/workflows/WorkflowEditor.tsx`
- `dashboard/src/features/workflows/useWorkflowData.ts`
- `dashboard/src/features/workflows/WorkflowsView.tsx`
- `dashboard/src/features/workflows/components/list/WorkflowTable.tsx`
- `dashboard/src/api/client.ts`
- `dashboard/src/api/types.ts`
- `dashboard/src/App.tsx`

Backend:
- `backend/src/workflow/routes.py`
- `backend/src/workflow/template_service.py`
- `backend/src/workflow/template_repo.py`
- `backend/src/workflow/schemas.py`
- `backend/src/workflow/instance_service.py` (working-copy save path only)
- `backend/src/workflow/rules.py` (business-rule validation)

Database:
- `backend/migrations/005_workflow_tables.sql`
- `backend/migrations/006_workflow_instances.sql`
- `backend/migrations/018_workflow_template_archive.sql` (new column used by every template read; see §4.4)

Tests:
- `dashboard/src/features/workflows/WorkflowEditor.test.tsx`
- `dashboard/src/features/workflows/useWorkflowData.test.ts`
- `backend/tests/workflow/integration/test_template_lifecycle.py`
- `backend/tests/workflow/integration/test_template_integrity.py`
- `backend/tests/workflow/integration/test_template_version_concurrency.py`
- `backend/tests/workflow/integration/test_api_routes.py`
- `backend/tests/workflow/integration/test_working_copy_edit.py`

---

## 2. Previous behaviour

### 2.1 Editing an approved workflow

1. The user opens the workflow in `WorkflowEditor`. `templateId` starts from the
   `workflowId` prop, and the editor loads the row with
   `GET /api/templates/{id}`.
2. `isApproved` is true, so the header button reads **“Create new version”**.
   Clicking it calls `createVersionFromCanvas()`.
3. That function calls `POST /api/templates/{id}/versions`, then
   `PUT /api/templates/{newId}` with `{ name, steps }` to carry the canvas edits
   into the new draft.
4. Backend `TemplateService.create_version` inserts a **new row** in
   `workflow_templates`: new `template_id`, `version = old + 1`,
   `based_on_version = old version`, `review_status = PENDING`,
   `is_active = false`. It also inserts a new PENDING row in `template_reviews`.
   The approved row is not written.
5. `WorkflowEditor` sets `templateId` to the new row and calls
   `onTemplateIdChange`, so `App.tsx` updates `editingWorkflowId` and the URL.
   The editor reloads the new row.

So the approved version was retained correctly. The old row, its id, its review
history and its runs all stayed.

### 2.2 Why it looked like a separate workflow

`useWorkflowData` mapped the template list one-to-one:

```ts
templates.map((template) => ({ id: template.templateId, ... }))
```

Every version row became its own row in the Workflows table. After editing an
approved workflow, the list held:

- the old active version (same name, version 1), and
- the new PENDING version (same name, version 2).

Two rows with the same name, no version label. To a user this is a new
workflow, even though the backend only added a version.

There was no insert into an “unrelated” template: the new row shared the name
and was linked by `based_on_version`. The duplicate impression was a display
problem.

---

## 3. New behaviour

### 3.1 Implemented

| Situation | What happens now | Endpoint |
|---|---|---|
| Edit a PENDING draft | Same row is updated in place. `template_id`, `version` and `origin` are unchanged. | `PUT /api/templates/{id}` |
| Edit a REJECTED draft | Same row is updated in place and a new PENDING review row is added so it returns to the queue. | `PUT /api/templates/{id}` |
| Edit an APPROVED manual template | Approved row is untouched. A new PENDING version row is created under the same lineage, then the canvas edits are saved into it. | `POST /{id}/versions` then `PUT /{newId}` |
| Edit an AI-drafted template | Provenance `AI_DRAFTED` is preserved; the draft stays PENDING and inactive until a person approves it. | `PUT /api/templates/{id}` |
| Edit a run at Gate 1 (working copy) | Only that run's steps change. The template is never written. | `PUT /api/instances/{id}/steps` |

The workflow list now shows one entry per logical workflow:

- `groupTemplatesByLineage` in `useWorkflowData.ts` groups rows by the stored
  `lineageId`.
- The entry opens the **highest version** row (`newestVersionOf`).
- The description shows `v2 of 2` when a second version exists.
- Archived rows are loaded separately and never mix into the normal list.
- After saving a new version, `onTemplateIdChange` points the editor and URL at
  the new version id. Reopening the list still shows one entry.

Execution history is unaffected: each `workflow_instances` row keeps its own
`steps` snapshot, `template_name` and `template_version`.

### 3.2 Not implemented, or blocked

| Requested behaviour | State | Reason |
|---|---|---|
| Update an approved template row in place | **Blocked** | D6: an approved template is immutable. `TemplateService.update` returns 409 for APPROVED. Tests `test_an_approved_manual_template_cannot_be_edited_in_place` and `test_an_approved_ai_draft_cannot_be_edited_in_place` enforce it. |
| “No new version is created” when editing an approved workflow | **Blocked** | Same D6 decision. Would also break template-hash provenance and old-run links. |
| Delete or replace the previous approved version | **Blocked** | Old runs and audit records reference that version. |
| A stable logical-workflow id in the database | **Implemented** | `lineage_id` (migration 019). See §3.3. |
| Correct grouping when two unrelated workflows share a name | **Implemented** | Grouping uses `lineageId`, never the name. See §3.3. |

### 3.3 Stable logical identity: `lineage_id`

`workflow_templates.lineage_id` (migration 019) is the logical workflow id.
Two rows share a lineage only when one was created as a version of the other.

- Every existing row received its own id during the migration. Same-name rows
  are never merged, because the data cannot prove they are versions.
  Consequence: an old version chain is not re-grouped; only new versions share
  a lineage.
- A new independent workflow gets a new id; `create_version` inherits the
  source row's id.
- Version history, next-version numbers, deactivation and archive are scoped by
  lineage. The name is no longer used for identity.
- Renaming a version does not change its lineage.
- Archive locks the lineage rows before it writes, so a concurrent version
  cannot leave an unarchived sibling.
- The dashboard groups rows by `lineageId` and falls back to `templateId` only
  when an old server response omits the field.

Migration 019 must be applied before the template routes can run.

---

## 4. Technical integration details

### 4.1 Save flow, end to end

```
User clicks Save
  └─ WorkflowEditor save button
       editingRun ? saveWorkingCopy()
       : isApproved ? createVersionFromCanvas()
       : save()

save()
  payload = { name, steps: stepsFromGraph(nodes, edges) }
  templateId ? PUT /api/templates/{templateId}
             : POST /api/templates
  → response { template }
  setTemplate, setTemplateId, setDirty(false)
  onTemplateIdChange only when a NEW template was created

createVersionFromCanvas()
  POST /api/templates/{templateId}/versions   → new PENDING row
  PUT  /api/templates/{newId} { name, steps }
  setTemplateId(newId); onTemplateIdChange(newId)  → URL + reload

saveWorkingCopy()
  PUT /api/instances/{instanceId}/steps { steps }
  → run-only revision; template untouched
```

Editor state rules:
- `isNew = !editingRun && (!workflowId || workflowId === "new")`.
- `templateId` is initialised from `workflowId` and never replaced except by a
  create or a version create.
- The loading effect runs on `[templateId]`, so a changed id reloads the row.
- `isArchived` disables Save, version creation, rename and Start.

### 4.2 Frontend contracts

Components and hooks:
- `WorkflowEditor` — canvas, load, save, version, start, archived state.
- `useWorkflowData` — list load, grouping, mutations, notices.
- `WorkflowsView` — filters, archive/deactivate confirmations, review panel.
- `WorkflowTable` — rows, status toggle, action menu.
- `App.tsx` — `editingWorkflowId` state; `onTemplateIdChange` rewrites the path.

API client (`dashboard/src/api/client.ts`):

| Function | Request |
|---|---|
| `getTemplate(id)` | `GET /api/templates/{id}` → `{ template }` |
| `createTemplate({name, steps})` | `POST /api/templates` → `{ template }` |
| `updateTemplate(id, {name?, steps?})` | `PUT /api/templates/{id}` → `{ template }` |
| `createTemplateVersion(id, name?)` | `POST /api/templates/{id}/versions` → `{ template }` |
| `listTemplates({origin?, status?, is_active?, archived?})` | `GET /api/templates` → `{ templates }` |

`Template` fields used by the editor: `templateId`, `lineageId`, `name`, `version`, `steps`,
`origin`, `isActive`, `reviewStatus`, `templateHash`, `basedOnVersion`,
`reviews`, `archivedAt`, `archivedBy`.

Every response is camelCase. Errors are
`{ "error": { "code", "message", "details" } }`.

### 4.3 Backend contracts

**Update a template (draft only)**

- `PUT /api/templates/{template_id}`
- Permission: `template:edit`
- Body: `UpdateTemplateRequest`
  ```json
  { "name": "optional, 1-200 chars", "steps": "optional, non-empty array" }
  ```
  At least one field is required.
- Service: `TemplateService.update`
- Steps:
  1. `SELECT … FOR UPDATE OF t` on the row.
  2. 404 if missing; 409 if `reviewStatus = APPROVED`; 409 if archived.
  3. Structural and business-rule validation (`rules.py`).
  4. Recompute the canonical hash (canvas position and editor wiring excluded).
  5. `UPDATE workflow_templates SET name, steps, template_hash, updated_at`
     on the **same row**.
  6. If the draft was REJECTED, insert a new PENDING review row.
  7. Audit `TEMPLATE_UPDATED` with `template_id`, `template_version`,
     `previous_hash`, `template_hash`, `changed_fields`.
- Response: `200 { "template": Template }`.

**Create a new version**

- `POST /api/templates/{template_id}/versions`
- Permission: `template:edit`
- Body: optional `{ "name": string }`
- Service: `TemplateService.create_version`
- Steps:
  1. Lock the source row; require `APPROVED`; refuse if archived.
  2. Advisory lock on the name (`pg_advisory_xact_lock(hashtext(name))`).
  3. `next_version = MAX(version) + 1` for that lineage.
  4. Refuse if the source is not the latest version (409 with `latestVersion`).
  5. Insert a new row: `version + 1`, the source lineage id, `based_on_version`,
     copies the source steps, PENDING, inactive. The name defaults to the source
     name but is only a label. Insert a PENDING review row.
  6. Audit `TEMPLATE_CREATED` with `based_on_version`.
- Response: `201 { "template": Template }` (the new row).

**Read**

- `GET /api/templates/{id}` — permission `template:read`.
- `GET /api/templates/{id}/versions` — all rows with the same lineage, newest
  first.

Error shapes:
- `404 NOT_FOUND` — unknown template id.
- `409 CONFLICT` — approved template edited in place, archived template,
  non-approved source for a version, stale source.
- `422 VALIDATION_ERROR` — bad body; `details.structural` and
  `details.businessRules` name the failing rules.

Authorization is enforced by `require_permission` on the server. Hiding a button
in the UI is never the control.

### 4.4 Database

`workflow_templates` (migration 005, plus additive columns):

| Column | Meaning |
|---|---|
| `template_id UUID PK` | One row = one version. Stable for that row. |
| `lineage_id UUID NOT NULL` | Logical workflow id shared by its versions (migration 019). |
| `name TEXT` | Display name. **Not unique**, and not identity. |
| `version INTEGER` | 1..n within a lineage. |
| `steps JSONB` | Executable steps for this version. |
| `origin` | `MANUAL` or `AI_DRAFTED`. Preserved on edit. |
| `is_active BOOLEAN` | One active version per lineage (enforced in code). |
| `template_hash TEXT` | Canonical SHA-256 of the content. |
| `based_on_version INTEGER` | Set only on a version created from an approved row. |
| `archived_at`, `archived_by` | Archive flag (migration 018). |

- Draft edit: `UPDATE` on the same row. `template_id` unchanged, `version`
  unchanged, no new row.
- Approved edit: `INSERT` a new row. Old row unchanged. New `template_id`.
- `template_reviews` gets a new row per review; `ON DELETE CASCADE` from the
  template.
- `workflow_instances.template_id` has `ON DELETE RESTRICT` and stores its own
  `template_name`, `template_version` and `steps` snapshot. Editing or
  versioning never changes a run.
- Audit rows reference `template:<id>` as text. No foreign key. They survive
  template changes.

Important operational note: every template read now selects `archived_at`.
Migration `018_workflow_template_archive.sql` must be applied before the backend
can serve any `/api/templates` route. Until then those routes fail with an
undefined-column error. The migration has not been applied to the development
database.

---

## 5. Lifecycle and compatibility

| Case | Behaviour |
|---|---|
| PENDING AI draft | Editable in place. `origin = AI_DRAFTED` and PENDING/inactive are preserved. Approval is still required before it can run. |
| APPROVED manual template | Frozen. A content change creates version + 1 (PENDING, inactive). The old version stays active until the new one is approved. |
| Active workflow | A new version is PENDING and inactive, so the active version keeps running and keeps serving the matcher. |
| Archived workflow | All edit, approve, reject, activate, deactivate, version and start routes return 409. The editor shows ARCHIVED and disables Save. |
| Existing executions | Unchanged. The run uses its own snapshot. A version change never rewrites a run. |
| Concurrent editing | `update` locks the row (`FOR UPDATE`). Last writer wins within the lock; no lost insert. |
| Concurrent version creation | Advisory lock per lineage plus a latest-version check: one unique version number, and a stale source gets 409 instead of a branch. |
| Working copy (Gate 1 edit) | `PUT /api/instances/{id}/steps` only. Server checks the revision; the template is never written. |
| Repeated Save | Draft: same row updated. Approved: the button is a version action, and a second click on the same approved row creates another version (guarded by the latest-version check if one already exists). |

Requires approval before change:
- **Workflow owner:** reversing D6 to allow in-place edits of approved
  templates, and adding a stable lineage id.
- **Audit owner:** any new audit semantics for in-place approved edits. The
  current `TEMPLATE_UPDATED` details assume a draft (`previous_hash`,
  `template_hash`, `changed_fields`); approved in-place editing would need a
  review of provenance and hash locking.
- **Security owner:** none for this change. `template:edit` is unchanged.

No audit event was added or changed by this work.

---

## 6. Tests and verification

Backend (real PostgreSQL, `case_test_workflow`):

| Test | Verifies |
|---|---|
| `test_template_lifecycle.py::test_a_manual_template_is_edited_while_pending_then_approved_and_activated` | A draft is updated in place, keeps its id and version, then is approved. |
| `test_template_lifecycle.py::test_a_new_version_increments_and_preserves_the_approved_row` | New version number, old approved row untouched. |
| `test_template_lifecycle.py::test_an_existing_run_keeps_the_template_version_it_started_with` | Run keeps its version snapshot. |
| `test_template_integrity.py::test_an_approved_manual_template_cannot_be_edited_in_place` | `PUT` on an approved row returns 409. |
| `test_template_integrity.py::test_an_approved_ai_draft_cannot_be_edited_in_place` | Same for an approved AI draft. |
| `test_template_integrity.py::test_a_new_manual_version_waits_for_review_and_keeps_the_old_one` | New version is PENDING and the old row is intact. |
| `test_template_integrity.py::test_an_existing_run_keeps_its_snapshot_after_a_new_version` | A new version does not alter an existing run. |
| `test_template_version_concurrency.py::test_two_concurrent_versions_produce_one_new_row_with_a_unique_number` | Advisory lock gives unique version numbers. |
| `test_template_version_concurrency.py::test_a_stale_source_version_is_refused_instead_of_branching_history` | Stale source gets 409, no history branch. |
| `test_api_routes.py::test_create_get_list_versions_activate_and_deactivate_a_template` | HTTP contract for create, list, detail, versions, approve, in-place edit refusal, deactivate. |
| `test_route_contracts.py::test_create_version_returns_the_next_version_waiting_for_review` | Version response shape and status. |
| `test_working_copy_edit.py` (3 tests) | Run-only edits; template untouched; business rules still apply. |

Dashboard:
- `WorkflowEditor.test.tsx`
  - `creates a new version from an approved template and saves into its id`
  - `saves a pending template with a plain PUT and creates no version`
  - `does not rename an approved template in place`
  - plus the selection-condition, HTTP/DB-node and legacy-trigger save tests.
- `useWorkflowData.test.ts`
  - `keeps a new version of the same workflow in one entry`
  - `keeps two unrelated workflows with the same name apart`
  - `never merges two different workflow names`
  - `keeps a renamed version under its original lineage`
  - `picks the highest version as the row the list opens`
- `backend/tests/workflow/integration/test_template_lineage.py` (8 tests) proves
  same-name independence, lineage inheritance, rename, archive and deactivate
  scoping, archive-versus-version concurrency, and that every row has a lineage.

Commands and results on this tree:

```
cd backend && ./.venv/Scripts/python.exe -m pytest tests/workflow/integration/test_template_archive.py tests/workflow/integration/test_api_routes.py tests/workflow/integration/test_template_lifecycle.py -q
48 passed

cd backend && ./.venv/Scripts/python.exe -m pytest tests/workflow tests/ai_intent tests/ingress -q
759 passed, 1 failed  (known, unrelated: test_auto_draft duplicate-start guard)

cd backend && ./.venv/Scripts/python.exe -m pytest tests/audit -q
620 passed

cd dashboard && npx vitest run
20 files passed, 170 tests passed

cd dashboard && npx tsc -b
exit 0

cd dashboard && npm run build
exit 0
```

The failing auto-draft test fails because the duplicate-start guard refuses a
second active run for the same operator. It fails alone too, and no editing code
touches that path.

Browser verification: **not performed.** The development database has not
applied migration 018, so the template screens would fail. All results above are
unit, DOM and PostgreSQL integration tests.

---

## 7. Guidance for the receiving module owner

Safe to assume:
- `templateId` identifies one stored version row. It never changes while that
  row exists.
- Editing a draft does not change `templateId`, `version` or validity of any
  run that used it.
- Editing an approved template produces a new `templateId` and `version + 1`.
- An execution's `templateId`, `template_version` and `steps` snapshot are fixed
  at start.
- `template_hash` is the canonical content hash and does not include canvas
  position.

Do not assume:
- That two rows sharing a name are the same workflow. Name is not unique.
- That a new version replaces the old one. The old version stays.
- That an approved template can be edited in place. It cannot; `PUT` returns 409.
- That `isActive` is unique per lineage at the database level. It is enforced in
  the service, not by a constraint.
- That `name` is identity. Use `lineageId`; the list groups by it.

Stable identifiers to link to:
- Use `templateId` for a version reference.
- Use `instanceId` for a run reference.
- Use audit `execution_id = instanceId`.
- Do not link records by `name`.

Code changes needed in another module:
- None for the current behaviour. The `Template` JSON gained only additive
  fields (`archivedAt`, `archivedBy`); the editing endpoints and payloads are
  unchanged.
- If another module stores a “logical workflow” reference, it should wait for
  the lineage id. Until then, store `templateId` and re-read the template.

Compatibility risks:
- An old server response without `lineageId` falls back to `templateId` in the
  dashboard, so rows never merge by name. Update the server before relying on
  lineage grouping.
- Renaming a draft does not change its lineage; the name is only a label.
- A new version is PENDING and inactive; anything that expects “the workflow
  changed immediately” will see no change until approval.

Use these APIs, do not bypass them:
- Read: `GET /api/templates/{id}`, `GET /api/templates/{id}/versions`.
- Edit a draft: `PUT /api/templates/{id}`.
- Change an approved workflow: `POST /api/templates/{id}/versions`, then `PUT`
  the new id.
- Start: `POST /api/instances` with `templateId`.
- Run-only edit: `PUT /api/instances/{id}/steps`.

All of them enforce permissions and validation on the server.

---

## 8. Handover summary

| Area | Previous behaviour | New behaviour | Integration impact |
|---|---|---|---|
| Workflow identity | One list row per version row; `templateId` per version; name not unique | `lineageId` is the logical id; the list groups by it and opens the highest version | Link by `templateId`; group by `lineageId`; never by name |
| Save operation | Draft `PUT` in place; approved `POST /versions` + `PUT` new id | Unchanged | No API change |
| Version creation | Approved edit inserted `version + 1`, PENDING, `based_on_version` | Unchanged (D6) | Still get a new `templateId` |
| Workflow list | Every version row was its own entry, so an edit looked like a new workflow | One entry per lineage, `v2 of 2`, archived rows separate | Same-name workflows stay separate |
| Execution history | Runs keep their own snapshot | Unchanged | Old runs still point at the old version |
| AI-drafted workflow | Editable draft, stays PENDING and inactive, provenance `AI_DRAFTED` | Unchanged | Approval still required |
| Approved workflow | Frozen; change creates a new version | Unchanged | In-place approved editing is blocked |
| Audit references | `template:<id>` text, `TEMPLATE_UPDATED` for drafts, `TEMPLATE_CREATED` for a version | Unchanged; no new events | No audit contract change |

---

*No application code, audit code, database records or Git state were changed to
produce this document.*
