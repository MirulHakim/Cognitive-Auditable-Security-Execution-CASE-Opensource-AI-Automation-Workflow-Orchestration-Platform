# Workflow Module Progress

> **Specification.** `SAMANTHA PROMPT.txt` (5 639 characters) is now at the repository root and
> was read in full. The merged module was checked against its Phase 2 rules; the conformance table
> is in §4a, next to the repository's own documents (`docs/workflow/UNIFICATION_PLAN.md`,
> `docs/audit/AUDIT_MODULE_PLAN.md`, `docs/audit/README.md`,
> `backend/src/audit/port.py|catalogue.py|errors.py`). The file is **untracked**
> (`?? SAMANTHA PROMPT.txt`): staging it is your decision.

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
- **Delivery and notifications** — terminal Gmail/Telegram steps through the shared vault.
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
  WF --> DBOUT[outbound.py<br/>Gmail / Telegram delivery]
  DOC --> DASH
```

- **Backend:** the single FastAPI app `backend/server.py`; `audit_lifespan` is wrapped (never
  replaced) and builds the one `Database` and `AuditService`; the checkpointer
  (`AsyncPostgresSaver`) is built on its own connection to the same `DATABASE_URL`; the ingress
  listeners start inside the lifespan and are stopped in its `finally`.
- **Shared database:** `src/storage/database.py` pool only. Migrations `001`–`013` are applied in
  order by `src/storage/migrate.py`; the Workflow tables are `005`–`006` plus `011`–`013`.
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

## 3. Completed Implementation

| Area | Implemented | Tested | Fully verified |
|---|---|---|---|
| AI matching over approved+active templates, token-score fallback when the model is down or names a non-candidate | yes | yes | yes (stub model) |
| `NO_MATCH` with `candidates_checked` + `reason_code`, and the operator's accept / manual switch / request-new / reject | yes | yes | yes |
| AI drafting, clarifying question, `NODE_CATALOGUE` + business-rule validation, `PENDING` + inactive, one-run use under Gate 1 | yes | yes | yes |
| Template lifecycle: manual create (APPROVED on save per develop), AI draft `PENDING` → approve/reject, activate/deactivate, versioning (D6), hash-based immutability | yes | yes | yes |
| Gate 1 and Gate 2 as fixed engine interrupts, decisions claimed once under a row lock, `pendingApproval` with `gate` | yes | yes | yes |
| Sequential execution, `EXECUTION_STARTED`, checkpointing, restart recovery, no repeated completed steps | yes | yes | yes |
| Pause / resume / cancel / failure, one terminal `EXECUTION_CLOSED`, cancel-vs-failure race protection | yes | yes | yes |
| Document intake (PDF/TXT extraction, upload pause), template library generation (DOCX/XLSX/PDF/JSON), download route | yes | yes | yes |
| Attachments on terminal Gmail/Telegram steps (10 MB limit), recipient mode manual/AI | yes | yes | yes |
| Real outbound delivery through the shared vault, with `simulated` mode when the plan is simulated | yes | yes (simulated + unreachable vault) | **no live provider send** |
| Audit integration: exact action names, details as ids/counts/hashes only, actor/role/source, `<type>:<id>` targets | yes | yes | yes |
| Provenance sealing on close, idempotent retry, visible seal status, never changes the outcome | yes | yes | yes |
| Dashboard: workflows editor, runs/timeline, documents, whitelist, workspace settings, setup wizard, notifications, tours | yes | build only | **not clicked through** |

## 4. Integration Changes from develop

- **Merged commit:** `origin/develop` `2970333` into `feature/ai-intent` (`7d3e5dd`) with
  `git merge --no-ff`, 114 paths (47 added, 65 modified, 2 deleted). The merge is staged and
  **not committed**.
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
| Async contract tests with mocked Ollama and real audit validation | `tests/ai_intent/` + the 970-test run | ✅ |

- **Tests adapted to the merged contracts** (no assertion weakened or deleted): fixtures
  `create → activate`; manual-create expectations now APPROVED+inactive; rejection/versioning cases
  use AI drafts, which stay PENDING; the AI document tests patch `generate_legacy_document`; the
  document node default is now `outputFormat: DOCX`; the failed-delivery case now expects
  `FAILED` + `INTEGRATION_NOT_CONNECTED` and no `JOB_DELIVERED` row.

## 5. Testing and Verification

Commands (from `backend/`, PostgreSQL 16 on `127.0.0.1:5433`):

```
export CASE_TEST_ADMIN_URL='postgresql://postgres:postgres@127.0.0.1:5433/postgres'
.venv/Scripts/python.exe -m pytest tests -q
→ 970 passed, 0 failed, 0 skipped, 1 warning in 40.53s  (exit 0)
```

- The one warning is develop's: `import fitz` is deprecated in PyMuPDF 2.2 (use `import pymupdf`).
- `python -m compileall -q src server.py` → OK.
- Dashboard: `npm run build` (`tsc -b && vite build`) → built in 498ms, 83 modules, exit 0;
  one chunk-size warning (588.62 kB, pre-existing).
- Migrations: `001`–`013`, no duplicate numbers; applied by `src/storage/migrate.py` in order.
- **No Python linter/type checker is configured** (`backend/` has `pytest.ini` only), so no lint
  run was claimed.
- The full suite was 881 passed / 0 failed before the merge and 970 / 0 after the reconciliation.
- Spec conformance was checked by reading `SAMANTHA PROMPT.txt` and grepping the merged code for
  each Phase 2 rule (§4a); it needed no live service.
- Environment limitations: WeasyPrint imports only with the native GTK/Pango libraries (absent here, so
  PDF templates use the ReportLab fallback); Tesseract is not installed, so OCR is covered by code
  but not exercised end to end; delivery tests use a stub/unreachable vault, so no live send was made.

## 6. Remaining Issues

1. **The merge is staged but not committed** (needs approval to commit).
2. **`SAMANTHA PROMPT.txt` is untracked** — the spec is checked (§4a), but the file is not in Git.
   *Fix:* decide whether to commit it.
3. **Duplicate `DocumentError` classes** (`document_engine` vs `documents`). *Fix:* unify on one class
   inside the Workflow Module (no audit file involved).
4. **WeasyPrint native libraries absent** — ReportLab fallback is used. *Fix:* install GTK3 and add its
   `bin` to `PATH`, or keep the documented fallback.
5. **OCR not verified** — Tesseract binary missing. *Fix:* install Tesseract and add an intake test.
6. **Live Gmail/Telegram sends unverified** — tests never use real credentials. *Fix:* a manual,
   opt-in integration run.
7. **Provenance status is an in-process mirror** — it reports `UNKNOWN` after a restart; Audit remains
   the durable source. *Fix:* read the status back from Audit.
8. **Manual templates skip the explicit approve step** (develop's `012` decision). This changes D1 in
   `UNIFICATION_PLAN.md`; record it in that decision table.

## 7. Next Development Steps

- **P0** Get the merge with `develop` committed (after review), keeping the backup branch.
- **P1** Unify `DocumentError` on one class and keep the failure codes stable.
- **P1** Install the GTK/Pango runtime or keep the ReportLab fallback documented in the runbook.
- **P1** Install Tesseract and add a real scanned-PDF intake test.
- **P1** Prove one real Gmail and one real Telegram send with a test credential, behind an opt-in marker.
- **P1** Update `UNIFICATION_PLAN.md` D1 for the manual auto-approval, and tell the dashboard owner
  about the `gate`/`outputFormat` contract changes.
- **P2** Read the provenance seal status from Audit after a restart.
- **P2** Add coverage for AI mode with attachments on both channels.
- **P3** Split the dashboard bundle (588 kB chunk warning); add error-state screens for documents.

## 8. Overall Completion Assessment

The Workflow Module **is integrated with the latest `develop` and its whole backend suite passes
(970/970)**. The AI classification, template lifecycle, gates, execution, documents, delivery
simulation/degradation, audit and provenance paths are implemented and tested; the dashboard builds.

It is **not finished**: the merge is uncommitted, live delivery and OCR have never been exercised,
and WeasyPrint runs only through its fallback. Every Phase 2 rule of the specification is met (§4a).
It should not be presented as a finished module.

## 9. Definition of Done

- [ ] The merge with `develop` is reviewed and committed on `feature/ai-intent` (no force-push, no history rewrite).
- [ ] `git status`/`git diff --check` are clean apart from intentionally uncommitted local files.
- [ ] The full backend suite passes (970+ tests) on a fresh test database.
- [ ] The dashboard builds and the workflow/runs/documents screens are checked against the API.
- [ ] `backend/src/audit/` and `docs/audit/` are unmodified.
- [ ] One real Gmail and one real Telegram delivery are verified, and delivery is never claimed without
  evidence.
- [ ] OCR intake is verified with Tesseract, or the limitation is accepted in writing.
- [x] The specification file has been read and the module checked against its Phase 2 rules (§4a).
- [ ] `SAMANTHA PROMPT.txt` is committed (or deliberately left untracked).
- [ ] This document matches the tested code.
