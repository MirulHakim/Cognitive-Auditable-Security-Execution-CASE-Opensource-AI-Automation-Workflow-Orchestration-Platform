# CASE Workflow Module — authoritative roadmap

**Status date:** 2026-12-16. This is the single roadmap/acceptance matrix for the
Workflow Module. Implementation detail stays in [`README.md`](README.md),
[`UNIFICATION_PLAN.md`](UNIFICATION_PLAN.md) and the C4.4/C5 evidence documents;
current test/live results are in [`PROGRESS.md`](PROGRESS.md) §14.

Status terms:

- **Complete** — implemented, reviewed in tests, and the acceptance evidence exists.
- **Implemented; live check blocked** — code and automated tests pass, but the
  acceptance check needs an authorised external destination/account.
- **Partial** — accepted with a documented limitation or owner decision needed.
- **Not complete** — acceptance criteria are unmet.

## Phase 1 — AI-intent ingress, OCR and matching

| Task | Requirements | Acceptance criteria | Dependencies | Evidence | Status |
|---|---|---|---|---|---|
| 1.1 Inbound AI-intent routing | Gmail, Telegram and dashboard requests enter the shared intent flow; trigger-first routing is preserved; no-match does not start a run. | Trigger template wins over content matching; unmatched request records `AI_TEMPLATE_NO_MATCH`; attachment-only messages are classified from bounded attachment metadata. | PostgreSQL, audit logger, ingress runtime | `backend/src/ai_intent/request_flow.py`; AI-intent/workflow tests; PROGRESS §14 | Complete |
| 1.2 Extraction and OCR | Read PDF/DOCX/XLSX/TXT/CSV; OCR JPG/PNG and scanned PDF pages (PyMuPDF + Tesseract, `CASE_OCR_LANG`, page/pixel/time bounds); refuse unsupported/encrypted/oversized files safely. | Supported formats read; scanned PDF image-only pages OCR in order; mixed PDF preserves text pages; PDFs above the page limit return 413; missing engine/renderer or requested language pack returns 503; tests cover bounds and failures. | Tesseract with `eng`/`msa`, `pypdf`, PyMuPDF, optional OCR config | `backend/src/ai_intent/file_reader.py`; `tests/ai_intent/test_pdf_ocr.py`, `test_ocr_pipeline.py`; local Tesseract 5.4.0; PROGRESS §0.1/§13 | Complete |
| 1.3 Manual intake scope | Manual intake remains single-file; inbound Gmail/Telegram attachments may be multiple. | API rejects multiple files with `INTAKE_MULTIPLE_FILES`; dashboard states one file and 15 MB limit; docs state the contract; no change to attachment mapping. | Existing intake contract | `backend/src/workflow/instance_service.py`; dashboard `RunDetail.tsx`; README §3; ROADMAP decision | Complete (intentional single-file) |

## Phase 2 — Confidence scoring and matching calibration

| Task | Requirements | Acceptance criteria | Dependencies | Evidence | Status |
|---|---|---|---|---|---|
| 2.1 Evidence separation | Evidence confidence (template fit, shared terms, signed margin) is separate from model confidence; thresholds are not tuned arbitrarily; ambiguity handling stays safe. | `confidenceBasis=MATCHING_EVIDENCE`; `modelConfidence` kept separately; `scoreMargin` is signed (negative when the nearest competitor has more overlap) while the evidence score uses a non-negative lead; nearest competitor detail is stored on the match payload and run `aiDecision`; identical near-duplicates refused; wider guard not reintroduced; Gate 1 remains human control and shows an advisory near-tie warning; regression tests pass. | C5 code, matcher | `backend/src/ai_intent/matcher.py`; `backend/src/workflow/template_service.py`; `backend/src/ai_intent/request_flow.py`; `dashboard/src/features/runs/RunDetail.tsx`; C5 docs; `test_confidence_evidence.py`; `RunDetail.test.tsx`; PROGRESS §14 | Complete (measurement and display only) |
| 2.2 Evaluation and calibration decision | Evaluate C4.4/C5 datasets for coverage, label quality, false positives/negatives and near-ties; do not fabricate results or edit labels to improve metrics. | Metrics reported honestly; dataset author-written limitation stated; no threshold change; documented calibration status. | C4.4/C5 frozen datasets | `docs/workflow/C5_EVIDENCE_CONFIDENCE.md`; C5 live run 91/104, precision 1.00, recall 0.88, ECE 0.6228, Brier 0.4124; PROGRESS §14 | Partial — uncalibrated; independent owner label review / acceptance decision pending |
| 2.3 Near-tie and ambiguity defects | Confirm ambiguity rejection does not reject valid distinct templates; add tests only for confirmed defects. | Identical-content guard covered in English/Malay/mixed tests; no confirmed new defect requiring a code change; near-ties between different rows remain an open limitation managed by human Gate 1; Gate 1 shows lower-overlap, true-tie and small-lead warnings, with neutral legacy wording, without blocking approval. | 2.1 | `tests/ai_intent/test_c44_near_duplicates.py`; `tests/ai_intent/test_confidence_evidence.py`; `dashboard/src/features/runs/RunDetail.test.tsx`; C4.4 Phase 2 report; C5 docs; PROGRESS §14 | Complete for implemented guard; near-tie limitation displayed at Gate 1 and accepted/documented |

