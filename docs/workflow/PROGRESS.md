# Workflow Module Progress

> **Specification.** `SAMANTHA PROMPT.txt` (5 639 characters) is now at the repository root and
> was read in full. The merged module was checked against its Phase 2 rules; the conformance table
> is in §4a, next to the repository's own documents (`docs/workflow/UNIFICATION_PLAN.md`,
> `docs/audit/AUDIT_MODULE_PLAN.md`, `docs/audit/README.md`,
> `backend/src/audit/port.py|catalogue.py|errors.py`). The file is **tracked** in this
> branch (committed by `f4bd2632`, absent from `develop`); it is kept as the task boundary.

## 0. Historical status (post-develop-merge review, 2026-12-05) — superseded by §14

The `origin/develop` merge (`6fe62e52`) was staged and uncommitted on `feature/ai-intent-2`
at that time, and the counts below were run on that merged working tree. Task 8 (2026-12-04)
established the module state. This section is kept as a historical milestone; the current
status, live evidence and test counts are in §14.

- **Schema:** migrations `001`–`014`; `014_workflow_deliveries.sql` adds the durable
  delivery ledger. The Workflow tables are `005`–`006` and `011`–`014`.
- **Backend suite:** **1158 passed, 0 failed, 0 skipped, 3 warnings** (`pytest tests -q`, real
  isolated PostgreSQL, including the 132 PostgreSQL-backed integration tests; 3 warnings: the
  pre-existing `fitz` deprecation and two Pydantic deprecations).
  The Audit subset is **566 passed**; `pytest tests -m "not integration" -q` is
  **1026 passed, 132 deselected**. The combined AI-intent + workflow suite is **300 passed**.
  No live Gmail, Telegram, Ollama or OCR call was made.
- **Dashboard:** `npm run build` (`tsc -b && vite build`) exits 0; the oversized-chunk
  warning remains (612.42 kB). No Python linter/type checker is configured.
- **Delivery:** terminal Gmail/Telegram sends now go through the canonical
  `backend/src/integrations/` `DeliveryService` and the `DeliveryOutbox`
  (`workflow_deliveries`). A live
  attempt is recorded as PENDING → ATTEMPTING → DELIVERED/FAILED/UNCERTAIN with stable ids,
  atomic claims and bounded retries; a crash after submission is never resent. When no
  integration credential is configured the service still returns `mode: simulated` and no
  ledger row. **No live Gmail/Telegram send has been performed.**
- **Inbound routing:** `backend/server.py` now passes `start_request` into the ingress
  runtime, so a channel with **no trigger template** is classified by the shared AI Intent
  flow; a channel with a trigger keeps trigger-first routing. This supersedes §2a's older
  "not on this path" statement and resolves old §6 item 1.
- **Audit handoff (resolved, December 2026):** the three actions requested in
  [`AUDIT_HANDOFF.md`](AUDIT_HANDOFF.md) are in the Audit catalogue and persisted.
- **Cleanup:** legacy, placeholder and unused surfaces are classified in
  [`CLEANUP_INVENTORY.md`](CLEANUP_INVENTORY.md); nothing was deleted or disconnected.
- **Dashboard review:** reject, pending-template review, version history and provenance are
  now implemented (Task 4/5). The delivery ledger has API routes but no dashboard panel yet.

### Verification status

| Level | What it means here | Examples |
|---|---|---|
| **Mocked** | A test double replaces the dependency | Ollama (`StubLlm`), Gmail/Telegram providers in delivery tests, attachment storage in route tests |
| **Simulated** | Production code intentionally does not send | `notification` steps; delivery when no integration is configured (`mode: simulated`, no ledger row) |
| **Locally verified** | Ran on this machine against real PostgreSQL/routes | backend 1158 tests (132 PostgreSQL-backed integration tests), audit 566 tests, dashboard build, HTTP contracts for intake/attachments/health/match/versions/document deletion |
| **Externally verified** | A real third party accepted the action | **None.** No live Gmail, Telegram, Ollama generation, Tesseract OCR or Google sign-in was performed |

### 0.1 P2 — untrusted OCR intake hardening (CLOSED 2026-12-11)

**Status: closed.** P2 covered three phases, all reviewed: P2 (implementation), P2.1
(targeted remediation of the review findings), P2.2 (independent read-only verification).
The P2.2 verdict is **PASS WITH FINDINGS**; only low and delivery items remain.

| Phase | Scope | Result |
|---|---|---|
| P2 | OCR reader hardening, untrusted-prompt boundary, intake fact extraction | done |
| P2.1 | H2 delimiter escaping, M1 pre-decode guard, M2 post-upscale pixel cap | done |
| P2.2 | Independent read-only verification, no code change | PASS WITH FINDINGS |

**What changed** (branch `feature/ai-intent-2`, HEAD `294d314`, nothing committed):

- `backend/src/ai_intent/untrusted.py` (new): `DELIMITER_OPEN`/`DELIMITER_CLOSE`,
  `UNTRUSTED_DATA_SYSTEM`, `neutralise_delimiters` (regex `untrusted.py:33`, replacement
  `:43`) and `wrap_document` (`:46-49`). Every document and sender text that reaches the
  model is wrapped in exactly one real `<document_data>` boundary.
- `backend/src/ai_intent/file_reader.py`: rewrite. `Image.open` header read, then the pixel
  guard (`:190-195`), then `image.load()` (`:198`) and `ImageOps.exif_transpose` (`:201`).
  `DecompressionBombError` maps to `IMAGE_TOO_LARGE` 413 (`:181-186`). `_upscale` (`:88-110`)
  caps at 3x and at `ocr_max_pixels`, computes the size before the resize, floors both sides
  and keeps aspect ratio. New `lowConfidence`, `language`, `totalChars`, `truncated` fields.
- `backend/src/ai_intent/config.py`: `ocr_lang`, `ocr_max_pixels` (40,000,000),
  `ocr_min_width` (0), `tesseract_cmd` (`CASE_TESSERACT_CMD`).
- `backend/src/workflow/steps.py`, `engine.py`, `document_engine.py`, `instance_service.py`:
  untrusted wrapping on every model path; intake facts extracted with the existing
  `extract_request` and merged into the instance input and graph state without overwriting.
  `attachment_result` reports `factCount` and `extractionStatus`.
- `backend/src/workflow/instance_repo.py`: `update(..., input_data=None)` merges with
  `input = input || %s::jsonb`.

**Security behaviour:** the model never approves, rejects, activates or sends. The gates,
message flow and template lifecycle are unchanged and do not read document text. Audit
details still carry only ids, counts, hashes and field names (for example
`attachment_count`, `file_hashes`, `extracted_chars` at `instance_service.py:734-738`).
No audit event, migration, second OCR pipeline, second database or second model client was
added.

**Verification at closure** (`backend/`, real Tesseract 5.4.0, no live Gmail/Telegram):

| Target | Result |
|---|---|
| `tests/ai_intent/test_p2_remediation.py` | 10 passed |
| `tests/ai_intent/test_ocr_pipeline.py` | 17 passed |
| `tests/ai_intent/test_ocr_engine.py` | 5 passed |
| `tests/workflow/integration/test_ocr_validation_flow.py` | 3 passed |
| `tests/workflow/test_validation_fields.py` (P1) | 12 passed |
| `tests/ai_intent tests/workflow -m "not integration"` | 264 passed |
| `tests/workflow/integration` | 145 passed |
| `tests/ingress` (except reliability) | 60 passed |

**Carried forward (not defects in P2):**

- `untrusted.py` and the five P2/P1 test files are still **untracked**. A commit of the
tracked diff alone will fail on import, so they must be included in the change set.
- Low: tag-like text that is not an exact tag (comment-split `</document_da<!--x-->ta>`,
  the entity form, an opening tag with attributes) is left literal. It cannot end the
  boundary and stays inside it `[untrusted.py:33]`.
- Low: floor rounding in `_upscale` can skew the aspect ratio by one pixel `[file_reader.py:107]`.
- The pre-existing ingress collection error (`CLAIM_DEAD_LETTER`) is unrelated and still open.

### 0.2 P3.1 — template integrity, immutability and untrusted prompt boundaries (done 2026-12-11)

**Status: implemented and verified, not committed.** Branch `feature/ai-intent-2`, starting HEAD
`4729f52`. Only P3 findings F1, F2 and F3 were addressed.

- **F1 — template hash enforcement** (`src/workflow/instance_service.py`, `InstanceService.respond`):
  at Gate 1 approval, under the existing row lock and in the same transaction, the working copy
  is re-hashed with `compute_template_hash` and compared with `approvedTemplateHash`. If they
  differ the run is refused before `EXECUTION_STARTED`: the existing
  `EXECUTION_TEMPLATE_MODIFY_REJECTED` action is recorded (`reason_code`, `revision`,
  `approved_template_hash`, `working_copy_hash` — no content), then `EXECUTION_FAILED` and
  `EXECUTION_CLOSED`; the instance becomes `FAILED` / `TEMPLATE_MODIFY_REJECTED`, no step run is
  recorded, the graph is not resumed, and the caller gets a 409. No audit action was added.
- **F2 — approved template immutability** (`src/workflow/template_service.py`):
  **Approved templates are immutable regardless of origin.** Changes require a new version and the
  required approval lifecycle. `update()` now refuses every `APPROVED` row, `MANUAL` and
  `AI_DRAFTED` alike (409, unchanged contract); drafts and rejected rows stay editable.
  `create_version()` re-runs structural and business-rule validation and creates the new version
  as `PENDING` and inactive for both origins, so a change to an approved workflow always waits
  for a person. The old approved row and its content are kept, and running executions keep their
  own step snapshot and hash.
- **F3 — untrusted sender text** (`src/ai_intent/matcher.py`, `extraction.py`):
  `build_match_prompt`, `build_intent_prompt` and `build_extraction_prompt` now put the sender's
  request through the shared `wrap_document` helper (truncate first, then wrap). System
  instructions and the template catalogue stay outside the boundary; thresholds and model
  selection are unchanged.

The two engine gates, the audit module, migrations and the ingress files were not changed.

