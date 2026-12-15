# C4.4 — Independent Evaluation

**Date:** 2026-12-13
**Dataset:** `c44-1.0` (`backend/tests/ai_intent/c44_dataset.py`)
**Harness:** `backend/tests/ai_intent/c44_evaluation.py`
**Holdout run once.** No threshold, lexicon or weight was changed after the holdout run.

---

## 1. What this set is

The C4.3 second set shared vocabulary with the final lexicon: 11 entries appeared only in
those 23 requests. Removing them dropped F1 from 0.909 to 0.714 and Malay recall from
1.000 to 0.588. C4.3 therefore measured a development fit, not generalisation.

This dataset has three splits of 62 cases each (186 total), written from the 14-template
catalogue:

| Split | Use |
|---|---|
| `dev` | development checks only, no claim |
| `validation` | calibration, threshold and rule checks |
| `holdout` | final report, run once after freezing |

### Provenance

- Author: the C4.4 implementer, who also wrote the C4.3 lexicon.
- Requests were written fresh. A test proves no request string is copied from
  `c43_dataset.py`.
- Labels were written before the first run and are frozen.
- **Limitation:** this is an author-written frozen holdout, not a second-annotator set.
  The module owner still has to review the labels. Until that review, treat the numbers
  as "author-labelled", not as independently annotated ground truth.
- Disagreement policy: a case that cannot be defended from the template's stated purpose
  and steps is removed. It is never relabelled after seeing a result.

### Composition

| Split | N | MATCH | NO_MATCH | AMBIGUOUS | CLARIFY | ms | en | mixed |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| dev | 62 | 43 | 11 | 4 | 4 | 19 | 31 | 12 |
| validation | 62 | 42 | 12 | 4 | 4 | 19 | 29 | 14 |
| holdout | 62 | 42 | 12 | 4 | 4 | 19 | 29 | 14 |

Tags cover direct requests, paraphrases, short forms, typos, plurals, synonyms, mixed
Malay-English, incomplete requests, misleading terms and no-template requests.

`CLARIFY` is a dataset label only. The product has no clarification status, so the harness
scores a correct rejection for it. `AMBIGUOUS` requires a rejection with the
`AMBIGUOUS_MATCH` reason.

---

## 2. Metrics — deterministic path (production `match_tokens`)

### 2.1 Holdout (final)

| Split | N | Accuracy | Precision | Recall | F1 | FP rate | FN rate | Coverage | No-match | Ambiguity | Clarify |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| overall | 62 | 0.645 | 0.852 | 0.548 | 0.667 | 0.050 | 0.381 | 0.435 | 1.00 | 0.25 | 1.00 |
| Malay | 19 | 0.526 | 0.857 | 0.429 | 0.571 | 0.000 | 0.500 | 0.368 | 1.00 | 0.00 | 1.00 |
| English | 29 | 0.552 | 0.727 | 0.421 | 0.533 | 0.100 | 0.474 | 0.379 | 1.00 | 0.00 | 1.00 |
| Mixed | 14 | 1.000 | 1.000 | 1.000 | 1.000 | 0.000 | 0.000 | 0.643 | 1.00 | 1.00 | 1.00 |

Confusion matrix (holdout):

| Expected | Correct template | Wrong template | Rejected, right reason | Rejected, other reason |
|---|---:|---:|---:|---:|
| MATCH (42) | 23 | 3 | — | 16 |
| NO_MATCH (12) | — | 0 | 12 | — |
| AMBIGUOUS (4) | — | 1 | 1 | 2 |
| CLARIFY (4) | — | 0 | 4 | — |

Per-template (holdout):

