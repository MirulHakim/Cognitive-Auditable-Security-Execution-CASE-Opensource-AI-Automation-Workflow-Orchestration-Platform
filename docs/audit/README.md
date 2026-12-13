# Audit & Transparency Layer

Owner: Ain · Code: [`backend/src/audit/`](../../backend/src/audit/) · Full design: [AUDIT_MODULE_PLAN.md](AUDIT_MODULE_PLAN.md)

The Audit module is CASE's independent evidence service. Other modules decide what happens; Audit **records** what happened, **protects** the records and **proves** they were not changed.

| Objective | Delivered by | Status |
|---|---|---|
| **O1** Readable, traceable audit timeline | `log_event()` records every step; timeline API | recording ✅, API in Phase 5 |
| **O2** SHA-256 hash chain that shows *where* it was altered | hash chain + chain head + `verify_chain()` | ✅ |
| **O3** Full lineage of each request as one record | provenance record + lineage hash + `verify_lineage()` | ✅ (API in Phase 5) |

---

## Status

| Phase | What it delivered | Status |
|---|---|---|
| 0. Move + interface | Audit schemas moved out of `secure_api`; async `AuditLogger` interface in `port.py` (with `session`); Standardization made async | ✅ |
| 1. Core | Event catalogue, canonical hashing, `AuditService.log_event`, in-memory repository | ✅ |
| 2. Verify | `verify_chain` with chain head: detects edits, re-hashing, deletions, reordering and rows inserted outside `log_event` | ✅ |
| 3. Postgres | Shared DB pool, migrations, `PostgresAuditRepository`, advisory lock, append-only triggers, role split, pattern A | ✅ |
| 4. Provenance | `seal_provenance`, `verify_lineage` (incl. gate order), mock scenarios A–E and G | ✅ |
| 5. Read API + export | Timeline/verify endpoints, JSON + PDF export | to do |
| 6. Plug in | Connect Standardization, Ingress, Integrations, Workflow Engine | to do, with Samantha and Amirul |

---
# REFERENCE FOR AMIRUL AND SAMANTHA :)
## Using Audit from your module

### 1. Take an `AuditLogger`, don't create one

Import the interface from `src.audit.port` (it has no other dependencies) and accept the logger as a parameter. Tests can pass `MemoryAuditLogger` or `NullAuditLogger`; the app passes the real `AuditService`.

```python
from src.audit.port import AuditLogger

async def add_to_whitelist(..., audit: AuditLogger) -> None:
    ...
```

The Workflow Engine also takes a `ProvenanceSealer` (same file) to seal each request when it closes. The app passes the same `AuditService` object for both. In tests, `MemoryAuditLogger` implements both and records seal calls in `.sealed`.

```python
from src.audit.port import AuditLogger, ProvenanceSealer

class WorkflowEngine:
    def __init__(self, audit: AuditLogger, sealer: ProvenanceSealer) -> None: ...
```

**To connect a module to Audit you only need** `src/audit/port.py` (the interface), `src/audit/catalogue.py` (action names, required details, gate order) and `src/audit/errors.py` (error codes), plus sections 3–7 below. Everything else in `src/audit/` is internal.

### 2. How the app builds the real one

```python
from src.storage.database import Database
from src.audit import AuditService, PostgresAuditRepository

db = Database()                    # reads DATABASE_URL (connects as case_app)
await db.open()
audit = AuditService(PostgresAuditRepository(db))
```

### 3. Recording an event

```python
await audit.log_event(
    workspace_id="6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b",  # UUID: one chain per workspace
    actor="u-123",               # user id, "system", or a model name such as "qwen3.5:9b"
    role="ADMIN",                # ADMIN | OPERATOR | AUDITOR | SYSTEM | AI
    action="WHITELIST_ADDED",    # must be in the catalogue (catalogue.py / plan §7)
    target="whitelist:wl-42",    # "<type>:<id>", e.g. execution:<id>, template:<id>
    source="WEB_APP",            # GMAIL | TELEGRAM | WEB_FORM | WEB_APP | SYSTEM
    outcome="SUCCESS",           # SUCCESS | FAILURE
    details={"sender_hash": "…"},
    execution_id=None,           # the request id (thread_id) when the event belongs to a request
    session=None,                # your transaction, for pattern A (below)
)
```