| Target | Result |
|---|---|
| `tests/ai_intent/test_untrusted_prompts.py` (new, F3) | 7 passed |
| `tests/workflow/integration/test_template_integrity.py` (new, F1+F2) | 7 passed |
| `tests/workflow/test_template_review_origin.py` (F2) | 4 passed |
| `tests/ai_intent` + new prompt tests | 149 passed |
| `tests/workflow` | 211 passed |
| `tests --ignore=tests/ingress/test_ingress_reliability.py` | 1268 passed, 5 failed |

The 5 failures are the pre-existing `tests/audit/integration/test_pattern_a.py` `WHITELIST_ADDED`
details failures, unchanged by this work.

**Contract note:** creating a version of a manual template used to return an `APPROVED` copy, so
the copy could never be edited — with F2 in place that would make any manual content change
impossible. A new version is therefore `PENDING` for both origins, and two existing tests were
updated to the approval flow (`test_route_contracts.py`, `test_execution_history_audit.py`).

### 0.3 P3.1.3 — complete template lifecycle (2026-12-11)

**Status: implemented, not committed.** P3.1.2 (H-1 audit fix) is preserved.

- **Manual creation now starts `PENDING` + inactive.** `initial_review("MANUAL")` returns
  `PENDING`; `origin` stays `MANUAL`. A human approval is the only path to activation
  (`template_service.py`). Every manual template therefore goes through review; the review
  comment reads "Manual template awaiting operator approval."
- **Immutability is unchanged.** `update()` still refuses every `APPROVED` row with 409, and a
  new version is still `PENDING` + inactive for both origins.
- **Dashboard lifecycle completed.** The editor shows the review status and version, turns Save
  into an explicit **Create new version** action for an approved template, carries the canvas
  edits into the new version's id, and refuses an inline rename of an approved title.
  `TemplateReviewPanel` has **Open in editor** for editable versions and navigates to the new
  version after creating it. The table hides Rename for approved rows. The status switch no
  longer approves a PENDING template; it opens review instead (`WorkflowsView`).
- **Tests:** `tests/workflow` **219 passed**, `tests/ai_intent` **144 passed**, combined
  **363 passed**; dashboard `npm test` **53 passed** (9 files); `npx tsc -b` reports no error in
  the workflow or API files (the remaining errors are the untracked ingress panel's missing
  `IngressStatus` types). No live Gmail, Telegram, Ollama or OCR call was made.
- **Fixtures updated to the approval flow** (no assertion weakened): the shared
  `approved_template` fixture and every `create → activate` helper now `create → approve`.

### 0.4 P3.4 — selection conditions (A, B and C accepted 2026-12-12)

**Status: P3.4-A and P3.4-B are COMPLETED and ACCEPTED (2026-12-11). P3.4-C is COMPLETED and
independently VERIFIED (2026-12-12, verdict PASS WITH FINDINGS).** Branch `feature/ai-intent-2`,
HEAD `4729f52`, nothing committed. The Phase C code is in the working tree; only this progress
file was changed by the documentation task.

A **selection condition** is a `logic_condition` node with `config.mode = "selection"`. It asks
whether an incoming message qualifies for a template. It does **not** branch inside a running
execution. That is the `branch` mode, which is unchanged.

| Phase | Scope | Status |
|---|---|---|
| P3.4-A | Shared condition evaluator, selection mode, validation, feature flag | COMPLETED / ACCEPTED |
| P3.4-B | Pre-matching enforcement and capability reporting | COMPLETED / ACCEPTED |
| P3.4-C | Trigger-first ingress selection enforcement | COMPLETED / VERIFIED |

#### P3.4-A — selection condition foundation

- **Shared safe condition evaluator** (`backend/src/workflow/conditions.py`): one parser and one
  comparison set, used by both in-execution `logic_condition` steps and the new selection filter.
  No model call, no code evaluation.
- **Selection mode** (`backend/src/workflow/schemas.py`): `CONDITION_MODES = ("selection", "branch")`.
  The two meanings are never interchangeable.
- **Supported fields** (`SELECTION_FIELDS`): `source`, `subject`, `body` only. There is no case
  data and no document text at selection time.
- **Structural and business-rule validation** (`backend/src/workflow/rules.py`):
  `selection-condition-single` (one selection condition per template) and
  `selection-condition-position` (it must be the first decision). A selection condition cannot
  carry execution routes.
- **Feature flag** `SELECTION_CONDITIONS_ENABLED` (`backend/src/workflow/config.py`), default
  **off**, read once through `get_workflow_settings()`.
- **Legacy behaviour preserved:** an IF/ELSE `branch` node keeps its old validation and routing.
- **No in-execution branching:** a selection condition never routes a run. It is not an engine
  gate.

#### P3.4-B — pre-matching selection enforcement

Implementation: `backend/src/ai_intent/selection.py` (new), `TemplateService._match_for_selection()`
and `select(..., selection_values=...)` in `template_service.py`, and one
`message_values(message)` call per request in `request_flow.py`.

1. Selection conditions are evaluated **before** the existing template matching.
2. A candidate whose condition is FALSE, or whose field value is invalid or missing, is
   declined.
3. The filter **fails closed**: an evaluation error declines the candidate.
4. A candidate with **no** selection condition stays eligible.
5. When the flag is on, the existing matcher receives only the qualifying candidates. The
   matcher itself, its thresholds and its prompt are unchanged.
6. Deterministic order applies only when the flag is on: `createdAt` descending, then
   `templateId` ascending.
7. Flag **off** preserves the original candidate order and matching behaviour exactly.
8. If every candidate is declined, the result is `NO_SELECTION_MATCH`, reported through the
   existing `AI_TEMPLATE_NO_MATCH` event with that reason code.
9. **No workflow instance is created** when no candidate qualifies; the flow returns before
   `instances.start()`.
10. Draft run-once and preview behaviour are unchanged. `preview()` was not touched, so preview
    matching stays unfiltered.

#### Capability reporting correction

- `/api/nodes` now reports `selectionConditions` from the **runtime setting**
  (`context.settings.selection_conditions_enabled`), the same value the matcher reads. It used
  to report configuration only, so the dashboard could show "enforced" while the matcher was
  not filtering.
- `selectionConditionsConfigured` stays a separate response field with its own API key.
- Dashboard warning visibility follows the backend response. The existing
  `loadNodeCapabilities()` → `WorkflowEditor` → `NodeSettingsModal` path fails safe: a missing or
  failed response leaves both flags false, so the warning is shown. No dashboard code changed
  for this correction.

#### Verification evidence

| Verification | Result |
|---|---|
| `tests/workflow/test_selection_conditions.py` | 38 passed |
| `tests/workflow tests/ai_intent` | 441 passed |
| `WorkflowEditor.test.tsx` (vitest) | 13 passed |
| P3.4-B.3 independent review | PASS WITH FINDINGS |
| P3.4-B.5 independent review | PASS WITH FINDINGS |
| Final Phase B acceptance | ACCEPTED |

The dashboard **build** was not verified: `tsc -b` stops on four pre-existing TypeScript errors in
the untracked ingress panel files (`IngressListenerStatusPanel.tsx`, `.test.tsx`). These errors
are outside P3.4-B and were not fixed. The Phase B change did not add, remove or weaken a test.

#### Non-blocking follow-up items

- A stale comment in `dashboard/src/features/workflows/WorkflowEditor.tsx` (around lines 151-152)
  still describes the old configuration-only meaning of `selectionConditions`.
- A stale comment in `backend/src/workflow/config.py` (around lines 35-37) says enforcement is
  absent; enforcement now exists behind the flag.
- The endpoint tests use a `SimpleNamespace` settings stub, so real context wiring is proven by
  reading `build_workflow_context()`, not by a test. A stronger endpoint test with the real
  settings object would close this.
- The dashboard build stays blocked by the four pre-existing ingress TypeScript errors.
- `selectionConditions` and `selectionConditionsConfigured` now read the same underlying setting,
  although they keep separate API keys. The "configured but not enforced" state is no longer
  reachable on this server.

#### P3.4-C — trigger-first selection enforcement

**Status: COMPLETED and independently verified (2026-12-12).** Amirul gave written agreement to
this scope, and a read-only architecture review came before the code. The protected-file
exception covered `backend/src/ingress/dispatcher.py` only.

Implementation: `allows_template_selection()` in `backend/src/ai_intent/selection.py`, and the
trigger loop in `IngressDispatcher.handle()`.

1. The shared helper is reused by the trigger-first dispatcher. It calls the Phase B
   `passes_selection()`, so there is one condition parser and one evaluation engine.
2. Selection runs **after** the sender-scope check and **before** instance creation.
3. Every eligible trigger candidate whose selection condition passes may start its own workflow.
   Multiple-trigger behaviour is unchanged.
4. A declined candidate creates no instance and never reaches Gate 1.
5. When trigger candidates exist but all are declined, there is no content-matching fallback.
6. `WORKFLOW_TRIGGER_NO_MATCH` uses `reason_code=NO_SELECTION_MATCH` when every evaluated
   candidate was declined. An ordinary no-trigger outcome keeps `NO_MATCHING_TRIGGER`.
7. Audit contracts are unchanged: no new event, field, schema or migration.
8. The feature flag **OFF** preserves the previous trigger behaviour.
9. Phase B content-based selection and draft run-once behaviour are unchanged.

#### P3.4-C.4 — corrected selection counters

- `selection_evaluated` counts only candidates that reached the selection check.
- `selection_declined` counts only candidates the condition declined.
- `NO_SELECTION_MATCH` is written only when `selection_declined == selection_evaluated` and at
  least one candidate was declined.
- A candidate that passes selection but is refused by the engine (inactive or unapproved) is not
  counted as a selection decline, so the outcome keeps `NO_MATCHING_TRIGGER`.
- Sender-scope skips return before the counters, so they are never counted as selection declines.

#### P3.4-C.5 — independent verification

Verdict **PASS WITH FINDINGS**. No blocker, high or medium finding.

