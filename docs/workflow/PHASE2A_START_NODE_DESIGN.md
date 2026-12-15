# CASE — Phase 2A Start Node and Duplicate-Start Design (revision 4)

**Status:** documentation correction after the Phase 2B-4 verification (revision 4).
**Date:** 2026-12-12
**Branch:** `feature/ai-intent-2` at `16267d57`; upstream reference `origin/develop` `16267d57`.
**Scope:** design and documentation only. No source, test, migration, database, environment or Git change was made for this revision.

**Label legend**

| Label | Meaning |
|---|---|
| **EXISTING** | Verified in the current source at the cited location. |
| **PROPOSED** | Design only. Not implemented. |
| **BLOCKED** | Needs another owner's decision. |
| **OWNER** | Needs Security or Audit owner review. |

**Verdict:** corrections from Phase 2B and Phase 2B-2 are applied. The design is not approved for implementation. It needs a fresh review, then Security owner review of the final predicate.

**Revision 2 changelog (Phase 2B corrections)**

1. Active-run predicate now uses `status IN ('RUNNING','PAUSED')`. `closed_at IS NULL` is only an extra check.
2. The `run_once` exemption is removed. It would have been a bypass.
3. The advisory lock key is namespaced and uses `hashtextextended`.
4. The Start connection is rebuilt on every load as `Start → template.steps[0]`.
5. Graph ordering and the saved step array are specified exactly.
6. Real-step counting, deletion and settings rules are specified.
7. Audit and Security ownership is stated.
8. Crash behaviour is documented. A stale `RUNNING` row keeps blocking.
9. Existing duplicate rows and the owner-run query are documented.
10. The test plan is expanded. Tests must check persisted rows, not only HTTP codes.

**Revision 3 changelog (Phase 2B-2 corrections)**

1. §12 no longer claims the duplicate-execution-id test stays unchanged. Its new shape is documented.
2. §4 states the READ COMMITTED assumption.
3. §8 gives a deterministic order for the selected run and defines `activeCount`.
4. §7 states the in-flight behaviour of the Start action.
5. §7.1 defines the behaviour when Start connects to a node that cannot open a plan.
6. §12 and §13 cover the template JSON export path.
7. §12 adds the deleted-operator test.
8. §12 states how the two-duplicate-row test seeds its rows.

**Revision 4 changelog (Phase 2B-4 correction)**

1. §7 states the four Start action visibility conditions and the frontend-versus-backend authority rule.
2. §12 tests each condition on its own.

---

## 1. Baseline facts (re-verified)

| # | Fact | Source | Label |
|---|---|---|---|
| B1 | Manual start uses `POST /api/instances` → `InstanceService.start`. The route does not pass `source`, so the service default `WEB_APP` is used. | `routes.py:324-335`; `instance_service.py:544` | EXISTING |
| B2 | The request body has `extra="forbid"` and no `source` field. A caller cannot choose the source. | `schemas.py:753-762` | EXISTING |
| B3 | `runOnce` is a client-supplied boolean. | `schemas.py:759` | EXISTING |
| B4 | Instance statuses are `RUNNING`, `PAUSED`, `COMPLETED`, `REJECTED`, `CANCELLED`, `FAILED`. Terminal set is `{COMPLETED, REJECTED, CANCELLED, FAILED}`. | `schemas.py:83`; `instance_service.py:56` | EXISTING |
| B5 | Gate 1, Gate 2 and intake pauses all use `PAUSED`. | `instance_service.py:1256-1266` | EXISTING |
| B6 | `closed_at` is written only by `InstanceRepo.update(closed=True)`. `PAUSED` passes `closed=False`. | `instance_repo.py:179-233`; `instance_service.py:1259-1266`, `:1281-1292`, `:1099-1106`, `:1167-1177`, `:779-787` | EXISTING |
| B7 | `closed_at` was added to an existing table with no backfill. | `migrations/006:31`, `:40` | EXISTING |
| B8 | `source` is limited to `GMAIL`, `TELEGRAM`, `WEB_FORM`, `WEB_APP`, `SYSTEM`. | `migrations/006:19-20` | EXISTING |
| B9 | `created_by` references `operators(operator_id)` with `ON DELETE SET NULL`. | `migrations/006:28` | EXISTING |
| B10 | No unique constraint or partial index limits active runs per template or per operator. Indexes exist on `status`, `template_id` and `created_at`. | `migrations/006:70-72` | EXISTING |
| B11 | The template hash drops `position`, `__outgoing` and `__incoming`. | `template_service.py:59-77` | EXISTING |
| B12 | `WorkflowStep.type` is a closed enum. A create request needs at least one step. | `schemas.py:689`, `:723-727` | EXISTING |
| B13 | Approval gates are forbidden as template steps. The first step must be a starter, a review, or a selection condition. | `schemas.py:84-88`; `rules.py:113-158` | EXISTING |
| B14 | The node catalogue hides a node when it has `hidden: true`. | `NodeCatalog.tsx:56-64`; `NodeRegistry.ts:150-176` | EXISTING |
| B15 | The editor rebuilds edges only from each stored step's `config.__outgoing`. | `WorkflowEditor.tsx:345-400` | EXISTING |
| B16 | `App.tsx` already passes `onOpenRun={openRun}` to the editor, but the editor does not use the prop. | `App.tsx:280-286`; `WorkflowEditor.tsx:554-558` | EXISTING |
| B17 | The editor renders unknown node types as `null`. | `WorkflowEditor.tsx:1803-1805` | EXISTING |

