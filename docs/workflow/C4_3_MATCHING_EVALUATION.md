# C4.3 — Matching Evaluation, Confidence Calibration and Semantic Grounding

**Status:** implemented and measured; documentation corrected after independent review.
**Date:** 2026-12-13
**Branch:** `feature/ai-intent-2`
**Baseline:** C4.2 at `3661e87b` (merged upstream as `bd66c570`).
**Scope:** `backend/src/ai_intent/` and matcher/drafter tests. No database,
API, dashboard, audit or security contract changed.

> **Revision note (post-review).** An independent read-only review reproduced
> every metric in this document, but found that the 23 "held-out" cases are not
> independent of the C4.3 vocabulary change, that the catalogue counts and two
> case scores were wrong, and that the `MATCH_THRESHOLD` change also affects the
> live-model confidence gate. This revision corrects the wording, the counts and
> the case scores, and discloses the second threshold path. No measured value was
> changed, and no code, test or dataset was modified. A later follow-up (§7)
> separates the deterministic and live-model thresholds.

---

## 1. Summary

C4.3 measured the matcher before changing it. It added a fixed evaluation
dataset, measured precision, recall, F1, false positives, false negatives,
ambiguity rejection, no-match rejection and lexical score reliability, then made
four evidence-based changes:

1. a shared bilingual **concept lexicon** (`concepts.py`) for the matcher and the
   purpose-grounding check;
2. **phrase concepts** for word pairs whose meaning is not in either word
   (`time off`, `away from work`, `cooling unit`, `conference space`);
3. a fix for the plural normaliser, which turned Malay nouns ending in `s`
   (`akses`, `kursus`) into lookup misses;
4. `MATCH_THRESHOLD` from **0.2 to 0.15**, because 0.2 rejected correct matches
   that shared two or three real words.

On the development set, purpose-plus-step F1 rose from **0.591 to 0.949**. On the
second evaluation set it rose from **0.435 to 0.909**. The second set is a fixed
measurement set, **not independent held-out evidence**: its vocabulary is
represented in the final lexicon, so the 0.909 value shows fit to that set, not
production generalisation. The false-positive rate stayed at **0.000** on both
fixed sets; this is not proof of zero production false positives. Purpose
grounding on the eight hand-written paraphrase cases rose from **5/8 to 8/8**;
those cases guided the lexicon, so that is a development fit, not independent
accuracy. Purpose weight 4 and guard margin 0.10 were kept: the sweeps did not
justify a different value. Confidence is still **not calibrated**, and this
document makes no probability claim.

---

## 2. Dataset methodology

Files: `backend/tests/ai_intent/c43_dataset.py`, run with
`python -m tests.ai_intent.c43_evaluation`.

### Catalogue

The catalogue has **14 rows**: **13 rows with a purpose** and **one legacy row
without a purpose**. `travel_a` and `travel_b` are identical rows, so the 14 rows
describe 13 distinct workflow designs. The two travel rows exist to test that an
exact tie is reported as ambiguous.

| Id | Name | Purpose present |
|---|---|---|
| `leave` | Staff Leave Application | yes |
| `maintenance` | Facilities Maintenance Request | yes |
| `invoice` | Supplier Invoice Processing | yes |
| `room` | Meeting Room Booking | yes |
| `itaccess` | IT Access Request | yes |
| `onboarding` | New Employee Onboarding | yes |
| `pothole` | Road Damage Complaint | yes |
| `procurement` | Purchase Requisition Approval | yes |
| `training` | Training Registration | yes |
| `leave_report` | Leave Balance Report | yes |
| `report_maintenance` | Maintenance Report Summary | yes |
| `travel_a` | Travel Request | yes |
| `travel_b` | Travel Request (identical to `travel_a`) | yes |
| `legacy_report` | Monthly Report Generation | **no** |

Every case is routed against the whole catalogue, so the measurement includes
competing workflows, similar names and near-miss purposes. The template data is
synthetic but shaped like the real editor output: step types, descriptions,
instructions and safe configuration.