| Verification | Result |
|---|---|
| `tests/ingress/test_ingress.py` | 63 passed |
| `tests/ai_intent/test_selection_engine.py` + `tests/workflow/test_selection_conditions.py` | 74 passed |
| `tests/workflow tests/ai_intent -m "not integration"` | 351 passed, 97 deselected |
| `test_ai_audit_lifecycle.py` + `test_request_matching.py` | 11 passed |

The whole `tests/ingress` folder still cannot be collected. `tests/ingress/test_ingress_reliability.py`
cannot import `CLAIM_DEAD_LETTER` from `src.ingress.state`. This error is pre-existing and outside
Phase C. It was not fixed.

#### Remaining Phase C findings (low priority, not blockers)

- A candidate skipped by sender scope combined with a selection-declined candidate can still give
  `NO_SELECTION_MATCH`. The mixed case has no dedicated test.
- A trigger candidate without a template id keeps the request out of content matching. This is
  pre-existing, and the validated routes cannot create such a record.
- Audit persistence of `reason_code=NO_SELECTION_MATCH` was checked with the real `AuditService`
  and `InMemoryAuditRepository`. PostgreSQL persistence and the hash chain were not verified.
- `message_values()` is still built when the feature flag is OFF. This has no functional effect.

#### Other limitations (not Phase B failures)

- A `subject` condition is only meaningful for Gmail, because the existing source validation
  rejects a subject for other sources.
- A change to `SELECTION_CONDITIONS_ENABLED` needs an application restart: the setting is cached
  (`lru_cache`) and snapshotted in the lifespan.
- Preview matching (`TemplateService.preview()`) stays unfiltered by design.

### 0.5 Start Node (Phase 3A) — implementation complete, owner decisions pending (2026-12-13)

**Status: COMPLETE WITH DOCUMENTED EXTERNAL DECISIONS. Not formally closed.** Branch
`feature/ai-intent-2`, HEAD `5ae70f28`, nothing committed. The Phase 3A.5 review found no
implementation blocker; the Phase 3A.6 test gap (delete the first real step) is now covered by
one dashboard test.

- Backend: `POST /api/instances` needs `workflow:start`; `start_guard.py` refuses a second
  active manual run per operator and template, with a transaction-scoped advisory lock, the
  lookup and the insert in one transaction. No audit event on refusal.
- Dashboard: one structural Start card, Start → `steps[0]` rebuilt on load and never saved,
  header Start action for an approved, active, saved template, 409 shows the active run.
- Verification: `pytest tests/workflow tests/ai_intent` **541 passed**; `npm test` **14 files / 109 tests passed**; `npm run build` exit 0; Phase 3A.3 browser run passed.
- §11 query (read-only, `case_workflow_db`): 331 instances, 14 active `WEB_APP` rows, **0 duplicate groups**, no partial unique index.
- **Pending owner decisions:** Security (predicate, `closed_at IS NULL`, advisory lock), Audit
  (no event on refusal, `web_form → WEB_FORM`), Workflow (stale `RUNNING`, header placement,
  case input), database (partial unique index). See
  [`PHASE3A_START_NODE_APPROVAL_RECORD.md`](PHASE3A_START_NODE_APPROVAL_RECORD.md).
- Not done: no migration written or applied, `selection.py` unchanged, nothing staged or
  committed.

## 1. Module Overview

The Workflow Module turns an incoming request (Gmail/Telegram message or a dashboard start) into an
**auditable, human-approved execution**. It owns:

- **AI Intent Classification** — match a normalised `StandardMessage` against approved, active
  templates; fall back to the deterministic token score when the model is down or picks a
  non-candidate; record the decision.
- **Template Management** — manual and AI-drafted templates, review, activation/deactivation and
  versioning.
- **Workflow Execution Engine** — a LangGraph graph with two fixed, engine-owned human approval gates,
  PostgreSQL checkpointing, pause/resume/cancel/failure, and recovery after a restart.
- **Document handling** — intake of uploaded/extracted text, generation from the shared template
  library, and download routes.
- **Delivery and notifications** — terminal Gmail/Telegram steps through the canonical
  integrations `DeliveryService`, with the durable delivery ledger; notifications stay simulated.
- **Audit integration** — every decision and execution event is written through the Audit Module's
  `AuditLogger`, and a closed execution is sealed through `ProvenanceSealer`.

It never owns authentication, audit storage, document rendering engines or external providers.

## 2. Current Architecture

```mermaid
flowchart TD
  GM[Gmail / Telegram] --> ING[src/ingress<br/>listeners in lifespan]
  DASH[dashboard] --> API[FastAPI backend/server.py]
  API --> SEC[src/security<br/>users, roles, vault, whitelist]
  ING --> STD[src/standardization<br/>StandardMessage]
  STD --> AI[src/ai_intent<br/>matcher / drafter / content]
  DASH --> WF[src/workflow<br/>templates · engine · documents · outbound]
  AI --> WF
  WF --> ENG[LangGraph + AsyncPostgresSaver]
  ENG --> PG[(PostgreSQL<br/>shared Database pool)]
  WF --> DOC[src/document_generators<br/>DOCX / XLSX / PDF / HTML]
  WF --> VLT[src/security/vault]
  WF --> AUD[src/audit<br/>AuditLogger + ProvenanceSealer]
  SEC --> AUD
  WF --> DBOUT[src/integrations<br/>DeliveryService + ledger]
  DOC --> DASH
```

- **Backend:** the single FastAPI app `backend/server.py`; `audit_lifespan` is wrapped (never
  replaced) and builds the one `Database` and `AuditService`; the checkpointer
  (`AsyncPostgresSaver`) is built on its own connection to the same `DATABASE_URL`; the ingress
  listeners start inside the lifespan and are stopped in its `finally`.
- **Shared database:** `src/storage/database.py` pool only. Migrations `001`–`014` are applied in
  order by `src/storage/migrate.py`; the Workflow tables are `005`–`006` plus `011`–`014`.
- **Integrations and delivery ledger:** provider code lives in `backend/src/integrations/`
  (`delivery.py`, `gmail.py`, `telegram.py`); `workflow/delivery_outbox.py` owns the durable
  `workflow_deliveries` row, stable `uuid5` id, atomic claim, attempts and the
  PENDING/ATTEMPTING/DELIVERED/FAILED/UNCERTAIN lifecycle.
- **AI Intent Classification:** `src/ai_intent/matcher.py` (match), `drafter.py` (draft + clarifying
  question), `content.py` (document body), `file_reader.py` (pypdf text, Tesseract OCR),
  `request_flow.py` (entry point), `llm.py` (shared Ollama client).
- **Template Management:** `template_service.py` (create, generate, update, create_version, approve,
  reject, activate, deactivate), `template_repo.py`, `rules.py`, `schemas.py`.
- **Workflow Execution Engine:** `engine.py` (LangGraph graph: instantiate → Gate 1 → steps → Gate 2 →
  deliver → close), `instance_service.py` (start, respond, cancel, intake, documents, history,
  reconcile, sealing), `instance_repo.py`.
- **Human approval gates:** fixed engine constants `gate_1` / `gate_2`, never template steps
  (`FORBIDDEN_STEP_TYPES`). `pendingApproval.kind` is `approval` for a gate and `intake` for an
  upload pause, with `gate: 1 | 2`.
- **Document Management:** `document_engine.py` (uploaded DOCX/XLSX/PDF/HTML templates),
  `document_service.py`, `document_repo.py`, `document_routes.py`, `attachments.py`, and the shared
  `document_generators/` builders.
- **Notifications and delivery:** `outbound.py` resolves the plan (manual or AI-chosen recipient) and
  performs the terminal send through `VaultService`; the run reports `mode: simulated` or `live`.
- **Audit and provenance:** `src/audit/port.py` (`AuditLogger`, `ProvenanceSealer`),
  `src/audit/catalogue.py` (actions/details/target rules), `src/audit/errors.py`.
- **Dashboard/API:** `dashboard/src/features/{workflows,runs,documents,whitelist,settings,auth}`
  against `/api/templates` and `/api/instances`, using the camelCase contract in
  `dashboard/src/api/types.ts`.

### 2a. Verified runtime paths (post-merge review)

**Inbound message** (`backend/src/ingress/worker.py` → `dispatcher.py`):
`JOB_RECEIVED` → `standardize_message` (the whitelist gate runs inside it via
`ingress=`) → active templates whose **first step is a channel trigger** are started
through `InstanceService.start`. If **no** trigger template accepts that channel, the
dispatcher calls the shared `start_request` flow (`backend/server.py` injects it), which
classifies the text, matches only active APPROVED templates, starts the selected run, or
records `AI_TEMPLATE_NO_MATCH` and starts nothing. A channel with a trigger never reaches
content matching, so a scoped trigger is not bypassed. This wiring was added after the
original review; the old "not on this path" finding no longer applies.

**Notifications:** there is no backend notification module (`backend/src/` has none).
A `notification` step is simulated (`steps.py:186`) and the dashboard bell derives its
items from runs/templates (`dashboard/src/features/notifications/NotificationsView.tsx`).
Terminal Gmail/Telegram delivery happens after Gate 2 through
`outbound.py` → `integrations.DeliveryService` → `delivery_outbox.py`; it is simulated only
when no integration credential is configured.

**Documents:** three layers coexist — `documents.py` (legacy ad-hoc builders),
`document_service.py` (uploaded template library), `document_engine.py`
(extraction/compile). `steps.py:22-25` imports all three and both `DocumentError`
classes.

**Placeholder API (removed, December 2026):** `src/secure_api/` and its
`/api/v1/resources` router were removed from `server.py`, together with the unused
`tests/secure_api/` fixtures (AUDIT_GAPS gap 2). See `CLEANUP_INVENTORY.md`.

Legend for the table in §4a/§3: **implemented** = code exists and is reachable,
**tested** = a test exercises it, **verified** = a run in this repository proved it.

## 3. Completed Implementation

