# Workflow Module — Full Body Review

**Status:** historical snapshot, written 2026-12-13 against `2fc899d7`. The body below is
unchanged, and later work is not covered.  
> **Current update (2026-12-22):** `Validation Check` (`validation`) and `Human Review` (`review`)
> were removed from the workflow builder, schema, drafting and execution engine after this
> snapshot. The `llm_agent` step is named **AI Thinker**. Gate 1, Gate 2 and system-level
> validation remain. See [`PHASE6_NODE_REMOVAL.md`](PHASE6_NODE_REMOVAL.md).

**Date written:** 2026-12-13  
**Reviewed commit:** `2fc899d7 feat(workflow): improve bilingual AI intent matching`  
**Current HEAD:** `49c4a5be` — feat(ai-intent): harden Ollama context and response handling
(2026-12-14)  
**Branch:** `feature/ai-intent-2`  
**Current tree:** uncommitted work is present (P2 remediation and the intake fact-conflict
choice); nothing is staged or committed for it.  
**Scope:** `backend/src/workflow/`, `backend/src/ai_intent/`, the related migrations, tests,
dashboard surfaces and Workflow documents.
**Method:** read the plan and the actual source, counted the code surfaces, ran the
non-integration backend suite and the C4.3 evaluation harness. No live Gmail, Telegram,
Ollama, OCR or Google sign-in call was made in this review.

---

## 1. Verdict

The Workflow Module implements the full scope of `UNIFICATION_PLAN.md` S1–S5 and steps 1–6
of §9. Template lifecycle, fixed gates, execution, intake, documents, delivery ledger, AI
drafting, AI matching, ingress entry point, security and audit wiring are all present and
tested.

It is **not production-validated**. No live model or live provider run exists. The delivery
ledger has no dashboard panel. The documentation still reports the older test count. Five
dashboard files form a dead, unreferenced cluster.

| Area | State |
|---|---|
| Core module plan (S1–S5, §9 step 6) | Implemented |
| Deterministic intent matching (C4.1–C4.3) | Implemented, evaluated on fixed sets |
| Live AI model behaviour | Not validated |
| Live delivery (Gmail/Telegram) | Not validated |
| Dashboard for delivery ledger | Not implemented |
| Documentation accuracy | Partly stale |

---

## 2. Repository snapshot

| Item | Value |
|---|---|
| Migrations | 21 files, `001`–`021`; two pairs share a number (`016`, `017`) |
| Workflow HTTP routes | 27 endpoints in `backend/src/workflow/routes.py` |
| AI Intent HTTP routes | 2 endpoints in `backend/src/ai_intent/routes.py` |
| Mounted routers | audit, security, whitelist, ingress, setup, workflow, document, ai |
| Audit call sites in `workflow/` | 7 direct `log_event` uses, plus the service layer |
| Backend collection | 1784 tests: 1518 run, 266 deselected as integration |
| C4.3 evaluation | exit 0 |
| Working tree | clean except 2 untracked files |

`backend/src/workflow/interim_auth.py` is gone. Every route now imports
`require_permission` from `src/security/deps.py`, so the temporary auth stand-in was replaced
as the plan required.

---

## 3. Core functions — implemented

### 3.1 Template store and lifecycle

Implemented in `template_repo.py`, `template_service.py` and `routes.py`.

- Create, read, list, update draft, approve, reject, activate, deactivate.
- Approve activates in one step (D1), and the audit event carries `self_approved`.
- Approved templates are immutable; an edit returns 409 and the caller creates a version
  (D6). `template_hash` excludes canvas `position`.
- `POST /api/templates/{id}/versions` creates version + 1 as `PENDING`.
- Archive (`POST .../archive`) keeps the row and hides it from normal lists.
- Permanent delete (`DELETE .../permanent`) exists, with its own migration and tests.
- Purpose is stored (`021_workflow_template_purpose.sql`) and reaches both the prompt and
  the deterministic score.

