# CASE — Start Node (Phase 3A) approval record

**Status: PROPOSED — AWAITING OWNER DECISIONS. No decision in this record is approved.**
**Date opened:** 2026-12-13
**Branch:** `feature/ai-intent-2` at `5ae70f28`
**Phase:** 3A.7 (documentation only)

This file is the formal record for the decisions needed to close the Start Node feature. It
replaces no code, migration or audit contract. The request text and the database evidence are
in [`PHASE3A_OWNER_DECISIONS.md`](PHASE3A_OWNER_DECISIONS.md); this file adds the approval
fields that an owner must complete.

**Rule:** an approval needs a named owner, a role, an exact decision, any conditions, a date
and the source (email, meeting minute, signed review or ticket). A general team
acknowledgement, this task request, or the fact that the code exists is **not** approval.
Until an owner answers, every decision stays **PENDING** and no related change is allowed.

---

## 1. Decision index

| ID | Decision | Owner | State |
|---|---|---|---|
| S1 | Option B duplicate-start predicate | Security owner | **PENDING** |
| S2 | Extra `closed_at IS NULL` condition | Security owner | **PENDING** |
| S3 | Transaction-scoped advisory lock and lookup/insert order | Security owner | **PENDING** |
| A1 | Refused duplicate start writes no new audit event | Audit owner | **PENDING** |
| A2 | `web_form` maps to `WEB_FORM` instead of `WEB_APP` | Audit owner | **PENDING** |
| W1 | Stale `RUNNING` execution keeps blocking manual starts | Workflow owner | **PENDING** |
| W2 | Start action stays in the Workflow Editor header | Workflow owner | **PENDING** |
| W3 | Manual Start requests case input before it runs | Workflow owner | **PENDING** |
| D1 | Partial unique index on the active-run key | Workflow + database owner | **PENDING** |

Evidence for every decision: the implemented code listed in each section, the tests that
exercised it, the Phase 3A.3 browser run, and the Phase 3A.4 read-only query.

---

## 2. Security owner decisions

### S1 — Option B duplicate-start predicate

**Decision requested:** accept Option B: one active **manual** run per operator per workflow
template. The implemented predicate is:

```sql
WHERE template_id = %s
  AND created_by  = %s
  AND source      = 'WEB_APP'
  AND status IN ('RUNNING', 'PAUSED')
  AND closed_at IS NULL
ORDER BY created_at DESC, instance_id DESC
```

It refuses with HTTP 409 and creates no row. `PAUSED` includes Gate 1, Gate 2 and File
Intake. Terminal rows never block. `created_by = NULL` (deleted operator) blocks nobody. The
guard has no `run_once` exemption because `runOnce` comes from the client.

**Implementation evidence:** `backend/src/workflow/start_guard.py` (`ACTIVE_STATUSES`,
`active_manual_runs`); called from `backend/src/workflow/instance_service.py:594` inside the
start transaction. Tests: `backend/tests/workflow/integration/test_duplicate_start.py`
(12 tests) and the HTTP 409 test in `test_api_routes.py:739`. Browser: Phase 3A.3 duplicate
banner and one active row.

**Record:**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Security owner |
| Decision | **PENDING** |
| Conditions / requested changes | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

### S2 — Extra `closed_at IS NULL` condition

**Decision requested:** accept `closed_at IS NULL` as an extra consistency check only.
`status` alone decides, because `closed_at` was added later with no backfill. A terminal
legacy row with `closed_at = NULL` must not block.

**Implementation evidence:** `start_guard.py` docstring and query; test
`test_a_terminal_row_without_closed_at_does_not_block`.

**Record:**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Security owner |
| Decision | **PENDING** |
| Conditions / requested changes | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

### S3 — Advisory lock and lookup/insert order

**Decision requested:** accept a transaction-scoped advisory lock, a lookup after the lock,
and the instance insert in the same transaction:

- Key: `start:<template_id>:<created_by>`, hashed with `hashtextextended(..., 0)`.
- Call: `pg_advisory_xact_lock(...)`; released at commit or rollback.
- Isolation: PostgreSQL default **READ COMMITTED**.
- Same operator and template wait; different operators do not block each other.
- The lock is taken before the audit write, so start order is always start-lock then
  audit-lock (no deadlock cycle).

**Implementation evidence:** `start_guard.py` `lock_manual_start`; call site in
`instance_service.py`; concurrency test
`test_concurrent_starts_from_one_operator_create_one_row` (real PostgreSQL, `asyncio.gather`:
one success, one conflict, one row).

**Record:**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Security owner |
| Decision | **PENDING** |
| Conditions / requested changes | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

---

## 3. Audit owner decisions

### A1 — Refused duplicate start writes no new audit event