| Area | Implemented | Tested | Fully verified |
|---|---|---|---|
| AI matching over approved+active templates, token-score fallback when the model is down or names a non-candidate | yes | yes | yes (stub model) |
| `NO_MATCH` with `candidates_checked` + `reason_code`, and the operator's accept / manual switch / request-new / reject | yes | yes | yes |
| AI drafting, clarifying question, `NODE_CATALOGUE` + business-rule validation, `PENDING` + inactive, one-run use under Gate 1 | yes | yes | yes |
| Template lifecycle: every new template (manual or AI-drafted) starts `PENDING` + inactive (P3.1.3) → approve/reject, activate/deactivate, versioning (D6), hash-based immutability | yes | yes | yes |
| Gate 1 and Gate 2 as fixed engine interrupts, decisions claimed once under a row lock, `pendingApproval` with `gate` | yes | yes | yes |
| Sequential execution, `EXECUTION_STARTED`, checkpointing, restart recovery, no repeated completed steps | yes | yes | yes |
| Pause / resume / cancel / failure, one terminal `EXECUTION_CLOSED`, cancel-vs-failure race protection | yes | yes | yes |
| Document intake (PDF text and JPG/PNG OCR with explicit 4xx/503 errors, upload pause), template library generation (DOCX/XLSX/PDF/JSON), download route | yes | yes | yes |
| Attachments on terminal Gmail/Telegram steps (10 MB limit), recipient mode manual/AI | yes | yes | yes |
| Real outbound delivery through the canonical `integrations` `DeliveryService`, with `simulated` mode when no credential is configured | yes | yes (simulated, unreachable vault, mocked providers) | **no live provider send** |
| Durable delivery ledger (`workflow_deliveries`): stable id, atomic claim, bounded retries, PENDING/ATTEMPTING/DELIVERED/FAILED/UNCERTAIN, operator resolution, no resend after uncertainty | yes | yes (outbox, routes, crash-before/after-send tests) | yes (PostgreSQL; providers mocked) |
| Audit integration: exact action names, details as ids/counts/hashes only, actor/role/source, `<type>:<id>` targets | yes | yes | yes |
| Provenance sealing on close, idempotent retry, visible seal status, never changes the outcome | yes | yes | yes |
| Dashboard: workflows editor, runs/timeline, documents, whitelist, workspace settings, setup wizard, notifications, tours | yes | typecheck + build + dev-server smoke | login screen rendered; authenticated screens not reachable in this environment |

### 3a. Dashboard integration review (TASK 4)

One dashboard only (`dashboard/`), reusing `App.tsx`, `SessionContext` and `api/client.ts`.
Every call is same-origin under `/api`; the Vite dev and preview proxy forwards to
`127.0.0.1:8000` (verified: `/api/operators/me` through 5174 → 401 JSON, not a proxy error).
No duplicate page or second API client was found.

| # | Feature | UI | Endpoint(s) | Status |
|---|---|---|---|---|
| 1 | Workflow template listing | `WorkflowsView`, `WorkflowTable`, stats/search bars | `GET /api/templates` (`origin`, `status`, `is_active`) | covered; filters, loading, empty state, pagination |
| 2 | Manual template creation | `WorkflowEditor` → `POST /api/templates` (canvas, not a file upload) | matches `CreateTemplateRequest` | covered |
| 3 | AI template drafting | “Generate with AI” dialog in `WorkflowsView` | `POST /api/templates/generate` | covered; response handles `{template}` and `{needsClarification}` |
| 4 | AI clarification flow | transcript in the same dialog, second answer builds on the question | same endpoint | covered (Enter/Ctrl+Enter, per-message rendering) |
| 5 | Pending template review | pending filter + `TemplateReviewPanel` | `GET /api/templates?status=PENDING`, `GET …/versions` | covered after Task 4: review detail, reject form and version history |
| 6 | Approval and rejection | `TemplateReviewPanel` → approve/reject with comments | `…/approve`, `…/reject` | covered after Task 4 |
| 7 | Activation / deactivation | switch + “Deactivate workflow” confirm | `…/activate`, `DELETE /api/templates/{id}` | covered (soft deactivate, copy says history is kept) |
| 8 | Instance listing | `RunsView`, `StatusBadge`, start dialog | `GET /api/instances`, `POST /api/instances` (`templateId`, `input`) | covered; loading/empty/error states |
| 9 | Execution details | `RunDetail`: header, input, timeline, per-step status | `GET /api/instances/{id}` | covered (documents, extracted text, failures) |
| 10 | Gate 1 approval | `pendingApproval.kind=approval` card, comments, approve/reject | `POST /api/instances/{id}/respond` | covered; rejection requires a reason client-side |
| 11 | Gate 2 approval | same card plus `deliveries` preview | same endpoint | covered; recipient/subject/body/attachments are shown before approval |
| 12 | Pause / resume / cancel | resume = gate response; cancel button | `…/respond`, `…/cancel` | **partial**: no manual pause (the engine only pauses at gates and intake) |
| 13 | Document upload and processing | `DocumentsView` upload modal, `RunDetail` intake upload | `POST /api/documents/templates`, `POST /api/instances/{id}/intake` | covered; `.docx/.xlsx/.pdf/.json` and intake `.pdf/.jpg/.png`, extraction shown |
| 14 | Generated output download | Documents list download, “Open document” per step | `GET /api/documents/{kind}/{id}/download`, `GET /api/instances/{id}/documents/{stepId}` | covered; blob download with filename, popup-blocked error |
| 15 | Notification and delivery status | bell/`NotificationsView`, Gate 2 delivery preview | derived from `GET /api/instances?status=PAUSED` + `GET /api/templates?status=PENDING` | **partial**: no delivery ledger, notification step is simulated by design |
| 16 | Audit history and provenance | `AuditView`, `AuditTrailList`, `HashChainInspector`, `RunDetail` provenance panel | `GET /api/v1/audit/events`, `GET …/events/{id}`, `POST …/verify`, `GET /api/instances/{id}` | covered after Task 4: audit chain and run seal status are shown |

Integration findings (P1 unless noted):

1. **Sign-in cannot complete without the external gateway.** The dashboard sends
   `x-operator-id` for the local identity switch (`client.ts`), but backend
   `get_current_user` only accepts a JWT cookie/Bearer token (`src/security/deps.py`) and
   ignores that header (verified live: 401 with the header). Google is the only button and
   returns 503 `GOOGLE_NOT_CONFIGURED` here, and the dev-identity form is hidden unless
   `VITE_DEV_IDENTITIES=true`. So every authenticated screen is unreachable in this repo
   configuration.
2. **Resolved in Task 4** — rejection is in `TemplateReviewPanel` with a comments field;
   `rejectTemplate()` is now called.
3. **Resolved in Task 4** — pending review detail and version history are shown;
   `/templates/match` remains a dry-run API not used by the UI.
4. **Resolved in Task 4** — `InstanceDetail` includes `provenance` and the run screen shows
   the seal state.
5. **No delivery status after Gate 2.** Notifications exist only for paused runs and
   pending templates; the `JOB_DELIVERED` outcome is visible only in the audit trail.
6. **Dead duplicate files (still open).** `src/api/nodes.ts`, `src/lib/nodeCatalog.ts`,
   `StepNode.tsx`, `NodeSettingsFields.tsx` and `AIGeneratorChatModal.tsx` remain
   unreferenced; the editor keeps its own `NodeRegistry` instead of `GET /api/nodes`, and
   `/api/nodes/health` plus `/api/ai/health` are unused by the UI. Classified in
   `CLEANUP_INVENTORY.md`; nothing removed.
7. **P2 — non-JSON errors crash the parser.** `request()` calls `JSON.parse` on any 2xx/4xx
   body, so an HTML 502/500 from a proxy surfaces as `SyntaxError` instead of the server
   message.

The loading, error, empty and validation states are otherwise present and consistent
(loading placeholders, retry buttons, empty-filter reset, disabled actions while busy,
permission-gated buttons, reject-reason validation). Typecheck (`npx tsc -b`) and
`npm run build` both pass; the dev server and login screen were exercised, but no
authenticated flow could be run because no sign-in path succeeds here.

## 4. Integration Changes from develop