### 3.2 Fixed gates and execution

Implemented in `engine.py`, `instance_service.py` and `instance_repo.py`.

- `START → Gate 1 → steps → Gate 2 → deliver → close`, with gates as engine nodes, never
  template steps. `approval` is in `FORBIDDEN_STEP_TYPES`.
- The working copy is hashed. A hash change after Gate 1 fails the run.
- Checkpoints use `AsyncPostgresSaver` with a fence (`017_workflow_checkpoint_fence.sql`)
  and run leases (`016_workflow_run_leases.sql`).
- Gate rejection, cancellation and system failure each map to their own final status.
- `GATE_STEPS` objects keep the dashboard run page working.
- Restart recovery and duplicate-start guards have integration tests.

### 3.3 Steps

Present step types (`schemas.py:25`): `review`, `validation`, `intake`, `document`,
`notification`, `trigger_webhook`, `trigger_cron`, `trigger_email`, `trigger_telegram`,
`llm_agent`, `agent_react`, `logic_condition`, `branch`, `http_request`, `document_reader`,
`db_query`, `gmail`, `telegram`.

- Document steps use the shared builders and keep the path-safety rule.
- Intake reads PDF text or OCR, with a pre-decode guard and a pixel cap. Real Tesseract
  5.4.0 was used in P2 verification.
- `document_reader` remains for stored templates only. The dashboard does not offer it, as
  the plan states.
- `http_request` is off by default. It returns `SIMULATED` with "HTTP steps are disabled"
  unless `allow_http_steps` is set.

### 3.4 Delivery

Implemented in `outbound.py`, `delivery_outbox.py` and `014_workflow_deliveries.sql`.

- Stable `uuid5` id per `(instance, step)`, one atomic claim, bounded retries.
- States: PENDING, ATTEMPTING, DELIVERED, FAILED, UNCERTAIN.
- An uncertain send is never resent automatically.
- API routes exist: `GET /instances/{id}/deliveries` and
  `POST /instances/{id}/deliveries/{delivery_id}/resolve`.
- With no credential the service returns `mode: simulated` and writes no ledger row.

### 3.5 AI drafting

`drafter.py` builds the prompt, the clarification question and the repair prompt.

- Only allowed node types are offered; approval gates are not in the vocabulary.
- `grounded_purpose` rejects a purpose that is not built from the request's words.
- The prompt is wrapped in the untrusted `<document_data>` boundary.
- Drafting is mocked in tests; no live Ollama draft was run.

### 3.6 AI matching and routing

`matcher.py`, `concepts.py`, `request_flow.py`, `selection.py`.

- Model choice is used only when its confidence reaches
  `MODEL_CONFIDENCE_THRESHOLD = 0.20` *and* the chosen template's content shares real words
  with the request.
- The deterministic fallback is a weighted F1 score with IDF, gated by
  `MATCH_THRESHOLD = 0.15`, at least 2 shared tokens, and a 0.03 ambiguity margin.
- Purpose weight is 4, with a 0.10 content guard so purpose cannot override clearly better
  steps.
- Only active, approved, non-archived templates are candidates.
- `POST /api/templates/match` is a dry run with no audit row.
- Ingress calls `start_request` when no trigger template accepts the channel. A trigger
  template still wins first.

### 3.7 Audit and provenance

- Every lifecycle change, gate, execution, intake, document and delivery event uses the
  shared audit port. Details carry ids, counts, hashes and codes only.
- `backend/src/audit/` and `docs/audit/` have no diff.
- No migration or dependency was added by C4.3.
- Provenance seals at `EXECUTION_CLOSED`, and `verify_lineage` is covered by integration
  tests.

### 3.8 Security and dashboard

- `src/security` now owns users, roles and permissions; the workflow routes use it.
- Dashboard screens exist for workflows, templates, runs, gates, documents, audit, settings,
  integrations, whitelist, tutorials and members.