### Cases and split terminology

- **31 development cases** (`DEV_CASES`) and **23 second-set cases**
  (`HELDOUT_CASES`; the name is only a code identifier, not a claim of
  independence).
- Each case has one hand-written expected result: a template id, `NO_MATCH`
  (nothing fits) or `AMBIGUOUS` (two workflows fit equally).
- Expected results are static data. No model generates or updates them.
- Coverage: Malay, English, mixed Malay-English, informal spelling, paraphrase
  with different vocabulary, similar names with different purposes, similar
  purposes with incompatible steps, incomplete requests, ambiguous requests and
  requests with no suitable template.

### Why the 23 cases are not independent

The 23 cases were not used for the initial development split. Tuning looked at
the 31 development cases only. However, **their vocabulary is represented in the
final lexicon**: 11 concept entries added in C4.3 support only the 23 second-set
requests. Ten of them appear as words in those requests; `chair` is reached from
`chairs`:

`bill`, `settle`, `conditioning`, `bulan`, `lubang`, `mohon`, `pembelian`,
`kerusi`, `petang`, `chair`, `chairs`.

Those entries are part of the change that is measured against those requests.
Removing only those 11 entries lowers the second-set result as follows:

| Measure | As implemented | Without the 11 entries |
|---|---:|---:|
| Second-set F1 | 0.909 | 0.714 |
| Second-set Malay recall | 1.000 | 0.588 |

Seven cases then fail: `ho-en-01`, `ho-en-03`, `ho-en-06`, `ho-ms-01`,
`ho-ms-05`, `ho-ms-07` and `ho-en-02` (still misrouted to `leave_report`).

A separate check showed that removing `kerusi`, `petang`, `chairs`, `chair` and
the phrase `away from work` alone does not change the numbers, and that the
harness output is identical under five different `PYTHONHASHSEED` values. The
dependence comes from the wider set of second-set-only entries listed above.

Therefore:

- results are **reproducible measurements on a fixed dataset**;
- the second set measures fit and regression, not generalisation to new wording;
- the 0.909 F1 must not be quoted as production accuracy.

The 23 cases are kept as they are. They are still useful as a stable second set:
they catch regressions and they contain no duplicate case ids.

### Metrics

| Metric | Definition |
|---|---|
| Precision | correct template / templates named |
| Recall | correct template / cases with an expected template |
| F1 | harmonic mean of precision and recall |
| False-positive rate | template named when the correct answer was `NO_MATCH` or `AMBIGUOUS`, over those rejection cases |
| False-negative rate | `1 - recall` |
| Ambiguity rejection | ambiguous cases answered `NO_MATCH` with `AMBIGUOUS_MATCH` |
| No-match rejection | no-template cases answered `NO_MATCH` without naming a template |

A wrong template for a real case lowers precision and recall. It is not counted
as a safe rejection.

---

## 3. Baseline measurements (C4.2 code, before any C4.3 change)

The baseline was measured with the committed C4.2 tokeniser, not with current
C4.3 code. The independent review rebuilt the C4.2 tokeniser from `git HEAD` and
reproduced every baseline value below exactly.

### Overall

| Split | View | N | Precision | Recall | F1 | FP rate | FN rate |
|---|---|---|---|---|---|---|---|
| dev | C4.1 steps only | 31 | 1.000 | 0.452 | 0.622 | 0.000 | 0.548 |
| dev | C4.2 purpose + steps | 31 | 1.000 | 0.419 | 0.591 | 0.000 | 0.581 |
| second set | C4.1 steps only | 23 | 0.800 | 0.235 | 0.364 | 0.000 | 0.765 |
| second set | C4.2 purpose + steps | 23 | 0.833 | 0.294 | 0.435 | 0.000 | 0.706 |

Ambiguity rejection and no-match rejection were already 1.00.

### By language (purpose + steps)