- **Merge commit:** the merge of `origin/develop` `2970333` into `feature/ai-intent` (`7d3e5dd`)
  was committed as **`12005be`** (`git merge --no-ff`, parents `7d3e5dd` + `2970333`). It is
  committed, not staged. The merge originally integrated **114 develop paths** (47 added,
  65 modified, 2 deleted — those deletions are `develop`'s own changes brought in by the merge).
  Do not confuse that with the PR comparison: `git diff --name-status origin/develop...HEAD` is
  **35 changed files and zero deletions**, because `origin/develop` is the merge base, so the
  PR shows only this branch's additions/modifications.
- **Backup branch:** `backup/pre-merge-develop-2026-12-03` at `7d3e5dd`.
- **Conflict:** one file, `backend/src/workflow/instance_service.py` (5 hunks), resolved by keeping
  both sides: my `actor`/`role` kwargs, provenance mirror, `run_once`/`instance_id` start signature,
  conditional `TEMPLATE_MANUALLY_SELECTED` and `failure_logged` guard; develop's single
  `runs`/`pending` read, delivery preview and rich failure `details`.
- **New architecture adopted:** ingress module + lifespan workers; workspace settings, whitelist,
  setup wizard and operator tutorials in `src/security`; document engine, `DocumentService`,
  attachments and document download routes; real `outbound.py`; dashboard documents/whitelist/
  settings/setup/notifications/tours; migrations `008`–`013`; runbook and compose updates.
- **Replaced implementations (develop is the source of truth):** `steps.generate_document` →
  `generate_legacy_document` + `DocumentService` template path; document node config
  `templateFormat`/`title` → `outputFormat`/`outputScope`/`filenamePattern`; manual templates are
  **APPROVED on save** (`012`) so `approve()` is only for AI drafts; a delivery that cannot reach
  its credential store now **fails the run** instead of completing as simulated.
- **Merge bug fixed in the module:** `steps.py` caught only `document_engine.DocumentError` while the
  legacy builder raises `documents.DocumentError`, so those failures surfaced as `STEP_FAILED`
  instead of `DOCUMENT_GENERATION_FAILED` / `UNSUPPORTED_DOCUMENT_FORMAT`. Both classes are now
  caught. No file in `backend/src/audit/` or `docs/audit/` was modified.
- **Reused shared services:** one `Database` pool, one `AuditService`, the shared `VaultService`,
  the shared Ollama `LlmClient`, and `AsyncPostgresSaver` on its own connection (it needs
  `autocommit`/`dict_row`).
### 4a. Specification conformance (`SAMANTHA PROMPT.txt`, Phase 2)

| Rule | Evidence in the merged code | Status |
|---|---|---|
| `backend/src/audit/` and `docs/audit/` are read-only | `git status --short -- backend/src/audit docs/audit` is empty | ✅ |
| `AuditLogger`/`NullAuditLogger` only from `src.audit.port` | every import in `ai_intent/` and `workflow/` is `from ..audit.port import …` | ✅ |
| `audit: AuditLogger \| None = None`, default `NullAuditLogger()` | `request_flow.py:157`, `context.py:45`, `document_service.py:72`, `instance_service.py:99`, `template_service.py:97` | ✅ |
| `AI_TEMPLATE_SELECTED` = `template_id`, `template_version`, `source_template_hash`, `confidence` (string) | `template_service.py:413-418`; `DecimalString` is `StrictStr` matching `^\d+(\.\d+)?$` | ✅ |
| `AI_TEMPLATE_NO_MATCH` = `candidates_checked` (int), `reason_code` (str) | `template_service.py:378-383` | ✅ |
| `AI_TEMPLATE_DRAFTED` = `template_id`, `template_version`, `template_hash`, `prompt_hash` | `template_service.py:276-284` | ✅ |
| `AI_CONTENT_GENERATED` = free-form safe details | no typed model in `REQUIRED_DETAILS`; `output_hash`/`output_chars`/`step_id`/`model` at `instance_service.py:694-699` and `:858` | ✅ |
| `actor=<model_name>`, `role="AI"`, `source="SYSTEM"`, `target="<type>:<id>"`, `execution_id` | every AI `_log` / `log_event` call | ✅ |
| No prompts, bodies, emails, tokens or floats in `details` | `sha256_hex` for prompts/outputs; `confidence` is a string; the tests assert the raw text is absent | ✅ |
| One async DB pool, no sync `psycopg` | `src/storage/database.py` only; `async with db.transaction()` | ✅ |
| One shared Ollama client, no hardcoded address | `src/ai_intent/llm.py` reads `OLLAMA_*` from the environment | ✅ |
| Match only `is_active = True` | `template_service.py:352-353` (`_candidates` = active + `APPROVED`) | ✅ |
| No `approval` step type in a template | `rules.py` (`FORBIDDEN_STEP_TYPES`) and the `drafter.py:34-35` prompt | ✅ |
| AI-drafted templates stay `PENDING` and run once | `initial_review` + `template_executable(..., run_once=True)` | ✅ |
| Async contract tests with mocked Ollama and real audit validation | `tests/ai_intent/`, delivery/outbox suites and the current 1158-test run | ✅ |

- **Tests adapted to the merged contracts** (no assertion weakened or deleted): fixtures
  `create → approve` (P3.1.3: every new template starts PENDING + inactive); rejection/versioning cases
  keep using both origins; the AI document tests patch `generate_legacy_document`; the
  document node default is now `outputFormat: DOCX`; the failed-delivery case now expects
  `FAILED` + `INTEGRATION_NOT_CONNECTED` and no `JOB_DELIVERED` row.

### 4b. Upstream develop synchronisation (merge `06137a1`)

After the merge in §4, the source repository's `develop` advanced to **`16bfd4f`** ("Merge pull
request #40 from MirulHakim/feature/audit-summary-wording"), five commits past the shared base
`2970333`. Its history was fetched from the local copy into `refs/tmp/develop-src` (no remote
configuration changed, no GitHub fetch) and merged into `feature/ai-intent` as **`06137a1`**
(parents `38ad72e` + `16bfd4f`). The merge had no conflicts.

It changed **four files** (94 insertions, 17 deletions; no files added, deleted or renamed):

| File | Upstream change |
|---|---|
| `backend/src/audit/queries.py` | summary wording when the operator picked a template with no AI suggestion |
| `backend/tests/audit/test_provenance.py` | the matching test for that wording |
| `dashboard/src/api/client.ts` | `exportAudit()` calls `POST /api/v1/audit/export` and keeps the 401 refresh |
| `dashboard/src/features/audit/components/AuditTrailList.tsx` | the export button now uses that audited endpoint, behind `audit:export` |

These four files were written **upstream on `develop`**, not by the Workflow Module. The Workflow
Module neither designed nor implemented them: it only received them through the merge. The §4a
conformance review was made **before** this sync, so its "`backend/src/audit/` is read-only" row no
longer describes the current tree.

**Flagged for the audit owner before the final PR is merged:** `backend/src/audit/queries.py` and
`backend/tests/audit/test_provenance.py` (alongside `dashboard/src/api/client.ts` and
`AuditTrailList.tsx`) changed inside the audit module. They are accepted only as an explicit
exception because they originate from `develop`; the audit owner must review them.

Verification after the merge at that time (historical): backend `pytest tests -q` →
**971 passed / 0 failed / 0 skipped** (`tests/audit` alone: 566 passed); dashboard
`npx tsc -b` and `npm run build` → exit 0. Current count: **1158 passed** (see §0).

## 5. Testing and Verification

Commands (from `backend/`, PostgreSQL 16 on `127.0.0.1:5433`):

```
export CASE_TEST_ADMIN_URL='postgresql://postgres:postgres@127.0.0.1:5433/postgres'
.venv/Scripts/python.exe -m pytest tests -q
→ 1158 passed, 0 failed, 0 skipped, 3 warnings in 59.46s  (exit 0)
```

The 970/971 results quoted later in this document are historical snapshots from earlier
tasks, not the current suite.

- The one warning is develop's: `import fitz` is deprecated in PyMuPDF 2.2 (use `import pymupdf`).
- `python -m compileall -q src server.py` → OK.
- Dashboard: `npm run build` (`tsc -b && vite build`) → built in 498ms, 83 modules, exit 0;
  one chunk-size warning (588.62 kB, pre-existing).
- Migrations: `001`–`014`, no duplicate numbers; applied by `src/storage/migrate.py` in order.
- **No Python linter/type checker is configured** (`backend/` has `pytest.ini` only), so no lint
  run was claimed.
- The full suite was 881 passed before the merge, 970 after that reconciliation, and is
  **1158 passed** at the current state (see §0).
- Spec conformance was checked by reading `SAMANTHA PROMPT.txt` and grepping the merged code for
  each Phase 2 rule (§4a); it needed no live service.
- Environment limitations: WeasyPrint imports only with the native GTK/Pango libraries (absent here, so
  PDF templates use the ReportLab fallback); Tesseract is not installed, so OCR is covered by code
  but not exercised end to end; delivery tests use a stub/unreachable vault, so no live send was made.

### 5a. End-to-end integrated verification (TASK 3, after merge `12005be`)

The environment was checked without printing any secret:

| Check | Result |
|---|---|
| Python / venv | `backend/.venv` Python 3.13.4; `pip check` → "No broken requirements found." |
| Dependencies | fastapi 0.165, uvicorn, psycopg 3.3.9, langgraph 1.2.24, docxtpl, weasyprint 70.0, pymupdf 2.2, pypdf 7.2.0, reportlab, python-docx, openpyxl, pytesseract, pytest 9.2.0 |
| PostgreSQL | 16.16 on `127.0.0.1:5433`; roles `case_app`, `case_owner`; databases `case_dev`, `case_test`, `case_test_workflow` |
| Migrations | 13 files (`001`–`013`) at the time; 14 (`001`–`014`) now; `apply_migrations` is the only applier |
| Ollama | configured model `qwen3.5:9b` (plus `llama3:latest`); `health()` → `reachable: True` at inspection. The E2E run uses a **stub** client, so no live model call was made. |
| Dashboard | `node_modules` present, Node 26.13.1, npm 11.2.0; `npm run build` → 588.62 kB chunk, exit 0 |
| Env vars | `.env` defines `DATABASE_URL`, `CASE_MIGRATION_URL`, `CASE_WORKSPACE_ID`, Ollama settings, max steps, roles, notification channels, `AUTH_JWT_SECRET`, `VAULT_MASTER_KEY`, Google/SMTP settings, `AUTH_PUBLIC_URL`, `DASHBOARD_URL`, `CORS_ORIGINS`, `CASE_OCR_ENABLED` (names only; values not printed) |
| API base URL / CORS | dashboard is same-origin and the Vite dev/preview proxy forwards `/api`; `cors_origins` = `localhost:5174`, `127.0.0.1:5174`, `localhost:4174`, `127.0.0.1:4174`; `dashboard_url`/`public_url` = `http://localhost:5174` |

Scenario run — **trace evidence only**: this harness was a scratch script, deleted afterwards and
never committed, so **these results cannot currently be reproduced from the committed test suite**
(it does not contain this harness). Recorded evidence: real `Database`, real
`AsyncPostgresSaver`, real `AuditService` on a fresh `case_e2e_workflow` database created from
`case_owner`, 13 migrations applied, checkpoint tables created and granted, operators seeded; the
Ollama client was a stub (`generate_json` returns a chosen template / draft / clarification, a raising
vault for the delivery-failure case). The same database was dropped after the run.

| Scenario | Test result | Evidence | Remaining issue |
|---|---|---|---|
| A — existing approved template | PASS | classification selected the active approved template; `STARTED` → Gate 1 → Gate 2 → `COMPLETED`/`DELIVERED`; 12 audit events incl. `AI_TEMPLATE_SELECTED`, `TEMPLATE_INSTANTIATED`, `GATE1_*`, `EXECUTION_STARTED`, `AI_CONTENT_GENERATED`, `DOCUMENT_GENERATED`, `GATE2_*`, `JOB_DELIVERED`, `EXECUTION_CLOSED`, `PROVENANCE_RECORDED`; terminal Gmail step held until Gate 2; delivery `delivered=false`, `mode=simulated` | no live Gmail send (no credentials) |
| B — no matching template | PASS | stub returned an unknown template id → token fallback `NO_MATCH` (`NO_CONFIDENT_MATCH`); no instance row for the template; `AI_TEMPLATE_NO_MATCH` (with `reason_code`, `candidates_checked`) then `REQUEST_UNSUPPORTED` + one `EXECUTION_CLOSED` + `PROVENANCE_RECORDED`; no template selected or instantiated | matching in ingress still absent (see §6) |
| C — AI-generated template | PASS | short prompt and a model clarification question both returned `needsClarification`; a draft was created PENDING/inactive/version 1; every step type in `NODE_BY_TYPE`; no approval gate in the draft; general start 409; `run_once` start allowed and paused at Gate 1; approval by an admin activated it | modal-only model answer; live Ollama not used |
| D — document processing | PASS | JSON template uploaded, generated and downloaded (`application/json`); intake PDF accepted, `ATTACHMENT_EXTRACTED` recorded `extracted_chars=193`, then Gate 2; unsupported `.exe` upload refused 422; unsupported template upload refused `DOCUMENT_TYPE_NOT_ALLOWED` | WeasyPrint native libs absent → PDF via ReportLab fallback; no OCR/Tesseract |
| E — failure and recovery | PASS | `document` step with legacy `templateFormat=TXT` failed `UNSUPPORTED_DOCUMENT_FORMAT` with exactly one `EXECUTION_FAILED`; cancel from a paused run → `CANCELLED`, no `JOB_DELIVERED`; a **new pool + new saver** (restart) resumed the paused run, completed it, and the AI call count did not change; cancel vs approval race closed once | failure injection used the legacy document path, not a real crash |
| F — notifications | PASS | `notification` step ran simulated (`delivered=false`, `mode=simulated`), no `JOB_DELIVERED`; Gmail delivery with an unreachable vault failed `INTEGRATION_NOT_CONNECTED` with no `JOB_DELIVERED` | external Gmail/Telegram delivery never exercised |
| G — security | PASS | auditor cannot approve templates or start workflows, admin can approve, operator can read, `audit:export` stays auditor-only; invalid create/respond payloads and blank names refused; another operator cannot list/read a personal template (404); non-admin cannot share a workspace template (403); no case body, email or prompt text in audit details | route-level 401/403 was asserted at the permission function level, not over HTTP |

**Passed 7 / failed 0** for the scenarios; the repository suite was then re-run unchanged:
**970 passed, 0 failed, 0 skipped** in 40.72 s (one pre-existing `fitz` warning).
Dashboard build unchanged: 83 modules, 588.62 kB chunk warning, exit 0.

Honest limits: no live Ollama, Gmail, Telegram, OCR or browser click-through was performed.
**TASK 3 did not open any UI screen** — only the dashboard build was run. **TASK 4 (§3a) is the
separate task that rendered the login screen**; the two are separate tasks, not contradictory
findings. The `notification` step, and therefore its delivery report, remains simulated by design.

### 5b. Historical re-run before push (TASK 5, superseded by §0)

Re-ran after the merge, unchanged code at that time: backend `pytest tests -q` → **970 passed, 0 failed,
0 skipped, 1 warning in 40.44 s**; dashboard `npx tsc -b` → exit 0 and `npm run build` →
exit 0 (588.62 kB chunk warning). No test was added, removed, skipped or weakened since the
earlier 970 run, so the count matches the previously reported result exactly. `git diff --check`
reports no whitespace errors and `git diff --cached` is empty. Nothing is staged.

## 6. Remaining Issues

1. **Resolved — inbound classification is wired.** `backend/server.py` passes
   `start_request` into `build_ingress_runtime`; the dispatcher uses it when a channel has no
   trigger template, so `AI_TEMPLATE_SELECTED`/`AI_TEMPLATE_NO_MATCH` are reachable for
   free-form inbound requests. Trigger-first routing is preserved. See §0 and §2a.
2. ~~**`src/secure_api/` is a registered placeholder (P0).**~~ **Done (December 2026):** the
   router and the package were removed. Original finding: `resources_router` was mounted at
   `/api/v1/resources` (not `/api/resources`) with a stub DB layer (`no-op connect`, its own
   `init_database` never called) and only fixture tests. *Fix:* remove `resources_router` from
   `backend/server.py` and the package, or port it to the shared `Database` with tests. See
   `CLEANUP_INVENTORY.md`; no change without the owner's approval.
3. **Dependency trees are tracked on `develop` (P0 for publishing).** `git ls-files` lists
   **4,537** files under `venv/` (3,767) and `.venv/` (770) of 4,851 tracked files. The merge
   did not add them, but they are in the branch history. *Fix:* `git rm -r --cached venv .venv`
   (after owner approval), add them to `.gitignore`, and commit the removal separately.
4. **Root generated artifacts and logs (P1).** `output/` (5 generated HTML documents),
   `samples/` (1 demo PDF) and `screenshots/` (3 captures) were **tracked** in this branch by
   the `f4bd2632` add-all; they are being removed as part of this cleanup, and `/output/`,
   `/samples/` and `/screenshots/` are added to `.gitignore` so a later `git add -A` cannot
   re-add them. `_legacy/` and `template-module/` are retired (untracked, removed from disk),
   and `api-dev.log`, `preview.log` are covered by `*.log`. The four root guides
   (`CODE-GUIDE.pdf`, `COMMIT-PLAN.md`, `DEMO-SCRIPT.md`, `RUNNING-THE-SOFTWARE.pdf`) are
   tracked but already deleted on disk; that deletion stays unstaged until it is committed.
5. **The merge is committed but not pushed** (needs explicit approval to push).
6. ~~**Three audit actions are not in the Audit catalogue (P1).**~~ **Done (December 2026).**
   `WORKFLOW_TRIGGER_SCOPE_SKIPPED`, `WORKFLOW_TRIGGER_NO_MATCH` and `ATTACHMENT_UPLOADED` are
   catalogued, persisted and hash-chained; the `log_pending_mapping` fallback was removed from
   the attachment route. See [`AUDIT_HANDOFF.md`](AUDIT_HANDOFF.md) (resolved).
7. **The dashboard cannot sign in without the external gateway (P1).** It sends `x-operator-id`,
   which `backend/src/security/deps.py` ignores (live 401); Google returns
   `GOOGLE_NOT_CONFIGURED` (503) and the dev-identity form is hidden. No authenticated screen
   was verified in TASK 4. *Fix:* ship/implement the gateway identity path, or restore a real
   legacy identity endpoint.
8. **Dashboard gaps (P1/P2).** Rejection, pending-template review, version history and
   provenance were added in Tasks 4–5. Still open: no dashboard panel for the delivery
   ledger (`GET /api/instances/{id}/deliveries`), and the unreferenced duplicate closure
   (`dashboard/src/api/nodes.ts`, `lib/nodeCatalog.ts`, `StepNode.tsx`,
   `NodeSettingsFields.tsx`, `AIGeneratorChatModal.tsx`); `/api/nodes` and its health route
   remain unused by the UI. See `CLEANUP_INVENTORY.md`.
9. **Duplicate `DocumentError` classes (P1).** `backend/src/workflow/document_engine.py` and
   `backend/src/workflow/documents.py`. *Fix:* unify on one class, keep failure codes stable.
10. **Environment-only paths are unverified (P1).** WeasyPrint native libraries are absent
    (ReportLab fallback), live Gmail/Telegram sends have never run, and on Windows the API only
    starts through `backend/run.py` (Selector loop). Tesseract 5.4.0 is installed with the
    `eng`, `msa` and `osd` language packs, so OCR runs locally for English and Malay. In a
    PDF, only pages with no text layer go to OCR; pages with text keep their text. See §0.1
    and §13.
11. **Provenance is an in-process mirror (P2).** It reports `UNKNOWN` after a restart; Audit
    remains the durable source. *Fix:* read the seal status back from Audit.
12. **`UNIFICATION_PLAN.md` D1 is stale** for develop's `012` manual auto-approval decision
    (P2); `SAMANTHA PROMPT.txt` is **tracked** in this branch (spec checked in §4a).

## 7. Next Development Steps

- **P0** Get explicit approval to remove `venv/` and `.venv/` from tracking, then commit the removal
  with a `.gitignore` change in its own commit.
- ~~**P0** Wire ingress classification to `start_request`~~ — done; trigger-first routing is
  preserved and free-form channels are classified.
- ~~**P1** Remove the `/api/v1/resources` placeholder or port `src/secure_api/` to the shared
  `Database`~~ — done; removed (AUDIT_GAPS gap 2).
- **P1** Decide and implement the dashboard sign-in path (gateway or a real legacy endpoint);
  then add the delivery-ledger panel.
- **P1** Resolve the dead dashboard catalogue closure; use `GET /api/nodes` as the editor's
  source or remove the duplicates after approval.
- **P1** Unify `DocumentError` (still two classes).
- **P1** Install GTK/Pango and Tesseract, or keep the fallbacks documented; prove one real Gmail and
  one real Telegram send behind an opt-in marker.
- **P2** Record the `012` decision in `UNIFICATION_PLAN.md`; read provenance from Audit.
  (`SAMANTHA PROMPT.txt` is already tracked and kept as the task boundary.)
- **P2** P3.4-C (trigger-first ingress selection enforcement) is **done**: implemented and
  independently verified (PASS WITH FINDINGS) on 2026-12-12; see §0.4.
- **P3** Split the dashboard bundle (588 kB chunk warning).

## 8. Overall Completion Assessment

The Workflow Module **is integrated with the latest `origin/develop` (`6fe62e52`) through the
staged merge on `feature/ai-intent-2`** (resolved, not yet committed; parents `1ea4f60` +
`6fe62e52` preserved, no force-push or history rewrite). The backend suite is **1158/1158** and
the dashboard typechecks and builds, and every Phase 2 rule of the
specification is met (§4a). The AI lifecycle, gates, execution/recovery, documents, durable
delivery ledger, simulated fallback and audit paths are implemented and tested; live provider
sends remain unverified.

It is **not ready to publish as finished**: publishing the branch would still expose the tracked
dependency trees, inbound classification is never reached from ingress, `secure_api` is a live
placeholder, the dashboard needs the external gateway to sign in, and live delivery, OCR and
WeasyPrint remain unexercised. See §6 for the ordered blockers.

## 9. Definition of Done

- [x] The merge with `origin/develop` (`6fe62e52`) is resolved and staged on `feature/ai-intent-2` (not committed yet; no force-push, no history rewrite; both parents preserved).
- [x] `git status`/`git diff --check` are clean apart from intentionally uncommitted local files; the develop merge is staged (7 files, uncommitted).
- [x] The full backend suite passes (**1158 passed / 0 failed / 0 skipped**) on the isolated test database at the current state (§0).
- [ ] The dashboard builds (yes) **and** the workflow/runs/documents screens are checked against the API (only the login screen was exercised; authenticated flows were not).
- [x] No Workflow Module change modifies `backend/src/audit/` or `docs/audit/`. After the upstream develop sync (§4b, merge `06137a1`), `backend/src/audit/queries.py` and `backend/tests/audit/test_provenance.py` **do** differ from the base commit, but only because upstream `develop` `16bfd4f` changed them; both are flagged for audit-owner review and are not presented as module work.
- [ ] One real Gmail and one real Telegram delivery are verified, and delivery is never claimed without evidence.
- [ ] OCR intake is verified with Tesseract, or the limitation is accepted in writing.
- [x] The specification file has been read and the module checked against its Phase 2 rules (§4a).
- [x] `SAMANTHA PROMPT.txt` is tracked in the branch (committed by `f4bd2632`, absent from `develop`) and kept as the specification.
- [ ] No dependency trees are tracked (`venv/`, `.venv/` ≈ 4,537 files), and the legacy/log trees are ignored.
- [x] This document matches the tested code and the current state; §0 is the authoritative current-status section.

---

## 12. C4.4 — independent evaluation, calibration and live validation (2026-12-13)

**Status:** implemented and measured. Nothing staged or committed.

C4.4 adds evidence; it does not change the matcher. `MATCH_THRESHOLD` stays 0.15,
`MODEL_CONFIDENCE_THRESHOLD` stays 0.20, the purpose weight stays 4, the guard stays 0.10,
the ambiguity margin stays 0.03, and the two-token minimum stays 2.

### Files

| File | Purpose |
|---|---|
| `backend/tests/ai_intent/c44_dataset.py` | 186 cases: dev, validation, holdout (62 each) |
| `backend/tests/ai_intent/c44_evaluation.py` | metrics, confusion matrix, calibration, threshold sweep |
| `backend/tests/ai_intent/c44_live_evaluation.py` | opt-in live Ollama runner |
| `backend/tests/ai_intent/test_c44_evaluation.py` | 14 dataset and harness invariants |
| `backend/tests/ai_intent/test_c44_safety.py` | 16 failure-mode and safety tests |
| `docs/workflow/C4_4_*.md` | baseline, evaluation, calibration, live run, readiness |

### Results (author-labelled frozen dataset)

| Path | Split | Accuracy | Precision | Recall | F1 | FP rate |
|---|---|---:|---:|---:|---:|---:|
| Deterministic (production scorer) | holdout | 0.645 | 0.852 | 0.548 | 0.667 | 0.050 |
| Live `qwen3.5:9b` | holdout | 0.823 | 0.946 | 0.833 | 0.886 | 0.100 |
| Live `qwen3.5:9b` | validation | 0.806 | 1.000 | 0.810 | 0.895 | 0.000 |

C4.3's second-set F1 of 0.909 did not generalise: fresh deterministic wording gives 0.667.
The live model does better, but its confidence is a constant `0.95`, so it cannot be
calibrated and the 0.20 floor never binds.

### Verification

- C4-focused tests: **122 passed**.
- Non-integration backend suite: **1548 passed, 266 deselected**.
- Integration subset (request matching, rejection, route contracts): **31 passed** on real PostgreSQL.
- Live Ollama: **124 calls**, 0 model errors, mean 2.3 s, p95 3.06 s.
- `git diff --check` clean; no change to `backend/src/audit/`, `docs/audit/`, migrations,
dependencies or the dashboard.

### Not done (see the C4.4 documents)

1. Labels are author-written; the owner review is still needed.
2. A plain NO_MATCH creates no run, so the Incoming Requests list still shows only
   `NO_MATCH`. The reason is in the API response and the audit event, not the list item.
   Showing it there needs an ingress record change (migration), so it is deferred.
3. No live concurrency, no production traffic, no post-fix calibration.

### Develop sync and follow-up fixes (2026-12-13)

- **Sync:** fetched `origin/develop` and fast-forwarded from `75c6ccd8` to
  **`cfc76d0a`** (12 commits, PRs #78–#84: builder Condition, intake under AI,
  no review-first rule, no Notification/AI-agent palette nodes, centred empty state).
  No conflict; local work was preserved.
- **Verified defect 1 — model ambiguity:** `match_template` had no post-model tie check,
  so it could pick one of two identical templates. Fixed in `matcher.py`: a chosen
  template whose name, purpose and steps are identical to another candidate now returns
  `NO_MATCH` with `AMBIGUOUS_MATCH`. Near-ties between different workflows are still
  left to the model. Contract unchanged.
- **Verified defect 2 — reason visibility:** `ai_decision` dropped the matcher's reason.
  `request_flow.ai_decision_of` now stores `reasonCode`, `AiDecision` types it, and the
  Gate 1 draft card shows plain words for it. Matched runs store `null`.
- **Tests added:** 2 ambiguity-guard tests, 4 `ai_decision_of` tests, 1 dashboard card
  test. Existing exact-dict tests updated for the new key.
- **Post-fix evidence:** non-integration **1554 passed**, workflow integration
  **282 passed**, AI-intent + document-generator **398 passed**, dashboard build exit 0,
  dashboard runs+workflows **19 files passed**. Live validation rerun after the narrowed
  guard: 62/62 model answers, accuracy 0.806, F1 0.895 — identical to the pre-fix run.
  The C4.4 holdout was **not** rerun and no post-fix generalisation is claimed.
- **Doc drift:** §0 still reports the historical 1158-test run; the current measured
  count is 1554 non-integration.

---

## 12. C4.4 Phase 2 — evaluation gaps, matching safety and observability (2026-12-14)

Base `b199d5a7`; upstream `origin/develop` `fc8d1691`. Nothing staged or committed.

- **Ambiguity:** a wider 0.9 content-similarity guard was investigated and removed.
  It changed zero dev/validation cases and refused a valid pair that differs only by
  a selection condition (`test_selection_engine.py` caught it). The identical-content
  guard stays, with new Malay/mixed tests. Near-ties between different rows remain an
  open limitation; Gate 1 is the control.
- **Observability:** `GET /api/ingress/requests` now returns `reasonCode`, read from
  the existing `AI_TEMPLATE_NO_MATCH` audit event (no migration). The Incoming
  Requests list explains known codes, hides unknown codes and falls back safely;
  historical claims return null.
- **Tests:** new `test_c44_near_duplicates.py`, expanded safety/observability and
  ingress integration tests, dashboard list and run-card tests. Non-integration
  **1567 passed, 266 deselected**; integration **266 passed**; ai_intent +
  document_generators **411 passed**; untrusted prompts **7 passed**; dashboard
  runs/workflows **179 passed, 19 files**; dashboard build exit 0.
- **Dataset:** `c44-1.0` labels reviewed; no change, three disputed NO_MATCH labels
  recorded. New 35-case `c44-holdout-2.0` frozen and run once: live accuracy 0.771,
  precision 1.000, recall 0.815, F1 0.898, FP 0.000; 35/35 answers, no errors. Small,
  author-written, not owner-reviewed; not a generalisation claim.
- **Confidence:** still constant 0.95 (35/35). Logprobs exist but the chosen id is
  0.96–0.999 probable, so no calibration is possible. No threshold changed.
- **Concurrency:** 6 concurrent live calls: 0 errors, 0 cross-request answers,
  16.27 s wall, mean 9.76 s. Local sample only, not production evidence.
- Full report: `C4_4_PHASE2_REPORT.md`.

---

## 13. Previous verification and open gaps (2026-12-15) — superseded by §14

This section records the state before the P1 roadmap-gap closure in §14. On
`feature/ai-intent-2` the OCR, draft timeout and fallback visibility work was committed;
the C5 confidence work was in the working tree.

### Test counts (measured 2026-12-15)

| Check | Result |
|---|---|
| Backend full suite (`pytest tests -q`, real isolated PostgreSQL) | **2039 passed**, 0 failed, 0 skipped, 4 warnings |
| Dashboard tests (`npx vitest run`) | **265 passed**, 32 files |
| Dashboard typecheck (`npx tsc -b`) | exit 0 |
| `git diff --check` | clean |
| C5 live matching run (`qwen3.5:9b`, 104 labelled cases) | 91 / 104 correct (87.5%), 0 model errors, 0 keyword fallbacks |
| Local OCR tools | Tesseract 5.4.0 with `eng`, `msa`, `osd`; scanned PDF OCR tests pass |

### Recent commits

- `23e32447` scanned PDF OCR: `file_reader.py` (real Tesseract engine), with
  `CASE_OCR_PDF_DPI` and `CASE_OCR_PDF_MAX_PAGES`.
- `6925ed34` draft latency: per-call timeout (`OLLAMA_DRAFT_TIMEOUT_MS`, default 120 s) and
  dashboard draft budget 300 s.
- `a631a598` keyword fallback visibility: `fallbackReason` in the match result, payload and
  run card.

### Uncommitted: C5 evidence-based matching confidence

- C5 evidence-based matching confidence: `confidenceBasis = MATCHING_EVIDENCE` for an
  accepted LLM match; model estimate kept in `modelConfidence`; `scoreMargin` added; dashboard
  shows evidence score, model estimate, template fit and lead.
- C5 labelled set, harness and live runner: `confidence_dataset.py` (c5-1.0, 104 cases),
  `confidence_evaluation.py`, `confidence_live_evaluation.py`, two new test files.
- Report: `docs/workflow/C5_EVIDENCE_CONFIDENCE.md`.

### Open gaps

1. **C5 is uncommitted.** The OCR, draft timeout and fallback visibility commits are local
   and not pushed. The C5 work is in the working tree only. The untracked JPEG in
   `backend/src/document_generators/attachments/` was left alone.
2. **C5 confidence is not calibrated.** On the 74 accepted live matches the evidence score
   varies (38 values, 0.11–0.78) but is strongly underconfident: ECE 0.6228, Brier 0.4124,
   accuracy 1.0 in every non-empty bin. No threshold changed (0.15 / 0.20 / 2 tokens / 0.03).
3. **Labels are author-written.** The C4.4 and C5 sets need owner review. C5 is frozen,
   single-author and one model at one temperature.
4. **Recall loss on the C5 set.** 10 MATCH cases were rejected live (4 `NO_CONFIDENT_MATCH`,
   6 `NO_TOKEN_GROUNDING`); no request was sent to a wrong template.
5. **Ambiguous reason label.** 3 of 4 AMBIGUOUS cases were rejected safely, but with
   `NO_CONFIDENT_MATCH` or `NO_TOKEN_GROUNDING`, not `AMBIGUOUS_MATCH`.
6. **Near-ties between different rows** remain an open limitation (C4.4 Phase 2); Gate 1 is
   the control. No wider similarity guard is in place.
7. **Dashboard sign-in** still needs the external gateway. The delivery ledger has API routes
   but no dashboard panel; the unreferenced duplicate node closure and unused `/api/nodes`
   remain (item 8 above).
8. **Code cleanup:** two `DocumentError` classes remain (item 9); provenance is still an
   in-process mirror (item 11).
9. **Live external actions never ran:** no real Gmail or Telegram send, no Google sign-in.
   WeasyPrint native libraries are absent, so PDF templates use the ReportLab fallback.
   OCR now runs locally with `eng` and `msa`.
10. **Publishing blockers remain:** 4,537 tracked files under `venv/` and `.venv/` (P0, needs
    owner approval), the branch is not pushed, and P2 low items from §0.1 are still open
    (tag-like text left literal, one-pixel aspect-ratio rounding in `_upscale`).
11. **`UNIFICATION_PLAN.md` D1** was revalidated on 2026-12-15 and is **not stale** (see §14): `initial_review` returns `PENDING` for MANUAL and AI_DRAFTED; migration `012` only approved historical rows. No D1 edit was needed.

---

## 14. P1 roadmap-gap closure and final readiness (2026-12-15) — authoritative

This section supersedes §0 and §13 for current status. Nothing was staged, committed or
pushed. `backend/src/audit/` and `docs/audit/` were not modified.

### Implemented in this pass

- **Telegram private-account linking** (migration
  `022_telegram_account_linking.sql`): single-use, 10-minute deep-link tokens stored as
  SHA-256 hashes; `TelegramLinkService`; `POST/DELETE /api/auth/telegram/link`;
  authenticated private `/start <token>` redemption in the ingress worker; username
  capture and change detection; duplicate/cross-operator/replay/expiry refusals;
  unlink/revocation on disconnect and bot label change. Redemption and username refresh
  require the matching bot label. Link revocation runs in the same transaction as the
  vault change. The whitelist remains the source of recipient authorisation; linking
  never grants permission.
- **Outbound and Gate 2 integrity:** a whitelisted linked `@username` displays as the
  username, resolves to the stored numeric Telegram id internally after fresh `getChat`
  validation, and binds the approved snapshot to that numeric id. A missing, changed or
  removed `getChat` username fails with `TELEGRAM_USERNAME_CHANGED`. Public usernames stay
  `@username`; unlinked private usernames fail with the connect-to-CASE-bot message;
  numeric chat ids keep existing support.
- **Dashboard:** Integrations shows linked/unlinked status, link and unlink actions, and
  the deep-link URL; a spent link is hidden once the account is linked. Run details labels
  a linked private recipient as "Linked Telegram account". Manual intake text now states
  one file per intake and scans use OCR; the editor intake help says the same.
- **Confidence:** revalidated evidence score (template fit, shared terms, margin),
  separate `modelConfidence`, near-duplicate guard and Gate 1 control. No threshold,
  dataset or formula change was made; C5 remains uncalibrated and author-labelled.
  A missing or malformed model confidence now uses the keyword baseline with
  `OLLAMA_INVALID_JSON`.
- **OCR, PDF and MIME gaps closed:** `CASE_OCR_PDF_MAX_PAGES` applies to every PDF
  before text extraction; any missing requested OCR language pack returns 503
  `OCR_LANGUAGE_UNAVAILABLE`; the declared MIME type is metadata only and never
  picks the reader.
- **Manual intake:** retains the intentional single-file contract (`INTAKE_MULTIPLE_FILES`
  for multiple files); inbound Gmail/Telegram multi-attachment staging is unchanged.
- **Docs:** `README.md` corrected for attachment metadata, scanned-PDF OCR and
  `CASE_OCR_LANG`/Tesseract, supported formats, Generate with AI and integration status,
  single-file manual intake, and test counts; roadmap created at `ROADMAP.md`.

### Committed local follow-up (2026-12-16): signed margin and Gate 1 near-tie warning

- `scoreMargin` is now signed: negative when the nearest competitor has more word
  overlap; `-0.00` is normalized to `0.00`. The evidence score still uses
  `max(0, margin)` for its lead part. No threshold changed.
- Accepted matches carry nearest competitor detail (`marginCompetitorId`,
  `marginCompetitorName`, `marginCompetitorScore`, `marginTiedOthers`) in the match
  payload and stored run `aiDecision`.
- Gate 1 warns when the margin is 0.03 or less and uses **Review suggested**. The
  wording distinguishes lower overlap (`Another workflow has more word overlap.`),
  a true tie (`Tie with another workflow.`) and a small lead (`Close match.`).
  Legacy records without `scoreMargin` show no warning; legacy zero margins without
  competitor scores use the neutral `Check another workflow.` wording; legacy
  clamped zero margins with both overlap scores show the lower-overlap warning and
  the real signed difference. Gate 1 approval remains mandatory.
- Audit payloads are unchanged: competitor detail and warning text stay on the run,
  not in `AI_TEMPLATE_SELECTED` or `AI_TEMPLATE_NO_MATCH`.
- Live check: a Gate 1 run for `Please summarise this email and send the report to
  Telegram.` stored `scoreMargin = -0.05` (chosen overlap 0.22, competitor 0.27) and
  showed the lower-overlap warning with `(0.27 vs 0.22)`, lead `-0.05`, and no
  "same word-overlap score" wording.
- Verification: backend full suite **2188 passed**, 4 warnings; dashboard
  **282 passed**, 33 files; dashboard build/typecheck exit 0; focused backend 87
  passed and `RunDetail.test.tsx` 55 passed. Committed locally as `42bd5f04`; not
  pushed.

### Live verification (controlled, 2026-12-15)

- **Ollama Generate with AI** through the running backend route and real `qwen3.5:9b`
  (`temperature 0.2`): valid English 200 in 24.803 s (4 steps, `PENDING`/inactive, no
  invented recipient/endpoint, start refused 409, saved 200); valid Malay 200 in 23.772 s
  (6 steps, `PENDING`/inactive, start refused, saved 200); vague/missing-essentials requests
  returned clarification 200 (2.456 s and 2.408 s); a mixed-language request returned 422
  after 45.422 s when repair still invented a document template id — no template was
  created. No failed generation created a template.
- **Gmail ingress:** a real self-sent message reached the running IMAP listener, created a
  `PAUSED` instance at Gate 1 in ~30.25 s (latest claim `COMPLETED`, detail 200, 2 steps),
  then was cancelled and the temporary template/whitelist entry removed.
- **Telegram ingress:** live listener status `ACTIVE`, successful polling every ~3 s,
  queue 0, no errors. No fresh human-sent inbound update was available; earlier live
  runs remain recorded in the database.
- **Not live-verified (external):** no human Telegram `/start <token>` or linked-private
  outbound; no authorised public channel/supergroup destination for `@username` outbound;
  no fresh Gmail outbound probe or generated-document delivery to a linked human account;
  no Google sign-in. Bot-to-bot delivery is not counted as human verification.

### Test results (measured 2026-12-15)

| Check | Result |
|---|---|
| Backend full suite (`pytest tests -q`, real isolated PostgreSQL) | **2186 passed**, 0 failed, 0 skipped, 4 warnings |
| New Telegram linking/ingress tests + security/integrations/workflow focused set | 287 passed |
| Confidence/C4.4/C5 focused tests | 56 passed |
| Dashboard tests (`npx vitest run`) | **276 passed**, 33 files |
| Dashboard typecheck (`npx tsc -b`) and build (`npm run build`) | exit 0 |
| C5 live matching run (`qwen3.5:9b`, 104 labelled cases, prior run) | 91/104 correct (87.5%), 0 model errors; precision 1.00, recall 0.88, ECE 0.6228, Brier 0.4124 |

### Remaining open work

1. **Externally blocked live checks:** Telegram human `/start`, linked-private outbound,
   generated-document delivery to a linked human account, public channel/supergroup
   `@username` outbound, fresh Gmail outbound, and Google sign-in.
2. **Confidence calibration:** not calibrated; 104-case C5 and C4.4 sets are author-written
   and frozen, no independent label review yet. Recommend a documented owner acceptance
   decision rather than threshold tuning on this sample.
3. **Telegram ingress human proof:** polling is live and health-checked, but a fresh
   human-initiated inbound message is still needed for end-to-end proof.
4. **Existing deferred items:** dashboard delivery-ledger panel, duplicate node closure,
   two `DocumentError` classes, provenance in-process mirror, tagged dependency trees in
   the branch, and P2 low OCR prompt/rounding items.

See [`ROADMAP.md`](ROADMAP.md) for the phase/task acceptance matrix.