- Template review, reject, version history and provenance are wired.
- The run page labels Gate 1 and Gate 2 and blocks auditors from gate decisions.

---

## 4. Additions and alterations over time

| Change | What it altered | Evidence |
|---|---|---|
| C4.1 | Flat token overlap became IDF-weighted F1 | `C4_1_MATCHING_IMPLEMENTATION.md`, `matcher._ranked` |
| C4.2 | Added template purpose, weight 4, content guard 0.10 | `021_workflow_template_purpose.sql`, `C4_2_*` docs |
| C4.3 | Bilingual concept lexicon, shared by matcher and drafter; lexical threshold 0.15; separate model floor 0.20 | `concepts.py`, `matcher.py:57,62`, C4.3 commit `2fc899d7` |
| P2 | OCR and untrusted-prompt hardening, intake facts | `untrusted.py`, `file_reader.py`, PROGRESS §0.1 |
| P3.1 | Template integrity, immutability, prompt boundaries | PROGRESS §0.2 |
| P3.4 | Selection conditions and IF/ELSE branching split | `selection.py`, `branching.py`, PROGRESS §0.3 |
| Delivery | Durable outbox with uncertain state | `014_workflow_deliveries.sql`, `delivery_outbox.py` |
| Archive / permanent delete | New lifecycle endpoints and migrations | `018`–`020`, route tests |
| Start node | Builder start node and duplicate-start guard | commits `5f5e54dd`, `b8f62208` |

C4.3 is now committed. It is not part of any pending diff. (Statement as at
`2fc899d7`.)

---

## 5. Not implemented, partial or unverified

### 5.1 Product gaps

| Item | State | Evidence | Effect |
|---|---|---|---|
| Delivery ledger dashboard panel | **Not implemented** | `dashboard/src/api/client.ts` has only a `deliveries?` field; no panel exists | Operators can see delivery status only as text; they cannot resolve an UNCERTAIN send from the UI |
| Notification steps | **Simulated by design** | `steps.py:230` | A notification step never sends a message; real send is `deliver` |
| `http_request` | **Off by default** | `steps.py:377-383` | The step reports `SIMULATED` unless the setting is enabled |
| `document_reader` | **Backend only** | `schemas.py:44`, no dashboard reference | Legacy stored templates keep working; no new UI exists |
| Gate 1 re-edit | **Not implemented (D4)** | plan D4 | A Gate 1 rejection closes the request |
| Mandatory second-person template review | **Not implemented** | plan D1/D3 | One user can complete a whole request; the audit trail detects it |
| Separation of duties | **Not implemented** | plan §11 | Listed as future work, not a defect |

### 5.2 Verification gaps

| Item | State | Effect |
|---|---|---|
| Live Ollama matching or drafting | **Not run** | Model quality, latency and failure modes are unknown |
| Confidence calibration | **Not done** | 0.15 and 0.20 are not probabilities |
| Independent unseen matching set | **Not available** | The 23-case set shares vocabulary with the lexicon |
| Production traffic | **Not measured** | Zero false positives on 54 fixed cases proves nothing for production |
| Live Gmail/Telegram send | **Not run** | Provider adapters are mocked |
| Live Google sign-in | **Not run** | Auth is tested with local identities |
| Dashboard build in this review | **Not re-run** | The last recorded build was exit 0 |

### 5.3 Hygiene and documentation drift found

