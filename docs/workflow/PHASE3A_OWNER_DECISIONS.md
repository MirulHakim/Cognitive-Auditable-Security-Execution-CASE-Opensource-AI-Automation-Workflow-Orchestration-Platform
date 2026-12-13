# CASE — Start Node owner decisions (Phase 3A.4)

**Date:** 2026-12-13
**Branch:** `feature/ai-intent-2` at `5ae70f28`
**Status:** request recorded. **No Security, Audit or Workflow owner approval has been received.**
Every owner decision below is **PENDING**. Nothing here authorizes a code change.

This document is a request for a named owner decision. A generic team acknowledgement is not
an approval. The implementation request that created this document is not Security or Audit
authorization.

---

## 1. Security owner decision — PENDING

**Owner:** Security owner (not named in the repository)
**Role:** Security owner for the Workflow Module
**Date of decision:** not recorded
**Source of approval:** none received

### 1.1 What is asked

Confirm the implemented duplicate-start predicate exactly as it runs today:

```sql
WHERE template_id = %s
  AND created_by  = %s
  AND source      = 'WEB_APP'
  AND status IN ('RUNNING', 'PAUSED')
  AND closed_at IS NULL
ORDER BY created_at DESC, instance_id DESC
```

| Element | Implemented behaviour |
|---|---|
| `source = 'WEB_APP'` | Only manual web-app starts. Ingress sources (`GMAIL`, `TELEGRAM`) are outside the predicate. |
| `status IN ('RUNNING', 'PAUSED')` | `status` is the lifecycle decision. `PAUSED` includes Gate 1, Gate 2 and File Intake. |
| `closed_at IS NULL` | Extra consistency check only. It never decides alone: `closed_at` was added later with no backfill. |
| `created_by = NULL` | A row whose operator was deleted (`ON DELETE SET NULL`) blocks nobody and is never named in another operator's conflict. |
| No `run_once` exemption | `runOnce` is client-supplied, so it is not a bypass. |

### 1.2 Advisory lock

Confirm this approach:

- Lock key: `start:<template_id>:<created_by>`.
- Call: `pg_advisory_xact_lock(hashtextextended(<key>::text, 0))`.
- The lock is transaction-scoped and released on commit or rollback.
- The lock, the active-run lookup and `InstanceRepo.create` share one transaction.
- Isolation is PostgreSQL default **READ COMMITTED**; the lookup runs after the lock, so it sees the previous holder's committed row.
- A hash collision can only make two unrelated starts wait. It cannot allow a duplicate.

### 1.3 Implementation references

- `backend/src/workflow/start_guard.py` — lock, lookup, 409 refusal.
- `backend/src/workflow/instance_service.py` — guard called inside the existing `start` transaction when `source == "WEB_APP"` and a real transaction exists.

### 1.4 What a Security approval must state

1. The predicate is accepted, including `closed_at IS NULL` as an extra check.
2. The lock design is accepted.
3. Any condition (for example: re-review if the isolation level changes).
4. Owner name, role, date and how the approval was given.

---

## 2. Audit owner decisions — PENDING

**Owner:** Audit Module owner (not named in the repository)
**Role:** Audit Module owner
**Date of decision:** not recorded
**Source of approval:** none received

### 2.1 Decision A — refused duplicate start writes no audit event

The guard raises a 409 before any instance row is created. It writes no `audit_events` row,
changes no state and invents no action name. Successful manual starts keep the existing
`TEMPLATE_MANUALLY_SELECTED`, `TEMPLATE_INSTANTIATED` and `GATE1_SUBMITTED` events.

Owner is asked to confirm this is acceptable, or to state which catalogued action should
record a refusal (the Workflow Module will not invent one).

### 2.2 Decision B — source mapping correction

Current code: `backend/src/ai_intent/selection.py` `SOURCE_LABELS` maps
`web_form`, `web`, `api` and unknown values to `WEB_APP`. `WEB_FORM` is already a real value
in the audit source vocabulary and in the `workflow_instances.source` check constraint.

Proposed correction:

