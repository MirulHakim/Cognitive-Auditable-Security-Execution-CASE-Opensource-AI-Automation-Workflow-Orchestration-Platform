# C4.4 — Phase 0 Baseline Review (read-only)

> **Historical note (2026-12-22):** this baseline describes the system before the
> `Validation Check` (`validation`) and `Human Review` (`review`) workflow steps were
> removed. Those steps are no longer available; see [`PHASE6_NODE_REMOVAL.md`](PHASE6_NODE_REMOVAL.md).

**Date:** 2026-12-13
**Branch:** `feature/ai-intent-2`
**HEAD:** `75c6ccd8 Merge pull request #77 from MirulHakim/feature/ai-intent-2`
**Upstream:** `origin/develop` is at the same commit (`git rev-list --left-right --count` → `0 0`).
**C4.3 commit:** `2fc899d7`, merged into `develop` by PR #77.
**Method:** inspected the current source, tests, dataset, harness, configuration and Git state. Ran read-only checks. No implementation file was changed.

---

## 1. Existing architecture

One FastAPI application and one PostgreSQL database.

```text
Ingress (Gmail / Telegram / web form)
  → StandardMessage (src/standardization)
  → start_request (src/ai_intent/request_flow.py)
      → match_template (src/ai_intent/matcher.py)
          → model path  (LlmClient → Ollama)
          → lexical fallback (weighted F1, local)
      → audit: AI_TEMPLATE_SELECTED / AI_TEMPLATE_NO_MATCH
      → template instance starts, paused at Gate 1
  → operator approves Gate 1
  → engine runs automatic steps (intake, validation, document, notification, …)
  → operator approves Gate 2
  → deliver (outbox) → EXECUTION_CLOSED → provenance seal
```

Relevant files:

| File | Role |
|---|---|
| `backend/src/ai_intent/matcher.py` | candidate filter, prompt, model gate, lexical scorer |
| `backend/src/ai_intent/concepts.py` | shared bilingual concept lexicon and tokeniser |
| `backend/src/ai_intent/drafter.py` | template drafting and `grounded_purpose` |
| `backend/src/ai_intent/request_flow.py` | `start_request`, audit events, draft-on-no-match |
| `backend/src/ai_intent/llm.py` | one shared Ollama client; `LlmUnavailable` reason codes |
| `backend/src/ai_intent/config.py` | `OLLAMA_BASE_URL`, `OLLAMA_MODEL`, timeout and OCR settings |
| `backend/src/workflow/template_service.py` | supplies candidates to the matcher |
| `backend/tests/ai_intent/c43_dataset.py` | 14 templates, 31 dev, 23 second-set, 8 grounding cases |
| `backend/tests/ai_intent/c43_evaluation.py` | deterministic harness and sweeps |

Matching and execution stay separate. The matcher returns a decision only. It does not
start a run, approve a gate, activate a template or send a message.

---

## 2. Existing matching pipeline

`match_template(request_text, templates, llm)`:

1. **Candidate filter** (`_is_candidate`): `isActive` true, not archived, review status
   absent or `APPROVED`.
2. **Baseline first** (`match_tokens`): the lexical result is always computed.
3. **Model call** with `LlmClient.generate_json`, `temperature=0.0`, system and user prompt,
   request wrapped in `<document_data>`.
4. **Fallback** to the baseline when: `llm is None`, `LlmUnavailable`, non-dict answer.
5. **Id validation**: a `templateId` outside the candidate list is treated as a
   hallucination and the baseline is used.
6. **Model confidence gate**: `confidence < MODEL_CONFIDENCE_THRESHOLD` → `NO_MATCH`,
   reason `BELOW_THRESHOLD`.
7. **Content grounding**: the chosen template's content-only token weights must share at
   least 2 tokens with the request, or one token weighted as an instruction. Purpose alone
   cannot ground a choice. A failure returns the baseline match when one exists, else
   `NO_CONFIDENT_MATCH` / `NO_TOKEN_GROUNDING`.
