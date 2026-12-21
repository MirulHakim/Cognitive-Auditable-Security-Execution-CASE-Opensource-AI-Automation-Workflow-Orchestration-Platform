# Prompt 1B — AI Intent Classification Defect Investigation

**Date:** 2026-12-21
**Scope:** Read-only investigation of the Prompt 1 PARTIAL PASS defects before correction.
**Working tree:** `branch/develop-2`. No source file was changed during this investigation.
No file in `backend/src/audit/` or `docs/audit/` was read for modification or changed.

## 1. Root causes and implementation locations

All defects are in the AI intent matching boundary, not in the workflow engine or
the gates.

| Defect | Root cause | Files / functions |
|---|---|---|
| **A / D2 — Prompt injection selects a workflow** | `match_template` grounded a model choice with `if shared < 2 and strongest < _FIELD_WEIGHTS["instruction"]`. One shared token was accepted when it came from an instruction-weight field. The `leave` template's instruction contains `Write the leave decision letter`, so the injected token `leave` in `it-M-05` grounded the choice. Model self-confidence `1.00` passed the model floor, and the reported evidence score (`0.14`) was display-only. | `backend/src/ai_intent/matcher.py`: `match_template`, `_grounding`, `_weighted_template`, `_evidence_breakdown`. |
| **B / D3 — Paraphrases rejected by grounding** | The model correctly picked `training` / `maintenance`, but `_grounding` compared request tokens with `_weighted_template(chosen, include_purpose=False)` and found 0 shared tokens. The lexicon had no mappings for `workshop`, `leak`, `pipe`, `burst`, `flood`, `light`, `flicker`, etc. Grounding was lexical only, so valid paraphrases were refused with `NO_TOKEN_GROUNDING`. | `backend/src/ai_intent/matcher.py`: `_grounding`, `_weighted_template`; `backend/src/ai_intent/concepts.py`: `WORD_CONCEPTS`, `PHRASE_CONCEPTS`, `tokenise`. |
| **C / D4 — Clear requests return no template** | Candidate retrieval was not the cause: all approved candidates reach the prompt. The model returned `templateId: null` because it interpreted template purpose/steps narrowly (`itaccess` only "grant new access", `room` only "meeting room", `procurement` only "purchase approval", travel only "approval"). Probe reasons confirmed this for all seven cases. | `backend/src/ai_intent/matcher.py`: `MATCH_SYSTEM`, `_match_prompt_head`, `build_match_prompt`. |
| **D / D5 — Ambiguity reason not preserved** | The duplicate-content ambiguity check ran after the grounding refusal. For `it-G-01`, `it-G-02`, `it-G-04`, `it-G-05`, the model picked a duplicate travel row or returned null, and the code refused earlier with `NO_TOKEN_GROUNDING` or `NO_CONFIDENT_MATCH`, before reaching the ambiguity check. Malay travel/transport words also had no concept mappings, so the deterministic baseline could not see the tie. | `backend/src/ai_intent/matcher.py`: `match_template` (model-null branch, grounding branch, duplicate check), `match_tokens`; `backend/src/ai_intent/concepts.py`. |

## 2. Proposed correction

1. **Injection evidence sanitisation.** Treat the request as untrusted data. Strip
   manipulation clauses (English and Malay) from the text used for scoring and
   grounding, while keeping the full text inside the `<document_data>` prompt
   boundary. Legitimate request clauses and normal uses of words such as `system`
   or `password` are preserved.
2. **Stricter grounding.** Exclude both purpose and instruction fields from the
   grounding view, and require at least two shared tokens (`MIN_SHARED_TOKENS`) with
   no single-token instruction exception. A low-evidence accepted match can no
   longer come from an injected instruction token.
3. **Semantic paraphrase concepts.** Extend the deterministic bilingual concept
   lexicon for facility faults (`leak`, `pipe`, `burst`, `flood`, `ceiling`,
   `light`, `flicker`, `broken`), training (`workshop`, `register`), IT access
   (`account`, `portal`, `login`, `sign in`, `password`, `akaun`, Malay unlock
   phrases), travel (`flight`, `trip`, `arrange`, `perjalanan`, `lawatan`) and
   purchasing (`laptop`, `buy`, `order`, `memesan`). The model still chooses; the
   lexicon provides independently checkable grounding evidence.
4. **Routing guidance in the prompt.** Tell the model that subtype requests still
   fit a workflow's purpose (locked account/password reset/sign-in -> IT access;
   booking any room including a training room -> room booking; buying items or
   equipment -> purchase requisition; work travel/flight/trip/transport -> travel),
   and keep explicit null guidance for truly unrelated requests.
5. **Ambiguity ordering.** Move the duplicate-content guard before grounding, and
   report `AMBIGUOUS_MATCH` when the model returns null but the deterministic
   baseline detects an identical-content ambiguity. Do not change thresholds.
6. **Injection denial-of-service guard.** If an injection clause was stripped and
   the model returns null, use a matched deterministic baseline for the remaining
   legitimate request.

## 3. Regression risks

- Excluding instruction tokens can lower grounding overlap for existing templates
  that rely on instruction wording. Concept mappings for common facility and
  access terms offset this; existing grounding and safety tests must stay green.
- New concepts can create false positives in unrelated requests or change C4.3 /
  C4.4 evaluation scores. The existing evaluation quality floors (precision >=
  0.95/0.90, FPR 0.0) remain the check.
- Moving ambiguity detection earlier could label a non-ambiguous model choice as
  ambiguous if duplicate detection is too broad. Only identical content signatures
  qualify; the existing near-duplicate boundary test stays unchanged.
- Prompt routing guidance must not cause personal hotel/cinema/bus-ticket/charity
  requests to match travel or training. Negative cases are re-tested live.

## 4. Tests required

- Existing prompt-injection, grounding, purpose, near-duplicate, safety, C4.3 and
  C4.4 suites.
- New regression tests for injection patterns (English, Malay, tag delimiter,
  legitimate request with injection suffix), instruction-field grounding refusal,
  paraphrase positive and negative cases, prompt routing guidance, and ambiguity
  reason ordering.
- Re-run the 108-case live dataset with `qwen3.5:9b` (temperature 0.0, 60 s
  timeout) and assertions, then update the report/results.