| Item | Evidence |
|---|---|
| Test counts are stale | `README.md:203` and `PROGRESS.md:19,23,51` say 1158 passed with 132 integration; the suite now collects 1784 tests (1518 non-integration) |
| Merge status is stale | `PROGRESS.md:12` says the develop merge is "staged and uncommitted"; it is committed as `b8f62208` |
| Duplicate migration numbers | `016_instance_ai_decision.sql` + `016_workflow_run_leases.sql`; `017_instance_working_copy_revision.sql` + `017_workflow_checkpoint_fence.sql`. Apply order is filename order, so it is stable, but the numbering is ambiguous |
| Dead dashboard cluster | `api/nodes.ts`, `lib/nodeCatalog.ts`, `StepNode.tsx`, `NodeSettingsFields.tsx`, `AIGeneratorChatModal.tsx` remain unreferenced |
| Pending cleanup | 16 approved deletions and dependency-tree tracking remain open per `CLEANUP_INVENTORY.md` |
| No Python linter or type checker | The plan and docs state this; only pytest covers the backend |
| Matching near the floor | `ho-en-06` scores 0.1476, just below 0.15; small text changes can flip it |
| Phrase and concept risks | Phrase matching has no word boundary (`holiday office` contains `day off`); broad maps such as `space → room` can add false overlap |

---

## 6. Test evidence

Run from `backend/` with `PYTHONDONTWRITEBYTECODE=1`:

| Command | Result |
|---|---|
| `pytest tests -m "not integration" -q` | **1518 passed, 266 deselected, 1 warning** in 42.24 s |
| `pytest tests/ai_intent/test_c43_matching.py tests/ai_intent/test_c43_evaluation.py -q` | **41 passed** |
| `pytest tests/ai_intent tests/workflow -m "not integration" -q` | **578 passed, 209 deselected** (measured before the C4.3 commit; same code) |
| `python -B -m tests.ai_intent.c43_evaluation` | exit 0, metrics unchanged |

Test files by area:

- 38 integration test files in `tests/workflow/integration/`, including lifecycle, gates,
  recovery, delivery outbox, OCR flow, purpose migration, archives, permanent delete and
  route contracts.
- The integration tests were **not run** in this review because they need the isolated
  PostgreSQL instance. They are reported as deselected, not passed.

Warning: one pre-existing `fitz` deprecation warning.

---

## 7. Safety and scope checks

| Check | Result |
|---|---|
| `backend/src/audit/` diff | None |
| `docs/audit/` diff | None |
| New dependency | None in C4.3; no change to `requirements.txt` |
| New migration in C4.3 | None; `021` predates it |
| API contract for C4.3 | Only the existing dry-run `/templates/match`; no new route |
| Dashboard change in C4.3 | None |
| Workflow lifecycle change in C4.3 | None |
| Secret or personal data in match details | None; details carry ids, counts, hashes and codes |

---

## 8. Risks

1. **Unvalidated model path.** The live model can pick a wrong template with high confidence.
   Grounding limits this, but no live measurement exists.
2. **No calibration.** The model's `confidence` is normalized to two decimals, not
   calibrated. The lexical score is also not a probability.
3. **Threshold sensitivity.** Several cases sit within 0.03 of the 0.15 floor. Future text
   changes can move them.
4. **Lexicon bias.** 11 concept entries support only the 23-case second set. F1 drops from
   0.909 to 0.714 if they are removed.
5. **Delivery uncertainty.** A timeout after submission becomes UNCERTAIN and is never
   resent. Without a dashboard panel, resolution depends on the API.
6. **Single-user completion.** D1/D3 allow one person to draft, approve and run a workflow.
7. **Doc drift.** Reported test counts and merge state do not match the repository.

---

## 9. Recommendation

**Ready as a module implementation. Not ready as a production claim.**

Next actions, in order:

1. Correct the stale test counts and merge status in `README.md` and `PROGRESS.md`.
2. Add a delivery ledger panel to the dashboard, or state clearly that delivery is
   API-only.
3. Run one live Ollama matching session and record the results as an observation, not a
   metric.
4. Resolve the dead dashboard cluster and the pending deletions.
5. Leave the duplicate migration numbers alone unless the team accepts a migration
   rewrite; applied migrations must not be edited.
6. Keep the report language at "fixed-set evaluation", not "accuracy" or "calibration".

No code was changed for this review. No file was staged or committed.