| Split | Language | N | Precision | Recall | F1 |
|---|---|---|---|---|---|
| dev | Malay | 12 | 1.000 | 0.167 | 0.286 |
| dev | English | 14 | 1.000 | 0.571 | 0.727 |
| dev | Mixed | 5 | 1.000 | 0.600 | 0.750 |
| second set | Malay | 8 | 1.000 | 0.125 | 0.222 |
| second set | English | 13 | 0.750 | 0.429 | 0.545 |
| second set | Mixed | 2 | 1.000 | 0.500 | 0.667 |

### What the baseline showed

The matcher was safe but under-recalled, and Malay was the weakest language.
Diagnostic output showed four causes:

1. **Missing Malay vocabulary.** `bilik`, `akses`, `sistem`, `kursus`,
   `keselamatan` and similar case words had no English concept, so a correct
   Malay request shared one token with its workflow.
2. **Plural normaliser bug.** `_tokens` stemmed before the synonym lookup, so
   `akses` became `akse` and `kursus` became `kursu`. Both missed the map.
3. **No paraphrase concepts.** `time off`, `cooling unit`, `conference space`,
   `bill` and `settle` shared no token with the correct template.
4. **Threshold too high.** Many correct matches scored 0.14–0.19 because the
   weighted F1 precision divides by the template's whole token total.

Baseline purpose grounding was **5/8**. The three failures were valid
paraphrases: `away from work`, `broken cooling unit`, and `supplier bill`.

---

## 4. Malay and English results (after)

| Split | Language | N | Precision | Recall | F1 |
|---|---|---|---|---|---|
| dev | Malay | 12 | 1.000 | 0.917 | 0.957 |
| dev | English | 14 | 1.000 | 0.857 | 0.923 |
| dev | Mixed | 5 | 1.000 | 1.000 | 1.000 |
| second set | Malay | 8 | 1.000 | 1.000 | 1.000 |
| second set | English | 13 | 0.833 | 0.714 | 0.769 |
| second set | Mixed | 2 | 1.000 | 1.000 | 1.000 |

Malay second-set recall moved from 0.125 to 1.000. The Malay cases were fixed by
vocabulary coverage, not by lowering a guard: the no-match cases still reject.
As stated in §2, the vocabulary was partly written for these very requests, so
this is a fit result, not a generalisation result.

Note also that the small subset sizes make these per-language figures unstable.
Malay has 8 second-set cases, so one case moves recall by 0.125.

The remaining English errors are semantic, not vocabulary:

- `ho-en-02` "Staff member needs to be away from work for five days" matches
  `leave_report` (staff, member, day) instead of `leave`. Raw score 0.425561 with
  four shared tokens. Both workflows are about staff leave; only the request's
  intent separates them.
- `ho-en-06` "Please approve the purchase of new chairs for the office" has a
  **raw score of 0.147617** and a displayed value of `0.15`. It is just below the
  0.15 floor, so the result is a safe `NO_MATCH`, not a wrong match.
- `dev-inf-02` "cuti urgent esok, boleh approve?" is rejected by the
  **two-token minimum**, not by the score. Its raw score is **0.158969**, which
  is above 0.15, but the top candidate (`leave_report`) shares only one
  meaningful token (`leave`) with the request. Both gates are needed: a score
  alone would have accepted an unsafe match here.
- `dev-par-01` "I need time off for a family matter next week" shares one token
  (`leave`) and scores **0.1407**. It is also rejected by the two-token rule.
- `dev-par-02` "The cooling unit in our office stopped working" has a raw score
  of **0.1156**, displayed as `0.12`, and is below the floor.

---

## 5. Purpose-weight evaluation

Development and second-set F1 for each purpose weight, all other values
unchanged:

| Purpose weight | Dev F1 | Dev FP rate | Second-set F1 | Second-set FP rate |
|---|---|---|---|---|
| 1 | 0.931 | 0.000 | 0.875 | 0.000 |
| 2 | 0.931 | 0.000 | 0.875 | 0.000 |
| 3 | 0.931 | 0.000 | 0.875 | 0.000 |
| **4 (kept)** | **0.949** | **0.000** | **0.909** | **0.000** |
| 6 | 0.931 | 0.000 | 0.909 | 0.000 |

