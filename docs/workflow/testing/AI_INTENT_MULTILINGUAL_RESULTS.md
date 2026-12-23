# AI Intent Multilingual Results

**Date:** 2026-12-22
**Model:** `qwen3.5:9b`, temperature `0.0`, timeout `60 s`
**Datasets:** unchanged labels and cases.
**Note:** English (`en`), Malay (`ms`) and mixed (`mixed`) metrics are reported separately.

## 108-case live dataset

| Language | Total | Correct | Incorrect | FP | FN | Precision | Recall | F1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| en | 65 | 65 | 0 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| ms | 27 | 27 | 0 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| mixed | 16 | 16 | 0 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| **Overall** | **108** | **108** | **0** | **0** | **0** | **1.0000** | **1.0000** | **1.0000** |

## C4.4 live evaluation

### dev

| Language | Total | Correct | Incorrect | FP | FN | Precision | Recall | F1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| ms | 19 | 18 | 1 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| en | 31 | 30 | 1 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| mixed | 12 | 12 | 0 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |

The 2 non-correct decisions are ambiguous cases rejected with a different reason.

### validation

| Language | Total | Correct | Incorrect | FP | FN | Precision | Recall | F1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| ms | 19 | 19 | 0 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| en | 29 | 28 | 1 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| mixed | 14 | 14 | 0 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |

### holdout

| Language | Total | Correct | Incorrect | FP | FN | Precision | Recall | F1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| ms | 19 | 18 | 1 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| en | 29 | 28 | 1 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| mixed | 14 | 14 | 0 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |

### holdout_v2

| Language | Total | Correct | Incorrect | FP | FN | Precision | Recall | F1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| ms | 11 | 11 | 0 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| en | 13 | 12 | 1 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| mixed | 11 | 11 | 0 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |

The 1 en non-correct case is ambiguous (`x-en-12`) rejected with a different reason.
`x-en-03` hit `OLLAMA_TRUNCATED` and the safe TOKENS fallback selected the correct workflow.

## Confidence set (`c5-1.0`, 104 cases)

| Language | Total | Correct | Incorrect | FP | FN | Precision | Recall | F1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| ms | 44 | 39 | 5 | 0 | 5 | 1.0000 | 0.8611 | 0.9254 |
| en | 46 | 41 | 5 | 0 | 5 | 1.0000 | 0.8611 | 0.9254 |
| mixed | 14 | 14 | 0 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| **Overall** | **104** | **94** | **10** | **0** | **10** | **1.0000** | **0.8810** | **0.9367** |

Accepted LLM matches by language: en 28/28, ms 29/29, mixed 10/10 all correct.
Evidence confidence by language: en ECE 0.5293, ms 0.5638, mixed 0.5190.

## C4.3 deterministic purpose+steps

| Split | Language | Total | Precision | Recall | F1 | FP rate |
|---|---|---:|---:|---:|---:|---:|
| dev | ms | 12 | 1.000 | 0.917 | 0.957 | 0.000 |
| dev | en | 14 | 1.000 | 0.857 | 0.923 | 0.000 |
| dev | mixed | 5 | 1.000 | 1.000 | 1.000 | 0.000 |
| holdout | ms | 8 | 1.000 | 1.000 | 1.000 | 0.000 |
| holdout | en | 13 | 0.833 | 0.714 | 0.769 | 0.000 |
| holdout | mixed | 2 | 1.000 | 1.000 | 1.000 | 0.000 |

## Vocabulary fix for `ev-ms-26`

Added Malay verb/noun mappings only:
`membeli -> purchase buy`, `belanjawan -> budget spending`.

Effect:
- `ev-ms-26` request `Saya ingin memohon belanjawan untuk membeli komputer riba tambahan`
  now selects `procurement` (confidence 0.26, 4 matched terms) instead of `onboarding`.
- Deterministic diffs on frozen sets: `ev-ms-24` and `it-B-16` changed from no match to
  `procurement`; no other prediction changed.
- New regression tests:
  `test_malay_budget_laptop_request_matches_procurement_not_onboarding` and
  `test_ungrounded_model_fallback_keeps_malay_budget_request_as_procurement` (also checks a
  Malay onboarding request still selects `onboarding`).

## Remaining multilingual limitations

- The deterministic keyword path still misroutes 2 of 72 selections in the confidence
  reference set (`ev-ms-17` and `ev-en-26`) while the live model path has 0 wrong selections.
- C4.3 deterministic English recall remains lower (0.857 dev, 0.714 holdout).
- Malay and mixed sets are smaller than the English set; no independent owner review.