---

## 2. Selected policy and the active-run predicate

**Policy: Option B.** One active manual execution per operator per workflow template. Different operators may run the same template at the same time.

**PROPOSED predicate.** All four conditions must match:

```sql
WHERE template_id = %s
  AND created_by  = %s
  AND source      = 'WEB_APP'
  AND status IN ('RUNNING', 'PAUSED')
```

`status` is the primary lifecycle condition. It is `NOT NULL` and has a check constraint (B4), so it cannot drift.

**Why `closed_at IS NULL` must not stand alone.** The column was added later with no backfill (B7). An old run that already finished can have `closed_at = NULL`. Such a row would look active and would block the operator forever. If the query also uses `closed_at IS NULL`, it is only an extra consistency check.

**Behaviour**

| Instance state | Blocks a new start? | Reason |
|---|---|---|
| `RUNNING` | Yes | Main body of the run. |
| `PAUSED` at Gate 1 | Yes | The run is not closed. A person must decide. |
| `PAUSED` at Gate 2 | Yes | The run is not closed. |
| `PAUSED` at File Intake | Yes | The run is not closed. |
| `COMPLETED` | No | Terminal. |
| `REJECTED` | No | Terminal. |
| `CANCELLED` | No | Terminal. |
| `FAILED` | No | Terminal. |
| Terminal legacy row with `closed_at = NULL` | No | `status` decides (B7). |

**Scope limits**

- `source = 'WEB_APP'` excludes every ingress channel (B8). Gmail, Telegram, web-form and system starts are not affected.
- The predicate is keyed on `template_id`. Each version is its own template row, so a new version does not block an older one.
- `created_by` is the authenticated operator id from the session. It is stable for one operator.
- `created_by` can be `NULL` after the operator is deleted (B9). Such a run blocks nobody, and the conflict response cannot name it. This is accepted.

---

## 3. No `run_once` exemption

**PROPOSED rule:** the guard has no condition for `run_once`.

**Reason:** `runOnce` comes from the client (B3). A guard that skips run-once requests could be bypassed by sending `runOnce: true` for the same approved template. The duplicate rule would then not hold.

A draft template that runs once has a **different `template_id`** from the approved template. The predicate already leaves it alone. No special case is needed.

A retried run-once request with the same execution id gets 409 `CONFLICT`. If the first run is still open, the active-run guard refuses it. If the first run is closed, the primary key on `instance_id` refuses it.

---

## 4. Transaction and advisory-lock design

**PROPOSED sequence, all on one connection and one transaction:**

1. Take a transaction-scoped advisory lock.
2. Query the matching active runs.
3. If one or more rows exist, raise `conflict(...)` with the details in §8.
4. Otherwise create the instance with `InstanceRepo.create(..., session=tx)`.
5. Commit. The engine then starts, as today.

**PROPOSED lock key**

```python
key = f"start:{template_id}:{created_by}"
await tx.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0))", (key,))
```

**Why this shape**

- `hashtextextended` returns a 64-bit key. The project already uses it for the workspace lock (`ai_intent/request_flow.py:197`).
- The `start:` prefix keeps this key apart from the workspace audit key and the template-name key in `TemplateRepo.lock_versions`. The single-argument advisory lock calls share one key space, so a prefix is a cheap guard against needless blocking.
- Different operators build different keys, so their starts do not wait for each other.
- The same operator and template build the same key, so their starts run one after the other.
- A hash collision can only make two unrelated starts wait for each other. It cannot allow a duplicate, because the active-run query still runs after the lock.
- The lock is released automatically at commit or rollback. No path can leak it.

