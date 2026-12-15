# CASE — Inbound web-form duplicate-start conflict: owner decision request

**Date opened:** 2026-12-13
**Branch:** `feature/ai-intent-2` at `a64e24eb759a6fce7faca794032a4ced628dbad1`
**Status:** **REQUEST ONLY — NO APPROVAL RECEIVED. Every decision below is PENDING.**
**Scope:** documentation only. This file authorises no code, test, schema or Audit change.

This request continues decision **A2** in
[`PHASE3A_START_NODE_APPROVAL_RECORD.md`](PHASE3A_START_NODE_APPROVAL_RECORD.md). It does not
replace or edit that record. The nine decisions there stay PENDING.

**Rule:** an approval needs a named owner, a role, an exact decision, any conditions, a date and
the evidence source (email, meeting minute, signed review or ticket). A general team
acknowledgement, this request, or the fact that code exists is **not** approval. Until an owner
answers, the related change stays blocked.

---

## 1. The problem

The latest `origin/develop` adds an AI auto-draft flow for inbound requests. Its integration test
`backend/tests/workflow/integration/test_auto_draft.py::test_a_later_request_that_matches_the_draft_passes_its_validation`
now fails.

What happens today:

1. An inbound **web-form** message arrives. `backend/src/ai_intent/selection.py:37` maps
   `web_form` → `WEB_APP`. `request_flow.py:288` stores that value as the run's `source`.
2. The run waits at Gate 1 with status `PAUSED`.
3. A second inbound web-form message matches the same template for the same operator.
4. `backend/src/workflow/instance_service.py:596-604` runs the duplicate-start guard because
   the source is `WEB_APP`.
5. `backend/src/workflow/start_guard.py:53-59` finds the first `PAUSED` row and
   `start_guard.py:79-90` returns HTTP 409.
6. The upstream test expects the second request to start. It fails.

Cause: the duplicate-start guard uses only the stored `source` to tell an operator's Start click
from an inbound web request. After the integration, both are stored as `WEB_APP`, so the guard
cannot separate them.

The conflict is real, not a broken test. Both sides are correct under their own rules:

- The local guard says: one active **manual** run per operator per template.
- Upstream says: each inbound request is its own execution.

---

## 2. Roles and current facts

Measured read-only on the development database, 2026-12-13:

| Fact | Value |
|---|---|
| Templates stored | 61 |
| Templates with a selection condition that reads `source` | **0** |
| Instances with `source = 'GMAIL'` | 265 |
| Instances with `source = 'WEB_APP'` | 66 (25 COMPLETED, 27 FAILED, 14 PAUSED) |
| Instances with `source = 'WEB_FORM'` | **0** |
| Audit events by source | `GMAIL` 1352, `WEB_APP` 986, `SYSTEM` 367, `WEB_FORM` 0 |

Contract facts:

- `WEB_FORM` is already a legal stored value:
  `backend/migrations/006_workflow_instances.sql:19-20`
  (`CHECK (source IN ('GMAIL','TELEGRAM','WEB_FORM','WEB_APP','SYSTEM'))`).
- `WEB_FORM` is already in the Audit source vocabulary:
  `backend/src/audit/catalogue.py:252` (`SourceName`).
- Standardization names `WEB_FORM` as the web-form channel:
  `docs/standardization/STANDARDIZATION_MODULE_SPEC.md:118,289`.
- The dashboard start sends `{ templateId }` only:
  `dashboard/src/features/workflows/WorkflowEditor.tsx:901-920`, `dashboard/src/api/client.ts:665-676`.

---

## 3. Options

### Option A (proposed) — distinct `WEB_FORM` source

- Map inbound `web_form` → `WEB_FORM` in `selection.py:37`.
- Keep `WEB_APP` for dashboard (manual) starts.
- The existing guard predicate stays `source = 'WEB_APP'`, unchanged.

Effect: one meaning per value. The guard sees only manual dashboard runs. Inbound web-form runs
are separate executions and do not block, and are not blocked by, manual starts.

### Option B — explicit dashboard-start signal

- Keep the source mapping unchanged.
- Add a server-set flag that marks an operator-initiated dashboard start, and run the guard only
  for that flag.

