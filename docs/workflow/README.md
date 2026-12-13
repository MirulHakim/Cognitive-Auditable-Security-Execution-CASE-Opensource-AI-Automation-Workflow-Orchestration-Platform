# Workflow execution — implementation reference

This page describes what the workflow engine does **today**, as implemented in
`backend/src/workflow/` and `backend/src/ai_intent/`. The wider unification plan
is in [`UNIFICATION_PLAN.md`](UNIFICATION_PLAN.md); the audit rules it relies on
are in [`../audit/README.md`](../audit/README.md). Current status, test counts and the
verification matrix are in [`PROGRESS.md`](PROGRESS.md) §0; the audit request in
[`AUDIT_HANDOFF.md`](AUDIT_HANDOFF.md) is resolved.

**Ingress routing:** a channel with an active trigger template is routed trigger-first. If
no trigger template accepts that channel, `backend/server.py` injects the shared
`start_request` flow, which classifies the text and starts an active APPROVED template or
records `AI_TEMPLATE_NO_MATCH` and starts nothing. Content matching never bypasses a
scoped trigger.

## 1. Request matching (`ai_intent/request_flow.py`, `ai_intent/matcher.py`)

An inbound `StandardMessage` (Gmail, Telegram, web form) is turned into a request
text (subject + body) and classified:

1. **Candidates are rows in `workflow_templates`** that are `is_active = TRUE`
   and have an `APPROVED` `template_reviews` row. `TemplateService._candidates()`
   asks `TemplateRepo.list({"is_active": "true", "status": "APPROVED"})`;
   `match_template` refuses any other template again as defence in depth. A
   `PENDING`, `REJECTED` or deactivated template is never selected, even when
   the model names its id.
2. **The model chooses** one candidate with strict JSON
   (`{"templateId": ..., "confidence": ..., "intentLabel": ...}`). The request
   text is marked as untrusted data in the system prompt. Its answer is used only
   when its own `confidence` reaches `MODEL_CONFIDENCE_THRESHOLD` (0.20) **and**
   the chosen template's content shares real words with the request. A high
   confidence cannot bypass that content check.
3. **A deterministic weighted-F1 score is the safety net.** It answers when
   the model is unreachable, returns a non-dict, names an id outside the
   candidate list, or gives a confidence that cannot be parsed. Its score must be
   at least `MATCH_THRESHOLD` (0.15); a weak score is an explicit `NO_MATCH`,
   never the "least bad" template. The two constants gate different decisions:
   `MATCH_THRESHOLD` the lexical score, `MODEL_CONFIDENCE_THRESHOLD` the model's
   self-reported confidence. Neither value is a calibrated probability.
4. **`confidence` is always a decimal string** (`"0.87"`), because the audit
   catalogue rejects floats.
5. A decision is recorded under the request's `execution_id` as
   `AI_TEMPLATE_SELECTED` or `AI_TEMPLATE_NO_MATCH` (with `candidates_checked`
   and, when the model supplied one, `intent_label`). The request text itself is
   never written to audit. `POST /api/templates/match` is a dry run and records
   nothing, because it has no execution id.

After `NO_MATCH` the request has two outcomes:

* `start_request` returns `{"status": "NO_MATCH", ...}` and **no instance is
  created**, or
* an operator drafts a template and passes it as `draft_template_id`; it runs
  once, under Gate 1, for that request only (`runOnce`). It stays `PENDING` and
  inactive, so later requests cannot pick it.

`reject_request` closes a request that classification could not route: it logs
`REQUEST_UNSUPPORTED` then `EXECUTION_CLOSED` under the same execution id and
attempts one provenance seal.

## 2. Execution sequence (`workflow/engine.py`)

```text
START → Gate 1 → automatic steps (intake may pause) → Gate 2 → deliver → END
```

* **Gate 1 and Gate 2 are fixed engine nodes**, never template steps. A template
  that contains an `approval` step is rejected by the business rules
  (`gate-step-forbidden`).
* Gate 1 runs **no step** before a person approves it. Gate 2 runs **after**
  every automatic step and before delivery.
* Steps run **in template order**. Each step returns one `step_runs` event; the
  state's `events` list is append-only, so a later step reads what earlier
  steps produced (the `document` step is handed the last AI answer through
  `ai_output`). A `validation` step reads the run's `input`, which includes the
  key the intake step wrote.
