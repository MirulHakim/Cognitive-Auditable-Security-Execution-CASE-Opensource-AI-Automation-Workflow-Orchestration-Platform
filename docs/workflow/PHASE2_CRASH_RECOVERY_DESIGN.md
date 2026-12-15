# CASE — Phase 2 Crash-Recovery Design (corrected, revision 4)

**Status:** corrections round for `DESIGN CORRECTIONS REQUIRED` (Phase 2D review).
**Date:** 2026-12-12
**Branch:** `feature/ai-intent-2` at `85b4463d`; upstream reference `origin/develop` `16267d57`.
**Scope:** design and documentation only. No source, migration, database, environment, flag or Git change was made.

**Label legend**

| Label | Meaning |
|---|---|
| **EXISTING** | Verified in the current source at the cited location. |
| **PROPOSED** | Design only. Not implemented, not migrated, not enabled. |
| **BLOCKED** | Needs another owner's decision. |
| **DEFERRED** | Outside crash recovery. |

**Verdict:** see §22.

---

## 1. Baseline (re-verified for this revision)

| # | Fact | Source | Label |
|---|---|---|---|
| B1 | The intake payload is built in memory and the status change commits before the payload reaches the engine. No durable copy exists. | `instance_service.py` `submit_intake` (payload `:985`, transaction `:1003`, `RUNNING` `:1059`, resume `:1070`) | EXISTING |
| B2 | A gate decision is not tied to an interrupt. | `migrations/016:50-66`; `instance_repo.py:269-334`; `instance_service.py:806/867/920` | EXISTING |
| B3 | `resume_attempts`, `resume_started_at`, `resumed_at` are read but never written. `gate_decision()` maps `resume_started_at` to the API key `resumeStartedAt`. | `instance_repo.py:308-334` | EXISTING |
| B4 | Delivery resolution changes only the ledger. No actor, no audit event. | `delivery_outbox.py` `resolve`; `routes.py:367-397` | EXISTING |
| B5 | No recovery action exists in the catalogue. | `backend/src/audit/catalogue.py:29-78` | EXISTING |
| B6 | The engine has no state reader. | `engine.py:419-436` | EXISTING |
| B7 | Interrupt identity is `Interrupt.id`; the payload has none. | `engine.py:62-73`, `:105`, `:258` | EXISTING |
| B8 | The status check has no `BLOCKED`. | `migrations/006:61-63` | EXISTING |
| B9 | `workflow_gate_decisions.decided_by_role` accepts only `admin`, `operator`, `auditor`. | `migrations/016:55` | EXISTING |
| B10 | Intake text is capped at 40,000 characters. | `file_reader.py:270-283` | EXISTING |
| B11 | A completed intake keeps only 4,000 characters in `step_runs.result`. | `steps.py:461-478` | EXISTING |
| B12 | Upload cap is 15 MB. | `routes.py:44` | EXISTING |
| B13 | The outbox never resends `UNCERTAIN`; a `DELIVERED` row is reused without a provider call. | `delivery_outbox.py` `claim`; `outbound.py:327-330`, `:402-411` | EXISTING |
| B14 | `provenance_records` is unique per `(workspace_id, execution_id)`; `seal_provenance` is idempotent; `case_app` may read it. | `migrations/001:56-72`; `service.py:210-224`; `migrations/003:17` | EXISTING |
| B15 | `_fail_instance` writes only the instance, audit and lease. It never updates the checkpoint. | `instance_service.py:1137-1193` | EXISTING |
| B16 | Recovery writes to non-checkpoint tables have no database trigger. Only the three checkpoint tables are fenced. | `migrations/017:196-218` | EXISTING |

### 1.1 Library evidence (LangGraph 1.2.24)

Probes were run on 2026-12-12 with `MemorySaver` and small graphs. Temporary files; no project or database write.

| Probe | Result | Use |
|---|---|---|
| `aget_state` for a thread with no checkpoint | `values={}`, `next=()`, `interrupts=()`, `created_at=None`, `metadata=None`, `checkpoint_id=None` | C0 detection |
| `aget_state` for a paused graph | metadata present, `next=('gate',)`, one interrupt | C6 detection |
| `aget_state` after completion | `next=()`, values complete, metadata present | C3 detection |
| Crash inside a node | `next=('b',)`, no interrupt, values from the previous checkpoint | C8 |
| `ainvoke(None)` after that crash | re-ran **only** the pending node | mid-node mechanism |
| `ainvoke(None)` while an interrupt is pending | no-op; same checkpoint, interrupt still pending | must be refused |
| Resume with a consumed/unknown id mapping | not an error; may be ignored or consume with `None` depending on graph shape | pre-resume checks are mandatory |

The interrupt id is stable across reads and a fresh compiled graph with the same checkpointer. Only `MemorySaver` was used; the Postgres saver was not exercised.

### 1.2 Limits

* No database was read or written; no migration was applied.
* No test was run for Phase 2.
* No test result is quoted as new evidence.
* Phase 1C/1E source documents are not in the repository.

---

## 2. Architecture and classification

**Recovery never bypasses the delivery outbox, never creates a human decision, and never reopens a closed run.** It can cause an external send in exactly one case: re-entering the `deliver` node for a delivery row that is still `PENDING` (§5.5). That send goes through `deliver_terminal` and the outbox claim. Recovery never calls a provider directly.

```
discover open runs (status RUNNING, no live lease)
discover closed runs without a seal record (separate, bounded)
  -> claim (takeover) -> classify -> choose ONE action -> act -> reconcile/complete -> release/block
```

### 2.1 Evidence used

| Source | Fields |
|---|---|
| Snapshot | `values`, `next`, `interrupts`, `created_at`, `metadata`, `config.configurable.checkpoint_id` |
| Instance row | `status`, `closed_at`, `final_status`, `failure_code`, `current_step`, `cursor_index` |
| Gate decisions | `interrupt_id`, `decision`, `decided_by`, `resume_started_at`, `resume_called_at`, `applied_at` |
| Intake | `workflow_intake_submissions` row and `resume_state` |
| Audit | `provenance_records` for `(workspace_id, execution_id)` — read only |
| Delivery | `workflow_deliveries` status per terminal step |

### 2.2 Terminal-first rule (fixes H2, M6)

The instance row is read first. **If the run is closed, the checkpoint never decides whether it is inconsistent merely because `next` is non-empty.** `_fail_instance` (B15) closes a run while the checkpoint is still paused or mid-node, so that shape is normal for a failed run.

Terminal branch, in order:

1. Require `closed_at IS NOT NULL` and `status IN ('COMPLETED','REJECTED','CANCELLED','FAILED')`. Otherwise the row is inconsistent → `C5`.
   * **A closed row with `final_status IS NULL` is the A6 out-of-scope case, not `C5` (fixes B3).** Stop the terminal branch here. Do not read the checkpoint, do not classify it, do not seal it, do not set `BLOCKED`, and leave its recovery state unchanged. The seal query never selects it; the independent A6 report (§11.1) lists it for a person.
2. Read the snapshot best effort:
   * read failure → `C1`, retried until the classification cap (`WORKFLOW_RECOVERY_MAX_CLASSIFICATIONS`, §13 S14), then `BLOCKED`; do not seal while the checkpoint cannot be checked;
   * no checkpoint (`created_at`, `metadata`, `checkpoint_id` all absent) → consistent;
   * checkpoint has a terminal `finalStatus` → it must map to the instance outcome (table below), else `C5`;
   * checkpoint has no terminal `finalStatus` → consistent only when `status='FAILED'` and `failure_code IS NOT NULL` (the `_fail_instance` path); any other status is `C5`.
3. `C4` → seal-only (§11) if unsealed, otherwise `DONE`.

**Terminal outcome mapping (M6)**

| Instance status / final_status | Acceptable checkpoint `finalStatus` |
|---|---|
| `COMPLETED` / `DELIVERED` | `DELIVERED` or absent |
| `REJECTED` / `REJECTED_GATE1` | `REJECTED_GATE1` or absent |
| `REJECTED` / `REJECTED_GATE2` | `REJECTED_GATE2` or absent |
| `CANCELLED` / `CANCELLED` | absent (cancel never writes a graph terminal state) |
| `FAILED` / `FAILED` | `FAILED` or absent |

Any other combination is `C5_TERMINAL_CONTRADICTION` → `BLOCKED`; do not seal, because the audit record would encode the wrong business outcome. A missing instance `final_status` is not in this table: it is the A6 out-of-scope case above. It is reported, not blocked and not sealed.

### 2.3 Classification for open runs