| Input | Today | Proposed |
|---|---|---|
| `web_form` | `WEB_APP` | `WEB_FORM` |
| `web` | `WEB_APP` | `WEB_APP` (unchanged) |
| `api` | `WEB_APP` | `WEB_APP` (unchanged) |
| unknown | `WEB_APP` | `WEB_APP` (unchanged) |

Why this needs Audit approval:

- It changes an **audit-visible** `source` value on any run started from a web-form message.
- It changes the `source` a selection condition reads (`source == 'WEB_APP'` would stop matching web-form messages).
- It changes one existing test expectation: `backend/tests/ai_intent/test_selection_engine.py::test_a_web_form_message_uses_the_run_source_label` asserts `WEB_APP`.
- No live web-form caller exists today: the ingress worker polls Gmail and Telegram, and trigger starts pass `source=channel`.

No catalogue action, audit contract or audit file changes. Until approval, `selection.py` is
unchanged.

---

## 3. Workflow owner decisions — PENDING

**Owner:** Workflow product owner (not named in the repository)
**Date of decision:** not recorded
**Source of approval:** none received

1. **Stale `RUNNING` run.** A process crash leaves the row `RUNNING`. The guard keeps
   blocking that operator for that template until the run is cancelled. Confirm this is
   intended, and that the 409 message telling the user to open or cancel the run is enough.
2. **Header placement.** The Start action stays in the Workflow Editor header for an
   approved, active, saved template. Confirm no canvas-only placement is required.
3. **Case input.** The header Start calls `POST /api/instances` with `{templateId}` only. It
   sends no case input and no workflow currently declares input as required at start. Decide
   whether manual Start must ask for case input before it creates a run. This document does
   not add an input requirement.

---

## 4. Database investigation — DONE (read-only)

**Environment:** development database `case_workflow_db` at `127.0.0.1:5433`.
**Connection:** application role, `default_transaction_read_only=on` (verified:
`transaction_read_only = on`).
**Date:** 2026-12-13.

Query (design §11):

```sql
SELECT template_id, created_by, count(*) AS active
FROM workflow_instances
WHERE source = 'WEB_APP'
  AND status IN ('RUNNING', 'PAUSED')
GROUP BY template_id, created_by
HAVING count(*) > 1;
```

Result:

| Measure | Value |
|---|---|
| Total instances | 331 |
| Active `WEB_APP` rows | 14 |
| Duplicate groups | **0** |
| Terminal rows with `closed_at IS NULL` | 0 |
| Partial unique index on `(template_id, created_by)` for `WEB_APP` | 0 |

Conclusion and recommendation:

- No duplicate active rows exist today, so the cleanup precondition for a partial unique
  index is met.
- A unique index is therefore **possible but not created**. It still needs a migration and
  an explicit decision. No migration file was written or applied.
- Risk if deferred: two concurrent starts are still serialised by the guard, but a manual
  SQL insert or a future code path that skips the guard could create a duplicate.
- Risk if added: `CREATE UNIQUE INDEX` briefly locks writes to `workflow_instances`; the
  index predicate must match the guard exactly, including `closed_at IS NULL`.

---

## 5. Decision table

| Decision | Owner | Result | Evidence |
|---|---|---|---|
| §2 predicate and lock design | Security owner | **PENDING** | Request §1; no named approval received |
| Refused duplicate start writes no audit event | Audit owner | **PENDING** | Request §2.1; no named approval received |
| `web_form` → `WEB_FORM` source mapping | Audit owner | **PENDING** | Request §2.2; no named approval received |
| Stale `RUNNING` blocks until cancelled | Workflow owner | **PENDING** | Request §3.1 |
| Start stays in the editor header | Workflow owner | **PENDING** | Request §3.2 |
| Manual Start and case input | Workflow owner | **PENDING** | Request §3.3 |
| §11 duplicate-row query | Workflow engineering (read-only run) | **DONE** | §4: 0 duplicate groups, 0 active-index |
| Partial unique index | Workflow owner + migration owner | **PENDING** | §4 recommendation; no migration created |

No decision is approved, rejected or not applicable in this phase except the read-only
query, which is completed.