* The first step must be a trigger or a `review` (`review-first`), terminal
  connectors (`gmail`, `telegram`) must be last (`terminal-last`), only one
  trigger is allowed and it must be first, and an intake step must declare
  `acceptedFileTypes`.
* **A failed step stops the run.** The remaining steps do not execute, the
  terminal connector never runs, and exactly one `EXECUTION_FAILED` row is
  logged followed by `EXECUTION_CLOSED`.
* **Checkpoints are PostgreSQL-only** (`AsyncPostgresSaver`), keyed by the
  instance id (`thread_id`). A restart resumes exactly where the run stopped:
  Gate 2 resumes at the delivery step and completed steps are not executed
  again. There is no `MemorySaver` fallback anywhere in the application.
* Rejection at Gate 1 ends the run as `REJECTED_GATE1` before any step; at
  Gate 2 as `REJECTED_GATE2` without delivery. Cancelling a run records
  `EXECUTION_CANCELLED` and it can never be decided afterwards.

Audit writes follow two patterns: the start row and its events share one
transaction (Pattern A), while gate decisions, intake and cancellation log first
and only then resume the graph (Pattern B), so a failed audit write stops the
run before it moves.

## 3. Document intake (`InstanceService.submit_intake`, `ai_intent/file_reader.py`)

* A template whose current step is `intake` pauses the run with a
  `{"kind": "intake"}` interrupt before Gate 2 (so the upload happens after
  Gate 1 was approved).
* `POST /api/instances/{id}/intake` accepts at most 15 MB. `read_upload`
  validates the extension/MIME type, refuses empty files, then prefers a PDF
  text layer (`pypdf`) and falls back to OCR (`pytesseract` + Tesseract) for
  images. Encrypted or unreadable PDFs, missing text layers and OCR problems
  raise a stable `FileReadError` code (`PDF_ENCRYPTED`, `OCR_UNAVAILABLE`, …).
* `submit_intake` forwards the reader's **status and code** rather than flattening
  everything to 422: invalid/unsupported/corrupt input is 4xx (`EMPTY_FILE`,
  `UNSUPPORTED_FILE_TYPE`, `FILE_TYPE_NOT_ALLOWED`, `PDF_ENCRYPTED`, `PDF_UNREADABLE`),
  oversized input is 413 (`FILE_TOO_LARGE`), and a missing capability is 503
  (`PDF_READER_UNAVAILABLE`, `OCR_UNAVAILABLE`, `OCR_DISABLED`, and `NO_READABLE_TEXT`
  for a scanned PDF with no text layer). The envelope carries the specific code, and
  `details.code` is kept for older clients.
* On success the run logs `ATTACHMENT_EXTRACTED` (file hash, byte and character
  counts) inside a row-locked transaction that also claims the paused status, so
  a second upload or a cancel cannot race it. When the step has an
  `instruction`, the shared Ollama client writes a summary; that summary is
  audited as `AI_CONTENT_GENERATED` with a hash and length only. If Ollama is
  down the intake still completes, without AI content.
* The engine then resumes and stores the reading under
  `input["intake.<step-id>"]`, so the following steps — including a
  `validation` step that requires that field — receive it. A refused upload
  leaves the run `PAUSED` at the intake step, records nothing, and a later
  supported upload still resumes it.
* The upload is **not claimed to be a real channel attachment**: the file comes
  from the HTTP request, not from Gmail or Telegram.

## 4. Document generation (`workflow/documents.py`)

* A `document` step drafts its body with `generate_body` (the shared
  `ai_intent/content.py`) from the case input, the step's instruction and the
  previous AI answer, then writes a real file with the shared builders in
  `document_generators/`:
  * `PDF` → `documents/pdf/` (reportlab),
  * `DOCX` → `documents/word/` (python-docx),
  * `XLSX` → `documents/xlsx/` (openpyxl),
  * `HTML` → `documents/html/` (built in `documents.py`).
* Filenames are derived from the instance and step ids and sanitised. The
  builder result is resolved again and must stay inside its own folder, and
  `resolve_document` refuses any recorded path outside those folders, so the
  download route (`GET /api/instances/{id}/documents/{step-id}`) cannot serve
  anything else.
