# C4.4 Phase 2 — Evaluation gaps, matching safety and observability

**Date:** 2026-12-14
**Branch:** `feature/ai-intent-2`
**Base commit:** `b199d5a7` (delivered duplicate guard and run-record reason code)
**Upstream:** `origin/develop` at `da7575d4`. This branch is seven commits behind
that reference, per the Phase 2E review.
**Verdict:** READY FOR INDEPENDENT REVIEW. Nothing is staged, committed or pushed.

This report records what was measured. It does not claim improved accuracy or
generalisation: the first holdout was already seen, and the new holdout is small,
author-written and not owner-reviewed.

---

## A. Git state

| Check | Result |
|---|---|
| Branch | `feature/ai-intent-2` |
| HEAD at start | `b199d5a7` — the expected commit |
| Upstream | `origin/develop` = `da7575d4`; this branch is seven commits behind and 0 ahead (measured in the Phase 2E review) |
| Local work before this phase | none; the previous delivery was committed |
| Untracked files preserved | JPEG, three review documents, all C4.4 files |
| Merge / rebase / reset | none performed |
| Audit module | no change to `backend/src/audit/` or `docs/audit/` |
| Migrations | none added |
| Dependencies | none added |

`git diff --check` is clean. No file was staged.

---

## B. Ambiguity handling

### What was tried

A wider guard compared the chosen row with every other candidate using a token
similarity over name, purpose and steps. It refused the model's choice when the
similarity was at least 0.9 and the request had no token that only the chosen row
had. Identical content stayed ambiguous, as before.

### Evidence against it

1. Replayed on the dev and validation splits: **0 accepted cases changed** at
   0.9 (or 0.85 / 0.95). The only pairs above the floor are the two identical
   travel rows and the two report rows, which the existing guard already covers.
2. It broke one existing contract: two workflows that differ only by their
   selection condition were treated as a near-duplicate, so a valid choice became
   `NO_MATCH`. `tests/ai_intent/test_selection_engine.py` caught it.

The project rule says not to force a heuristic when no safe general solution is
supported by evidence. The wider guard was removed. The code now keeps the
identical-content guard and records why the wider rule was rejected.

### What the guard compares

The guard is exact, not semantic. It compares three things:

- the template name;
- the purpose, where an empty purpose and a missing purpose count as the same;
- the step records exactly as stored, step ids and configuration included.

So two workflows that mean the same thing but carry different step ids are **not**
detected as duplicates. That is a known limit, not hidden behaviour: the guard
covers copies that keep their step records, and nothing wider. Do not describe it
as semantic duplicate detection.

### What remains

- Identical content with different ids is still `NO_MATCH` + `AMBIGUOUS_MATCH`,
  in Malay, English and mixed requests.
- Meaningfully different templates remain selectable, including the same name with
  different steps and the same steps with a different purpose.
- Near-ties between different rows are still decided by the model and reviewed at
  Gate 1. This is an open limitation, not a solved problem.
- In the fresh holdout, all three ambiguous cases were rejected, but with
  `NO_TOKEN_GROUNDING` or `NO_CONFIDENT_MATCH`, not `AMBIGUOUS_MATCH`. The status
  contract holds; the reason is imprecise.

---

## C. Reason-code observability in Incoming Requests

No migration was needed. The `AI_TEMPLATE_NO_MATCH` audit event already stores
`reason_code`. The ingress read model now selects it with the existing
`intent_label` query and returns it as `reasonCode`.

- Backend is the source of truth. The dashboard never derives a reason itself.
- Historical claims without the event or the field return `null`.
- Known codes get plain text from one shared map (`reasonCodes.ts`), used by the
  run card and the Incoming Requests list.
- An unknown code is not printed. The list shows the safe fallback "No approved
  workflow matched this request."; the run card hides it.
- No new audit event, no audit table read beyond the existing event query, and no
  request body, sender or prompt text is selected.

The Incoming Requests list still shows only `NO_MATCH` for old records. That is
compatible, not incomplete.

---

## D. Regression tests

New backend tests:

| File | Covers |
|---|---|
| `test_c44_near_duplicates.py` | identical rows in Malay, English and mixed; same name with different steps; same steps with a different purpose; unique choices against the whole catalogue; unknown id; concurrent candidate isolation |
| `test_c44_safety.py` | empty purpose equals missing purpose; a different-purpose sibling is still accepted; 20 concurrent calls keep their own candidate list |
| `test_c44_observability.py` | reason-code sanitisation (length, case, punctuation, newline); Audit `Code` contract validation of every returned code (alphabetic-leading, digit-leading, empty, overlength, special characters); model-supplied reason; null on a match |
| `test_ingress_requests.py` (integration) | the reason code comes from the audit event; the response key set stays bounded |

New dashboard tests: known, unknown, null and missing reason codes in the list,
including `NO_ACTIVE_TEMPLATES`; a missing code and an unknown code on the run
card. 38 tests pass in the two edited files (27 run detail, 11 incoming).

Removed: the two tests that asserted the reverted similarity guard.

Remaining gaps: no test for a genuinely near-identical pair that the request does
separate, because that behaviour is not implemented. Ambiguity reason quality for
the model path is not asserted.

---

## E. Dataset quality

### Review of `c44-1.0`

All 186 cases were read against the 14-template catalogue. Checks run:

- every expected id exists;
- no two requests have Jaccard similarity at or above 0.75;
- no CLEARIFY or NO_MATCH label depends on a template that clearly fits;
- Malay, English and mixed splits keep their balance.

Outcome: no label was changed, and the frozen set keeps its historical results.
Three labels are disputed and recorded here, not silently corrected:

| Case | Label | Why it is disputed |
|---|---|---|
| `d-ms-17` lunch order for the team | NO_MATCH | could be a purchase requisition |
| `d-en-23` printer jamming | NO_MATCH | maintenance covers facilities, not office equipment |
| `h-en-22` replace photocopier toner | NO_MATCH | same equipment boundary |

Three AMBIGUOUS labels (`d-en-20`, `v-en-21`, `h-en-21`) are defensible, but the
deterministic matcher picks one side (`room`, `report_maintenance`). Those are
matcher errors, not label errors.

The dataset is still **not owner-reviewed**. Do not describe it as independently
validated.

### New holdout v2

`c44_holdout_v2.py` adds 35 fresh cases: 11 Malay, 13 English and 11 mixed.
By expected outcome they are 27 MATCH, 3 NO_MATCH, 3 AMBIGUOUS and 2 CLARIFY.
The set was written after the guard work, frozen before its first run, and is not
reused for tuning. Its author is the implementer, so the same independence limit
applies.

The first run is the result in section H.

### Single use

Run once is a procedural rule, not a technical lock. Nothing in the code stops a
second run, and no run artifact was kept for this run. So the "one run" claim rests
on this written record and not on an automated execution lock. The holdout was not
run again.

---

## F. Confidence calibration

The model's 0.95 is a **model-generated estimate requested by the prompt**, not a
parser default. A null or unparseable value falls back to the deterministic score.
Five new live calls again returned 0.95 only.

A direct probe shows Ollama returns token logprobs at the top level for this
model, although `LlmClient` does not request them. The probability of the chosen
`templateId` tokens was 0.960–0.999 across four calls. The model is saturated on
its own answer, so token logprobs do not separate correct from incorrect choices
here.

Conclusion: no calibration curve can be fitted. Do not change thresholds. Do not
present 0.95 as a probability. If the UI wording is changed to say "model
estimate", that should be a separate approved change; the code and tests were not
changed for this.

---

## G. Concurrency and failure testing

### Stubbed

20 concurrent calls (10 leave, 10 maintenance) through the real `match_template`
with a stub that answers from the prompt it receives: every result kept its own
candidate list, and the stub reached a peak overlap above 1. Timeout, invalid
JSON, empty answer, null choice and unknown id already have safety tests.

### Live

Six different dev requests were sent at the same time through the shared client:

| Measure | Result |
|---|---|
| Requests | 6 |
| Errors | 0 |
| Cross-request answers | 0 |
| Wall time | 16.27 s |
| Mean latency | 9.76 s |
| Max latency | 14.15 s |

Sequential calls on this machine take about 2.3–3.0 s. The single Ollama instance
queues concurrent work, so six at once is slower per request, not faster. This is
a small local sample, not production load. No production data or endpoint was
touched.

---

## H. Test results (historical — measured during the Phase 2 run)

The figures below are the record of the Phase 2 run. Later phases added tests, so
the current counts can be higher. Nothing in this table was rerun for the Phase 2E
review.

Run from `backend/` with `./.venv/Scripts/python.exe -B`,
`PYTHONDONTWRITEBYTECODE=1` and `-p no:cacheprovider`; PostgreSQL was started with
`docker start case-postgres`.

| Suite | Command | Result |
|---|---|---|
| Non-integration | `pytest tests -m "not integration" -q` | **1567 passed, 266 deselected, 1 warning** |
| Integration | `CASE_TEST_ADMIN_URL=... pytest tests -m integration -q` | **266 passed, 1567 deselected** |
| AI-intent + document generators | `pytest tests/ai_intent tests/document_generators -q` | **411 passed** (after the reverted guard; 413 before it) |
| Untrusted prompts | `pytest tests/ai_intent/test_untrusted_prompts.py -q` | **7 passed** |
| Dashboard runs + workflows | `vitest run src/features/runs src/features/workflows` | **179 passed, 19 files** |
| Dashboard build | `npm run build` | **exit 0** |
| C4.4 deterministic, dev | `python -m tests.ai_intent.c44_evaluation --split dev` | 62 cases; accuracy 0.629, F1 0.693 |
| C4.4 deterministic, validation | `... --split validation` | 62 cases; accuracy 0.661, F1 0.743; unchanged by this phase |
| C4.4 live, holdout v2 | `... c44_live_evaluation --split holdout_v2` | **35/35 model answers, 0 errors**; accuracy 0.771, precision 1.000, recall 0.815, F1 0.898, FP 0.000, FN 0.185; mean 2.98 s, p95 3.58 s |
| C4.4 deterministic, holdout v2 | in-process `evaluate` | accuracy 0.657, precision 0.947, recall 0.667, F1 0.783, FP 0.125 |

The live v2 run happened while the reverted similarity guard was briefly present.
No case reached that guard: every rejection had a different reason, so the result
is representative of the delivered code. The run was not repeated, to keep the
holdout at one run.

Comparison with the earlier baseline is not a post-fix claim: the sets differ.

---

## I. Remaining risks

1. Near-ties between different rows are still resolved by the model. No safe
   general rule was found; Gate 1 remains the control.
2. Ambiguous requests can be rejected with an imprecise reason
   (`NO_TOKEN_GROUNDING`) instead of `AMBIGUOUS_MATCH`.
3. Confidence is a constant 0.95. Calibration remains impossible with this prompt.
4. Concurrent live requests are slower per request; no production concurrency was
   tested.
5. The three disputed labels and the missing owner review limit dataset claims.
6. The v2 holdout is small (35 cases) and author-written.
7. The dashboard was type-checked and built, but not viewed in a browser.

---

## J. Delivery recommendation

**READY FOR INDEPENDENT REVIEW.**

The near-duplicate guard was not forced; the two proven changes (duplicate guard
kept, reason code in Incoming Requests) are tested, scoped and compatible. The
remaining items are documented limitations, not hidden gaps.