8. **Acceptance**: `MATCH` with the model's confidence string and `method="LLM"`.

Deterministic path `match_tokens`:

1. Rank candidates with weighted F1 (purpose included).
2. Re-rank with content only and apply the purpose/content guard.
3. Reject when shared tokens < 2.
4. Reject when the score < `MATCH_THRESHOLD`.
5. Reject when a second candidate is within `AMBIGUITY_MARGIN` (`AMBIGUOUS_MATCH`).
6. Otherwise `MATCH`, `method="TOKENS"`, confidence is the lexical score.

---

## 3. Current scoring methodology

- Tokenisation: lowercase `[a-z0-9]{3,}`, plural normaliser, stopwords, concept expansion.
  The raw word is looked up before the stem, so `akses` and `kursus` survive.
- Field weights: purpose 4, name 3, instruction 3, step name 2, description 2, required 2,
  step type 1, files 1, output 1, channel 1, data source 1, tools 1. A token keeps its
  strongest field weight inside one template.
- Per-request IDF: `log((N + 1) / (df + 1)) + 1`, where `N` is the number of candidates
  with content.
- Weighted F1: precision = matched template weight ÷ total template weight; recall =
  matched request weight ÷ total request weight.
- Guard: if the content-only winner beats the purpose-included winner by more than
  `PURPOSE_CONTENT_SWING` (0.10), the content winner takes first place.
- Ties: sorted by score, then template id.

The score is lexical. It is not semantic and not a probability.

## 4. Current confidence methodology

Two different numbers, deliberately separate:

| Value | Source | Floor | Used for |
|---|---|---:|---|
| `MATCH_THRESHOLD` | code constant | 0.15 | deterministic lexical score |
| `MODEL_CONFIDENCE_THRESHOLD` | code constant | 0.20 | model's self-reported confidence |

- Model confidence is the model's own estimate, parsed from JSON, normalised to two
  decimals in `[0, 1]`, and stored as a string. It is not calibrated and was not measured
  live.
- Lexical confidence is the weighted F1 value, rounded to two decimals.
- The two are never combined.
- `ai_decision_of` stores `confidence`, `explanation`, `intentLabel` and `method` on the
  run for Gate 1. **It does not store `reason_code`.**

### Verified configuration

| Setting | Verified value | Where |
|---|---:|---|
| `MATCH_THRESHOLD` | 0.15 | `matcher.py:57` |
| `MODEL_CONFIDENCE_THRESHOLD` | 0.20 | `matcher.py:62` |
| `MIN_SHARED_TOKENS` | 2 | `matcher.py:65` |
| `AMBIGUITY_MARGIN` | 0.03 | `matcher.py:67` |
| `PURPOSE_CONTENT_SWING` | 0.10 | `matcher.py:72` |
| Purpose weight | 4 | `matcher.py:136` |
| Ollama host | `http://127.0.0.1:11434` (default, no env override set) | `config.py:47` |
| Ollama model | `qwen3.5:9b` (default, no env override set) | `config.py:49` |
| Match temperature | 0.0 (per call) | `matcher.py:764` |
| Request timeout | 60 s default | `config.py:52` |
| Thinking mode | `think=False` | `llm.py:135` |
| Ollama daemon | reachable, version 0.40.21 | `/api/version` |
| Model present | `qwen3.5:9b` (9.0B, Q4_K_M, 262144 context) | `/api/tags` |

The values match C4.3. No contradiction with the stated configuration.

---

## 5. Existing test coverage

| Area | Tests | Result |
|---|---:|---|
| C4-focused files (`test_c43_matching`, `test_c43_evaluation`, `test_match_purpose`, `test_match_grounding`, `test_match_content`) | 92 | all passed |
| `tests/ai_intent` non-integration | 333 | passed, 9 deselected |
| Whole backend non-integration | 1518 | passed, 266 deselected |
| Integration-marked tests | 0 run | not executed in Phase 0 |
| C4.3 harness | 1 run | exit 0 |

Commands used:

