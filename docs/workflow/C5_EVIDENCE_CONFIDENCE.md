# C5 — Evidence-based matching confidence and calibration

Date: 2026-12-15

## What changed

Before C5, the confidence reported for a model-chosen match was the model's own
estimate. In live runs that estimate was almost constant (0.95 in every call of
the earlier C4.4 checks; 0.92 or 0.95 in this run), so the reported score did not
vary with the evidence.

The matching prompt is unchanged. For a model-chosen match, the reported
`confidence` is now computed from matching evidence that the keyword scorer
already measures. The model's own estimate stays beside it in
`modelConfidence` (`MatchResult.model_confidence`).

Formula (all parts in 0..1, weights fixed before the first run):

| Part | Meaning | Weight |
| --- | --- | --- |
| fit | Chosen template's weighted word overlap with the request (same lexical F1 as the keyword path) | 0.5 |
| terms | Matched request terms in the template's own content (purpose excluded): `shared / (shared + 2)` | 0.3 |
| margin | Lead of the chosen template over the next best candidate: `min(1, margin / 0.20)`, or 1.0 when there is no other candidate | 0.2 |

`score = 0.5 * fit + 0.3 * terms + 0.2 * margin`, rounded to two decimals.

Where the score comes from (`confidenceBasis`):

| Decision | Basis | `confidence` |
| --- | --- | --- |
| Model chose a template and it was accepted | `MATCHING_EVIDENCE` | evidence score |
| Model named no template, or refused below its floor | `MODEL_ESTIMATE` | model estimate |
| Keyword path (no model, or model call failed) | `LEXICAL_SIMILARITY` | lexical similarity |

`scoreMargin` (payload field `scoreMargin`, decision field `scoreMargin`) carries
the chosen template's lead over the next best candidate when the basis is
`MATCHING_EVIDENCE`; it is null on the other paths.

The reported confidence is display and measurement only. No gate reads it:

* `MATCH_THRESHOLD = 0.15` — unchanged.
* `MODEL_CONFIDENCE_THRESHOLD = 0.20` — unchanged, still gates the model's own estimate.
* `MIN_SHARED_TOKENS = 2` — unchanged (grounding).
* `AMBIGUITY_MARGIN = 0.03` — unchanged (keyword ranking, duplicate-content guard).

A unit test proves the score is not a gate: a grounded model match with evidence
score 0.18 (below the model floor) is still accepted because the model estimate
is at its 0.20 floor.

## Labelled test set

`backend/tests/ai_intent/confidence_dataset.py`, version `c5-1.0`, frozen on
2026-12-15 before the first live run.

* 104 hand-written requests over the 14 catalogue templates reused from
  `c43_dataset.TEMPLATES`.
* Labels: 84 `MATCH` (12 matchable templates, at least 4 each), 12 `NO_MATCH`,
  4 `AMBIGUOUS` (the two identical travel rows), 4 `CLARIFY`.
* Languages: 36 Malay, 36 English, 12 mixed, plus negatives in ms/en/mixed.
* Provenance: written by the C5 implementer. No request is copied from C4.3 or
  C4.4; a test enforces this. Labels were not changed after the run. This is an
  author-written frozen set, not a second-annotator set.

## How calibration was measured

Harness: `backend/tests/ai_intent/confidence_evaluation.py`.
Live runner: `backend/tests/ai_intent/confidence_live_evaluation.py`.

* Bins cover 0..1 in steps of 0.2 (the evidence score can be below 0.15).
* ECE = count-weighted mean gap between mean confidence and accuracy.
* Brier = mean squared error of the score against the 0/1 correctness label.
* Rejections are not scored for calibration; correctness follows the expected
  outcome. Only accepted template selections enter the calibration table.
* The harness calls the real `matcher.match_template`; no formula changes.

Reproduce:

```
cd backend
./.venv/Scripts/python.exe -B -m pytest tests/ai_intent/test_confidence_evidence.py tests/ai_intent/test_confidence_evaluation.py
./.venv/Scripts/python.exe -B -m tests.ai_intent.confidence_live_evaluation --timeout 60
```

## Live run results

