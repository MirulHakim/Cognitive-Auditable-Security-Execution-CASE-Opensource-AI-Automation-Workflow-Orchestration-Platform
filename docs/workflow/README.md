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

**Removed workflow nodes:** `Validation Check` (`validation`) and `Human Review` (`review`)
are no longer supported workflow steps in the palette, schema, drafting or engine. System-level
input, schema, security, configuration and workflow-structure validation remain. Existing
templates and runs that contain either removed node stay in storage and are never offered to
the matcher or run: startup and edits return a clear `UNSUPPORTED_STEP` / `removed-node`
error, and a paused legacy step fails explicitly when resumed. Gate 1, Gate 2 and human
approval of AI-generated drafts remain mandatory. The product name for the `llm_agent` step
is **AI Thinker**. See [`PHASE6_NODE_REMOVAL.md`](PHASE6_NODE_REMOVAL.md) for the
compatibility behaviour and stored-data findings.

## 1. Request matching (`ai_intent/request_flow.py`, `ai_intent/matcher.py`)

An inbound `StandardMessage` (Gmail, Telegram, web form) is turned into a request
text (subject, body and bounded attachment metadata) and classified:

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
   confidence cannot bypass that content check. For an accepted model match the
   reported `confidence` is the C5 evidence score (template fit, shared request
   terms and lead over the next best candidate); the model's own estimate stays
   in `modelConfidence` and `confidenceBasis` says which score is shown. The
   evidence score is display/measurement only and gates no decision. For an
   accepted match, `scoreMargin` is a signed two-decimal string: a negative value
   means the next best candidate has more word overlap, and `0.00` means no positive
   lead is shown (the run view compares the two stored overlap scores to tell a tie
   from lower overlap; the evidence score still uses a non-negative lead). The payload
   and stored Gate 1 decision also carry the nearest competitor's ID, name, overlap
   score and extra tie count (`marginCompetitorId`, `marginCompetitorName`,
   `marginCompetitorScore`, `marginTiedOthers`). These are display data only.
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

### Gate 1 near-tie warning

On an accepted `MATCHING_EVIDENCE` match, Gate 1 shows a warning when
`scoreMargin <= 0.03`, including a negative margin, and changes the badge to
**Review suggested**. The warning is advisory: it never refuses a match or blocks
approval. Its wording depends on the stored scores:

* **Lower overlap:** `Another workflow has more word overlap.` — the competitor has
  a higher word-overlap score (for example `0.27 vs 0.22`).
* **True tie:** `Tie with another workflow.` — `scoreMargin = 0.00` and the displayed
  overlap scores are equal.
* **Small positive lead:** `Close match.` — with the lead value.
* **Legacy record without competitor scores:** `Check another workflow.` — a neutral
  "same or higher" sentence because a stored clamped `0.00` cannot distinguish a
  tie from lower overlap. A record with no `scoreMargin` shows no warning. A legacy
  record that has both overlap scores shows the lower-overlap warning and the real
  signed difference even if its stored margin is `0.00`.

The card shows the competitor name and ID, both overlap scores where available, and
any extra tied count. The competitor fields and warning live only in the match
payload and run `aiDecision`. Audit payloads (`AI_TEMPLATE_SELECTED`,
`AI_TEMPLATE_NO_MATCH`) and all match thresholds are unchanged. See
[`C5_EVIDENCE_CONFIDENCE.md`](C5_EVIDENCE_CONFIDENCE.md#gate-1-near-tie-warning).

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
  `ai_output`). An intake step writes its reading under `input["intake.<step-id>"]`,
  which later supported steps (for example a `logic_condition` step) can read.