**Isolation assumption (verified).** `Database.transaction()` (`src/storage/database.py:92-96`) sets no isolation level. PostgreSQL's default `READ COMMITTED` therefore applies.

- The advisory lock is acquired first.
- The active-run query runs after the lock is granted.
- Under `READ COMMITTED` each statement takes a fresh snapshot, so the query sees a row that the previous holder of the same key committed.
- The lock, the lookup and the insert must stay in one transaction. A lookup in a separate transaction or connection would lose this guarantee.
- A future change to `REPEATABLE READ` or `SERIALIZABLE` needs a new concurrency analysis and explicit retry or conflict handling. The check would then read the transaction snapshot, which may not include the winner's row. Do not change the isolation level as part of this feature.

**Order note:** the new lock is taken before the audit write. The audit write takes the workspace audit lock. Every manual start uses this order, so no deadlock cycle exists.

---

## 5. Synthetic Start node: model and connection

**PROPOSED.** The Start node is a canvas element only. It is never a `WorkflowStep`.

- It is not in `stepsFromGraph()` output and not in any API payload.
- It does not change `template_hash`, because the hash already drops canvas keys (B11).
- It does not change validation, approval, versions or execution.
- One Start node exists on every canvas. It is mandatory, non-deletable and non-duplicable.
- It is absent from the Add Node catalogue through `hidden: true` (B14).
- The template copy action (`useWorkflowData.ts` `copy`) copies stored steps only, so a copy never contains Start.

**Connection rule (correction from Phase 2B).** The Start edge exists only in memory. The stored `__outgoing` list of a real step is the only edge data that survives a save (B15). So the edge must be rebuilt on every load:

```text
Start  →  template.steps[0]
```

The engine runs steps in stored array order. The first stored step is therefore the first executed step. The Start connection must never be written to `config`, to `__outgoing`, or to the request body.

---

## 6. Graph ordering and serialization

**PROPOSED rules for `stepsFromGraph()`:**

1. Keep the Start node in the ordering pass. It is the root anchor.
2. Read the first real step from the Start node's outgoing edge.
3. Order the remaining real steps with the normal ordering logic, as today.
4. Remove the Start node from the mapped array.
5. Move the first real step to index 0 of the saved array.
6. Never write the synthetic Start edge into the payload.

**Why rule 5 matters.** The current ordering sorts independent roots by position (B13 context). If Start is dropped before ordering, a data tool with a smaller x value can be saved before the opening step. The server then refuses the template under `review-first`. Rule 5 makes the saved order match the canvas intent.

The backend `review-first` rule stays as it is (B13). The Start node does not relax it.

---

## 7. Validation, deletion and settings

**PROPOSED**

| Rule | Detail |
|---|---|
| Step count | `save()` and `createVersionFromCanvas()` count real steps, not canvas nodes. The current check uses `nodes.length`, which would include Start. |
| Start-only canvas | Refused before the request. It has zero executable steps, and the server needs at least one (B12). |
| Trash | Dropping Start on the trash does nothing. The current handler removes any node. |
| Duplicate | Start has no duplicate action. |
| Settings | `NodeSettingsModal` must not open for Start. It would show a generic "Node" panel. |
| Mandatory | Start cannot be removed by delete-key, trash, or catalogue actions. |
| Catalogue | Start is never listed in the Add Node catalogue. |
| Visibility | The Start action is available only when all four conditions hold: review status is `APPROVED`; the template is active; the editor has no unsaved changes (`dirty === false`); the current user has `workflow:start`. The frontend hides or disables the action when any condition fails. |
| In flight | The Start action is disabled as soon as a start request is sent. It stays disabled until the request returns. Then the normal visibility and dirty rules apply again. The backend guard stays the final authority. |

**Frontend control is not authorization.** The visibility rule is a user-experience control only. `POST /api/instances` still requires `workflow:start` through `require_permission`, and that check is authoritative (B1, §9). A direct API request cannot bypass it, and a hidden or disabled button is never the protection.

**Rendering:** the editor returns `null` for unknown types (B17), so Start needs its own render branch. It also needs a port position entry, because the port maths has a branch per node family.

### 7.1 Start connected to a node that cannot open a plan

The backend accepts only a starter, a `review`, or a selection condition (`logic_condition` with `mode = "selection"`) as the first step (B13). The design does not silently reorder a graph that breaks this rule.

**PROPOSED**

- The editor checks that Start connects to an opening step of those kinds.
- If the target cannot open a plan, the editor shows an actionable error: "Start must connect to a review step, a starter, or a selection condition."
- The editor does not substitute another node as the first step.
- The editor does not weaken or bypass the server rule. `rules.py` stays the final authority.
- The template cannot be saved until the user fixes the connection.