Weight 4 is the best on development and ties weight 6 on the second set. Weight 6
gains no measurable quality and makes purpose more able to dominate content, so
it was not adopted. The value remains a design choice supported by this set, not
a trained parameter.

The choice is justified from the development set alone: weight 4 is the unique
best value there. The second-set column is reported for completeness, not used
to pick the value.

---

## 6. Guard-margin evaluation

The C4.2 purpose/content guard (`PURPOSE_CONTENT_SWING`) was swept on the second
set:

| Swing | Precision | Recall | F1 |
|---|---|---|---|
| 0.03 | 0.933 | 0.824 | 0.875 |
| 0.05 | 0.938 | 0.882 | 0.909 |
| **0.10 (kept)** | **0.938** | **0.882** | **0.909** |
| 0.15 | 0.938 | 0.882 | 0.909 |
| 0.20 | 0.938 | 0.882 | 0.909 |

0.05–0.20 are indistinguishable on this dataset. 0.03 is slightly worse, which
supports keeping a margin rather than removing the guard. The margin was not
changed; the dataset does not support picking a different value inside the flat
range.

---

## 7. Matching threshold and model confidence threshold

C4.3 changed `MATCH_THRESHOLD` from `0.2` to `0.15`. That constant was used on
**two different acceptance paths**:

| Path | Use |
|---|---|
| Deterministic fallback | `match_tokens` rejects a lexical score below `MATCH_THRESHOLD` |
| Live model | `match_template` rejects a model answer whose self-reported confidence is below the same constant |

### The original shared-threshold issue

The two values are different measurements. One is a deterministic weighted F1
score between a request and template content. The other is the model's own
estimate, on an unknown scale. Because both used `MATCH_THRESHOLD`, lowering the
lexical floor from 0.20 to 0.15 also lowered the minimum accepted model
confidence from 0.20 to 0.15. That was an unintended production behaviour change
and it was not measured by the deterministic evaluation.

### The separation introduced by the follow-up

`backend/src/ai_intent/matcher.py` now defines two constants:

| Constant | Value | Used by |
|---|---:|---|
| `MATCH_THRESHOLD` | `0.15` | `match_tokens` lexical score gate |
| `MODEL_CONFIDENCE_THRESHOLD` | `0.20` | `match_template` model confidence gate |

The live-model path keeps the floor it had before C4.3. Each constant affects
only its own path. Changing one does not move the other; focused tests in
`backend/tests/ai_intent/test_c43_matching.py` prove this in both directions.

All other rules are unchanged: candidate filtering, the two-token minimum, the
0.03 ambiguity margin, the 0.10 purpose/content guard, content-only AI grounding
and the model-output validation. A model answer at or above 0.20 still needs
content support. A high confidence value cannot bypass grounding.

### What this does not establish

- the deterministic harness never calls a model;
- no live Ollama evaluation was conducted for C4.3 or for this follow-up;
- the effect of either floor on real model selection quality is **unverified**;
- the model's self-reported confidence is **not** a calibrated probability, and
  neither is the lexical score. No calibration mapping exists for either;
- the deterministic metrics in this document say nothing about live-model
  accuracy or confidence reliability.

---

## 8. Confidence calibration findings

### What the two numbers are

| Value | Method | Meaning |
|---|---|---|
| Model `confidence` | `LLM` | The model's own estimate, normalised to two decimals. Not verified, not calibrated. |
| Weighted F1 score | `TOKENS` | Deterministic lexical overlap. Not a probability. |

They are never combined or converted into one another.

### Lexical score against correctness

Matched decisions only:

| Split | Score bucket | Decisions | Correct | Accuracy |
|---|---|---|---|---|
| dev | [0.20, 0.40) | 17 | 17 | 1.00 |
| dev | [0.40, 0.60) | 5 | 5 | 1.00 |
| dev | [0.60, 0.80) | 1 | 1 | 1.00 |
| second set | [0.20, 0.40) | 7 | 7 | 1.00 |
| second set | [0.40, 0.60) | 6 | 5 | 0.83 |
| pooled | [0.20, 0.40) | 24 | 24 | 1.00 |
| pooled | [0.40, 0.60) | 11 | 10 | 0.91 |
| pooled | [0.60, 0.80) | 1 | 1 | 1.00 |
| pooled | [0.80, 1.00) | 0 | 0 | — |