| Class | Condition |
|---|---|
| `C0_NO_CHECKPOINT` | `created_at IS NULL` and `metadata IS NULL` and `checkpoint_id IS NULL` and `next=()` |
| `C1_CHECKPOINT_UNREADABLE` | `aget_state` raises or times out |
| `C2_CHECKPOINT_INCOMPLETE` | checkpoint exists but `values` lacks a required key (`instanceId`, `steps`, `cursor`, `events`) or `instanceId` differs (the `events` key rule is specific to this engine's `ExecutionState`) |
| `C3_FINISHED_UNRECONCILED` | `next=()`, `values["finalStatus"]` is terminal, run open |
| `C6_GATE_PENDING` | one interrupt with `kind='approval'`, `gate in (1,2)`, and `next=('gate1',)`/`('gate2',)` |
| `C7_INTAKE_PENDING` | one interrupt with `kind='intake'` and `next=('run_step',)` |
| `C8_NODE_PENDING` | no interrupt, `next` has exactly one name, and it is `run_step` or `deliver` |
| `C9_AMBIGUOUS` | anything else (more than one interrupt, more than one pending node, unknown node) |

Closed runs do not use this table; they use §2.2 (`C4`, `C5`, `C1`).

### 2.4 Decision table

| Class | Action |
|---|---|
| `C0` + open `RUNNING` | restart from the run row (§13 S2) |
| `C0` + `PAUSED` | `BLOCKED NO_CHECKPOINT_UNEXPECTED` |
| `C1` | retry with backoff; after `WORKFLOW_RECOVERY_MAX_CLASSIFICATIONS` (10) failed reads → `BLOCKED CHECKPOINT_UNREADABLE`, written under a takeover (§13 S14, B4) |
| `C2` | `BLOCKED CHECKPOINT_INCOMPLETE` |
| `C3` | reconcile only |
| `C4` | seal-only if unsealed, else `DONE` (§11) |
| `C5` | `BLOCKED`, reason `STATUS_INCONSISTENT` or `TERMINAL_CONTRADICTION` |
| `C6` | gate path (§4) |
| `C7` | intake path (§3) |
| `C8` | mid-node re-entry (§5) |
| `C9` | `BLOCKED RECOVERY_AMBIGUOUS` |

**Reconciliation rule (fixes H3):** `_reconcile` may be called only for:

* `C3` — the checkpoint proves the graph finished and has a terminal outcome;
* `C6` — to sync a paused run to `PAUSED` without an engine call.

`_reconcile` must never be called for `C8`. A `C8` run has no terminal outcome; `_reconcile` would write `FAILED`. `C8` uses re-entry.

**Safety rules**

1. No checkpoint metadata is not success.
2. `next=()` with no checkpoint is never reconciled.
3. Disagreement becomes `C5`/`C9`, never a guess.
4. Unclassifiable or contradictory runs become `BLOCKED`, never `FAILED`.
5. `BLOCKED` is a new status (018), not terminal: `closed_at` and `final_status` stay null, and discovery excludes it.

---

## 3. Durable intake submission

### 3.1 Table (PROPOSED)

```sql
CREATE TABLE IF NOT EXISTS workflow_intake_submissions (
    instance_id          UUID NOT NULL
                           REFERENCES workflow_instances(instance_id) ON DELETE RESTRICT,
    step_id              TEXT NOT NULL CHECK (btrim(step_id) <> ''),
    submission_id        UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    submission_hash      TEXT NOT NULL CHECK (submission_hash ~ '^[0-9a-f]{64}$'),
    actor_id             TEXT NOT NULL CHECK (btrim(actor_id) <> ''),
    actor_role           TEXT NOT NULL CHECK (actor_role IN ('admin','operator','auditor')),
    source               TEXT NOT NULL,
    file_name            TEXT NOT NULL,
    mime_type            TEXT NOT NULL,
    bytes                BIGINT NOT NULL CHECK (bytes > 0),
    method               TEXT NOT NULL,
    chars                INTEGER NOT NULL CHECK (chars >= 0),
    total_chars          INTEGER NOT NULL CHECK (total_chars >= chars),
    text                 TEXT NOT NULL CHECK (char_length(text) <= 40000),
    ai_summary           TEXT CHECK (ai_summary IS NULL OR char_length(ai_summary) <= 8000),
    file_hash            TEXT NOT NULL CHECK (file_hash ~ '^[0-9a-f]{64}$'),
    facts                JSONB NOT NULL DEFAULT '{}'::jsonb
                           CHECK (jsonb_typeof(facts) = 'object'),
    extraction_status    TEXT NOT NULL
                           CHECK (extraction_status IN ('EXTRACTED','NO_FACTS','FAILED','SKIPPED')),
    resume_state         TEXT NOT NULL DEFAULT 'AUTHORISED'
                           CHECK (resume_state IN ('AUTHORISED','CALLED','APPLIED','BLOCKED')),
    resume_attempts      INTEGER NOT NULL DEFAULT 0 CHECK (resume_attempts >= 0),
    resume_started_at    TIMESTAMPTZ,
    resume_called_at     TIMESTAMPTZ,
    applied_at           TIMESTAMPTZ,
    last_error           TEXT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (instance_id, step_id),
    CHECK (resume_state <> 'APPLIED' OR applied_at IS NOT NULL)
);
```

`resume_state`: `AUTHORISED` = committed, engine not called; `CALLED` = a worker called resume; `APPLIED` = reconciliation saw the step complete; `BLOCKED` = a person must act.

### 3.2 Canonical hash

`submission_hash = sha256_hex(canonical_json(payload))` using the existing helper (`src/standardization/utils.py`): sorted keys, `separators=(',',':')`, UTF-8. Exact field set:

```
instance_id, step_id, actor_id, actor_role, source,
file_name, mime_type, bytes, method, chars, total_chars,
text, ai_summary, file_hash, facts, extraction_status
```

`None` is JSON `null`. One function, `intake_submission_hash(row)`, is used by the writer and the reader.

### 3.3 Transaction boundary

`T_intake`: lock the run row (`FOR UPDATE`); require `PAUSED`, open and `current_step=step_id`; `takeover`; insert with `ON CONFLICT DO NOTHING`; apply the duplicate rule; write the audit rows with `session=tx`; merge facts; set `RUNNING`; commit. The engine call follows the commit, and its payload is rebuilt from the row.

### 3.4 Duplicate rule

| Existing row | Action |
|---|---|
| Same `file_hash` + same `actor_id` + same `step_id` | same submission; do not overwrite; resume only if `AUTHORISED` |
| Different `file_hash` or `actor_id` | `409 INTAKE_ALREADY_SUBMITTED`; no resume |

The file hash is one input to this decision, not proof of the whole submission.

### 3.5 Limits (Workflow decision, PROPOSED)

text ≤ 40,000 characters; summary ≤ 8,000; facts ≤ 50 entries with values ≤ 500 characters; canonical JSON ≤ 512 KB, else 413 `INTAKE_PAYLOAD_TOO_LARGE`. 64 KB is too small: 40,000 characters can be 160 KB in UTF-8 before the other fields. `jsonb` moves large values out of the row header.

### 3.6 Retention

File bytes stay out of this table. Keep the row for the life of the run and after it; `step_runs` keeps only 4,000 characters. Retention and erasure are DEFERRED to the data owner (§19). No deletion path exists before that decision.

---

## 4. Gate identity: pre-resume and post-resume verification

### 4.1 Pre-resume

1. Read `snapshot = engine.state(instance_id)`; require class `C6`, exactly one interrupt, `value.gate == g`, and the expected gate node in `next`.
2. Lock the instance row `FOR UPDATE`; require `current_step = gate_g`, `closed_at IS NULL` and `status IN ('PAUSED','RUNNING')`.
3. Require the stored decision for `g` with `interrupt_id == interrupts[0].id`, a decision value, and `applied_at IS NULL`.
4. Gate 1 only: compare the recomputed working-copy hash with `approved_template_hash`.
5. `takeover` in the same transaction (lock order: instance → lease).
6. Cap check and atomic claim, in this transaction (fixes A2):
   * Cap read (fixes N6): `COALESCE((SELECT attempts FROM workflow_recovery_state WHERE instance_id = %s), 0) >= 5`, or the decision's `resume_attempts >= 3` → `BLOCKED RECOVERY_EXHAUSTED`; commit; stop. This read gives a clear reason only; the upsert below is authoritative, so a missing row counts as 0 and cannot bypass the cap.
   * Else `INSERT INTO workflow_recovery_state (instance_id, state, attempts) VALUES (%s,'CLAIMED',1) ON CONFLICT (instance_id) DO UPDATE SET attempts = workflow_recovery_state.attempts + 1, state='CLAIMED', claimed_generation=%s, updated_at=clock_timestamp() WHERE workflow_recovery_state.attempts < %s RETURNING attempts`. Zero rows means another worker reached the cap first → `BLOCKED RECOVERY_EXHAUSTED`; commit; stop.
   * `UPDATE workflow_gate_decisions SET resume_attempts = resume_attempts + 1, resume_started_at = clock_timestamp() WHERE instance_id = %s AND gate = %s AND interrupt_id = %s AND applied_at IS NULL AND resume_attempts < %s RETURNING resume_attempts`.
   * If that update affects 0 rows, re-read the decision **in this same transaction** (the instance row lock holds it) and choose by cause (fixes B1):

     | Re-read evidence | Result |
     |---|---|
     | `applied_at IS NOT NULL` | the decision was consumed by another path. Commit the claim (the attempt stays counted, which is conservative), release, and classify (`C3`/`C8`). Do **not** mark `BLOCKED`. |
     | `interrupt_id` differs from the snapshot interrupt | `BLOCKED IDENTITY_MISMATCH`; commit; stop. |
     | `resume_attempts >= 3` | `BLOCKED RECOVERY_EXHAUSTED`; commit; stop. |
     | `applied_at IS NULL`, `interrupt_id` matches and `resume_attempts < 3` | impossible under the instance lock; roll back and let the next sweep retry once. |

     The lease and generation from step 5 stay in force. A concurrent normal request or recovery worker cannot turn a successfully consumed decision into a false `BLOCKED`, because the consumed case is checked first and never writes `BLOCKED`.
7. Commit.

A claim is consumed when this transaction commits, whether or not the engine call is made. The instance row lock serialises every claim for one run, so two workers cannot both pass the cap check. Read-only classification never touches these counters.

Any other failure is a refusal: `last_error` is set; if the run cannot proceed it becomes `BLOCKED`.

### 4.2 The call and its bookkeeping (fixes M3, A1, A7)

Before the engine call, one short transaction `T_called`, in the same lock order as the claim (instance → lease → decision):

1. `SELECT closed_at, status FROM workflow_instances WHERE instance_id = %s FOR SHARE`; require `closed_at IS NULL` and `status IN ('RUNNING','PAUSED')`. A cancel either waits for this lock or has already closed the run; the check fails closed.
2. `SELECT generation, owner, released_at, expires_at FROM workflow_run_leases WHERE instance_id = %s FOR SHARE`; require the claim's generation, the claim's owner, `released_at IS NULL`, `expires_at > clock_timestamp()`.
3. `UPDATE workflow_gate_decisions SET resume_called_at = clock_timestamp() WHERE instance_id = %s AND gate = %s AND interrupt_id = %s AND applied_at IS NULL`. There is **no** `resume_called_at IS NULL` condition: a retry overwrites the informational marker (fixes A1).
4. If the update affects 0 rows, re-read the decision row in the same transaction (fixes A7):
   * `applied_at` is set → the decision was consumed by another path. Commit, do **not** rewrite the marker, do **not** call; classify the checkpoint (`C3`/`C8`).
   * `interrupt_id` differs or the row is missing → roll back this transaction, then **re-verify the lease** (generation, owner, `released_at IS NULL`, not expired) in a short follow-up transaction. Only if it still holds, write `BLOCKED IDENTITY_MISMATCH`; if a cancel or takeover revoked it, write nothing (N3). No call.
5. Commit.

`resume_called_at` is **informational only**. The claim (§4.1) already counted the attempt; `T_called` never increments `attempts` or `resume_attempts`. The checkpoint fence is the safety control: a stale call's write is rejected with 45001. A crash after the commit and before the call leaves the marker set; the next sweep makes a new claim and `T_called` overwrites the marker. The claim cap bounds the retries, so there is no infinite loop (A1).

Then: enter `lease_token(token)`, heartbeat, call `Command(resume={stored_interrupt_id: payload})`, stop and await the heartbeat, write `resumed_at`, reconcile, and let the reconcile transaction set `applied_at`.

Crash windows are in §4.5.

### 4.3 Post-resume verification (fixes K3)

Read the resulting checkpoint before writing any terminal state. Require:

1. the gate interrupt for `g` is gone;
2. exactly one event for the current gate `g`, and it matches its stored decision (decision value and `performedBy`);
3. every earlier gate (only gate 1 when `g=2`) has exactly one event and it matches that gate's stored decision;
4. no event exists for a gate that has no stored decision;
5. no duplicate event for `g`;
6. `next` is the expected next node (`run_step` after gate 1, `deliver` after gate 2) or `()` at the end.

**Gate 2 rule:** gate 2 requires the gate-1 event to be present and to match the stored gate-1 decision. It is never rejected because gate 1 was already decided. Only an unexpected *new* event, a mismatch, or a duplicate causes a refusal.

A mismatch is `BLOCKED` with reason `BLOCKED_GATE_MISMATCH`; there is no automatic retry.

This closes the failure mode where a resume with an empty or wrong value is accepted: at gate 1 it would produce a `REJECTED` event, and reconciliation would otherwise seal `REJECTED_GATE1`.

### 4.4 Decision identity

`interrupt_id` is stored on the decision row. Nullable only for legacy rows, which are `BLOCKED` (`INTERRUPT_ID_UNKNOWN`) and never resumed. Recovery never writes a decision row (B9), and never fabricates an actor.

### 4.5 Crash windows

| Situation | Evidence | Action |
|---|---|---|
| Claim committed, call not made | `resume_called_at IS NULL`, interrupt pending | retry: a new claim counts one more `resume_attempts`; `T_called` writes the marker |
| Marker written, call not made | `resume_called_at` set, interrupt pending | retry with the same id; `T_called` overwrites the marker; the claim cap bounds the retries (A1) |
| Call made, checkpoint unchanged | interrupt pending, decision not applied | one more claim with the same id; when the claim budget is spent, `BLOCKED RECOVERY_EXHAUSTED` (N1) |
| Claim cap or run cap reached | `resume_attempts >= 3` or `attempts >= 5` | `BLOCKED RECOVERY_EXHAUSTED`; no call, no marker (A2) |
| Decision consumed while `T_called` runs | `applied_at` already set | no marker rewrite, no call; classify (`C3`/`C8`) (A7) |
| Checkpoint advanced to a node, gate event matches | interrupt gone, event matches, `next` is `run_step`/`deliver`, `applied_at IS NULL` | **`C8` path**: validate, set `applied_at` in the claim transaction, re-enter the pending node (§5). Never resume again. |
| Checkpoint terminal, gate event matches | `next=()`, terminal finalStatus, `applied_at IS NULL` | `C3`: reconcile, set `applied_at` |
| Checkpoint advanced, event differs | event mismatch | `BLOCKED BLOCKED_GATE_MISMATCH` |
| Checkpoint at the other gate | other interrupt pending | `BLOCKED CHECKPOINT_AHEAD` |

The distinction is evidence-based: a consumed decision has an event in the state; an unconsumed decision does not.

---

## 5. Mid-node recovery

### 5.1 Preconditions

1. Class is `C8_NODE_PENDING`.
2. `len(snapshot.interrupts) == 0`.
3. `snapshot.next` has exactly one name.
4. The name is `run_step` or `deliver`. A gate node never qualifies.
5. `snapshot.values["instanceId"] == instance_id`.
6. Instance is `RUNNING`, `closed_at IS NULL`.
7. **No decision or submission is authorised but unconsumed.** A decision is unconsumed when its gate event is absent from the checkpoint state; a submission is unconsumed when its intake step is not complete. If one is unconsumed, the gate/intake path wins and this path refuses. If it is consumed but `applied_at IS NULL`, this path is allowed and the claim transaction sets `applied_at` (fixes H1).
8. The lease is held and the fence is on.
9. `workflow_recovery_state.attempts < MAX_RECOVERY_ATTEMPTS` (5), checked and claimed atomically in the claim transaction (`attempts = attempts + 1`, zero rows → `BLOCKED RECOVERY_EXHAUSTED`).
10. When the pending node is `deliver` (fixes A3): the delivery service is configured, `outbox is not None`, and the engine uses the same `DeliveryOutbox` instance as normal execution. If any is missing, do not re-enter; `BLOCKED DELIVERY_OUTBOX_MISSING`; no provider call. Recovery must never use the `outbox is None` direct-send path in `deliver_terminal`.

Contradictory evidence (event present but actor or decision mismatch, event for a gate with no stored decision) → `BLOCKED`, no re-entry.

### 5.2 Mechanism

`await graph.ainvoke(None, config)` under `lease_token(token)` and the heartbeat. The probe confirms it re-runs only the pending task. It is never used while an interrupt is pending (no-op) and never for a gate node.

Wrapper:

```
async def continue_pending(instance_id) -> dict   # graph.ainvoke(None, config)
```

### 5.3 What is re-run

| Pending node | Work |
|---|---|
| `run_step` | the step at `values["cursor"]`; if it is `intake`, an interrupt appears and the next classification is `C7` |
| `deliver` | the terminal steps in sequence, with §5.5 |

### 5.4 Side effects (not claimed safe in general)

| Step type | Second run | Mitigation |
|---|---|---|
| `document` | second file, different hash; older files orphaned | accepted risk; disk cleanup DEFERRED |
| `llm_agent` / `agent_react` | second model call, hash may differ | accepted risk |
| `intake` | interrupt re-raised | §3 |
| `query` | read-only query repeats | accepted |
| `notification` | simulated; never sends | accepted |
| `deliver` | see §5.5 | outbox |

### 5.5 Delivery during recovery (fixes K1, H4)

Recovery may cause one external send, and only through `deliver_terminal` and the outbox claim: a `PENDING` row with no evidence of a prior attempt. Recovery never calls a provider, never writes a provider result, and never resends.

**Outbox precondition (fixes A3):** re-entry into `deliver` requires a configured delivery service and a wired `DeliveryOutbox` — the same instance used by normal execution. Without it, `deliver_terminal` sends directly with no ledger row (`outbound.py:380-392`). The wrapper checks this before calling the node, writes `BLOCKED DELIVERY_OUTBOX_MISSING`, and makes no provider call.

| Delivery row | `deliver_terminal` behaviour | Recovery result |
|---|---|---|
| `PENDING` | claimed atomically, sent once | normal completion; the event records the outcome |
| `DELIVERED` | returns the recorded result, no provider call (`outbound.py:402-411`) | continue; no send |
| `ATTEMPTING`, fresh | claim refused; `DELIVERY_IN_PROGRESS` (`:329-330`) | `BLOCKED DELIVERY_IN_PROGRESS`; retry after the 300 s claim lease |
| `ATTEMPTING`, stale | `claim` moves it to `UNCERTAIN`; the follow-up read sees `UNCERTAIN` | `BLOCKED DELIVERY_UNCERTAIN`; never resent |
| `UNCERTAIN` | raises `DELIVERY_UNCERTAIN` (`:410-411`) | `BLOCKED DELIVERY_UNCERTAIN`; never resent |
| `FAILED` (definite) | raises a definite delivery error (`:404-409`) | `BLOCKED DELIVERY_FAILED` plus the error code; evidence preserved for a person |
| outbox or delivery service missing | the node is not called | `BLOCKED DELIVERY_OUTBOX_MISSING`; provider calls = 0; ledger unchanged |

The recovery wrapper catches `DeliveryError` and maps it to `BLOCKED` with the code. It never calls `_fail_instance` and never closes the run as `FAILED`. Only the normal request path may fail a run, and only through its existing rules.

### 5.6 After the call

1. Re-read the snapshot.
2. If `next=()` or an interrupt appeared, classify again within the attempt cap.
3. Reconcile only if the new class is `C3` (terminal) or `C6` (sync); otherwise follow the new class.

---

## 6. Recovery actor and audit contract (BLOCKED)

Recovery is a system process. It must never write a human identity.

`_reconcile` and `_reconcile_events` take a `CurrentUser` and write every audit row with that actor. Recovery needs a system actor object for those rows. This is the same Audit decision as the recovery actions.

| ID | Question | Owner | Effect |
|---|---|---|---|
| A1 | Canonical system actor identifier | Audit | no recovery audit row can be written |
| A2 | Canonical system actor role | Audit | same |
| A3 | Distinguishable from `ADMIN` | Audit | attribution ambiguous |
| A4 | System rows with `execution_id=<instance>` | Audit | evidence cannot join the run |
| A5 | Approve/rename `EXECUTION_RECOVERED`, `EXECUTION_RECOVERY_BLOCKED`, `EXECUTION_RECOVERY_RETRIED` | Audit | no outcome vocabulary |
| A6 | Which events are audited (success, blocked, operator retry, operator pause, backoff, ownership loss) | Audit | event boundary undefined |
| A7 | Delivery-resolution event and details | Audit | operator resolution unaudited (B4) |
| A8 | Allowed metadata keys; no payloads, prompts, recipients, file names | Audit | details cannot be frozen |

Attribution rules (PROPOSED): the stored gate decision keeps its human actor; the recovery event carries the system actor and an action name; step rows keep `performed_by` from the engine event; run-level events written by recovery reconciliation use the system actor. Workflow will not emit an uncatalogued action.

---

## 7. Lease, fencing and ownership rules (fixes M2)

Only the three checkpoint tables are protected by a database trigger (B16). Other workflow writes are protected by transaction-level ownership checks. The design must not claim more than that.

| Table | Protection | Details |
|---|---|---|
| `checkpoints`, `checkpoint_blobs`, `checkpoint_writes` | PostgreSQL trigger `case_checkpoint_fence` | every INSERT/UPDATE rejected without a live generation and owner; DELETE refused for everyone |
| `workflow_gate_decisions` | instance row `FOR UPDATE` + `verify` + `takeover` in the claim transaction | no trigger; a direct write outside that transaction is not fenced by the database |
| `workflow_intake_submissions` | same as gate decisions | same |
| `workflow_recovery_state` | written only by a worker that holds the lease, in a transaction that verifies it | same; `attempts` and `state` writes must not happen outside a claim |
| `workflow_deliveries` | atomic `claim`/`mark_*` statements keyed by `attempts` | no lease generation; at-most-once semantics come from the claim, not from fencing |
| `workflow_instances` | instance row lock + `_verify_owner` inside the reconcile transaction | same as gate decisions |

Rules:

* Every engine call runs under `lease_token(token)`.
* Recovery claims with `takeover`; a live lease is never stolen.
* No engine call runs inside a database transaction.
* A write to a non-checkpoint table without a valid lease is a design defect even though no trigger would reject it.
* Seal-only makes no workflow state change; its bookkeeping needs a lease (or is written only after the seal succeeds).
* **Cancel exception (fixes N5):** the cancel transaction may write `workflow_recovery_state` to `DONE` after it sets the terminal status and revokes the lease. This is safe because the transaction holds the instance row lock: a claim, a takeover or a recovery-state write for the same run waits for it. After commit the run is closed and excluded from discovery, so no worker can act on it. The write is a terminal bookkeeping record, not a recovery action: it increments no counter and needs no generation. A worker that held the old lease fails its next ownership check and writes nothing.
* **Stale-state repair exception (fixes B2):** the repair in §11.3 writes `DONE` for a closed run without a lease. The run is closed, so it cannot be claimed; the instance row lock serialises the write against a cancel, seal or repair. No decision is made and no counter changes.

---

## 8. Shutdown and fence-loss behaviour

| Stage | Behaviour | Lease |
|---|---|---|
| Before a claim | stop the loop | none |
| After claim, before `T_called` | release with `RECOVERY_ABORTED` | safe: no graph call can run |
| After `T_called`, before the call | do not release; let it lapse | conservative; the marker is informational |
| During a node / gate / intake call | cancel the wait, stop and await the heartbeat, write nothing | must lapse |
| During reconciliation | the transaction rolls back, including renewal and release | must lapse |
| Lease expiry during the engine call | the next checkpoint write is rejected (45001); treat as ownership loss | lapsed |
| Ownership loss during reconciliation | roll back; no writes, no seal | other owner |
| Hard kill | nothing runs; TTL expires | lapsed |
| Graceful stop with grace period | wait up to `WORKFLOW_RECOVERY_GRACE_SECONDS`; if the call returns, reconcile; else let the lease lapse | lapsed if unfinished |

**Hard rule:** never release a lease while a graph call may still be running. **On ownership loss:** no step rows, no audit rows, no status change, no seal.

---

## 9. Single-flight across replicas

| Scope | Mechanism | Lifetime | Failure |
|---|---|---|---|
| Same process | one `asyncio.Lock` | the sweep | skip |
| All processes/replicas, open-run sweep | `pg_try_advisory_lock(key_open)` on a dedicated connection | the sweep, released in `finally` and on disconnect | skip this sweep; retry next interval |
| All processes/replicas, seal sweep | `pg_try_advisory_lock(key_seal)` on a separate dedicated connection | the sweep | skip |
| One run | `workflow_run_leases.takeover` | the run lease | skip the run |

**Key derivation (exact):**

```
prefix = b"case:workflow-recovery:open:"  (or b"case:workflow-recovery:seal:")
digest = sha256(prefix + workspace_id.encode("ascii")).digest()
key    = int.from_bytes(digest[:8], "big", signed=True)
```

* 64-bit signed value, passed to `pg_try_advisory_lock(bigint)`.
* A collision with an unrelated advisory lock is possible in principle; the project prefix makes it unlikely, and a collision only causes a skipped sweep, never a wrong write.
* The lock is session-scoped. A pooled connection must not be used; the worker takes a dedicated connection for the sweep.
* Losing the sweep lock skips the sweep only. A run already claimed proceeds under its lease.
* The per-run lease remains the authoritative ownership mechanism.

---

## 10. Resume bookkeeping and recovery limits

### 10.1 Counters

| Counter | Table | Meaning | Bounds |
|---|---|---|---|
| `attempts` | `workflow_recovery_state` | recovery executions for the run | **yes**, 5 per run |
| `classifications` | `workflow_recovery_state` | failed checkpoint reads (`C1`), bounded | **yes**, 10 per run |
| `resume_attempts` | `workflow_gate_decisions` | resume **claims** (authorisations) for this decision | yes, 3 |
| `resume_attempts` | `workflow_intake_submissions` | resume claims for this submission | yes, 3 |
| `attempts` | `workflow_deliveries` | provider send attempts (EXISTING) | yes, `max_attempts` |
| `recovery_attempts` | `workflow_run_leases` | takeover count (EXISTING column) | no; informational |

A claim is consumed when its transaction commits, whether or not the engine call is made. That is deliberate: three crashes before any call exhaust the decision and send it to a person. The same rule applies to gate decisions and intake submissions (fixes A2). `attempts` and `resume_attempts` are incremented in the same claim transaction, under the instance row lock, so concurrent workers cannot overshoot either cap. Classification is read-only with one narrow exception (B4): a failed checkpoint read increments `classifications` under a takeover (§13 S14). That counter is separate from execution attempts and resume claims, and a successful classification never touches it. A read-only classifier that finds nothing to do writes nothing.

### 10.2 Field semantics

| Field | Written when | By | Meaning |
|---|---|---|---|
| `resume_attempts` | claim transaction, `+1` | claim | a resume is authorised |
| `resume_started_at` | claim transaction | claim | the claim committed. The column keeps its existing name for repository and API compatibility (`resumeStartedAt`) |
| `resume_called_at` | `T_called`, overwritten on each retry | worker | a worker was about to call the engine (informational; never a safety control) |
| `resumed_at` | after the call returns | worker | the engine returned without a fence error |
| `applied_at` | reconcile or C8 claim transaction | worker | the checkpoint proves the decision was consumed |
| `last_error` | on any refusal or failure | worker | reason code |

### 10.3 States

```
AUTHORISED --T_called--> CALLED --return--> reconcile/C8 claim --> APPLIED
     |                       |
     |                       +-- crash --> classify the checkpoint
     +-- crash --> retry: new claim (counts), T_called overwrites the marker
```

| Situation | Evidence | Action |
|---|---|---|
| Attempt begins | `resume_started_at` set | call |
| Successful | `resumed_at` and `applied_at` | none |
| Interrupted | `resume_called_at` set, `resumed_at` null | classify |
| Consumed | event present | set `applied_at`, continue by class |
| Succeeded before a crash | checkpoint advanced, event matches | never resume again |
| Bounded | `resume_attempts >= 3` or `attempts >= 5` | `BLOCKED RECOVERY_EXHAUSTED`; checked in the claim transaction (A2) |
| Marker set, no call | `resume_called_at` set, `resumed_at` null | retry is allowed; the marker is overwritten (A1) |
| Interrupted attempts | any | never mark the run `FAILED` |

### 10.4 One authoritative configuration (minor fix)

| Setting | Default | Meaning |
|---|---|---|
| `WORKFLOW_RECOVERY_ENABLED` | `false` | recovery active |
| `WORKFLOW_RECOVERY_SHADOW` | `false` | classify and log only; requires `ENABLED=true`; no DB writes (§17) |
| `WORKFLOW_RECOVERY_MAX_ATTEMPTS` | `5` | recovery executions per run |
| `WORKFLOW_RECOVERY_MAX_RESUME_CLAIMS` | `3` | resume claims per decision or submission |
| `WORKFLOW_RECOVERY_MAX_CLASSIFICATIONS` | `10` | failed checkpoint reads (`C1`) per run before `BLOCKED` |
| `WORKFLOW_RECOVERY_SEAL_ATTEMPTS` | `3` | seal attempts per run |
| `WORKFLOW_RECOVERY_BATCH` | `50` | runs per sweep |
| `WORKFLOW_RECOVERY_INTERVAL_SECONDS` | `30` | sweep interval |
| `WORKFLOW_RECOVERY_GRACE_SECONDS` | `20` | shutdown grace |
| `WORKFLOW_RECOVERY_BACKOFF_SECONDS` | `5, 15, 60, 300` | retry delays by attempt |
| `WORKFLOW_RECOVERY_SEAL_WINDOW_DAYS` | `30` | seal sweep looks back this far |

No other cap exists. Operator retry sets `state='PENDING'`, `next_attempt_at=now()` and clears `last_error`; it does **not** reset `attempts`, so a run cannot loop forever.

---

## 11. Seal-only recovery and stale-state repair (fixes K2, B2)

### 11.1 Separate bounded discovery

The normal sweep only looks at `RUNNING` open runs. Seal completion has its own query, because a failed or cancelled run is closed and would otherwise never be found.

```sql
SELECT i.instance_id
  FROM workflow_instances i
 WHERE i.closed_at IS NOT NULL
   AND i.final_status IS NOT NULL
   AND i.closed_at >= now() - make_interval(days => %s)   -- seal window
   AND NOT EXISTS (
         SELECT 1 FROM provenance_records p
          WHERE p.workspace_id = %s::uuid
            AND p.execution_id = i.instance_id::text)
 ORDER BY i.closed_at
 LIMIT %s
```

* Index: `workflow_instances (closed_at) WHERE final_status IS NOT NULL` (§14). The anti-join uses the unique index on `provenance_records (workspace_id, execution_id)`.
* Bounded by `WORKFLOW_RECOVERY_SEAL_WINDOW_DAYS` and `WORKFLOW_RECOVERY_BATCH`; an older unsealed run needs an explicit operator backfill mode.
* Runs independently of the open-run sweep, with its own advisory lock and its own interval.
* Already sealed → skip or mark `DONE` idempotently; no write is required.
* **Closed runs with `final_status IS NULL` are outside the seal-only scope (fixes A6, B3).** Current code paths always set `final_status` when they close a run, so such a row means legacy or manual data. Sealing it could encode a wrong outcome, so the sweep never seals it, never classifies it as `C5`, never sets `BLOCKED`, and leaves its recovery state unchanged. It is reported only.
  The report is an independent bounded query, because the seal query above excludes these rows by design:
  `SELECT instance_id, status, closed_at FROM workflow_instances WHERE closed_at IS NOT NULL AND final_status IS NULL ORDER BY closed_at, instance_id LIMIT %s;`
  Metrics: the repair/report pass writes one application log line `recovery.seal.out_of_scope` with the count and up to 20 run ids, and increments the counter `recovery.seal.out_of_scope_total`. A person must investigate and repair each row. The sweep is not allowed to guess a final status.
* No engine call, no graph read, no checkpoint write.

### 11.2 Seal procedure

| Step | Check |
|---|---|
| 1 | `closed_at IS NOT NULL`, terminal status and final_status set |
| 2 | terminal-consistency check (§2.2) passes (checkpoint read best effort) |
| 3 | no `provenance_records` row |
| 4 | `takeover` before any `workflow_recovery_state` write |
| 5 | call `seal_provenance`; no workflow state change |
| 6 | on success, write `DONE` under the lease (or skip if the row does not exist) |
| 7 | on `ProvenanceError` or any failure: `WORKFLOW_RECOVERY_SEAL_ATTEMPTS` with backoff, then `BLOCKED SEAL_FAILED` |

Rules:

* Two sweeps may race; Audit's unique constraint and idempotent seal make the second a no-op.
* Never re-enter the graph, never write a second `EXECUTION_CLOSED`, never reopen.
* More than one `EXECUTION_CLOSED` → `BLOCKED`; Audit investigates.
* Never use this path to "repair" a wrong business outcome.

### 11.3 Stale recovery-state repair (fixes B2)

The seal query cannot repair every closed run: it selects only unsealed runs inside the window. A separate bounded pass repairs recovery rows that a cancel, a crash or a rollout left behind.

```sql
SELECT r.instance_id, r.state
  FROM workflow_recovery_state r
  JOIN workflow_instances i ON i.instance_id = r.instance_id
 WHERE i.closed_at IS NOT NULL
   AND i.final_status IS NOT NULL
   AND r.state <> 'DONE'
 ORDER BY i.closed_at, r.instance_id
 LIMIT %s
```

* Covers sealed and unsealed closed runs, and runs older than the seal discovery window.
* Deterministic order (`closed_at`, then id); batch size `WORKFLOW_RECOVERY_BATCH`.
* Runs inside the seal sweep, after the seal pass, under the same `key_seal` advisory lock (§9). No second lock and no new worker.
* Per row, one transaction: `SELECT … FROM workflow_instances WHERE instance_id = %s AND closed_at IS NOT NULL FOR UPDATE`, then `UPDATE workflow_recovery_state SET state='DONE', last_error='STALE_CLOSED', updated_at=clock_timestamp() WHERE instance_id = %s AND state <> 'DONE'`.
* **No lease (narrow exception, justified):** the run is closed, so it is excluded from open-run discovery and cannot be claimed. The instance row lock serialises this write against a concurrent cancel, seal or repair. No generation is needed because this write authorises no recovery action and makes no workflow decision. It changes no business outcome, creates no recovery attempt and no delivery attempt, and creates no audit event. It is idempotent: a second pass updates 0 rows.
* **Audit attribution:** the closure already has its event. A repair event would need the system actor, which is still BLOCKED (Audit A1/A2), so this design does not emit one and does not invent an action.
* A stale `BLOCKED` row on a closed run becomes `DONE` the same way: blocking has no meaning once the run is terminal.
* A6 rows (`final_status IS NULL`) are excluded: their recovery state is left unchanged (B3).

---

## 12. State machine

```
 open-run sweep                          seal sweep (closed, unsealed)
        |                                         |
        v                                         v
     PENDING <--- backoff ----+               PENDING
        |                     |                  |
   takeover + classify        |            takeover (state writes only)
        |                     |                  |
  C0 start / C6 call / C7 call|            terminal check -> seal -> DONE
  C8 re-enter / C3 reconcile  |                  |
  C4 seal-only (lease for state) |         3 failures -> BLOCKED
        |                     |
   post-check ----------------+--> PENDING / DONE or PAUSED
        |
   cap reached / refusal
        v
     BLOCKED --(operator retry / cancel)--> PENDING or terminal
```

* `BLOCKED` is never written by an automatic retry.
* `DONE` means closed, paused or sealed; the lease is released.
* `BLOCKED` runs are excluded from discovery.
* **Cancel (fixes A5):** the existing cancel transaction, after it sets the terminal status and revokes the lease, also upserts the run's `workflow_recovery_state` row to `state='DONE'`, `last_error='RUN_CANCELLED'` in the same transaction. That transaction already holds the instance row lock and performs the revocation, so the recovery row cannot disagree with the terminal status. No recovery claim is needed, no counter is incremented, and no generation is required: the write belongs to the authorised cancel, not to a recovery worker. The existing `EXECUTION_CANCELLED` event is the audit record, so no new attribution is needed. The seal sweep's separate stale-state pass (§11.3) marks any closed run's recovery row `DONE` idempotently, which repairs rows left stale before this rule existed.

---

## 13. Transaction and locking sequences

**Reconcile preconditions:** `_reconcile` is called only for `C3` (terminal) or `C6` (sync). Never for `C8`.

**`T_recover` (used by S2, S3, S5 and S6):** one transaction that locks the instance row, performs the cap check and the conditional counter increment (A2), sets `claimed_generation`, and verifies ownership. A zero-row conditional update means the cap is reached → `BLOCKED RECOVERY_EXHAUSTED`.

### S2: no checkpoint (C0)

1. discovery → takeover.
2. confirm C0 (three metadata signals).
3. build the state from the run row (`operatorId=created_by`, `operatorRole=actor_role`).
4. `T_recover`: verify owner, bump `attempts`, commit.
5. `engine.start(state)` under the token and heartbeat.
6. reconcile.

### S3: gate checkpoint, no decision (C6)

1. takeover.
2. `T_recover`: verify, bump `attempts`.
3. reconcile to `PAUSED` (sync only); the audit rows use the system actor from §6.
4. release.

### S4: decision committed, no resume (C6)

§4.1 (caps checked, both counters claimed atomically) → `T_called` (marker overwrite, ownership re-check) → call → post-check → set `applied_at` in the reconcile or C8 claim.

### S5: resume consumed

* `C3` (terminal, event matches): reconcile, set `applied_at`.
* `C8` (node pending, event matches, `applied_at` null): `T_recover` claims one attempt (cap check plus `attempts = attempts + 1`), validates the event and the decision identity, sets `applied_at`, then re-enters the pending node (§5). Never call `_reconcile`. The `C3` branch claims one attempt the same way.

### S6: intake committed, no resume (C7)

Lock the instance row; validate the submission hash and the intake interrupt. In one transaction: `takeover`; cap check (`submission.resume_attempts < 3` and `workflow_recovery_state.attempts < 5`) → otherwise `BLOCKED RECOVERY_EXHAUSTED`; then `attempts = attempts + 1` and `resume_attempts = resume_attempts + 1`, each conditional on its cap. `T_called`; call with the stored id; post-check the intake event; reconcile; `APPLIED`. A claim is consumed on commit, as for gate recovery.

### S8: mid-node (C8)

§5. On success, classify again and act by class.

### S10: mid-reconcile

The transaction rolled back; reclassify and retry.

### S12: terminal, no seal (C4)

§11.2.

### S13: stale recovery state (B2)

§11.3. Bounded, under the seal sweep advisory lock; no engine call, no counter, no delivery, no lease.

### S14: unreadable checkpoint (C1, B4)

1. Lock the instance row `FOR UPDATE`; require `closed_at IS NULL` and no live lease.
2. `takeover`; conditional `UPDATE workflow_recovery_state SET classifications = classifications + 1, updated_at=clock_timestamp() WHERE instance_id = %s AND classifications < %s RETURNING classifications` (use the upsert form if the row is absent; a missing row counts as 0).
3. Zero rows, or the returned value reaches `WORKFLOW_RECOVERY_MAX_CLASSIFICATIONS` → `BLOCKED CHECKPOINT_UNREADABLE` in the same transaction; commit.
4. Otherwise commit, release, and retry after the backoff. `attempts` and `resume_attempts` are not touched.
5. The instance row lock serialises concurrent classifiers, so the cap cannot be exceeded. A re-run after the commit is idempotent: the row is already `BLOCKED` and discovery excludes it.

**Lock order:** `instance → lease → recovery state → gate/intake decision → checkpoint`. Every claim, `T_called`, S14 and reconcile follows this order. `T_called` takes the first three and skips the state, so it cannot form a cycle. No engine call inside a transaction.

---

## 14. Migration 018 proposal (PROPOSED, not applied)

1. `workflow_intake_submissions` — §3.1 (includes the `APPLIED ⇒ applied_at` CHECK).
2. `workflow_recovery_state`:

```sql
CREATE TABLE IF NOT EXISTS workflow_recovery_state (
    instance_id        UUID PRIMARY KEY
                         REFERENCES workflow_instances(instance_id) ON DELETE RESTRICT,
    state              TEXT NOT NULL
                         CHECK (state IN ('PENDING','CLAIMED','RESUMING','BLOCKED','DONE')),
    attempts           INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    classifications    INTEGER NOT NULL DEFAULT 0 CHECK (classifications >= 0),
    next_attempt_at    TIMESTAMPTZ,
    claimed_generation BIGINT,
    last_class         TEXT CHECK (last_class IS NULL OR last_class IN
                         ('C0','C1','C2','C3','C4','C5','C6','C7','C8','C9')),
    last_error         TEXT,
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
```

3. `workflow_gate_decisions`: add `interrupt_id TEXT`, `resume_called_at TIMESTAMPTZ`, `applied_at TIMESTAMPTZ`, `last_error TEXT`. **Keep `resume_started_at`** (fixes M1): it is now the authorisation timestamp, set by the claim, and the existing repository mapping and `resumeStartedAt` API key stay valid. Keep `resume_attempts` and `resumed_at`. Add `CHECK (applied_at IS NULL OR interrupt_id IS NOT NULL)`.
4. `workflow_instances`: add `actor_id TEXT`, `actor_role TEXT`; replace the status check to include `'BLOCKED'` (drop and re-add, as `006:61-63` does).
5. `workflow_deliveries`: add `resolved_by TEXT`, `resolved_at TIMESTAMPTZ`.
6. Indexes:
   * `workflow_gate_decisions (instance_id) WHERE applied_at IS NULL`
   * `workflow_recovery_state (next_attempt_at) WHERE state IN ('PENDING','CLAIMED')`
   * `workflow_instances (updated_at) WHERE status='RUNNING' AND closed_at IS NULL`
   * `workflow_instances (closed_at) WHERE final_status IS NOT NULL` (seal sweep)
   * `workflow_instances (closed_at) WHERE final_status IS NULL` (A6 report query)
   * The B2 repair query uses the existing `(closed_at) WHERE final_status IS NOT NULL` index; it needs no new index.
7. Grants: `SELECT, INSERT, UPDATE` on the two new tables to `case_app`; no `DELETE` anywhere new.

No column is renamed, so no repository change is required. `instance_repo.gate_decision` keeps working; the new fields are additive and the repository must be extended (not changed) to read them when the worker is built. The A1–A7 corrections need no other schema change: the retry fix removes a condition, it does not add a column. The B-series corrections add **no** schema change: the B2 repair query uses the existing seal index, and B4 reuses the existing `classifications` column for the C1 cap.

---

## 15. Crash scenario matrix (13 original + 13 added = 26)

| # | Scenario | Evidence | Class | Preconditions | Lease / fence | Action | Post-check | Retry / BLOCKED | Audit / test |
|---|---|---|---|---|---|---|---|---|---|
| 1 | Crash before the run insert | no run row | n/a | ingress retry | none | none | unique id conflict refused | n/a | existing test |
| 2 | Run committed, no checkpoint | `RUNNING`, open; no metadata | `C0` | `actor_role` | takeover + token | rebuild, `start` | checkpoint or interrupt | 5 then `BLOCKED` | A5 / new |
| 3 | Checkpoint at a gate, no reconcile | paused snapshot; open run | `C6` | no stored decision | takeover | sync `PAUSED` | interrupt unchanged | retry, then `BLOCKED` | §6 / new |
| 4 | Decision committed, no resume | decision row, no `resumed_at` | `C6` | §4.1 | takeover + token | resume by id | gate event matches | 3 claims then `BLOCKED` | A5/A6 / new |
| 5 | Resume consumed, checkpoint terminal | `next=()`, terminal value | `C3` | event matches | takeover | reconcile only | status, step row, audit once | retry | A5 / new |
| 6 | **Resume consumed, checkpoint at the next node** | `next=('run_step',)`, event matches, `applied_at` null | `C8` | §5.1.7 consumed | takeover + token | set `applied_at`, re-enter | pending node ran | 5 then `BLOCKED` | A5 / new |
| 7 | Intake committed, no resume | submission `AUTHORISED` | `C7` | hash + interrupt match | takeover + token | resume by id | intake event matches | 3 claims then `BLOCKED` | A5 / new |
| 8 | Crash during OCR, before the tx | `PAUSED`, no submission | `C7` | no submission | none | operator re-uploads | new submission | none | existing |
| 9 | Crash inside `run_step` | `next=('run_step',)`, no interrupt | `C8` | §5 | takeover + token | `ainvoke(None)` | pending node ran | 5 then `BLOCKED` | A5 / new |
| 10 | Crash inside `deliver` after a send | `next=('deliver',)`, ledger `ATTEMPTING`/`DELIVERED` | `C8` | §5, **wired outbox (A3)** | takeover + token | `ainvoke(None)` | ledger and result | `UNCERTAIN` → `BLOCKED`; no outbox → `BLOCKED DELIVERY_OUTBOX_MISSING` | A5/A7 / new |
| 11 | Provider accepted, claim expired | ledger `ATTEMPTING` stale | — | claim lease expired | none | claim → `UNCERTAIN` | never resent | `BLOCKED` | A7 / existing |
| 12 | Marked delivered, no reconcile, `END` | ledger `DELIVERED`; `next=()` | `C3` | event matches | takeover | reconcile | `COMPLETED`, no send | retry | A5 / new |
| 13 | Crash mid-reconcile | rollback | reclassify | — | takeover | retry | one close, one seal | retry | A5 / existing |
| 14 | Stale worker races the new owner | old generation | any | — | 45001 | stop | no writes | none | existing |
| 15 | Terminal committed, no seal | closed; no provenance row | `C4` | §2.2 | lease only for state | seal-only | provenance row | 3 then `BLOCKED` | A5/A8 / new |
| 16 | Resolve `UNCERTAIN`→`DELIVERED` on `FAILED` | ledger `DELIVERED`, run `FAILED` | `C4` | terminal | none | keep terminal | marker visible | none | A7 / new |
| 17 | Cancel during recovery | lease revoked | `C4` | — | 45001 | stop; the cancel transaction sets the recovery row `DONE` | no writes | `DONE` (`RUN_CANCELLED`) | new |
| 18 | Shutdown during a node/resume | checkpoint unchanged | any | — | lapse | stop | none | next sweep | A5 / new |
| 19 | Shutdown during reconcile | rollback | reclassify | — | lapse | none | none | next sweep | A5 / new |
| 20 | DB outage during discovery/claim | none | `C1` | — | takeover for the counter | backoff | — | 10 failures then `BLOCKED CHECKPOINT_UNREADABLE` | A6 / new |
| 21 | Graph shape changed | stored id ≠ pending id | `C6` | — | none | refuse | — | `BLOCKED` | A5 / new |
| 22 | Two replicas sweep | advisory lock | — | — | advisory + lease | one sweep | correct claim | other skips | new |
| 23 | Intake retry by a different actor | row with another actor | `C7` | — | none | refuse | — | 409 | new |
| 24 | **Closed run with a contradictory checkpoint** | terminal value differs from `final_status` | `C5` | §2.2 | none | do not seal | — | `BLOCKED` | A5 / new |
| 25 | **Closed run with `final_status` NULL** | `closed_at` set, `final_status` null | n/a — out of seal scope | A6 | none | report only; no seal, no block | independent report query + log/metric | none | A5 / new |
| 26 | **Stale recovery row on a closed run** | `closed_at` set, recovery state `PENDING`/`BLOCKED` | n/a — repair | B2 | instance row lock; no lease | §11.3 repair | `DONE`, no counter change | idempotent | A5 / new |

---

## 16. Testing matrix (PROPOSED; none run)

### 16.1 Required new tests with expected states

| Test | Database state after | Checkpoint after | Lease | Audit |
|---|---|---|---|---|
| `test_closed_failed_run_is_sealed_by_the_sweep` | run `FAILED`, closed, `provenance_records` row present | unchanged, still paused/mid-node | no lease needed for the seal; state row written under a lease | one seal; no new execution event |
| `test_gate2_post_check_accepts_the_existing_gate1_event` | run paused at gate 2 | gate-1 event unchanged, gate-2 event added | released with `PAUSED` | one gate-2 event, matching the stored decision |
| `test_crash_after_gate_node_before_run_step_continues` | decision `applied_at` set; run advances | `run_step` executed; next interrupt or terminal | released | gate event not duplicated |
| `test_failed_instance_is_not_classified_inconsistent` | unchanged `FAILED` | unchanged | none | none; no `BLOCKED` status |
| `test_c8_is_never_reconciled` | unchanged status until the node finishes | pending node re-entered, not closed | released after | no `EXECUTION_CLOSED` from a premature reconcile |
| `test_definite_delivery_failure_blocks_not_fails` | run `BLOCKED`, `failure_code` unchanged | unchanged | released | recovery-blocked event (A5) |
| `test_shadow_mode_writes_no_state_without_a_lease` | no `workflow_recovery_state` row | unchanged | no lease taken | only an application log line |
| `test_delivery_recovery_blocks_without_outbox` | run `BLOCKED`, `failure_code='DELIVERY_OUTBOX_MISSING'`; delivery row unchanged | unchanged, still `next=('deliver',)` | released | recovery-blocked event (A5); provider calls = 0; no ledger row |
| `test_stale_recovery_row_on_a_sealed_run_becomes_done` | recovery row `DONE`, `last_error='STALE_CLOSED'`; run and provenance unchanged | unchanged | no lease | no new audit event; no provider call |

### 16.2 Other tests

| Test | Covers |
|---|---|
| `test_classify_unknown_thread_is_not_success` | C0 vs C4 |
| `test_classify_completed_run_without_reconcile` | C3 |
| `test_classify_unreadable_checkpoint_blocks` | C1 |
| `test_classify_open_run_status_conflict` | C9 |
| `test_terminal_contradiction_blocks_the_seal` | C5 / S24 |
| `test_midnode_reentry_reruns_only_the_pending_node` | C8 |
| `test_midnode_reentry_refused_with_a_pending_interrupt` | §5.1 |
| `test_midnode_delivered_reuses_without_send` | §5.5 |
| `test_midnode_uncertain_blocks` | §5.5 |
| `test_midnode_fresh_attempting_blocks` | §5.5 |
| `test_midnode_stale_attempting_blocks_without_resend` | §5.5 |
| `test_gate_event_after_resume_matches_decision` | §4.3 |
| `test_gate_event_mismatch_blocks_without_retry` | §4.3 |
| `test_gate_event_duplicate_blocks` | §4.3 |
| `test_resume_crash_before_call_retries_same_id` | §4.5 |
| `test_resume_crash_after_call_does_not_resume_again` | §4.5 |
| `test_intake_submission_hash_is_stable_and_detects_change` | §3.2 |
| `test_intake_duplicate_rules` | §3.4 |
| `test_intake_payload_over_512kb_is_refused` | §3.5 |
| `test_seal_only_never_calls_the_engine` | §11 |
| `test_seal_only_is_idempotent` | §11 |
| `test_seal_failure_reaches_blocked_after_three` | §11 |
| `test_seal_sweep_respects_the_window_and_batch` | §11.1 |
| `test_shutdown_during_node_leaves_the_lease_to_lapse` | §8 |
| `test_shutdown_before_the_call_releases_safely` | §8 |
| `test_ownership_loss_writes_nothing` | §8 |
| `test_advisory_lock_excludes_the_second_sweep` | §9 |
| `test_two_recovery_workers_claim_one_run_once` | §9 |
| `test_cancel_during_recovery_stops_it` | S17 |
| `test_recovery_exhaustion_blocks_not_fails` | §10 |
| `test_attempt_counters_are_not_double_incremented` | §10 |
| `test_operator_retry_does_not_reset_attempts` | §10.4 |
| `test_resume_marker_is_overwritten_on_retry` | A1 |
| `test_marker_requires_matching_interrupt_and_unapplied_decision` | A7 |
| `test_gate_claim_cap_blocks_at_three` | A2 |
| `test_recovery_claim_is_consumed_on_commit` | A2 |
| `test_concurrent_claims_cannot_overshoot_the_cap` | A2 |
| `test_intake_claim_cap_blocks_at_three` | A2 |
| `test_cancel_marks_recovery_state_done` | A5 |
| `test_closed_run_with_null_final_status_is_reported_not_sealed` | A6 / B3: not blocked, not sealed, recovery state unchanged, report logged |
| `test_claim_lost_to_a_consumed_decision_is_not_blocked` | B1 |
| `test_stale_blocked_recovery_row_is_repaired_idempotently` | B2 |
| `test_stale_state_repair_covers_runs_outside_the_seal_window` | B2 |
| `test_unreadable_checkpoint_reaches_the_cap_and_blocks` | B4 |
| `test_classification_cap_does_not_touch_attempts_or_claims` | B4 |
| `test_shadow_mode_does_not_start_without_the_enabled_flag` | B5 |
| `test_migration_018_has_no_delete_grant` | §14 |
| `test_blocked_status_is_not_terminal` | §2 |

All tests use the disposable `case_test_workflow` database.

---

## 17. Rollout, shadow mode and rollback

**Shadow mode (fixes M4, A4):** the classifier runs and writes **only** an application log line (`recovery.shadow` with class, reason, run id, generation). It takes **no lease**, writes **no** `workflow_recovery_state`, and performs **no** action. For seal-only it may classify and log candidate run ids (`recovery.shadow.seal_candidate`), but it does **not** seal, does **not** call `seal_provenance`, and does **not** write a recovery row. It does not claim a lease, write recovery state, write a checkpoint, re-enter the engine, call a provider or seal.

**Flag semantics (fixes B5):** `ENABLED=false` means the worker does not start. `ENABLED=true` + `SHADOW=true` means classify and log only. `ENABLED=true` + `SHADOW=false` means actions are allowed, subject to the owner decisions. There is no third mode, and `SHADOW=true` with `ENABLED=false` must be refused at startup with a clear configuration error. Any future shadow mode that needs database state must take a lease first and is a separate design.

**Rollout**

1. Stop workers.
2. Apply `016`, `017`; run `fence_setup`.
3. Enable `WORKFLOW_FENCE_ENABLED=true`; start workers; confirm a green probe.
4. Apply `018` (additive; the only constraint change is the status check).
5. Deploy with `WORKFLOW_RECOVERY_ENABLED=true` and `WORKFLOW_RECOVERY_SHADOW=true`; review shadow logs for one business cycle. In this mode the worker starts and runs the classifier only (B5). With `ENABLED=false` the worker does not start, so no shadow evidence exists.
6. After the shadow review and all owner decisions: set `WORKFLOW_RECOVERY_SHADOW=false` and enable the open-run sweep for one workspace.
7. Enable the seal sweep separately, after its owner decisions and the activation conditions. It never runs inside shadow mode, and it keeps its own interval and advisory lock.
8. Enable all workspaces.

**Rollback**

* Turn recovery flags off first; classification stops, nothing else changes.
* Turning the fence off requires dropping the triggers with workers stopped (reverse of `fence_setup`).
* `018` is additive; reverting the status check is safe only while no row has `BLOCKED`.
* No rollback deletes recovery or intake rows.

---

## 18. Cross-module decisions (BLOCKED)

| Decision | Owner | Status | Blocks |
|---|---|---|---|
| Recovery actions and audited-event boundary | Audit | BLOCKED | Stages 3–7, activation |
| System actor id and role | Audit | BLOCKED | every recovery audit row |
| System recovery `execution_id` contract | Audit | BLOCKED | activation |
| Delivery-resolution audit event | Audit | BLOCKED | Stage 6, activation |
| `workflow:resolve_delivery` permission | Security | BLOCKED | Stage 6 |
| Intake boundary and 512 KB cap | Workflow | PROPOSED | Stage 2 |
| Exact interrupt protocol and `BLOCKED` behaviour | Workflow | PROPOSED | Stages 2–5 |
| Keep-terminal delivery policy | Workflow | PROPOSED | Stage 6 |
| Operator retry/block endpoint shape (`POST /instances/{id}/recovery/retry`, `/block`) | Workflow | PROPOSED | Stage 6 |
| Repair procedure for closed runs with `NULL final_status` | Workflow | PROPOSED | activation |
| Intake retention | Data owner | DEFERRED | activation |
| Dashboard `BLOCKED` state and mismatch marker | AMIRUL | BLOCKED | activation |

No approval is implied. The dashboard and recipient-selection work stays with AMIRUL.

---

## 19. Assumptions and remaining ambiguities

**Assumptions**

1. Postgres-saver interrupt ids follow the `MemorySaver` derivation (unverified on Postgres).
2. No production run has an unapplied decision or a lost intake payload; `016`/`017` are unapplied and the fence is off.
3. Gate 1 approval is valid only for the stored `approved_template_hash`.
4. Delivery is at-most-once for uncertain outcomes; exactly-once is not claimed.
5. Audit's seal is idempotent and a run has one `EXECUTION_CLOSED`.
6. The graph is linear, so at most one pending node exists.

**Remaining ambiguities**

1. The exact operator endpoint contract is PROPOSED, not approved (Workflow).
2. `last_class` is a frozen enum; a new class needs a migration.
3. The Postgres saver and the real graph were not exercised.
4. The seal window default (30 days) is a proposal; the data owner may choose another.
5. Closed runs with `NULL final_status` need a person to investigate; the repair procedure is not approved.
6. The classification cap default (10) is a proposal; it is a Workflow configuration value, not an owner decision.
7. The stale-state repair takes no lease. It relies on the closed-run invariant and the instance row lock (§11.3), not on a generation check.

---

## 20. Consistency with Phase 1

| Phase 1 rule | Position |
|---|---|
| Lease generation is authoritative | preserved; recovery uses `takeover` |
| `verify` and renewal inside reconcile | preserved |
| Heartbeat stopped before reconcile | preserved |
| No engine call in a transaction | preserved |
| Checkpoint DELETE refused | preserved |
| Canonical UUID only | preserved |
| Probe fails closed | preserved |
| Fence and flag switch together | recovery requires the fence |
| Stale worker writes nothing | preserved |

---

## 21. Changes in this revision

| Review finding | Fix |
|---|---|
| K1 | §2 opening, §5.5: recovery may send only a `PENDING` delivery through the outbox; never directly |
| K2 | §11.1: bounded seal sweep with its own query, index, lock and window |
| K3 | §4.3: gate 2 accepts the matching gate-1 event |
| H1 | §5.1.7, §4.5: a consumed decision with a missing `applied_at` is allowed |
| H2 | §2.2: terminal-first classification; `_fail_instance` runs are not inconsistent |
| H3 | §2.4, §4.5, §13: `C8` never reconciles |
| H4 | §5.5: definite delivery failure → `BLOCKED`, never `_fail_instance` |
| M1 | §14: keep `resume_started_at`; no rename |
| M2 | §7: per-table protection, no false trigger claim |
| M3 | §4.2: `T_called` verifies the lease and writes the marker in one transaction |
| M4 | §17: shadow mode is log-only |
| M5 | §15: split row 5 and add row 6 |
| M6 | §2.2: terminal outcome mapping table |
| Minor | §10.4 limits, §9 key derivation, §16.1 test states, CHECK constraints |
| A1 | §4.2, §4.5: the marker is overwritten; 0 rows means consumed or refused; the claim cap bounds the retry |
| A2 | §4.1, §4.2, §10.1, §13 S6: caps checked and both counters claimed atomically under the instance lock |
| A3 | §5.1.10, §5.5: wire the outbox or `BLOCKED DELIVERY_OUTBOX_MISSING`; never the direct-send path |
| A4 | §17: shadow mode logs seal candidates but never seals |
| A5 | §12: the cancel transaction sets the recovery row `DONE`; the seal sweep repairs stale rows |
| A6 | §11.1, §14, §18: `NULL final_status` is out of seal scope and is reported, never sealed |
| A7 | §4.2: the marker requires the match, `applied_at IS NULL` and a live lease; a consumed decision is never rewritten |
| B1 | §4.1: a 0-row decision update is classified by re-reading the row; a consumed decision is never marked `BLOCKED` |
| B2 | §11.3, §12, §13 S13: separate bounded stale-state repair for closed runs, including sealed and old runs |
| B3 | §2.2, §11.1: `NULL final_status` is out of scope and reported only, never `C5`, never blocked |
| B4 | §2.4, §10.1, §10.4, §13 S14: bounded `classifications` cap for unreadable checkpoints |
| B5 | §17: shadow mode runs with `ENABLED=true` + `SHADOW=true`; flags documented |
| N1 | §4.5: `RESUME_NO_PROGRESS` removed; the claim cap is the bound |
| N2 | §4.2: removed the impossible `resume_attempts` 0-row cause |
| N3 | §4.2: the BLOCKED follow-up re-verifies the lease |
| N4 | §12: the diagram shows a lease for the seal state write |
| N5 | §7: cancel state-write exception documented |
| N6 | §4.1: `COALESCE` read; the upsert is authoritative |
| N7 | §16: tests for B1–B5 and the repair path |

---

## 22. Verdict

**DESIGN CORRECTIONS COMPLETE, READY FOR FINAL INDEPENDENT VERIFICATION.**

This is not an implementation authorization. The Audit, Security, data-owner, dashboard and Workflow decisions in §18 remain open. Stage 1 must not begin.