## Phase 3 — Generate with AI through the real pipeline

| Task | Requirements | Acceptance criteria | Dependencies | Evidence | Status |
|---|---|---|---|---|---|
| 3.1 Live Ollama route verification | Exercise route → TemplateService → shared LLM client → Ollama → structured draft → validation → pending template for English, Malay, mixed, missing, ambiguous and failure cases. | Valid drafts match schema, do not invent recipients/endpoints/template ids, stay `PENDING` and inactive; start is refused until approval; vague requests clarify; failed generation creates no invalid template; timings recorded. | Running backend, configured Ollama (`qwen3.5:9b`) | PROGRESS §14 live probe: English 200 in 24.803 s, Malay 200 in 23.772 s, vague clarifications 200, mixed-language safely refused 422 after 45.422 s; no template created on failure | Complete for English/Malay/clarification/safe-refusal; failure-mode route behavior covered by automated tests |
| 3.2 Failure, repair and timeout paths | Malformed output, unavailable Ollama, timeout and repair attempts fail safely without invalid templates. | Automated tests cover each failure; repair runs after validation; invalid IDs are refused; no draft persists on failure. | LLM client, TemplateService | Existing route/drafting tests; mixed-language live repair returned 422 and no template row | Complete (automated); live failure matrix not fully repeated |

## Phase 4 — Telegram outbound, account linking and Gate 2 integrity

| Task | Requirements | Acceptance criteria | Dependencies | Evidence | Status |
|---|---|---|---|---|---|
| 4.1 Public/numeric destination support | Public channel/group uses `@username`; numeric chat id remains supported; `getChat` validation and failure classification remain correct. | Public username preserved as `chat_id`; `getChat` verifies chat exists/type; failures classified consistently; numeric destinations unaffected. | Telegram Bot API integration | `backend/src/integrations/telegram.py`, `delivery.py`; integration tests | Complete (automated); public/supergroup live send externally blocked |
| 4.2 Private account linking | Single-use expiring deep-link token, authenticated `/start`, capture numeric id + username, associate operator/bot, verify username, protect duplicates/replay/expiry/change, unlink/revoke, secure storage; whitelist still authorises recipients. | Migration 022 applied; token hashes stored; `/start` redeems once; wrong/expired/replayed/duplicate operators refused; matching bot label required; username change detected; disconnect/bot rename revokes in the vault transaction; linking never grants whitelist permission. | Migration 022, security store/service/routes, ingress worker | `migration 022`; `backend/src/security/telegram_links.py`; `tests/ingress/test_telegram_linking.py`; dashboard Integrations UI; PROGRESS §14 | Complete (automated against real PostgreSQL); human `/start` live verification externally blocked |
| 4.3 Outbound and Gate 2 integrity | Linked private username displays username but resolves to verified numeric id internally; unlinked private user gets connection message; no send before approval; approval binds destination identity; changes detected; documents bind to snapshot. | Linked username resolves after fresh `getChat` username/private check; snapshot stores resolved numeric id; public usernames stay username; unlinked private fails with instruction; changed or missing username refuses with `TELEGRAM_USERNAME_CHANGED`; tests pass. | 4.1, 4.2, Gate 2/delivery outbox | `backend/src/integrations/delivery.py`; `backend/src/workflow/outbound.py`; `tests/integrations/test_telegram_linking_resolution.py`; security/integration focused suite | Complete (automated); linked human delivery externally blocked |
| 4.4 Live Telegram acceptance | Public channel/supergroup `@username` send; human linked-private send; generated-document delivery to authorised linked human account. | Messages/documents received by genuine human authorised destinations, with no bot-to-bot substitute. | Authorised Telegram test account/channel and human interaction | Not performed: no authorised public destination or human client/`/start`; Telegram ingress polls ACTIVE, queue 0 | Implemented; live check blocked by external verification |