Findings:

- Accuracy is **not monotonic** in the score: the one wrong decision sits in the
  higher bucket. The score ranks candidates; it is not a probability.
- Every matched decision scored below 0.60, so the dataset says nothing about
  behaviour above 0.60.
- With 36 matched decisions and 6 rejections, no calibration curve can be
  fitted. A reliability diagram or Brier score would be misleading.
- **No calibration mapping was implemented, and no score is labelled a
  probability.**
- The threshold change came from the F1/FP sweep, not from calibration.

The **LLM confidence was not calibrated or measured**: the deterministic suite
has no live model. A stub cannot measure model reliability. That remains a
separate, unverified path.

---

## 9. Purpose grounding evaluation

### Baseline behaviour

`grounded_purpose` compared raw words, so a valid paraphrase with no shared word
was dropped. Result: **5/8**.

### Change

The grounding check now uses the same `concepts.tokenise` expansion as the
matcher. A purpose and a request that use different vocabulary for the same
concept can still share a token:

| Purpose wording | Request wording | Shared concept |
|---|---|---|
| `time off` | `vacation` | `leave` |
| `away from work` | `five days off work` | `leave` |
| `broken cooling unit` | `faulty air conditioner` | `air conditioning` |
| `supplier bill` | `invoice from a vendor` | `invoice`, `payment` |

Result: **8/8**. Invented purposes and an empty purpose are still refused
(3/3 negatives correct).

### What the 8/8 does and does not mean

The eight cases were used to guide the lexicon changes. The three baseline
failures (`away from work`, `broken cooling unit`, `supplier bill`) are covered
by entries that the same change added. Therefore:

- 8/8 is a **successful fit against the development grounding set**;
- it shows that the curated concepts cover those known examples;
- it is **not** an independent held-out grounding result;
- it does **not** establish generalisation to unseen purpose paraphrases.

A paraphrase outside the concept map is still dropped. That is the intended,
safer failure.

### Why this does not let purpose validate a workflow

- Grounding still requires a real shared concept with the **user's request**.
  An invented purpose has none.
- The matcher's AI-choice grounding still uses **content-only** weights
  (`include_purpose=False`), so purpose alone cannot validate a model choice.
- The purpose/content guard is unchanged. Purpose can break a near tie; it
  cannot overturn clearly better step content.
- The check is still deterministic. No second LLM call, no embedding service and
  no new dependency were added.

---

## 10. Changes implemented

| Change | File | Reason |
|---|---|---|
| Shared bilingual concept lexicon, word and phrase entries | `backend/src/ai_intent/concepts.py` (new) | Baseline failures were vocabulary and phrase gaps |
| Raw word looked up before the plural normaliser | `backend/src/ai_intent/concepts.py` | `akses`/`kursus` became `akse`/`kursu` and missed the map |
| Matcher tokeniser uses the shared lexicon | `backend/src/ai_intent/matcher.py` | Same evidence for matching and grounding |
| Purpose grounding uses the shared lexicon | `backend/src/ai_intent/drafter.py` | 5/8 to 8/8 on the grounding development set |
| `MATCH_THRESHOLD` 0.2 → 0.15 | `backend/src/ai_intent/matcher.py` | 0.2 rejected correct 2–3 word matches; 0.15 improved F1 on both fixed sets with zero measured false positives |
| Deterministic dataset and harness | `backend/tests/ai_intent/c43_dataset.py`, `c43_evaluation.py` (new) | Reproducible measurement |
| C4.3 tests | `test_c43_matching.py`, `test_c43_evaluation.py` (new) | Behaviour and fixed-set quality floors |
| Threshold assertion updated | `test_match_grounding.py` | It asserted the old 0.2 value |