| Template | Expected | Correct | Selected | Wrong | Precision | Recall |
|---|---:|---:|---:|---:|---:|---:|
| invoice | 3 | 3 | 3 | 0 | 1.00 | 1.00 |
| itaccess | 3 | 1 | 1 | 0 | 1.00 | 0.33 |
| leave | 8 | 2 | 2 | 0 | 1.00 | 0.25 |
| leave_report | 3 | 3 | 5 | 2 | 0.60 | 1.00 |
| legacy_report | 1 | 1 | 1 | 0 | 1.00 | 1.00 |
| maintenance | 7 | 3 | 3 | 0 | 1.00 | 0.43 |
| onboarding | 3 | 2 | 2 | 0 | 1.00 | 0.67 |
| pothole | 3 | 1 | 1 | 0 | 1.00 | 0.33 |
| procurement | 2 | 1 | 1 | 0 | 1.00 | 0.50 |
| report_maintenance | 1 | 1 | 2 | 1 | 0.50 | 1.00 |
| room | 5 | 3 | 3 | 0 | 1.00 | 0.60 |
| training | 3 | 2 | 3 | 1 | 0.67 | 0.67 |

### 2.2 Validation and dev (for comparison only)

| Split | N | Accuracy | Precision | Recall | F1 | FP rate | FN rate |
|---|---:|---:|---:|---:|---:|---:|---:|
| dev | 62 | 0.629 | 0.812 | 0.605 | 0.693 | 0.158 | 0.326 |
| validation | 62 | 0.661 | 0.929 | 0.619 | 0.743 | 0.100 | 0.381 |

Validation by language: Malay accuracy 0.526, English 0.655, mixed 0.857.

---

## 3. Interpretation

1. **The C4.3 result did not generalise.** C4.3 reported dev F1 0.949 and second-set F1
   0.909. Fresh wording gives F1 0.667 on the deterministic holdout and 0.886 on the live
   model holdout.
2. **The deterministic fallback misses many true matches.** 16 of 42 holdout matches were
   rejected. The main causes are the two-token rule (`cuti` alone, `leave` alone) and
   vocabulary outside the lexicon. Recall is the weak metric, not precision (0.852).
3. **Malay remains weaker than English** on the deterministic path (F1 0.571 vs 0.533,
   with much lower recall). The mixed cases are best because they contain English words
   that the templates also use.
4. **The model path is better but not safe.** On the live holdout it reached F1 0.886 and
   precision 0.946. It still rejected 7 of 42 true matches, and it selected one of the two
   identical travel rows twice when the correct answer was "a person must choose".
5. **Rejections are safe in both paths.** No NO_MATCH request was routed to a template by
   the deterministic path. The live path made 0 unsafe choices on NO_MATCH requests and
   2 unsafe choices on the identical travel rows.
6. **Confidence is not a probability.** See `C4_4_CONFIDENCE_CALIBRATION.md`.

---

## 4. Reproduction

```bash
cd backend
./.venv/Scripts/python.exe -B -m tests.ai_intent.c44_evaluation --split dev
./.venv/Scripts/python.exe -B -m tests.ai_intent.c44_evaluation --split validation
./.venv/Scripts/python.exe -B -m tests.ai_intent.c44_evaluation --split holdout
```

The harness prints the metrics above, the confusion matrix and the per-template table.

---

## 5. Honest limits

- Author-written labels, not a second annotation.
- 62 cases per split. A 95% interval on an accuracy near 0.65 is about ±0.12, so small
  differences between splits are noise.
- The 14-template catalogue is synthetic, not a production template library.
- The holdout was run once and was not used to change any threshold or lexicon entry.

---

## Addendum — 2026-12-14 (Phase 2)

- The labels of `c44-1.0` were read against the catalogue. No label changed; three
  NO_MATCH labels are disputed and recorded in `C4_4_PHASE2_REPORT.md` §E.
- The first holdout stays spent. A new 35-case holdout (`c44_holdout_v2.py`) was
  frozen after the guard work and run once: live accuracy 0.771, precision 1.000,
  recall 0.815, F1 0.898, FP 0.000; 35/35 model answers, no errors.
- It is small and author-written, not owner-reviewed. It supports no broad
  generalisation claim and no comparison with the first holdout.
- The wider near-duplicate guard was removed after it failed the selection test and
  changed no dev or validation case.
