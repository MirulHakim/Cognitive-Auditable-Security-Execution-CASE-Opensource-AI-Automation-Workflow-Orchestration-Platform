# C4.4 — Production-Readiness Validation

**Date:** 2026-12-13
**Scope:** matching safety, workflow boundary, performance, reliability, security,
observability.
**Verdict:** safe boundaries hold. Two operational gaps remain: the model confidence is a
constant, and operators cannot see the matching reason code in the run view.

This is a local validation, not production traffic.

---

## 1. Matching safety

| Check | Result | Evidence |
|---|---|---|
| Only active, approved, non-archived templates are candidates | Pass | `_is_candidate`; archive/inactive tests |
| A model id outside the candidate list is refused | Pass | `test_c44_safety.py`, existing C4.3 tests |
| Matching cannot activate a template | Pass | matcher has no write path |
| Matching cannot approve a gate | Pass | matcher returns a decision only |
| Matching cannot start or execute a workflow | Pass | `start_request` is a separate caller; integration tests |
| NO_MATCH never routes to the "least bad" template | Pass | 12/12 NO_MATCH holdout cases rejected, both paths |
| Archived templates cannot be selected | Pass | safety test |
| Scope and eligibility filters stay enforced | Pass | candidate filter tests |

### Ambiguity: **fixed after measurement**

The deterministic path refused the two identical travel rows with `AMBIGUOUS_MATCH`.
The live model path had no such guard and selected `travel_a` for 2 of 4 ambiguous
holdout cases.

The measured gap was fixed in the develop-sync session. `match_template` now refuses a
choice whose name, purpose and steps are identical to another candidate, returning
`NO_MATCH` with `AMBIGUOUS_MATCH`. Lexical near-ties between different workflows are
still left to the model. The C4.4 holdout was not rerun, so no post-fix score is claimed.

---

## 2. Workflow integration

The full path remains:

```text
Ingress → StandardMessage → match_template → AI_TEMPLATE_SELECTED / NO_MATCH
        → template instantiated → Gate 1 (human) → steps → Gate 2 → deliver
```

- Matching and execution are separate modules. The matcher returns `MatchResult`; it does
  not touch instances, gates or deliveries.
- AI-drafted templates stay `PENDING` and inactive until a person approves them.
- A request-drafted template runs once under Gate 1 only.
- 31 integration tests passed: request matching, request rejection and route contracts,
  against real PostgreSQL.

No approval bypass, no automatic execution, no auto-activation was observed.

---

## 3. Performance

| Operation | Measured |
|---|---|
| Deterministic match on the 14-template catalogue | mean 5.8 ms, p95 8.96 ms, max 32.4 ms (558 calls) |
| Live model match, validation | mean 2.315 s, p95 3.06 s, max 4.25 s |
| Live model match, holdout | mean 2.341 s, p95 3.01 s, max 3.24 s |

These are baselines, not targets. A reasonable starting budget is a 5 s p95 for the model
path and 50 ms for the fallback. That budget is a recommendation, not a measured
requirement. The 60 s timeout is a safety ceiling, not an expected latency.

No timeout or failure occurred in 124 live calls, so the timeout path is proven only by
stub tests.

---

## 4. Reliability

| Condition | Behaviour |
|---|---|
| Ollama down | `LlmUnavailable`; deterministic fallback; no invented template |
| Ollama timeout | same |
| Invalid model JSON | same |
| Empty model answer | same |
| Database down | matching does not need the database; `start_request` does, and the existing route error path applies. **Not exercised with the database stopped.** |
| Concurrent matching | 20 concurrent stubbed calls returned identical results |
| Repeated requests | deterministic path is stable across runs |
| Empty request | NO_MATCH, no exception |
| Very large request | prompt is capped at 4000 characters of request text; no exception |

Failures never produced a workflow instance, an approval or a delivery. The live runner
does not start instances at all.

**Gap:** live concurrency was not tested. Local Ollama serialises requests, and a 20-way
live burst could change latency and answer quality. Do not claim concurrency safety from
the stub test alone.

---

## 5. Security