**Limitation.** The editor's validation today reports server issues after a save attempt. If a reliable local check is not available for a node type, the editor must show the server error and name the step. It must never save a plan in a different order than the canvas shows.

---

## 8. API behaviour and the 409 response

**PROPOSED.** The guard sits in `InstanceService.start`, after the existing `template_executable` check and before `InstanceRepo.create`.

- Inactive or unapproved templates keep their current 409, unchanged.
- A duplicate start returns 409 with the existing `conflict()` helper: `{error: {code: "CONFLICT", message, details}}`.
- Details: `activeInstanceId`, `activeCount`, `instanceStatus`, `templateId`.
- "Newest" means `ORDER BY created_at DESC, instance_id DESC`. The second key makes the choice deterministic when two rows share a timestamp.
- `activeCount` counts all matching active rows for the authenticated operator and this template. It never counts another operator's runs.
- All values are ids or statuses. No content, input or document data is returned.
- The predicate is limited to the caller's own runs, so no other operator's run id can appear.
- The frontend can open the run: `RunsView` takes `openInstanceId`, and `App.tsx` has `openRun()` (B16).

---

## 9. Audit and Security ownership

**Decision for this design**

- A rejected duplicate start creates **no new audit event**. It creates no execution and no state change. The catalogue has no fitting action, and other start refusals work the same way today.
- Successful manual-start events stay unchanged: `TEMPLATE_MANUALLY_SELECTED`, `TEMPLATE_INSTANTIATED`, `GATE1_SUBMITTED`.
- Authorization stays unchanged: `workflow:start` through `require_permission`, which logs `ACCESS_FORBIDDEN` for unauthorized callers.
- No audit file is modified. No action name is invented.

**OWNER.** A future request to record duplicate-start refusals needs Audit owner approval. It is outside this design.

**OWNER.** The final predicate in §2 needs Security owner review before implementation. A wrong predicate could block ingress or another operator.

---

## 10. Crash-related behaviour

Crash recovery is outside this feature.

- If a process crashes while a run is `RUNNING`, the row stays `RUNNING` even after its execution lease expires.
- The guard therefore keeps blocking that operator for that template. This is intended: the run is not closed.
- The 409 response must help the user inspect the run and cancel it, if their permissions allow `workflow:cancel`.
- The system must not cancel, restart, resume or recover the run from this feature.

---

## 11. Existing duplicate rows

The guard does not exist yet, so several matching active rows may already exist.

**PROPOSED**

- The guard refuses a new start when one or more matching rows exist.
- It returns the newest row as `activeInstanceId`.
- It returns `activeCount` so the UI can state "2 active runs".
- It never exposes another operator's run.

**Deferred:** a partial unique index on `(template_id, created_by) WHERE source = 'WEB_APP' AND status IN ('RUNNING','PAUSED')`. It needs a migration and a cleanup of existing duplicates. It is not part of Phase 2A.

**OWNER — run this read-only query before any index decision (not run in this phase):**

```sql
SELECT template_id, created_by, count(*) AS active
FROM workflow_instances
WHERE source = 'WEB_APP'
  AND status IN ('RUNNING', 'PAUSED')
GROUP BY template_id, created_by
HAVING count(*) > 1;
```

If it returns rows, those runs must be closed or cancelled before a unique index can be added.

---

## 12. Test plan

**PROPOSED backend tests** (`backend/tests/workflow/integration/test_duplicate_start.py`, new):

1. Same operator, same template, second active start → 409 with `activeInstanceId`; the row count stays 1.
2. Different operators, same template → both 201; the row count is 2.
3. Concurrent starts from one operator (`asyncio.gather`) → one 201, one 409, one new row. Model the test on `test_template_version_concurrency.py`.
4. `RUNNING` blocks another start.
5. `PAUSED` at Gate 1 blocks.
6. `PAUSED` at Gate 2 blocks.
7. `PAUSED` at File Intake blocks.
8. `COMPLETED` does not block.
9. `REJECTED` does not block.
10. `CANCELLED` does not block.
11. `FAILED` does not block.
12. A legacy terminal row with `closed_at = NULL` does not block (guards §2).
13. `runOnce: true` on the same template does not bypass the guard (guards §3).
14. An ingress start (`source = 'GMAIL'`) is unaffected.
15. Auditor and unauthorized callers still get 403.
16. Two pre-existing active rows are handled: 409, newest id returned, `activeCount = 2`. The test seeds both rows directly in its own isolated test database or fixture, never from production data. Both rows use one `template_id`, one `created_by`, `source = 'WEB_APP'`, and a status of `RUNNING` or `PAUSED`. The test then calls the normal start API and asserts three things: the 409, the deterministic newest id with `activeCount = 2`, and that no third instance exists.
17. A historical `WEB_APP` run with `created_by = NULL` does not block a different authenticated operator. The conflict response never names that NULL-owner run as the caller's active run.