Unchanged on purpose: purpose weight 4, guard swing 0.10, ambiguity margin 0.03,
two-shared-token rule, candidate filter, purpose/content guard order,
content-only AI grounding, template lifecycle, approval and execution gates.

### Implementation findings versus evaluation findings

**Implementation findings (verified by reading the code and running the
focused tests):**

- one shared bilingual lexicon is used by the matcher and by grounding;
- Malay plural normalisation no longer truncates `akses` and `kursus` before the
  concept lookup;
- purpose alone cannot ground an AI choice;
- the deterministic floor is 0.15 and the model confidence floor is 0.20, as
  separate constants (§7);
- C4.1 and C4.2 guards (IDF, weighted F1, candidate filter, two-token rule,
  ambiguity margin, purpose/content guard) are retained.

**Evaluation findings (measurements on fixed, hand-built sets):**

- reproducible before-and-after metrics on the development set;
- reproducible before-and-after metrics on the second set, with the vocabulary
  overlap described in §2;
- grounding fit on 8 development cases;
- confidence is not calibrated and model reliability is unmeasured.

A passing implementation check is **not** proof of production routing accuracy.
The evaluation sets are small, synthetic and partly fitted.

---

## 11. Before and after

### Overall (purpose + steps)

| Split | Precision before | Precision after | Recall before | Recall after | F1 before | F1 after |
|---|---|---|---|---|---|---|
| dev | 1.000 | 1.000 | 0.419 | 0.903 | 0.591 | 0.949 |
| second set | 0.833 | 0.938 | 0.294 | 0.882 | 0.435 | 0.909 |

The second-set gain is a fit result. The development gain is also measured on
the set used for tuning, so it is an in-sample result.

### Steps only (C4.1 view)

| Split | Precision before | Precision after | Recall before | Recall after | F1 before | F1 after |
|---|---|---|---|---|---|---|
| dev | 1.000 | 1.000 | 0.452 | 0.839 | 0.622 | 0.912 |
| second set | 0.800 | 0.929 | 0.235 | 0.765 | 0.364 | 0.839 |

The steps-only "after" includes the concept lexicon and the threshold. The
purpose view still beats the steps-only view on both fixed sets, so the C4.2
purpose value is measurable, not assumed.

### Safety

| Measure | Before | After |
|---|---|---|
| False-positive rate (dev / second set) | 0.000 / 0.000 | 0.000 / 0.000 |
| Ambiguity rejection | 1.00 | 1.00 |
| No-match rejection | 1.00 | 1.00 |
| Purpose grounding (development set) | 5/8 | 8/8 |

A higher match rate alone would not be an improvement. Here the match rate rose
while precision stayed high, the measured false-positive rate stayed zero, and
both rejection measures stayed at 1.00.

This is evidence about 54 fixed cases. It is **not** proof of zero production
false positives. Real traffic can contain wording, templates and edge cases that
this set does not.

---

## 12. Tests

| Command | Result |
|---|---|
| `pytest tests/ai_intent/test_c43_matching.py tests/ai_intent/test_c43_evaluation.py -q` | **41 passed** (31 before the follow-up tests) |
| `pytest tests/ai_intent -m "not integration" -q` | **333 passed, 9 deselected** |
| `pytest tests/ai_intent tests/workflow -m "not integration" -q` | **578 passed, 209 deselected** |
| Full backend `pytest tests` with `CASE_TEST_ADMIN_URL` | **1770 passed, 0 failed (127.73 s)**, before the follow-up tests |
| Dashboard `npm test -- --run` | **202 passed in 24 files** |
| Dashboard `npm run build` | **exit 0** (one pre-existing >500 kB chunk warning) |

The independent review re-ran the two C4.3 files (31 passed at that time; 41
after the follow-up tests) and seven related matcher/drafter files (121 passed),
and ran the evaluation harness under five `PYTHONHASHSEED` values with identical
output. The follow-up changed no evaluation metric.