## Phase 5 — Ingress live checks, documentation and release readiness

| Task | Requirements | Acceptance criteria | Dependencies | Evidence | Status |
|---|---|---|---|---|---|
| 5.1 Gmail live ingress | Verify mailbox auth, IMAP poll, sender whitelist, parsing, attachments, duplicate prevention, request creation, intent processing, matching and run creation with an authorised mailbox. | Real incoming message reaches a workflow instance; claim completes; whitelist enforced; temporary probe cleaned up. | Configured Gmail vault credential, IMAP access | PROGRESS §14 fresh self-sent probe: `PAUSED` at Gate 1 in ~30.25 s, claim `COMPLETED`, detail 200, cancelled and cleaned up | Complete |
| 5.2 Telegram live ingress | Verify bot update retrieval, identity extraction, whitelist enforcement, parsing, attachments, duplicate prevention, request creation and workflow matching. | Real human update is ingested once and reaches a workflow; simulated provider tests are distinguished from live proof. | Human Telegram account, bot configured | Live listener `ACTIVE`, successful ~3 s polls, queue 0; no fresh human update; earlier live synthetic-update real-file run exists in DB | Partial — polling verified; fresh human inbound externally blocked |
| 5.3 Documentation reconciliation | README accurate for OCR/Tesseract/formats/Generate/integrations/matching margin/Gate 1 warning/test counts/intake; PROGRESS keeps history clearly labelled and states current results; C5 doc describes signed margin, warning wording, legacy records and unchanged audit payloads; D1 checked against architecture; one authoritative roadmap. | No stale claims in current-status sections; historical sections labelled; matching and confidence docs match signed-margin and Gate 1 warning behavior and unchanged audit payloads; UNIFICATION_PLAN D1 not stale (`initial_review` returns `PENDING` for MANUAL and AI_DRAFTED; migration 012 only approved historical rows); roadmap exists. | Current test/live evidence | README, PROGRESS §14, C5_EVIDENCE_CONFIDENCE.md, this ROADMAP; `git diff --check` | Complete |
| 5.4 Regression and safety suite | Run backend, dashboard and type/build checks; preserve approvals, audit boundaries and user work; commit locally only when requested; never push without instruction. | Full backend and dashboard tests pass; build and typecheck pass; `git diff --check` clean; no audit/docs-audit changes; working tree preserved. | Backend/dashboard environment | PROGRESS §14: backend 2188 passed; dashboard 282 passed/33 files; build/typecheck exit 0; Gate 1 tie/extra-tie warning visually checked; local commit `42bd5f04`, not pushed | Complete |

## External acceptance checklist (must not be marked complete without evidence)

- [ ] Telegram human `/start <token>` through the connected bot and linked-private delivery.
- [ ] Telegram public channel or supergroup `@username` outbound with an authorised destination.
- [ ] Generated-document delivery to an authorised linked human Telegram account.
- [ ] Fresh human-initiated Telegram inbound message reaching the expected workflow.
- [ ] Fresh Gmail outbound live probe through the configured credential.
- [ ] Owner/independent review of the C4.4/C5 labels and documented confidence-calibration acceptance decision.
- [ ] Dashboard sign-in through the external gateway (if in release scope).

## Dependencies and non-negotiable controls

- PostgreSQL for checkpoints, instances, audit and delivery ledger; migration `022` is
  required for Telegram linking.
- Ollama (`OLLAMA_BASE_URL`, model configured locally as `qwen3.5:9b`) for generation and
  matching; degradation paths are tested.
- Tesseract 5.4.0 with `eng`, `msa`, `osd` for OCR; missing tools or any requested language pack return stable 503 codes.
- Gate 1 always requires human approval before any step; Gate 2 always requires approval and
  binds destination identity; no model call approves, activates or sends. The Gate 1
  near-tie warning is advisory only: it never refuses a match, changes thresholds or
  blocks approval. Competitor detail stays on the match payload and run `aiDecision`,
  never in audit payloads.
- `backend/src/audit/` and `docs/audit/` are protected and unchanged; no new audit event was
  added for this roadmap work.
- The recipient whitelist remains the authorisation source; account linking never grants
  delivery permission.