* Trigger steps must be first (`trigger-first`), terminal connectors (`gmail`,
  `telegram`) must be last (`terminal-last`), and only one trigger is allowed.
  A selection condition must be the first step or immediately after a starter.
  An intake step must declare `acceptedFileTypes`. `Validation Check` and
  `Human Review` are removed step types and are rejected with `removed-node` /
  `UNSUPPORTED_STEP`; they can never be saved as supported steps or executed.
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
* **Manual intake is single-file by contract.** `POST /api/instances/{id}/intake`
  accepts exactly one file in the `file` field, at most 15 MB. The retired
  `files` field or more than one uploaded file is refused with
  `INTAKE_MULTIPLE_FILES` (422), and the dashboard renders a single-file picker
  and states "One file per intake". Gmail/Telegram inbound messages may carry
  multiple attachments; those are staged by ingress and read in order.
* `read_upload` validates the file extension and checks the file bytes against
  it. The declared MIME type is recorded as metadata; it is not validated or used
  to choose a reader. Empty files are refused, then PDF, DOCX, XLSX, TXT and CSV
  text is read directly. JPG/JPEG/PNG images use OCR
  (`pytesseract` + Tesseract). A scanned PDF uses `pypdf` for pages with a text
  layer and renders image-only pages with PyMuPDF at `CASE_OCR_PDF_DPI` (200
  default). All PDFs are refused with `PDF_TOO_MANY_PAGES` above
  `CASE_OCR_PDF_MAX_PAGES` (10 default); a mixed text/scanned PDF keeps page
  order. OCR language is `CASE_OCR_LANG` (default
  `eng+msa`, English and Malay). Legacy `.doc`/`.xls` are refused with guidance
  to save as `.docx`/`.xlsx`. Encrypted or unreadable PDFs, page/pixel/time
  limits and OCR problems raise a stable `FileReadError` code
  (`PDF_ENCRYPTED`, `PDF_TOO_MANY_PAGES`, `OCR_UNAVAILABLE`, …).
* `submit_intake` forwards the reader's **status and code** rather than flattening
  everything to 422: invalid/unsupported/corrupt input is 4xx (`EMPTY_FILE`,
  `UNSUPPORTED_FILE_TYPE`, `FILE_TYPE_NOT_ALLOWED`, `PDF_ENCRYPTED`, `PDF_UNREADABLE`),
  oversized input is 413 (`FILE_TOO_LARGE`), and a missing capability is 503
  (`PDF_READER_UNAVAILABLE`, `PDF_RENDERER_UNAVAILABLE`, `OCR_UNAVAILABLE`,
  `OCR_DISABLED`, `OCR_LANGUAGE_UNAVAILABLE` when a requested language pack is
  missing, or `NO_READABLE_TEXT` when OCR finds no readable text). The
  envelope carries the specific code, and `details.code` is kept for older clients.
* On success the run logs `ATTACHMENT_EXTRACTED` (file hash, byte and character
  counts) inside a row-locked transaction that also claims the paused status, so
  a second upload or a cancel cannot race it. When the step has an
  `instruction`, the shared Ollama client writes a summary; that summary is
  audited as `AI_CONTENT_GENERATED` with a hash and length only. If Ollama is
  down the intake still completes, without AI content.
* The engine then resumes and stores the reading under
  `input["intake.<step-id>"]`, so the following supported steps — for example a
  `logic_condition` checking that field — receive it. A refused upload
  leaves the run `PAUSED` at the intake step, records nothing, and a later
  supported upload still resumes it.
* A Gmail or Telegram request can also arrive with its own attachments. After
  the whitelist gate accepts the sender, ingress takes the Gmail MIME parts or
  downloads the Telegram document/photo and stages the raw bytes under opaque
  ids; it does not parse or read attachment content before Gate 1. The run
  state carries only those references, and the first intake step reads each
  file after Gate 1 with the same `read_upload` path (PDF, DOCX, XLSX, CSV, TXT,
  scanned-PDF/image OCR), then consumes it automatically without pausing for a
  manual upload. Manual dashboard intake remains the single-file path above. A staged file is discarded after reading, rejected at Gate 1, or left
  without an intake step; abandoned files expire by TTL. That step logs one
  `ATTACHMENT_EXTRACTED` (count, file hashes and extracted characters, never file
  names) and stores the reading under `input["intake.<step-id>"]`. A dashboard
  run without channel attachments still pauses at intake for an upload as before.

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
* `pypdf` for PDF text, `PyMuPDF` for rendering scanned PDF pages, and
  `pytesseract` + Tesseract for image/scanned-PDF OCR (optional). Tesseract needs
  every language pack named by `CASE_OCR_LANG` (default `eng+msa`). If any
  requested pack is missing, OCR fails with 503 `OCR_LANGUAGE_UNAVAILABLE` rather
  than reading with a partial language set. A missing renderer or engine also
  fails with a clear 503 rather than an unreadable document. Local verification
  uses Tesseract 5.4.0 with `eng`, `msa` and `osd`.