Audit sets the timestamp (UTC), `seq`, `previous_hash` and `current_hash` itself. Callers never pass them.

### 4. Rules for `details`

- **Never** put message bodies, attachment or document content, prompts, passwords, tokens, API keys or email addresses in `details`. Store **ids, counts, labels and hashes** instead (e.g. `prompt_hash`, `sender_hash`).
- These keys are rejected anywhere in `details`: `body`, `body_text`, `content`, `raw`, `prompt`, `prompt_text`, `password`, `token`, `secret`, `api_key`, `credentials`, and any key ending in `_token`, `_secret`, `_password`, `_api_key` or `_credentials`.
- **No floats.** Pass numbers as `int`, or as a string such as `"0.87"` (AI confidence). Floats do not hash the same way everywhere.
- Max 8 KB. Some actions require specific keys (e.g. `GATE1_APPROVED` needs `revision`); see [section 7](#7-which-events-your-module-records).
- `actor`, `target` and `execution_id` cannot contain `@`, so an email address cannot be stored by mistake.

### 5. Errors

| Error | Meaning | What to do |
|---|---|---|
| `AuditValidationError` (has `.code`, e.g. `FORBIDDEN_DETAILS`, `UNKNOWN_ACTION`) | Your input is wrong; nothing was recorded | Fix the call. This is a bug in the caller |
| Anything else (e.g. `psycopg.OperationalError`) | Audit could not store the event (database down, ...) | Follow the pattern below for your action |

### 6. Which logging pattern to use (plan §8.2)

| Pattern | Use for | How | If the audit write fails |
|---|---|---|---|
| **A. Shared transaction** | Changes stored in our Postgres: whitelist, integrations, templates | Open a transaction, make your change, call `log_event(..., session=tx)` **last**, then commit | Everything rolls back; your change does not happen |
| **B. Log before act** | Actions whose state is not in our Postgres: Gate 1 / Gate 2 decisions, `EXECUTION_STARTED` | Call `log_event` first; resume the LangGraph graph **only if it succeeded** | Do not resume; return an error |
| **C. Best-effort** | Read-only actions, `ACCESS_FORBIDDEN`, `AUTH_FAILED` | Call `log_event`; on failure, log a warning (no secrets) | Return the normal response anyway |

Pattern A example:

```python
async with db.transaction() as tx:                       # BEGIN
    await tx.execute("INSERT INTO whitelist_entries ...", (...))
    await audit.log_event(..., action="WHITELIST_ADDED", session=tx)   # last step
# COMMIT here. If anything above raised: ROLLBACK, nothing saved.
```

Audit never commits a transaction it did not open. Keep `log_event` as the last step: other writers to the same workspace chain wait until you commit.

### 7. Which events your module records

The source of truth is [`catalogue.py`](../../backend/src/audit/catalogue.py); this section lists the same actions and required `details` keys. **"free"** means no required keys: send ids, codes or hashes that help an auditor (still checked for forbidden keys and size).

Value formats used below:

| Kind | Format |
|---|---|
| hash | SHA-256, 64 lowercase hex characters (e.g. of the template JSON or the document file) |
| number | whole number ≥ 0 (`revision`, counts) |
| code | `UPPER_SNAKE_CASE`, e.g. `NO_TEMPLATE_FITS` |
| confidence | decimal **as a string**, e.g. `"0.87"` |
| `template_version` | text or whole number, as the template store defines it |

#### One request, in order (Workflow Engine, template store, AI)

Every event of a request carries the same `execution_id` (the LangGraph `thread_id`, assigned at `JOB_RECEIVED`).

| Step | Action | Required `details` | Pattern |
|---|---|---|---|
| 1. AI suggests a template | `AI_TEMPLATE_SELECTED` | `template_id`, `template_version`, `source_template_hash`, `confidence` | B |
| | or `AI_TEMPLATE_NO_MATCH` | `candidates_checked` (number), `reason_code` | B |
| 2. Operator switches template | `TEMPLATE_MANUALLY_SELECTED` | `ai_template_id` (`null` after NO_MATCH), `template_id`, `template_version`, `source_template_hash` | B |
| 2. Operator asks AI for a new one | `TEMPLATE_REQUESTED` | `prompt_hash` (hash of the prompt, **never the text**) | B |
| | `AI_TEMPLATE_DRAFTED` | `template_id`, `template_version`, `template_hash`, `prompt_hash` | B |
| | `TEMPLATE_CREATED` (operator saves it) | `template_id`, `template_version`, `template_hash`, `origin` (`MANUAL` \| `AI_DRAFTED`); optional `based_on_version` | A |
| 2. AI drafts one itself after NO_MATCH (inbound request, nobody asked) | `AI_TEMPLATE_DRAFTED` then `TEMPLATE_CREATED`, **no** `TEMPLATE_REQUESTED` | as above | B / A |
| 2. Operator rejects after NO_MATCH | `REQUEST_UNSUPPORTED` | free (e.g. `reason_code`) | B |
| 3. Working copy created | `TEMPLATE_INSTANTIATED` | `template_id`, `template_version`, `working_copy_id`, `revision`, `content_hash` | B |
| 3. Working copy edited at Gate 1 ("Edit steps"; this run only, the template is not changed) | `EXECUTION_TEMPLATE_MODIFIED` | `working_copy_id`, `revision`, `previous_hash`, `content_hash`, `changed_fields` (field **names** only) | B |
| 3. Edit after Gate 1 blocked | `EXECUTION_TEMPLATE_MODIFY_REJECTED` | free | C |
| 4. Gate 1 | `GATE1_SUBMITTED` | free | B |
| | `GATE1_APPROVED` | `revision`, `approved_template_hash`, `comment_hash` (optional) | B |
| | `GATE1_REJECTED` | `revision`, `comment_hash` (optional) | B |
| 5. Execution (**after** `GATE1_APPROVED`) | `EXECUTION_STARTED` | `approved_template_hash`, `executed_template_hash` (must be equal: check before running) | B |
| | `ATTACHMENT_EXTRACTED` | `attachment_count`, `file_hashes` (list of hashes), `extracted_chars` (number) | B |
| | `AI_CONTENT_GENERATED` | free | B |
| | `DOCUMENT_GENERATED` | free (e.g. `document_hash`) | B |
| | `EXECUTION_FAILED` | free (e.g. `reason_code`) | B |
| Any time before delivery | `EXECUTION_CANCELLED` (a person stopped it; never use `EXECUTION_FAILED` for this) | `reason_code` | B |
| 6. Gate 2 | `GATE2_APPROVED` / `GATE2_REJECTED` | `document_hash`, `comment_hash` (optional) | B |
| 7. Delivery (**after** `GATE2_APPROVED`) | `JOB_DELIVERED` | free. Log **after** the send succeeds; retry the log once | B |
| 8. Close (exactly once) | `EXECUTION_CLOSED` | `final_status`: `DELIVERED` \| `REJECTED_GATE1` \| `REJECTED_GATE2` \| `UNSUPPORTED` \| `FAILED` \| `CANCELLED` | B |

After `EXECUTION_CLOSED`, call `await audit.seal_provenance(workspace_id, execution_id)`. Audit then builds the request's lineage record (see [Sealing a request](#sealing-a-request-provenance-phase-4)).

**Optional keys the provenance record picks up** (in "free" details). Send them if you have them; the record shows `null` otherwise:

| Action | Key | Shown in the record as |
|---|---|---|
| `JOB_RECEIVED` | `request_ref` (e.g. the Gmail message id or Telegram update id, ≤ 256 chars) | `objective.request_ref` |
| `AI_TEMPLATE_SELECTED` / `AI_TEMPLATE_NO_MATCH` | `intent_label` (readable label, e.g. `"leave application"`, ≤ 128 chars) | `objective.intent_label` |
| `DOCUMENT_GENERATED` | `document_hash` | `result.document_hash` |
| `JOB_DELIVERED` | `recipient_hash` (hash of the address, **never the address**) | `result.recipient_hash` |

**Gate order is checked.** `EXECUTION_STARTED`, `ATTACHMENT_EXTRACTED`, `AI_CONTENT_GENERATED` and `DOCUMENT_GENERATED` must come after a `GATE1_APPROVED` of the same request, and `JOB_DELIVERED` after a `GATE2_APPROVED`. Otherwise `verify_lineage` reports an order violation.

#### Outside a request (`execution_id` empty)

| When | Action | Required `details` | Pattern |
|---|---|---|---|
| Template saved outside a request (e.g. demo templates) | `TEMPLATE_CREATED` | as above | A |
| ADMIN deactivates a template | `TEMPLATE_DEACTIVATED` | `template_id`, `template_version`, `reason_code` | A |
| Authorized operator permanently deletes one workflow lineage | `TEMPLATE_DELETED` | `template_id`, `lineage_id`, `reason_code` | A |
| Template approved (by anyone, including its creator) | `TEMPLATE_APPROVED` | `template_id`, `template_version`, `template_hash`, `self_approved` (`true` when approver = creator) | A |
| Template rejected | `TEMPLATE_REJECTED` | `template_id`, `template_version`, `reason_code` (a code, never the comment text); optional `comment_hash` | A |
| Draft edited (never an approved template; that needs a new version) | `TEMPLATE_UPDATED` | `template_id`, `template_version`, `previous_hash`, `template_hash`, `changed_fields` (names only) | A |
| Deactivated template switched back on | `TEMPLATE_ACTIVATED` | `template_id`, `template_version` | A |

#### Ingress, integrations, security

| When | Action | Required `details` | Pattern |
|---|---|---|---|
| Request accepted (creates the `execution_id`) | `JOB_RECEIVED` | free | B |
| Sender not whitelisted | `INGRESS_REJECTED_NOT_WHITELISTED` | `channel`, `reason_code`, `identifier_hash` (never the address or chat id); optional `matched_scope` (may be `null`) | C |
| DKIM-SPF fails | `INGRESS_REJECTED_DKIM_FAIL` | free (store a hash, never the address) | C |
| Whitelisted message skipped by one template's sender scope | `WORKFLOW_TRIGGER_SCOPE_SKIPPED` | `channel`, `identifier_hash`, `reason_code`, `request_ref` (hashed) | C |
| Whitelisted message, no template triggered | `WORKFLOW_TRIGGER_NO_MATCH` | `channel`, `identifier_hash`, `reason_code`, `request_ref` (hashed) | C |
| Gmail / Telegram listener could not poll or read its credential | `INGRESS_POLL_FAILED` | `channel` (`GMAIL` \| `TELEGRAM`), `error_code` (a stable code such as `IMAP_TIMEOUT`, never the exception text or mailbox) | C |
| Whitelist entry added / removed | `WHITELIST_ADDED` / `WHITELIST_REMOVED` | `scope` (`WORKSPACE` \| `PERSONAL`), `channel` (`GMAIL` \| `TELEGRAM`), `match_type` (`EXACT` \| `DOMAIN`), `identifier_hash` | A |
| Workspace setup wizard finished, or workspace settings edited later | `WORKSPACE_SETTINGS_UPDATED` | `section` (`SETUP` \| `SETTINGS`), `changed_fields` (at least one of `workspace_name`, `ollama_base_url`, `ollama_model`, `ollama_api_key`, `smtp_user`, `smtp_app_password`). **Names only, never the values** | A |
| Gmail / Telegram connected or disconnected | `INTEGRATION_CONNECTED` / `INTEGRATION_DISCONNECTED` | `integration_id`, `channel` (`GMAIL` \| `TELEGRAM`), `scope_label`. **Never the token** | A |
| Logged-in user lacks a permission | `ACCESS_FORBIDDEN` | free | C |
| Login fails | `AUTH_FAILED` | free | C |
| First admin created / login / logout | `ROOT_ADMIN_INITIALIZED` / `AUTHENTICATION_SUCCESS` / `AUTHENTICATION_LOGOUT` | free (no raw email; use `email_hash`) | C |
| Operator invited / invitation withdrawn / accepted | `OPERATOR_INVITED` / `OPERATOR_INVITATION_WITHDRAWN` / `INVITATION_ACCEPTED` | free (`email_hash`, never the email) | C |
| Operator revoked / role changed / profile updated | `OPERATOR_REVOKED` / `OPERATOR_ROLE_CHANGED` / `OPERATOR_PROFILE_UPDATED` | free (field **names** only, never values) | C |

#### Attachments and document library

| When | Action | Required `details` | Pattern |
|---|---|---|---|
| File uploaded for a Gmail/Telegram node | `ATTACHMENT_UPLOADED` | `attachment_id`, `mime_type`, `size_bytes` (never the file name) | C |
| Document template uploaded (success or failure) | `DOCUMENT_TEMPLATE_UPLOADED` | `scope`, `size_bytes` (success adds `template_id`, `format`, `placeholder_count`; failure adds `error_code`) | C |
| Document template deleted | `DOCUMENT_TEMPLATE_DELETED` | `template_id`, `scope`, `format` | C |
| Template or generated document downloaded | `DOCUMENT_DOWNLOADED` | `scope`, `format`, `size_bytes` (plus `template_id` or `document_id`) | C |
| Generated document deleted | `DOCUMENT_DELETED` | `document_id`, `template_id` (null if none), `scope`, `format`, `size_bytes` | C |
| Generated document previewed | `DOCUMENT_PREVIEWED` | `document_id`, `template_id` (null if none), `scope`, `format`, `size_bytes` (never the preview text) | C |
| Test generation failed | `DOCUMENT_GENERATION_FAILED` | `template_id`, `error_code` | C |

Document payloads carry metadata only: never file bytes, file names or extracted values.

#### Standardization (already connected)

`MESSAGE_STANDARDIZED` and `STANDARDIZATION_FAILED` are emitted by `standardize_message` / `standardize_resource`; see [STANDARDIZATION_MODULE_SPEC.md](../standardization/STANDARDIZATION_MODULE_SPEC.md).

Audit's own events (`AUDIT_INTEGRITY_*`, `LINEAGE_*`, `AUDIT_EXPORTED`, `PROVENANCE_RECORDED`) are written by Audit itself; other modules never send them.

---

## Verifying the chain

```python
result = await audit.verify_chain(workspace_id, actor="u-7", role="AUDITOR")
result.status          # VERIFIED or BROKEN
result.broken_at_seq   # the exact record, when BROKEN
result.reason          # why (below)
result.head_seq, result.head_hash              # what the chain head says
result.last_found_seq, result.last_found_hash  # the last record actually found
```

Each run is stored in `hash_chain_verifications` and logged as `AUDIT_INTEGRITY_VERIFIED` / `AUDIT_INTEGRITY_FAILED`, both in one transaction.

| `reason` | What happened |
|---|---|
| `RECORD_MODIFIED` | A record was edited (its stored hash no longer matches) |
| `LINK_BROKEN` | A record was edited and re-hashed, so the next record no longer links to it |
| `GAP` | A record in the middle was deleted |
| `DUPLICATE_SEQ` | A seq number repeats or goes backwards |
| `TAIL_TRUNCATED` | The last record(s) were deleted (head says seq 250, last found is 249) |
| `INSERTED_OUTSIDE_LOG_EVENT` | A record exists after the head, i.e. it was not written by `log_event` |
| `HEAD_MISMATCH` | Same seq as the head, different hash |

---

## Sealing a request (provenance, Phase 4)

When a request ends, the Workflow Engine logs `EXECUTION_CLOSED` and then calls `seal_provenance` on its `ProvenanceSealer` (from `src.audit.port`; at runtime it is the `AuditService`):

```python
record = await sealer.seal_provenance(workspace_id, execution_id)
```

Audit collects every event of that request (up to `EXECUTION_CLOSED`) and writes **one** record to `provenance_records`:

| Part | What it says |
|---|---|
| `objective` | Where the request came from (`source`, `request_ref`), the AI's `intent_label`, hash of the standardized message |
| `decision` | What the AI suggested, which template was used, and `template_choice`: `AI_SUGGESTED`, `OPERATOR_SWITCHED` (operator picked another) or `OPERATOR_REQUESTED_NEW` (operator asked the AI for a new one) or `AI_DRAFTED_NEW` (no template matched and the AI drafted one itself; no operator asked) |
| `approvals` | Every Gate 1 / Gate 2 decision: who, role, when, which hash was approved |
| `execution` | Template approved at Gate 1 vs template executed, and whether they match |
| `result` | `final_status`, document hash, recipient hash |
| `event_ids`, `event_hashes` | The events it was built from, in `seq` order |
| `lineage_hash` | One hash over `event_hashes`: changes if any event changes |
| `record_hash` | One hash over all the fields above: changes if the record itself changes |

Then it logs `PROVENANCE_RECORDED` in the **same transaction** (both saved, or neither).

- **Sealed once.** Calling it again returns the same record, also when two calls run at the same time.
- **Refused** (`ProvenanceError`, check `.code`): `NOT_CLOSED` (no `EXECUTION_CLOSED`, or more than one) or `CHAIN_BROKEN` (the chain fails verification; `AUDIT_INTEGRITY_FAILED` is logged).
- `PROVENANCE_RECORDED` comes after `EXECUTION_CLOSED`, so it is never part of its own lineage.

### Verifying a request

```python
result = await audit.verify_lineage(workspace_id, execution_id, actor="u-7", role="AUDITOR")
result.status      # VALID or INVALID
result.problems    # every problem found (not only the first), each with reason and seq
```

Logged as `LINEAGE_VERIFIED` / `LINEAGE_VERIFICATION_FAILED`. Raises `ProvenanceError` `NOT_SEALED` if the request has no record yet.

| `reason` | What happened |
|---|---|
| `RECORD_HASH_MISMATCH` | A field of the provenance record was changed |
| `EVENT_MISSING` | An event listed in the record was deleted |
| `EVENT_MODIFIED` | An event listed in the record was changed |
| `LINEAGE_HASH_MISMATCH` | The list of event hashes in the record was changed |
| `CHAIN_BROKEN` | `verify_chain` fails up to `PROVENANCE_RECORDED` (`detail` gives the chain reason) |
| `PROVENANCE_EVENT_MISSING` / `PROVENANCE_EVENT_MISMATCH` | The `PROVENANCE_RECORDED` event is gone, or no longer matches the record (catches a record that was changed **and** re-hashed) |
| `TEMPLATE_HASH_MISMATCH` | The executed template is not the one approved at Gate 1 |
| `ORDER_VIOLATION` | A step ran before its gate, e.g. `DOCUMENT_GENERATED` before `GATE1_APPROVED` |

`VALID` proves the record and its events are unchanged and the recorded order respected both gates. It does **not** prove the AI's classification or the human decision was correct.

### Mock scenarios

[`tests/audit/scenarios.py`](../../backend/tests/audit/scenarios.py) plays whole requests with valid events. They are the reference for the order and `details` your module should log, and the demo script for Phase 6:

| | Scenario | Expected |
|---|---|---|
| A | AI selects → operator accepts → Gate 1 → executed → Gate 2 → delivered | `VALID`, `AI_SUGGESTED` |
| B | AI no match → operator rejects | `VALID`, `UNSUPPORTED`, no execution |
| C | AI picks X → operator picks Y | `VALID`, `OPERATOR_SWITCHED`, shows X and Y |
| D | Operator asks AI for a new template → saved → both gates | `VALID`, `OPERATOR_REQUESTED_NEW` |
| D (auto) | No template matched; the AI drafts one itself → saved → both gates | `VALID`, `AI_DRAFTED_NEW` |
| E | Edit after Gate 1 refused | `VALID`, approved = executed |
| F | Audit write fails at approval | Phase 6 (needs the LangGraph graph) |
| G | Document generated with no Gate 1 | `INVALID`, `ORDER_VIOLATION` |

---

## Database (Phase 3)

Migrations live in [`backend/migrations/`](../../backend/migrations/) and are applied with `python -m src.storage.migrate` (see the root README).

| Table | Content |
|---|---|
| `audit_events` | One row per step, append-only. `UNIQUE (workspace_id, seq)` |
| `audit_chain_heads` | Last `seq` and hash of each workspace chain; detects a deleted tail |
| `hash_chain_verifications` | One row per `verify_chain` run |
| `provenance_records` | One sealed record per closed request. `UNIQUE (workspace_id, execution_id)` |
| `audit_exports` | Who exported what, with the chain head at that time (Phase 5) |

How the records are protected:

1. **Two database roles.** `case_owner` owns the tables and runs migrations. The app connects as `case_app`, which may only `INSERT` and `SELECT` the evidence tables (plus `UPDATE` the chain head). It cannot `UPDATE`, `DELETE` or `TRUNCATE` them, and as it is not the owner, it cannot disable triggers or drop tables.
2. **Triggers** (`002_audit_protection.sql`) refuse `UPDATE`, `DELETE` and `TRUNCATE` on `audit_events` and `provenance_records`, **even for the owner**.
3. **Head trigger.** The chain head can only move forward by exactly one, to an event that exists.
4. **Hash chain.** Someone with superuser access can still get past 1–3. `verify_chain` then reports the exact record that was changed. Keep a copy of the chain head (shown in every verification result and export) outside the system to compare later.

**No fork under concurrency.** Each write takes a per-workspace lock in Postgres (`pg_advisory_xact_lock`) and reads the head with `SELECT ... FOR UPDATE`. Two writers, even in two separate app processes, can never get the same `seq` or link to the same previous hash.

---

## Files

| File | Purpose |
|---|---|
| `port.py` | Public interface: `AuditLogger`, `NullAuditLogger`, `MemoryAuditLogger`. The only file other modules need to import |
| `catalogue.py` | Every allowed `action`, its `event_type`, required `details`, forbidden keys, gate-order rules |
| `canonical.py` | Canonical JSON and SHA-256 hashing (`compute_event_hash`, `compute_lineage_hash`, `compute_record_hash`) |
| `service.py` | `AuditService`: records events (`log_event`), runs and stores verification, `seal_provenance`, `verify_lineage` |
| `provenance.py` | Builds the provenance record from one request's events (incl. `template_choice`) |
| `repository.py` | Storage: `PostgresAuditRepository` (real) and `InMemoryAuditRepository` (unit tests) |
| `verifier.py` | `verify_chain` (first broken record) and `verify_lineage` (every problem, incl. gate order) |
| `schemas.py` | Pydantic models: `AuditEvent`, `ChainVerificationResult`, `ProvenanceRecord`, `LineageVerificationResult`, ... |
| `errors.py` | `AuditValidationError`, `ProvenanceError` |
| `../storage/database.py` | Shared connection pool + `transaction()` helper, used by every module |
| `../storage/migrate.py` | Applies `backend/migrations/*.sql` in order |

---

## Tests

Run from `backend/` (see the root README for setup):

| Command | What runs |
|---|---|
| `.venv\Scripts\python -m pytest tests\audit` | All Audit tests |
| `.venv\Scripts\python -m pytest tests\audit -m "not integration"` | Unit tests only (in memory, no database) |
| `.venv\Scripts\python -m pytest tests\audit\integration -v` | Postgres tests only (needs `docker compose up -d`) |

The integration tests create their own `case_test` database on each run (your `case_dev` data is not touched). If Postgres is not running they are **skipped** with a message, not failed.

| Area | Where |
|---|---|
| Hashing, catalogue, `log_event` rules | `test_canonical.py`, `test_catalogue.py`, `test_service.py` |
| Chain building, 50 parallel writes | `test_repository.py`, `integration/test_postgres_repository.py` |
| Tamper detection, 10,000 events < 2 s | `test_verifier.py`, `integration/test_postgres_repository.py` |
| Triggers and roles | `integration/test_db_protection.py` |
| Pattern A (all or nothing) | `integration/test_pattern_a.py` |
| Standardization works with `AuditService` | `test_standardization_contract.py` |
| Sealing, record contents, `template_choice` | `test_provenance.py` |
| `verify_lineage` checks 1–7, tampering, gate order | `test_lineage.py` |
| Scenarios A–E and G | `test_scenarios.py` (in memory), `integration/test_provenance_postgres.py` |
| Seal in Postgres: round trip, parallel seals, rollback | `integration/test_provenance_postgres.py` |

---

## Known limitations

- A hash chain proves **integrity** (changes are detectable), not who made them. A database superuser could rebuild the whole chain; comparing the chain head with a copy kept outside the system detects that. External anchoring / signing is future work.
- A valid chain does not prove every action was logged. Patterns A and B make sure state changes and approvals cannot happen without a record.
- `verify_lineage` checks the order of what was **logged**. If a module skipped a gate and also did not log the step, Audit cannot see it; the gates themselves are enforced by the Workflow Engine.
- The provenance record reads optional keys (`request_ref`, `intent_label`, `document_hash`, `recipient_hash`) from free-form details; if a module does not send them they are `null`.
- Full list: plan §15.