* The `step_runs.result` records the file, name, MIME type, byte count and the
  SHA-256 of the bytes; the generated text itself never leaves the step as
  audit data (`bodyHash` / `bodyChars` only). Success logs
  `AI_CONTENT_GENERATED` (when AI text was used) then `DOCUMENT_GENERATED`.
* An unsupported format is refused with `UNSUPPORTED_DOCUMENT_FORMAT`, and a
  builder error becomes `DOCUMENT_GENERATION_FAILED`. Both fail the run, stop
  the following steps, log no `DOCUMENT_GENERATED`, and leave nothing
  downloadable. If Ollama is down, a readable body is produced without AI text
  and the file is still generated.

## 5. Simulated functionality, dependencies and limitations

Delivery is **live when configured, simulated otherwise**:

* Terminal `gmail`/`telegram` steps call the canonical
  `backend/src/integrations/` `DeliveryService` (provider code stays in `gmail.py` /
  `telegram.py`). With no integration credential the service returns
  `{"delivered": false, "mode": "simulated"}` and no delivery row is written.
* A live attempt is recorded in `workflow_deliveries` through
  `workflow/delivery_outbox.py`: stable `uuid5` id per `(instance, step)`, one atomic
  claim, bounded retries for failures that cannot have sent, and
  PENDING/ATTEMPTING/DELIVERED/FAILED/UNCERTAIN states. A timeout or crash after
  submission becomes `UNCERTAIN` and is **never resent automatically**; an operator
  resolves it through the delivery API without sending. This is at-most-once for the
  uncertain window because neither SMTP nor the Telegram Bot API supports a client
  idempotency key.
* `notification` steps never send a real message; `trigger_*` steps only record
  that they matched.
* `db_query` is read-only, over a fixed table/column allowlist.

External dependencies:

* Ollama at `OLLAMA_BASE_URL` (default `http://127.0.0.1:11434`) for AI text and
  matching; every AI path degrades when it is unreachable.
* PostgreSQL for checkpoints, instances and audit.
* `pypdf` for PDF text, and `pytesseract` + Tesseract for image OCR (optional;
  a scanned PDF without a text layer is refused with `NO_READABLE_TEXT`, 503).

Known limitations:

* Outbound Gmail/Telegram clients live in `backend/src/integrations/`, not in
  `standardization/adapters/` (those parse inbound messages). No live provider send is
  part of the automated suite; the provider calls are mocked and no production
  credentials are used.
* The intake summary is kept in the LangGraph state and the step event, but it is
  not mirrored into `workflow_instances.input`; the run row still shows the
  input it was started with.
* Reconciling a resumed run re-upserts every replayed event, so a completed
  step's `finished_at` is refreshed while `started_at` is preserved.
* Template validation is covered at both the service and route layers. HTTP contracts
  for intake, attachments, node health, matching, template versions and document-template
  deletion live in `backend/tests/workflow/integration/test_route_contracts.py`.
* AI-drafting tests stub the drafter model; a live Ollama draft is not part of
  the suite. Live OCR, Gmail, Telegram and Google sign-in are likewise unverified.

## 6. Verification status (post-develop-merge review, 2026-12-05)

| Level | Examples |
|---|---|
| **Mocked** | Ollama (`StubLlm`), Gmail/Telegram providers in delivery tests, attachment storage in route tests |
| **Simulated** | `notification` steps; delivery when no integration credential is configured (no ledger row) |
| **Locally verified** | backend **1158 passed** (Audit subset **566**), including 132 PostgreSQL-backed integration tests; dashboard `npm run build` exit 0, real PostgreSQL and real HTTP routes |
| **Externally verified** | **None** — no live Gmail, Telegram, Ollama generation, Tesseract OCR or Google sign-in was exercised |

## 7. Audit fallback

The three routing/attachment actions (`WORKFLOW_TRIGGER_SCOPE_SKIPPED`,
`WORKFLOW_TRIGGER_NO_MATCH`, `ATTACHMENT_UPLOADED`) are in the Audit catalogue and are
persisted and hash-chained like every other action. The attachment upload route calls
`AuditLogger.log_event` directly. `src/security/whitelist.py::log_pending_mapping` remains
only as a general fallback for a future, uncatalogued action; no Workflow action uses it
today. The original request is kept in [`AUDIT_HANDOFF.md`](AUDIT_HANDOFF.md) (resolved).