Known weakness: the guard's lookup reads stored rows by `source = 'WEB_APP'`
(`start_guard.py:53-59`). An inbound web-form run is stored as `WEB_APP`
(`request_flow.py:288`), so it would still block a later manual Start. To be correct, the marker
must be **stored on the row**: a new column or a new source value. That needs a schema change and
possibly an Audit vocabulary change.

### Comparison

| Criterion | Option A | Option B |
|---|---|---|
| Schema change | None | Needed for correctness (column or new source) |
| Audit source vocabulary change | None (value already exists) | Only if a new source value is used |
| Audit-visible `source` for web-form runs | Changes to `WEB_FORM` | Unchanged |
| Guard symmetry (inbound not blocked, does not block) | Yes, by construction | No, unless the marker is persisted |
| Historical rows needing change | None (0 `WEB_FORM` rows today) | None, but old rows keep one merged meaning |
| Selection conditions reading `source` | `web_form` no longer matches `WEB_APP` (0 stored conditions today) | Unchanged |
| Test expectation change | One: `test_selection_engine.py:241-256` | New tests only |
| Files touched | 1 code file + 1 test | routes, service, guard, repo, migration, possibly Audit |

---

## 4. Recommendation (technical, not a decision)

Option A is recommended for owner consideration:

1. It uses a value that already exists in both the database constraint and the Audit vocabulary.
   It needs no migration.
2. It makes the guard's rule match its stated meaning: one active **manual** run.
3. Both directions work: an inbound run does not block a manual Start, and a manual run does not
   block an inbound request.
4. The cost is measured and small today: 0 `WEB_FORM` rows, 0 templates with a `source`
   selection condition, and one test expectation.

Option A is a proposal only. The owners decide.

---

## 5. Expected behaviour (same for both options unless stated)

| # | Situation | Expected result |
|---|---|---|
| 1 | First inbound web-form request, then a second inbound web-form request, same template, same operator, first is `PAUSED` at Gate 1 | Both executions are created. The second does not receive 409. (This is the failing test.) |
| 2 | Inbound web-form request while a manual dashboard run of the same template is active | Inbound execution is created. It is not refused. |
| 3 | Manual Start click while an inbound web-form run is active | Manual start is allowed. It is refused only if another **manual** run is active. |
| 4 | Second manual Start click, same template, same operator, first manual run `PAUSED` | Refused with HTTP 409. Unchanged. |
| 5 | Gmail or Telegram request arrives | Unchanged. Not part of the guard predicate. |
| 6 | First inbound web-form request, then a second request with a different operator | Allowed. The guard is per operator. |
| 7 | Run started from a web-form message on an approved template | Stored `source = 'WEB_FORM'` (Option A). Audit events carry `source = 'WEB_FORM'`. |
| 8 | Run started from a web-form message on a **drafted** template (runs once) | Same as 1 and 7; the run-once rule still applies to that run. |

Examples:

- **Allowed after Option A.** Operator A submits the web form twice. Two executions exist. Each
  waits at its own Gate 1.
- **Still refused.** Operator A clicks Start twice in the editor on the same template. The second
  click gets 409 and names the active run.
- **Allowed after Option A.** Operator A has a manual run paused at Gate 1. A web-form request
  arrives for the same template. The request starts.
- **Not allowed (unchanged).** A second manual Start while Operator A's manual run is active.

---

## 6. Decision 1 — Audit owner

**Question:** Does Audit approve using `WEB_FORM` as a distinct source, including the
audit-visible `source` classification change for runs started from a web-form message?

**What changes if approved:**

- Runs from web-form messages store `source = 'WEB_FORM'` and write audit events with
  `source = 'WEB_FORM'` (`WEB_FORM` is already in `catalogue.py:252`).
- No Audit action name, required detail, error, hash rule or file changes.
- Selection conditions that read `source == 'WEB_APP'` stop matching web-form messages. No stored
  template does this today (0 of 61).

**Alternative open to the owner:** keep `WEB_APP` and choose Option B. Then Audit answers the
follow-up question below.

**Follow-up if Option B is chosen:** is a persisted marker acceptable, and if it is a new source
value, is that value added to the Audit source vocabulary?

