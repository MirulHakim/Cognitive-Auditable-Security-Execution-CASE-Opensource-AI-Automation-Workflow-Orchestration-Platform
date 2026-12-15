# C4.4 — Confidence Calibration

**Date:** 2026-12-13
**Verdict:** the lexical score is a similarity value, not a probability. The model's
self-reported confidence is a constant (0.95) in every live run. **No calibration curve can
be fitted from this evidence.** No threshold was changed.

---

## 1. What each number is

| Value | Produced by | Range seen | Meaning |
|---|---|---|---|
| Lexical confidence | weighted F1 in `match_tokens` | 0.15–0.55 | overlap between request and template text |
| Model confidence | the model's own JSON `confidence` | 0.95 only | the model's unsupported self-estimate |

The two are never combined. `MATCH_THRESHOLD = 0.15` gates the first.
`MODEL_CONFIDENCE_THRESHOLD = 0.20` gates the second. The floors stay separate.

---

## 2. Lexical score calibration

Selected (matched) decisions only, dev + validation, 60 decisions:

| Confidence bin | Decisions | Mean confidence | Accuracy | Gap |
|---|---:|---:|---:|---:|
| [0.15, 0.30) | 43 | 0.220 | 0.814 | 0.594 |
| [0.30, 0.50) | 15 | 0.342 | 1.000 | 0.658 |
| [0.50, 0.70) | 2 | 0.550 | 1.000 | 0.450 |
| [0.70, 0.90) | 0 | — | — | — |
| [0.90, 1.00) | 0 | — | — | — |

- **ECE: 0.605**
- **Brier: 0.473**
- Overconfident false positives (confidence ≥ 0.50 and wrong): **0**
- Underconfident correct matches (confidence < 0.30 and correct): **35**

The score is **underconfident**: correct matches often score 0.20–0.30. The bins are also
sparse above 0.30, so ECE is dominated by one bin.

For comparison, the same measurement on the C4.3 54-case set gives ECE 0.668 and Brier
0.490. The new set reproduces the same behaviour.

### Conclusion

Do not present the lexical score as a probability. Do not fit Platt or isotonic scaling to
it: the shape is monotone-safe but the sample is small and the result would be a mapping
from a similarity score to a set-specific accuracy, not a stable probability.

---

## 3. Model confidence calibration

Live Ollama, `qwen3.5:9b`, 124 matched decisions over validation and holdout:

| Run | Matched decisions | Confidence values | Accuracy | ECE | Brier |
|---|---:|---|---:|---:|---:|
| validation | 34 | all 0.95 | 1.000 | 0.050 | 0.003 |
| holdout | 37 | all 0.95 | 0.946 | 0.004 | 0.051 |

The table looks well calibrated only because every value sits in one bin and the accuracy
happens to be near 0.95. There is **no discriminative signal**: a wrong choice and a right
choice both report 0.95.

Consequences:

1. `MODEL_CONFIDENCE_THRESHOLD = 0.20` never binds in practice. The lowest observed value
   is 0.95.
2. Platt scaling or isotonic regression on one constant input would return a constant. Any
   fitted "calibration" would be an artefact, not evidence.
3. The gate cannot protect against an overconfident wrong answer. Grounding and the
   candidate filter are the effective controls.

### Evidence needed before calibration is possible

- Model confidence must vary. The prompt or the output schema should ask for a justified
  score, and the model must actually use the range.
- At least about 100 matched decisions per confidence bin before an ECE is meaningful. With
  three or four usable bins, that is 300–400 matched cases.
- A held-out set that is not used for prompt or threshold tuning.

Until then, C4.4-C is reported as **insufficient evidence**, not as a calibrated result.

---

## 4. Threshold justification (validation only)

Deterministic path, validation split, `MATCH_THRESHOLD` sweep:

| Threshold | Accuracy | Precision | Recall | F1 | FP rate | FN rate |
|---:|---:|---:|---:|---:|---:|---:|
| 0.10 | 0.661 | 0.897 | 0.619 | 0.732 | 0.100 | 0.357 |
| 0.12 | 0.661 | 0.897 | 0.619 | 0.732 | 0.100 | 0.357 |
| **0.15** | **0.661** | **0.929** | **0.619** | **0.743** | **0.100** | **0.381** |
| 0.18 | 0.613 | 0.957 | 0.524 | 0.677 | 0.050 | 0.476 |
| 0.20 | 0.565 | 0.950 | 0.452 | 0.613 | 0.050 | 0.548 |
| 0.25 | 0.484 | 0.933 | 0.333 | 0.491 | 0.050 | 0.667 |

`0.15` gives the best validation F1. Lower values only trade precision for the same recall.
Higher values lose recall faster than they gain precision. The C4.3 value is supported by
this independent validation split, so it is **not changed**.

Two-token minimum, same split:

| `MIN_SHARED_TOKENS` | Accuracy | Precision | Recall | F1 | FP rate |
|---:|---:|---:|---:|---:|---:|
| 1 | 0.677 | 0.844 | 0.643 | 0.730 | 0.100 |
| **2** | 0.661 | 0.929 | 0.619 | **0.743** | 0.100 |
| 3 | 0.532 | 1.000 | 0.405 | 0.576 | 0.000 |

Two tokens gives the best F1 and much better precision than one. It is retained.

The holdout was not used to pick either value.

---

## 5. What this means for use

- A lexical `0.30` is not "30% likely correct". On this data it was correct 15 of 15
  times, but that is a small sample and a fixed template set.
- A model `0.95` is not 95% reliable. On the holdout, 2 of 37 such choices were wrong.
- Report confidence as "the matcher's score" and keep the decision with the human gate.

---

## Addendum — 2026-12-14 (Phase 2)

- Source confirmed: `confidence` is the model's own JSON estimate requested by the
  prompt; a missing or invalid value falls back to the lexical score.
- 35/35 fresh live answers returned 0.95, matching the earlier 124 calls.
- Ollama does return token logprobs (top-level field), but the probability of the
  chosen `templateId` tokens was 0.960–0.999 in four probes. The model is saturated
  on its own answer, so this is not a usable correctness signal either.
- No Platt or isotonic fit, no threshold change, and no production code change.
  Recommendation: stop describing 0.95 as a probability in UI and docs; that needs
  a separate approved change.