Unchanged existing coverage: `test_api_routes.py:478` (inactive template 409) and the route contract start/gate/cancel tests.

**Existing test that must change (not edited in this phase).** `test_instance_duplicate_id.py::test_a_duplicate_execution_id_returns_conflict_and_keeps_the_first_run` starts one approved template twice for one operator, and the first run stays `PAUSED` at Gate 1. Under this design the second request is refused by the active-run guard before the insert, and the details carry `activeInstanceId`, not `instanceId`. The current assertion on `details["instanceId"]` would fail, and the test would no longer prove the primary-key path.

Future shape of that test:

- Keep its purpose: a duplicate execution id is a conflict, and the first run is not changed.
- Send the second request for a **different approved and active template**.
- Reuse the same execution id, so the primary-key conflict stays the condition under test.
- A different `template_id` cannot match the Option B predicate, so the guard stays out of the way.
- Keep it separate from the same-template duplicate-start tests.

The concurrent variant in the same file still passes, because it asserts only the code and the row count. It should also assert which refusal path ran.

**PROPOSED frontend tests:**

1. Exactly one Start node renders.
2. Start is absent from the Add Node catalogue.
3. Start is absent from the saved step payload.
4. Load reconstructs exactly one Start and its connection to `steps[0]`.
5. Start cannot be deleted through the trash.
6. Start does not open `NodeSettingsModal`.
7. A Start-only canvas cannot be saved.
8. An existing template with hidden legacy node types still round-trips.
9. The Start action is hidden or disabled when the review status is not `APPROVED`.
10. The Start action is hidden or disabled when the template is inactive.
11. The Start action is hidden or disabled when the editor is dirty.
12. The Start action is hidden or disabled when the user lacks `workflow:start`.
13. Repeated clicks during an in-flight request send one request.
14. A 409 shows the active run and offers navigation to it.
15. Start connected to a data tool shows a validation error and the template is not saved. The payload is never silently reordered.
16. The template JSON export (`useWorkflowData.ts` `exportJson`) contains no Start node and no synthetic Start edge.

**Rule:** every duplicate test asserts the persisted instance count. A status-code check alone does not prove the guard.

`WorkflowEditor.test.tsx` counts nodes in its round-trip tests. It must be updated for the synthetic node.

---

## 13. Files for a future implementation (not changed here)

**Backend:** `instance_service.py` (`start`), `instance_repo.py` (active-run lookup), `tests/workflow/integration/test_duplicate_start.py` (new).

**Frontend:** `constants/NodeRegistry.ts` (hidden definition), `components/editor/nodes/` (Start card), `WorkflowEditor.tsx` (load, order, save count, trash, render, header action, `onOpenRun`), `WorkflowEditor.test.tsx`, a new Start-node test file, and a `RunsView` test file for the start modal.

**Export path (no change needed).** `dashboard/src/features/workflows/useWorkflowData.ts` `exportJson` writes the template object from the API to a downloaded JSON file. The Start node is synthetic and is never stored, so the export holds persisted steps only. No import feature exists, and none is proposed. A test must confirm that the exported JSON has no Start step and no synthetic Start edge.

No migration in Phase 2A.

---

## 14. Phases

1. **2A-1** backend guard + tests.
2. **2A-2** synthetic Start node: registry, render, load/save exclusion, tests.
3. **2A-3** Start action in the editor + 409 conflict path.
4. **2A-4** optional partial unique index, after the query in §11 and after cleanup.

Steps are independent of crash recovery.

---

## 15. Unresolved questions

1. Security owner review of the §2 predicate is still open.
2. The product owner must accept that a stale `RUNNING` run blocks the operator until it is cancelled (§10).
3. The duplicate-row query in §11 has not been run. It needs an owner.
4. Whether the Start action belongs in the editor header or only on the Runs page is still a product choice. This design assumes the header.

---

## 16. Verdict

**Phase 2B-2 corrections applied. Not approved for implementation.**

This document needs a fresh review. After that, the predicate in §2 needs Security owner approval. Implementation needs a separate authorization and prompt.