```bash
cd backend
./.venv/Scripts/python.exe -B -m pytest tests/ai_intent/test_c43_matching.py \
  tests/ai_intent/test_c43_evaluation.py tests/ai_intent/test_match_purpose.py \
  tests/ai_intent/test_match_grounding.py tests/ai_intent/test_match_content.py \
  -q -p no:cacheprovider
```

Coverage exists for candidate filtering, threshold separation, grounding, purpose guard,
ambiguity, Malay concepts, plural normalisation, audit decision recording, failure
fallbacks and evaluation invariants.

### Dataset composition (verified)

| Split | N | MATCH | NO_MATCH | AMBIGUOUS | ms | en | mixed |
|---|---:|---:|---:|---:|---:|---:|---:|
| Dev | 31 | 31 | 0 | 0 | 12 | 14 | 5 |
| Second set | 23 | 17 | 4 | 2 | 8 | 13 | 2 |

All 54 requests are unique strings. There are 14 templates: 13 with a purpose, 1 legacy
without, 14 distinct ids. `travel_a` and `travel_b` are identical apart from the id.
There are 8 grounding cases.

---

## 6. Known weaknesses

1. **No independent evaluation set.** The 23-case second set shares vocabulary with the
   final lexicon. Removing the 11 second-set-only entries drops F1 from 0.909 to 0.714 and
   Malay recall from 1.000 to 0.588. This is leakage, not generalisation.
2. **Too few negatives.** Only 6 non-match cases exist in total (4 NO_MATCH + 2 AMBIGUOUS).
   A false-positive rate of 0.000 is measured on 6 cases. That number has almost no
   statistical weight.
3. **No calibration.** Model confidence was never collected from a live model, so no
   reliability diagram, ECE or Brier score can be computed today for the model path.
4. **No live evaluation.** The model path is covered only by stubs in tests.
5. **Threshold sensitivity.** `ho-en-06` scores 0.1476 against a 0.15 floor;
   `dev-inf-02` scores 0.158969 and is rejected by the two-token rule. Small text changes
   can flip several cases.
6. **No clarification outcome.** The matcher can return `MATCH`, `NO_MATCH`
   (`AMBIGUOUS_MATCH`, `NO_CONFIDENT_MATCH`, `NO_TOKEN_GROUNDING`, `BELOW_THRESHOLD`) and
   nothing else. A "requires clarification" result does not exist.
7. **No reason code on the run.** Gate 1 shows confidence, method and an explanation, but
   not the reason code. Operators cannot tell a low lexical score from low model
   confidence or an Ollama outage in the UI.
8. **Lexical limits.** Phrase matching has no word boundary; broad maps such as
   `space → room` and `chair → item` can add false overlap.
9. **No performance baseline.** No matching latency or timeout measurement exists.
10. **Stale docs elsewhere.** `docs/workflow/PROGRESS.md` still reports 1158 tests.

---

## 7. Missing capabilities

| Capability | Needed for |
|---|---|
| Separate dev / validation / independent holdout files | C4.4-A, B |
| Confusion matrix (overall and per language) | C4.4-B |
| Live Ollama runner with latency and error categories | C4.4-E |
| Confidence capture for both paths, with labels | C4.4-C |
| ECE, Brier and reliability bins | C4.4-C |
| Distribution comparison, correct vs incorrect | C4.4-C |
| Failure-mode tests: timeout, unavailable, invalid JSON, empty answer | C4.4-F |
| Concurrency and large-request checks at the matcher boundary | C4.4-G |
| Reason code exposed to the run record | C4.4-G observability |
| Documented threshold justification from a validation split only | C4.4-D |

---

## 8. Files likely to require changes

New, all inside the Workflow/AI Intent scope:

| File | Purpose |
|---|---|
| `backend/tests/ai_intent/c44_dataset.py` | dev, validation and independent holdout cases with provenance |
| `backend/tests/ai_intent/c44_evaluation.py` | metrics, confusion matrix, calibration math |
| `backend/tests/ai_intent/test_c44_evaluation.py` | invariants, leakage checks, metric floors |
| `backend/tests/ai_intent/c44_live_evaluation.py` | opt-in live Ollama runner (not collected by default) |
| `docs/workflow/C4_4_INDEPENDENT_EVALUATION.md` | dataset and metrics record |
| `docs/workflow/C4_4_CONFIDENCE_CALIBRATION.md` | calibration record or insufficiency report |
| `docs/workflow/C4_4_LIVE_OLLAMA_EVALUATION.md` | live run record |
| `docs/workflow/C4_4_PRODUCTION_READINESS.md` | safety, reliability, performance record |
| `docs/workflow/PROGRESS.md` | short C4.4 status entry |

Possible, only if evidence requires it:

| File | Condition |
|---|---|
| `backend/src/ai_intent/request_flow.py` | add `reasonCode` to `ai_decision_of` for observability |
| `backend/src/ai_intent/matcher.py` | comment or constant change, only with validation evidence |
| `dashboard/src/api/types.ts`, `RunDetail.tsx` | only if the reason code must be shown |

No change to `backend/src/audit/`, `docs/audit/`, migrations or dependencies.

---

## 9. Risks and dependencies

1. **Annotation honesty.** I can author a new dataset, but I also wrote the lexicon. A set
   authored by the implementer is not fully independent. The document must state the
   provenance, and the owner should review the labels.
2. **Small-sample calibration.** With 54 existing cases and 6 negatives, ECE and Brier are
   unstable. A credible calibration needs a larger set. If that is not built, C4.4-C must
   report insufficient evidence, not a fitted curve.
3. **Live-model nondeterminism.** Temperature 0.0 reduces but does not remove variation.
   Live results are a snapshot, not a fixed metric.
4. **Runtime override.** `get_llm_client()` reads workspace settings from the database. A
   live runner should pass explicit `AiSettings` so the result does not depend on a
   workspace row.
5. **Time and privacy.** Live runs send request text to the local daemon only. Eval output
   must not copy full prompts, and `.eval` artefacts stay out of Git.
6. **Threshold protection.** Thresholds must not move to raise coverage. Any change needs
   validation-split evidence and must keep the two floors separate.

---

## 10. Architectural contradictions and decisions needed

These are the only points that block clean implementation.

### A. "Requires clarification" has no matching outcome

Phase 1 asks for an expected result of "requires clarification". The matcher has no such
status. Ambiguous requests already return `NO_MATCH` with `AMBIGUOUS_MATCH`.

Options:

1. Record clarification as dataset metadata and score it as an ambiguity rejection
   (no production change). **Recommended.**
2. Add a new matcher status. This would change `MatchResult`, the API dry-run response and
   possibly the audit contract. It is out of scope for C4.4 and needs an approved plan.

### B. Independence of the new dataset

A dataset written by me is not independent of my own lexicon. It can still be useful as a
held-out set if the labels are written before running and the owner reviews them.

Options:

1. I author it, freeze it, then run it once; the document states "author-written, not
   independently annotated". **Recommended, with owner review.**
2. The owner supplies labels or a second annotator. Slower, stronger evidence.

### C. Calibration feasibility

With the current sample size, a fitted calibration curve would be misleading.

Options:

1. Report insufficient evidence and give the minimum sample needed. **Recommended.**
2. Expand the dataset to at least 150–200 evaluated cases first, then calibrate.

No contradiction exists with the C4.3 architecture, thresholds or audit contract. The
module boundaries stay as they are.

---

## 11. Phase 0 conclusion

- The implementation matches the C4.3 record: 0.15 and 0.20, purpose weight 4, guard 0.10,
  ambiguity 0.03, two-token minimum, content-only grounding.
- Ollama is available locally: version 0.40.21, model `qwen3.5:9b`.
- The deterministic path is well tested. The model path is not measured.
- The evidence base is too small for calibration, and the existing second set is not
  independent.
- Two product decisions are needed before Phase 1: the clarification label and the
  dataset provenance. Neither requires an architecture change.

No code was changed. Nothing was staged or committed.