**Record:**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Audit Module owner |
| Exact decision | **PENDING** (approve Option A; approve Option B; or a different rule) |
| Conditions | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

---

## 7. Decision 2 — Security owner

**Question:** Does Security approve restricting the existing duplicate-start guard to
operator-initiated dashboard starts, so an inbound web-form request is never refused by it and
never blocks a manual start?

**What stays the same:** predicate `status IN ('RUNNING','PAUSED')`, `closed_at IS NULL`,
per-operator scope, the advisory lock and the lookup/insert order (decisions S1–S3 in the existing
record). A manual start is still refused while another manual run of the same template is active.

**What changes:** inbound web-form runs no longer fall inside the guard.

**Record:**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Security owner |
| Exact decision | **PENDING** |
| Conditions | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

---

## 8. Decision 3 — Workflow owner (concurrency)

**Question:** Does Workflow approve allowing multiple inbound web-form requests for the same
template and operator to create separate workflow executions?

**Note:** this holds even while earlier runs are `PAUSED` at Gate 1 or Gate 2.

**Record:**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Workflow product owner |
| Exact decision | **PENDING** |
| Conditions | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

---

## 9. Decision 4 — Workflow owner (cross-blocking)

**Question:** Should inbound executions block manual dashboard starts, or should manual and
inbound executions be treated independently?

**Expected answer if Option A is approved:** independent. Manual starts are compared only with
manual runs; inbound runs are compared with nothing.

**Record:**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Workflow product owner |
| Exact decision | **PENDING** |
| Conditions | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

---

## 10. Decision 5 — Database owner

**Question:** Does the approved option require a schema change?

**Evidence for Option A:** none is required.

- `WEB_FORM` is already allowed by the check constraint at
  `backend/migrations/006_workflow_instances.sql:19-20`.
- No column is added or removed.
- The future partial unique index (decision D1) still uses `source = 'WEB_APP'` and stays valid.
- No data migration is needed: 0 rows store `WEB_FORM` today.

**For Option B:** yes, if the marker must be persisted. That needs a new column or a new allowed
source value, plus a new migration, and a D1 index review.

**Record:**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Database owner (with Workflow owner for D1) |
| Exact decision | **PENDING** (Option A needs no schema change; confirm) |
| Conditions | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

---

## 11. Decision 6 — inbound request while a manual run is active

**Question:** Confirm the expected behaviour when an inbound request arrives while a manual
execution of the same template is already active.

**Proposed behaviour:** create the inbound execution. Do not refuse it. Do not pause it because of
the manual run. The 409 rule applies only between two manual starts.

**Record (Workflow owner, with Security confirmation):**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Workflow product owner (Security confirms) |
| Exact decision | **PENDING** |
| Conditions | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

---

## 12. Implementation scope if the owners approve Option A

Small, and limited to what is described here:

- `backend/src/ai_intent/selection.py:37` — map `web_form` → `WEB_FORM`. Update the comment at
  `selection.py:32-33`.
- `backend/tests/ai_intent/test_selection_engine.py:241-256` — assert `WEB_FORM` instead of
  `WEB_APP`.
- No change to `start_guard.py`, `instance_service.py`, `routes.py`, the migrations, or any Audit
  file.
- No change to the failing upstream test. It must pass as written.

Tests that will be required:

1. Unit: `message_values(WEB_FORM)["source"] == "WEB_FORM"`.
2. Integration: the previously failing auto-draft test passes.
3. Integration: a `PAUSED` `WEB_FORM` run does not block a manual Start.
4. Integration: a manual run does not block an inbound web-form request.
5. Integration: two manual Starts are still refused (`test_duplicate_start.py`, unchanged).
6. Integration: Gmail and Telegram behaviour unchanged.
7. Audit: a web-form request writes `source = WEB_FORM` and still passes validation.
8. Selection: a condition reading `source == 'WEB_APP'` declines a web-form message.

No commit will be made until the user asks.

---

## 13. Current result

No owner has answered. Every decision in this document is **PENDING**. No code, test, schema or
Audit change is allowed. The failing test stays failing until a decision is recorded.
