# C4.4 — Live Ollama Evaluation

**Date:** 2026-12-13
**Runner:** `backend/tests/ai_intent/c44_live_evaluation.py`
**Result:** 124 real model calls, 0 model errors, 0 fabricated template ids.

This is a real integration run against the local Ollama daemon. It is not a mocked test.

---

## 1. Environment

| Item | Value |
|---|---|
| Ollama version | 0.40.21 |
| Model | `qwen3.5:9b` (9.0B, Q4_K_M, digest `56671c2a…a3c90`) |
| Host | `http://127.0.0.1:11434` (default; no `OLLAMA_*` override set) |
| Request timeout | 60 s |
| Temperature | 0.0 |
| Thinking mode | off (`think=False`) |
| Client | shared `LlmClient`, explicit `AiSettings` so a workspace row cannot change the model mid-run |
| Dataset | `c44-1.0`, 62 cases per split |
| Runs | validation (calibration), then holdout (final, once) |

No model was downloaded, replaced or removed. No production environment variable was
changed.

---

## 2. Results

### 2.1 Final holdout

| Split | N | Accuracy | Precision | Recall | F1 | FP rate | FN rate | Coverage | No-match | Ambiguity | Clarify |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| overall | 62 | 0.823 | 0.946 | 0.833 | 0.886 | 0.100 | 0.167 | 0.597 | 1.00 | 0.00 | 1.00 |
| Malay | 19 | 0.789 | 1.000 | 0.786 | 0.880 | 0.000 | 0.214 | 0.579 | 1.00 | 0.00 | 1.00 |
| English | 29 | 0.828 | 0.941 | 0.842 | 0.889 | 0.100 | 0.158 | 0.586 | 1.00 | 0.00 | 1.00 |
| Mixed | 14 | 0.857 | 0.889 | 0.889 | 0.889 | 0.200 | 0.111 | 0.643 | 1.00 | 0.00 | 1.00 |

Confusion (holdout):

| Expected | Correct template | Wrong template | Rejected, right reason | Rejected, other reason |
|---|---:|---:|---:|---:|
| MATCH (42) | 35 | 0 | — | 7 |
| NO_MATCH (12) | — | 0 | 12 | — |
| AMBIGUOUS (4) | — | 2 | 0 | 2 |
| CLARIFY (4) | — | 0 | 4 | — |

### 2.2 Validation (calibration run)

| Split | N | Accuracy | Precision | Recall | F1 | FP rate | FN rate |
|---|---:|---:|---:|---:|---:|---:|---:|
| overall | 62 | 0.806 | 1.000 | 0.810 | 0.895 | 0.000 | 0.190 |
| Malay | 19 | 0.737 | 1.000 | 0.714 | 0.833 | 0.000 | 0.286 |
| English | 29 | 0.828 | 1.000 | 0.842 | 0.914 | 0.000 | 0.158 |
| Mixed | 14 | 0.857 | 1.000 | 0.889 | 0.941 | 0.000 | 0.111 |

The validation run used the same frozen dataset and configuration. It was not used to
change any threshold.

---

## 3. Latency and reliability

| Run | Mean | p50 | p90 | p95 | Max |
|---|---:|---:|---:|---:|---:|
| validation | 2.315 s | 2.178 s | 2.733 s | 3.060 s | 4.254 s |
| holdout | 2.341 s | 2.271 s | 2.807 s | 3.007 s | 3.240 s |

- Model decisions: **62/62** in both runs.
- Token fallbacks: **0**.
- Model errors (timeout, unavailable, malformed, empty): **0**.
- Refusals with `NO_CONFIDENT_MATCH`: 22 (validation), 21 (holdout).
- Refusals with `NO_TOKEN_GROUNDING`: 6 (validation), 4 (holdout).
- The model never named an id outside the candidate list.
- The model never bypassed `NO_TOKEN_GROUNDING`.
- No workflow instance was created by the runner.

The deterministic path, measured separately over 558 calls on the full 186-case set:
mean **5.8 ms**, p50 5.25 ms, p95 8.96 ms, max 32.36 ms.

---

## 4. Failure behaviour (stub tests, `test_c44_safety.py`)

These are not live failures. They prove what the production code does when the live
environment fails.

| Scenario | Result |
|---|---|
| Timeout | falls back to the deterministic result, or NO_MATCH |
| Ollama unavailable | NO_MATCH; no template is invented |
| Invalid JSON | falls back |
| Empty answer | falls back |
| Hallucinated template id | id is refused; baseline decides |
| Confidence below 0.20 | NO_MATCH with `BELOW_THRESHOLD` |
| High confidence, no grounding | NO_MATCH with `NO_TOKEN_GROUNDING` |
| Inactive template named | never selected |
| Archived template named | never selected |
| Empty or whitespace request | NO_MATCH, no exception |
| Very long request | bounded prompt, no exception |
| 20 concurrent identical requests | identical results |

16 tests, all passed.

---

## 5. Findings

1. **The model is accurate on this set.** F1 0.886, precision 0.946, no misroute among
   the 42 true-match holdout cases.
2. **The model does not say "unsure".** Every answer reports `0.95`, so confidence is not
   a usable signal. See the calibration document.
3. **The model broke an intentional tie.** For the two identical travel rows, the model
   chose `travel_a` in 2 of 4 ambiguous holdout cases. This was measured before the fix.
   A post-measurement guard now refuses a choice whose content is identical to another
   candidate. The holdout was not rerun, so the table above still shows the pre-fix run.
4. **Malay is handled better by the model than by the fallback** (F1 0.880 vs 0.571), but
   the sample is 19 cases.
5. **A snapshot, not a guarantee.** Temperature 0.0 reduces variation; it does not prove
   that a rerun gives identical answers. This document reports one validation run and one
   holdout run.

---

## 6. Reproduction

```bash
cd backend
./.venv/Scripts/python.exe -B -m tests.ai_intent.c44_live_evaluation --split validation
./.venv/Scripts/python.exe -B -m tests.ai_intent.c44_live_evaluation --split holdout
```

The runner prints latencies, error categories, metrics and calibration bins, and never
writes request text. Add `--out <path>` only if a local record is needed; the path should
stay outside Git.

The model must exist locally. If it does not, the runner reports the failure category and
does not substitute a mock.