Known limitations:

* Outbound Gmail/Telegram clients live in `backend/src/integrations/`, not in
  `standardization/adapters/` (those parse inbound messages). The automated
  suite mocks provider calls. Controlled live checks are separate and recorded
  in §6 and [`PROGRESS.md`](PROGRESS.md) §14.
* Telegram private recipients can link their account through a single-use,
  expiring deep link created in Integrations; linked usernames resolve to the
  verified numeric Telegram id internally. Telegram's live `getChat` answer must
  still match the linked username; a changed or removed username blocks the
  delivery until the recipient reconnects. Linking never grants whitelist
  permission. Public channel/group usernames remain `@username` destinations,
  and numeric chat ids remain supported.
* The intake summary is kept in the LangGraph state and the step event, but it is
  not mirrored into `workflow_instances.input`; the run row still shows the
  input it was started with.
* Reconciling a resumed run re-upserts every replayed event, so a completed
  step's `finished_at` is refreshed while `started_at` is preserved.
* Template validation is covered at both the service and route layers. HTTP contracts
  for intake, attachments, node health, matching, template versions and document-template
  deletion live in `backend/tests/workflow/integration/test_route_contracts.py`.
* AI-drafting tests stub the drafter model. A controlled live Generate-with-AI
  probe was run through the real route and Ollama on 2026-12-15 (see §6 and
  `PROGRESS.md` §14). Public Telegram channel/supergroup delivery, linked private
  human delivery and Google sign-in still need authorised external test accounts.

## 6. Verification status (measured 2026-12-15)

| Level | Examples |
|---|---|
| **Mocked** | Ollama (`StubLlm`), Gmail/Telegram providers in delivery tests, attachment storage in route tests |
| **Simulated** | `notification` steps; delivery when no integration credential is configured (no ledger row) |
| **Locally verified** | backend **2186 passed**, 0 failed, 0 skipped (real isolated PostgreSQL, HTTP routes and integration tests); dashboard **276 tests passed** in 33 files; dashboard `npm run build` exit 0; real Tesseract 5.4.0 OCR tests with `eng+msa` |
| **Live verified (controlled)** | Generate with AI through the real route, TemplateService and `qwen3.5:9b` Ollama (English and Malay drafts saved `PENDING`/inactive; vague requests clarified; a mixed-language draft refused safely after repair); fresh Gmail inbound through the running IMAP listener created a PAUSED workflow at Gate 1; Telegram ingress listener polling was ACTIVE with successful polls |
| **Not yet live-verified** | Gmail outbound fresh probe; Telegram human-initiated inbound message; Telegram public channel/supergroup `@username` outbound; linked-private human `/start` and outbound; generated-document delivery to a linked human account; Google sign-in |

## 7. Audit fallback

The three routing/attachment actions (`WORKFLOW_TRIGGER_SCOPE_SKIPPED`,
`WORKFLOW_TRIGGER_NO_MATCH`, `ATTACHMENT_UPLOADED`) are in the Audit catalogue and are
persisted and hash-chained like every other action. The attachment upload route calls
`AuditLogger.log_event` directly. `src/security/whitelist.py::log_pending_mapping` remains
only as a general fallback for a future, uncatalogued action; no Workflow action uses it
today. The original request is kept in [`AUDIT_HANDOFF.md`](AUDIT_HANDOFF.md) (resolved).