| Check | Result |
|---|---|
| Request wrapped as untrusted `<document_data>` | Pass |
| Delimiter neutralisation | Pass (7 prompt-boundary tests) |
| Template content treated as untrusted evidence | Pass (system prompt, allow-listed fields) |
| Prompt-injection resistance measured | **No.** Boundaries are tested; a broad injection claim is not supported |
| Template id validation | Pass |
| Candidate scope enforcement | Pass |
| Sensitive data in audit | Pass: details carry ids, counts, hashes and codes |
| Request text in audit | Never |
| Secrets or recipients in prompt | None added; no endpoint or credential is accepted from the model |

The model cannot approve, reject, activate, send or execute. It can only name an id from
the supplied list.

---

## 6. Observability

Operators can see, at Gate 1: the chosen template, the confidence as a percentage, the
method (`LLM` or `TOKENS`) and a short explanation.

The Gate 1 draft card now shows the reason code in plain words. `ai_decision_of` stores
`reasonCode`, and the audit event still carries the same code. A matched run stores
`null`.

A **plain NO_MATCH creates no run**, so there is no run view for it. The Incoming
Requests list now shows why matching refused, in plain words.

**Superseded, kept for the historical record:** before Phase 2 the list showed only
`NO_MATCH`, the reason stayed in the API response and the audit event, and adding it
to the list was judged to need an ingress record change.

What is delivered now:

- the backend reads `reason_code` from the existing `AI_TEMPLATE_NO_MATCH` audit
  event and returns it as `reasonCode` in the ingress read model
  (`src/ingress/status.py`);
- no migration and no new audit event were needed, because that event already
  stored the code;
- the dashboard explains the code through one shared map
  (`dashboard/src/features/runs/reasonCodes.ts`), used by both the Incoming
  Requests list and the Gate 1 run card;
- an unknown code is never printed: the list shows a safe fallback sentence and
  the run card hides the line;
- an old claim with no event, or with no code, returns `null`.

An operator can now tell these apart in the list: no template fits
(`NO_CONFIDENT_MATCH`), the model was too unsure (`BELOW_THRESHOLD`), the model's
choice was not grounded (`NO_TOKEN_GROUNDING`), two templates fit about equally
(`AMBIGUOUS_MATCH`), and no approved workflow is active (`NO_ACTIVE_TEMPLATES`).
A model outage is still silent: it falls back to the deterministic path, and
`method` becomes `TOKENS`.

---

## 7. Operational risks

1. **Constant model confidence.** The confidence gate is ineffective; grounding is the
   real control.
2. **Model tie-breaking.** Identical templates can be resolved by the model instead of a
   person.
3. **Malay fallback.** Offline Malay routing is weak (holdout recall 0.429).
4. **Single-user completion.** Decision D1 still lets one person draft, approve and run.
5. **Silent fallback.** A model outage is invisible in the run view.
6. **Small evaluation.** 62 cases per split cannot prove production accuracy.

---

## 8. Readiness statement

The matching system is **safe to keep behind the human gates** in its current form. It is
**not validated for production traffic**, and two fixes should come before any pilot:
the ambiguity guard on the model path, and a visible reason code.

No production deployment was performed. No production data was used.

---

## Addendum — 2026-12-14 (Phase 2)

- **Reason code in Incoming Requests: fixed.** The `AI_TEMPLATE_NO_MATCH` audit
  event already stored the code, so the ingress read model returns it as
  `reasonCode` with no migration. Known codes are explained; unknown codes use a
  safe fallback; old claims return null. The run card and the list share one map.
- **Wider ambiguity guard: not delivered.** A 0.9 content-similarity rule changed
  no dev or validation case and refused a valid pair that differs only by a
  selection condition. It was removed. Identical-content ambiguity still holds.
- **Confidence: still a constant.** 35/35 fresh live answers returned 0.95. Token
  logprobs exist but the chosen id is 0.96–0.999 probable, so they do not support
  calibration.
- **Concurrency: bounded local probe only.** Six concurrent live calls: 0 errors,
  0 cross-request answers, 16.27 s wall, mean 9.76 s. Not production evidence.
- Verdict unchanged for production: safe boundaries, open limitations. See
  `C4_4_PHASE2_REPORT.md`.