Model `qwen3.5:9b`, temperature 0.0, timeout 60 s, one run, 104 cases.
No model errors, no keyword fallbacks (104 LLM decisions).
Mean latency 3.30 s, max 15.37 s.

Decision accuracy: 91 / 104 correct (87.5%).

| Expected outcome | Total | Correct | Selected a template |
| --- | --- | --- | --- |
| MATCH | 84 | 74 | 74 |
| NO_MATCH | 12 | 12 | 0 |
| AMBIGUOUS | 4 | 1 | 0 |
| CLARIFY | 4 | 4 | 0 |

* Every admitted match was correct: precision 74 / 74 = 1.00, recall 74 / 84 = 0.88.
* 10 MATCH cases were rejected: 4 `NO_CONFIDENT_MATCH`, 6 `NO_TOKEN_GROUNDING`.
  None was sent to a wrong template.
* 3 of 4 AMBIGUOUS cases were rejected as no match for another reason
  (`NO_CONFIDENT_MATCH` / `NO_TOKEN_GROUNDING`), not `AMBIGUOUS_MATCH`; the
  outcome is safe but the reason text is not the duplicate-row reason.

### Evidence score (74 accepted LLM matches)

The score varies: 38 distinct two-decimal values from 0.11 to 0.78
(mean confidence about 0.38). The old model estimate had only two values
(0.92 once, 0.95 otherwise).

| Bin | Count | Mean confidence | Accuracy | Gap |
| --- | --- | --- | --- | --- |
| 0.0–0.2 | 9 | 0.143 | 1.000 | 0.857 |
| 0.2–0.4 | 28 | 0.276 | 1.000 | 0.724 |
| 0.4–0.6 | 31 | 0.483 | 1.000 | 0.517 |
| 0.6–0.8 | 6 | 0.653 | 1.000 | 0.347 |
| 0.8–1.0 | 0 | — | — | — |

ECE = 0.6228, Brier = 0.4124.

By language (all accepted matches were correct in each language):

| Language | Records | ECE | Brier |
| --- | --- | --- | --- |
| ms | 31 | 0.6697 | 0.4689 |
| en | 32 | 0.5981 | 0.3849 |
| mixed | 11 | 0.5627 | 0.3329 |

### Keyword path on the same set (reference, unchanged code)

56 selections, 55 correct (98.2%), 28 distinct values from 0.15 to 0.68.
ECE = 0.7029, Brier = 0.5212.

| Bin | Count | Mean confidence | Accuracy |
| --- | --- | --- | --- |
| 0.0–0.2 | 12 | 0.175 | 1.000 |
| 0.2–0.4 | 34 | 0.261 | 0.971 |
| 0.4–0.6 | 9 | 0.443 | 1.000 |
| 0.6–0.8 | 1 | 0.680 | 1.000 |
| 0.8–1.0 | 0 | — | — |

## Reading of the result

* The new score varies with evidence and is strictly lower than the old
  constant estimate. It does not overstate confidence on this set.
* It is strongly **underconfident**: every accepted match was correct, while the
  mean evidence score was about 0.38. ECE is high mainly because the score caps
  low for short requests and because no accepted match was wrong (accuracy 1.0
  in every non-empty bin).
* The same underconfidence appears on the keyword path (ECE 0.7029, Brier
  0.5212), so this is not introduced by the evidence formula alone.
* This set cannot show how the score behaves on wrong matches: there were none
  among the accepted ones. A larger, more varied set is needed before any score
  can be called calibrated.

## Threshold decision

No threshold changed. The evidence score is not calibrated on this sample
(ECE 0.62, no observed wrong matches), so lowering a gate to use it would be
unjustified. The old rules still decide matches; the evidence score is shown to
the approver beside the model estimate and the template fit.

## Limits

* One model, one temperature, one run; the model values varied only once
  (0.92) on this set.
* Author-written labels, one author, no second annotator; the dataset is frozen
  but not independently reviewed.
* Small sample (74 accepted matches, 6–28 per non-empty bin). Treat all numbers
  as indicative, not as production calibration.
* The evidence formula was fixed before the run and not fitted to these results.