**Decision requested:** confirm that a 409 refusal writes **no** `audit_events` row, changes
no state, and invents no action name. Successful manual starts keep
`TEMPLATE_MANUALLY_SELECTED`, `TEMPLATE_INSTANTIATED` and `GATE1_SUBMITTED` as today.
Alternative: name a catalogue action that should record a refusal. The Workflow Module will
not add an audit action without that named decision.

**Implementation evidence:** `start_guard.py` raises `conflict(...)` before any write; test
`test_a_refused_start_writes_no_instance_and_no_audit_event`.

**Record:**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Audit Module owner |
| Decision | **PENDING** |
| Conditions / requested changes | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

### A2 — `web_form` source mapping

**Decision requested:** decide whether `web_form` should map to `WEB_FORM` instead of
`WEB_APP` in `backend/src/ai_intent/selection.py` `SOURCE_LABELS`. `web`, `api` and unknown
values stay `WEB_APP`.

Current mapping (unchanged): all four inputs map to `WEB_APP`.

Effect of a change:

- An audit-visible `source` value changes for any run started from a web-form message.
- A selection condition that reads `source == 'WEB_APP'` would stop matching web-form
  messages.
- One test expectation changes:
  `test_a_web_form_message_uses_the_run_source_label` asserts `WEB_APP`.
- No live web-form caller exists today: the ingress worker polls Gmail and Telegram, and
  trigger starts pass `source=channel`. `WEB_FORM` is already a valid value in the source
  check constraint and the audit vocabulary.

**Rule:** no mapping change before this decision. If approved, the change is one constant
plus that test expectation.

**Record:**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Audit Module owner |
| Decision | **PENDING** (approve `WEB_FORM`, keep `WEB_APP`, or a different rule) |
| Conditions / requested changes | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

---

## 4. Workflow owner decisions

### W1 — Stale `RUNNING` keeps blocking

**Decision requested:** confirm that a run left `RUNNING` by a process crash keeps blocking
that operator for that template until the run is closed or cancelled. The guard will not
cancel, restart, resume or recover the run. The 409 message tells the user to open or cancel
the active run.

**Implementation evidence:** `start_guard.py`; test `test_a_running_row_blocks_the_next_start`;
design §10.

**Record:**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Workflow product owner |
| Decision | **PENDING** |
| Conditions / requested changes | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

### W2 — Start action placement

**Decision requested:** confirm the Start action stays in the Workflow Editor header for an
approved, active, saved template, and that the canvas Start card stays structural only (it
never starts a run). Visibility needs all of: `APPROVED`, active, not dirty, and
`workflow:start` permission. The backend route is the authority.

**Implementation evidence:** `WorkflowEditor.tsx:875–921`, `:1750`; `StartNode.tsx`;
`WorkflowEditor.start.test.tsx` (8 tests); Phase 3A.3 browser checks.

**Record:**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Workflow product owner |
| Decision | **PENDING** |
| Conditions / requested changes | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

### W3 — Manual Start and case input

**Decision requested:** decide whether the header Start must ask for case input before it
creates a run. Today it sends `{templateId}` only and no workflow declares start input as
required. This record does not add an input requirement.

**Record:**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Workflow product owner |
| Decision | **PENDING** |
| Conditions / requested changes | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

---

## 5. Database / architecture decision

### D1 — Partial unique index on the active-run key

**Evidence (Phase 3A.4, read-only, 2026-12-13):**

- Environment: development database `case_workflow_db`, `127.0.0.1:5433`, application role,
  `transaction_read_only = on`.
- Total instances: **331**.
- Active `WEB_APP` rows: **14**.
- Duplicate groups by `(template_id, created_by)`: **0**.
- Terminal rows with `closed_at IS NULL`: 0.
- Partial unique index on that key for `WEB_APP`: **0** (absent).

**Decision requested:** choose one:

1. Add a partial unique index on `(template_id, created_by) WHERE source = 'WEB_APP' AND
   status IN ('RUNNING','PAUSED') AND closed_at IS NULL` in a new migration, then apply it
   only with separate authorization.
2. Defer the index; the advisory lock plus guard stays the only protection.
3. Reject the index.

The cleanup precondition is met (zero duplicates). The predicate in the index must match the
guard exactly. No migration was written or applied in Phase 3A.

**Record:**

| Field | Value |
|---|---|
| Owner name | *not recorded* |
| Role | Workflow + database owner |
| Decision | **PENDING** (option 1, 2 or 3) |
| Conditions / requested changes | *not recorded* |
| Date | *not recorded* |
| Evidence source | *none received* |

---

## 6. How to close this record

1. An owner writes their name, role, decision and date in the table, and attaches or cites
   the evidence source.
2. A reviewer checks that no condition was skipped.
3. Only then may a follow-up task change code (for A2), add a migration (for D1), or mark the
   Start Node complete.

## 7. Current result

No owner has answered. All nine decisions are **PENDING**. The only completed item is the
read-only duplicate-row query. The Start Node stays **implementation complete, owner
decisions pending**; it is not formally closed.