The deterministic tests stub or omit the model. Live Ollama behaviour is not
tested and is not claimed.

---

## 13. Known limitations

1. **Confidence is not calibrated.** Neither the lexical score nor the model's
   self-reported confidence is a probability.
2. **No live Ollama evaluation.** Model choice, model confidence and model
   reliability are unmeasured.
3. **Small dataset.** 54 routing cases and 8 grounding cases. There is no second
   annotator, so label agreement is not measured. The intervals are wide.
4. **One annotator.** The labels are hand-written by the implementer.
5. **The lexicon is curated.** It does not provide general semantic
   understanding.
6. **Informal misspellings are not handled.** `cmne`, `utk` and similar forms
   rely on the coincidental English words in the request.
7. **The two-token rule rejects some legitimate short requests.** `dev-par-01`
   and `dev-inf-02` fail for this reason.
8. **The `leave_report` versus `leave` confusion remains.** `ho-en-02` is routed
   to `leave_report` because both workflows mention staff leave and days.
9. **The threshold is not validated against production traffic.** 0.15 is the
   best value on this fixed set. `ho-en-06` sits at 0.1476, so real requests near
   the boundary can flip. It must be watched against real no-match traffic.
10. **The second evaluation set contains vocabulary represented in the final
    lexicon.** 11 entries support only those 23 requests: ten appear as words,
    and `chair` is reached from `chairs`. Without them, second-set F1 is 0.714
    and Malay recall is 0.588.
11. **The eight grounding cases influenced lexicon development.** 8/8 is a fit
    result, not independent accuracy.
12. **Phrase and concept maps can create false overlap.** Phrase matching uses a
    substring test with no word boundary, so `holiday office` contains
    `day off`. Broad maps such as `space → room`, `chair → item` and
    `masuk → access` can also add overlap. Each lexicon addition needs a
    regression run.
13. **Synthetic templates.** The catalogue is realistic but not production data.
    Real templates can contain vocabulary this set does not.
14. **No dashboard or API change.** The confidence string contract and `method`
    field are unchanged.
15. **Purpose weight and guard margin are design choices.** Weight 4 and swing
    0.10 are supported by this set, not trained or calibrated values.

---

## 14. Exact changed files

- `backend/src/ai_intent/concepts.py` (new)
- `backend/src/ai_intent/matcher.py`
- `backend/src/ai_intent/drafter.py`
- `backend/tests/ai_intent/c43_dataset.py` (new)
- `backend/tests/ai_intent/c43_evaluation.py` (new)
- `backend/tests/ai_intent/test_c43_matching.py` (new)
- `backend/tests/ai_intent/test_c43_evaluation.py` (new)
- `backend/tests/ai_intent/test_match_grounding.py`
- `docs/workflow/C4_3_MATCHING_EVALUATION.md` (this file)

No file in `backend/src/audit/` or `docs/audit/` was changed. No migration, API
route, permission, audit event, approval gate or dashboard file was changed.
No dependency was added.

---

## 15. Corrections made in this revision

| First version | Corrected version |
|---|---|
| "23 held-out cases"; "heldout was run once" | 23 **second-set** cases; vocabulary overlap stated; not independent evidence |
| "12 templates with a purpose, 13 rows" | **13 rows with a purpose, 14 rows total**; 13 distinct designs |
| `ho-en-06` "scores 0.1499" | raw score **0.147617**, displayed `0.15` |
| `dev-inf-02` "scores 0.14 for leave" | raw score **0.158969**, top candidate `leave_report`, rejected by the **two-token rule** |
| Threshold change described as fallback-only | both paths disclosed: deterministic score gate and live-model confidence gate |
| One shared constant on both paths | follow-up adds `MODEL_CONFIDENCE_THRESHOLD = 0.20`; the paths are now independent (§7) |
| 8/8 grounding presented as an accuracy result | 8/8 is a **fit** on the development grounding set, not independent accuracy |
| "zero false positives" | zero on 54 fixed cases, not proof of zero production false positives |

The measured values themselves were not changed. The independent review
reproduced all of them.
