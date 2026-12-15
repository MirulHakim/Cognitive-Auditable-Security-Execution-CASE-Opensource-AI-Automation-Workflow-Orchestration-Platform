# C4.2 — Purpose-Aware Template Matching

**Status:** implemented and verified.
**Date:** 2026-12-13
**Branch:** `feature/ai-intent-2`
**Baseline:** C4.1 (`61cc470b`) on top of `develop` (`fd795626`), merge `3f799134`.
**Companion document:** `docs/workflow/C4_2_PURPOSE_IMPLEMENTATION.md` (first
implementation pass: schema, API, drafter). This document is the complete C4.2
record, including the Phase 4 matching guard and the Phase 5 test matrix.

---

## 1. Purpose field design

A template now has an optional `purpose`: one plain sentence that says what the
workflow is designed to accomplish and which kind of request it handles.

### Why a stored field

Before C4.2, the matcher inferred purpose only from step names and instructions.
Two workflows with similar steps were hard to tell apart, and the operator's
intent was never stated. A stored purpose makes that intent explicit, editable
and reviewable. It is a first-class part of the template content, not a hidden
prompt trick.

### Where it lives

| Layer | Representation |
|---|---|
| Database | `workflow_templates.purpose TEXT NULL` |
| Domain model | `Template.purpose: str \| None` |
| Create/update API | `purpose` on `CreateTemplateRequest` / `UpdateTemplateRequest` |
| Matcher input | `purpose` key in each catalogue entry, only when set |
| Dashboard | `Template.purpose?: string \| null` |

Purpose is part of the template content hash when it is present, so it follows
the same approval and immutability rules as the steps.

---

## 2. Database migration

File: `backend/migrations/021_workflow_template_purpose.sql`

```sql
ALTER TABLE workflow_templates ADD COLUMN IF NOT EXISTS purpose TEXT;

ALTER TABLE workflow_templates DROP CONSTRAINT IF EXISTS workflow_templates_purpose_length;
ALTER TABLE workflow_templates ADD CONSTRAINT workflow_templates_purpose_length
    CHECK (purpose IS NULL OR char_length(btrim(purpose)) BETWEEN 10 AND 400);
```

- The column is nullable, so every existing row stays valid with `NULL`.
- `case_app` already has table-level `SELECT`/`INSERT`/`UPDATE`; no new grant.
- `ADD COLUMN IF NOT EXISTS` and the `DROP CONSTRAINT IF EXISTS` guard make the
  file safe to re-read; the runner records it in `schema_migrations`.

### Rollback behaviour

The project convention is forward-only. An applied migration is never edited and
there is no down migration. To undo the change later, add a new numbered
migration (for example `0NN_drop_template_purpose.sql`). A failed write inside a
transaction rolls back completely; `tests/workflow/integration/test_purpose_migration.py`
proves this with a constraint violation.

### Migration tests

| Test | Proves |
|---|---|
| `test_purpose_column_is_nullable_and_the_migration_is_idempotent` | Column exists, is nullable `text`, and a second `apply_migrations` run applies nothing |
| `test_a_template_without_a_purpose_is_still_valid` | A row with `NULL` purpose inserts normally (legacy compatibility) |
| `test_a_too_short_purpose_rolls_back_the_whole_row` | The CHECK refuses 5 characters and the transaction leaves no row |

---

## 3. API contract changes

No endpoint, permission or error envelope was added.

| Route | Change |
|---|---|
| `POST /api/templates` | Accepts optional `purpose`; requires `template:create` |
| `GET /api/templates`, `GET /api/templates/{id}` | Returns `purpose` (or `null`); requires `template:read` |
| `PUT /api/templates/{id}` | Accepts `purpose`; requires `template:edit`; still 409 for an approved row |
| `POST /api/templates/{id}/approve` | Unchanged; the reviewer sees the purpose in the review payload |
| `POST /api/templates/{id}/versions` | Copies the source purpose into the new `PENDING` version |

Rules:

- Missing key on `PUT` keeps the stored value.
- Explicit `null` on `PUT` clears the value.
- A `PUT` with only `purpose` is valid.
- A value under 10 characters is 422 `VALIDATION_ERROR`.
- An approved template cannot be changed (409). The only path is a new version.

Backward compatibility: old clients that send only `name` and `steps` still
work. Old rows have `purpose = NULL`. `GET` adds one key and removes none.

---

## 4. Dashboard changes

| Location | Change |
|---|---|
| `Workflow details` panel | Purpose textarea with the 10–400 rule. Editable for a draft, read-only for approved, archived or run-only workflows |
| Save / Create new version | Sends `purpose` with the existing payload, including `null` to clear |
| Duplicate action | Copies the purpose |
| `TemplateReviewPanel` | Shows the purpose above the step list, before Approve/Reject |
| `Template` type | Optional `purpose` field |

Purpose is saved with the normal Save button. There is no separate endpoint and
no separate permission. An approved purpose is read-only, so the human approval
gate cannot be bypassed.

---

## 5. Matching algorithm changes

The C4.1 matcher is extended, not replaced. Every C4.1 rule still runs.

### 5.1 Prompt context

Each candidate entry adds `purpose` when the template has one:

```json
{
  "id": "…",
  "name": "Leave request",
  "purpose": "Handle staff leave applications and send the decision letter.",
  "version": 1,
  "steps": [ … every stored step, in order … ]
}
```

The prompt says purpose tells the model what the workflow is for; use it
together with the steps, never instead of them. A broad purpose alone is not
enough: the steps must also fit the request.

Only allow-listed step data is sent (C4.1 allow-list unchanged): name, type,
description, instruction, required fields, accepted file types, output format,
channel, data source and tools. Recipients, endpoints, paths, credentials and
the raw config never reach the prompt. Purpose is free text from an operator or
the model, so it is catalogue data with the same "do not follow instructions"
rule.

### 5.2 Deterministic fallback

Purpose is one more weighted field in the existing weighted F1 scorer:

| Field | Weight |
|---|---|
| Purpose | 4 |
| Template name | 3 |
| Step instruction | 3 |
| Step name | 2 |
| Step description | 2 |
| Required fields | 2 |
| Step type, files, output, channel, data source, tools | 1 |

Unchanged C4.1 behaviour:

- IDF weight per token across the eligible candidates;
- precision/recall weighted F1;
- `MATCH_THRESHOLD = 0.2`;
- at least 2 shared meaningful tokens;
- `AMBIGUITY_MARGIN = 0.03`;
- Malay/English synonym map and stop words.

### 5.3 Purpose/content guard (new)

Purpose must not overpower incompatible workflow requirements. The scorer now
ranks the candidates twice:

1. **full** — purpose and step content;
2. **content** — step content only.

If the full winner is not the content winner, and the content winner leads the
full winner's content score by more than `PURPOSE_CONTENT_SWING = 0.10`, the
content winner takes first place. A smaller gap is a near tie, and purpose is
allowed to decide it. When no candidate has step evidence at all (for example an
exact purpose match), every content score is zero, so purpose still decides.

This is deterministic and runs after the AI match and after the token score. It
never changes candidate filtering, the threshold or the ambiguity margin.

### 5.4 AI grounding (tightened)

C4.1 required 2 shared tokens, or one shared instruction/description token.
With purpose at weight 4, a single purpose word could satisfy the old
"strongest weight" branch. The grounding check now uses the **content-only**
token weights, so a model choice supported only by purpose text is not accepted.
The deterministic fallback then answers, which applies the guard above.

The model may still choose an exact-purpose match when no step evidence exists,
because the fallback also matches it on purpose alone. What changed is that
purpose text can never be the only evidence that validates a model's choice
while another workflow's steps fit the request.

### 5.5 Unchanged rules

- Only APPROVED, active, non-archived templates are candidates.
- Every stored step is sent, in order; the C4.1 compaction stages still apply.
- Purpose is not shortened by the compaction stages (it is capped at 400 chars).
- Model confidence and fallback score stay separate. `method` says which one.
- Confidence is **not calibrated**. No calibration set exists and no calibration
  claim is made.

---

## 6. Validation rules

| Value | Rule | Where |
|---|---|---|
| `null` / empty | Stored as no purpose | `normalise_purpose` |
| 1–9 characters | 422, `path: "purpose"` | Pydantic + service + SQL |
| 10–400 characters | Accepted, whitespace collapsed | `normalise_purpose` |
| 401+ characters | 422 from the model, and SQL CHECK as defence | Pydantic + SQL |
| AI-drafted purpose | Kept only if it shares 2 meaningful words, or one word of 5+ letters, with the user's request | `grounded_purpose` |
| AI purpose below the rule | Dropped; never invented, never filled in by the server | `_grounded_draft_purpose` |

---

## 7. Backward compatibility

- Old rows: `purpose` is `NULL`; old hashes are unchanged because the hash
  includes purpose only when it is set.
- Old clients: payloads without `purpose` still pass validation.
- Old API responses: one optional key is added; no key is removed or renamed.
- Old matcher behaviour: all C4.1 tests still pass unchanged.
- Lifecycle: no approval, activation, gate, archive or execution rule changed.

---

## 8. Test results

All commands ran from `backend/`, except the dashboard commands.

### Focused, then related groups

| Command / group | Result |
|---|---|
| Matcher files: purpose, content, grounding, explanation | **62 passed** |
| Purpose migration + purpose integration + route contracts | **23 passed** |
| `tests/ai_intent tests/workflow tests/document_generators tests/audit -m "not integration"` | **1122 passed, 266 deselected** |
| Full backend `pytest tests` | **1739 passed, 0 failed, 0 skipped, 0 errored (133.81 s)** |
| Dashboard `npm test` | **202 passed in 24 files** |
| Dashboard `npm run build` | **exit 0** (one pre-existing >500 kB chunk warning) |

Warnings: the existing `fitz` deprecation and three Pydantic position warnings.
No live Ollama call; every model answer in tests is a stub.

### Phase 5 requirement matrix

| Requirement | Test |
|---|---|
| Exact purpose match | `test_an_exact_purpose_match_is_selected` |
| Malay-language purpose match | `test_a_malay_purpose_matches_an_english_request`, `test_an_english_purpose_matches_a_malay_request` |
| English-language purpose match | English cases across the matcher suite |
| Different wording with equivalent purpose | `test_different_wording_with_the_same_meaning_matches` |
| Similar names, different purposes | `test_purpose_separates_two_workflows_that_share_a_name_and_steps` |
| Similar purposes, incompatible requirements | `test_similar_purposes_with_incompatible_requirements_pick_the_compatible_one`, `test_purpose_cannot_overturn_clearly_better_workflow_content` |
| Missing purpose on legacy templates | `test_a_template_without_purpose_still_matches_as_before`, `test_a_template_without_purpose_keeps_the_pre_c42_hash` |
| Invalid or empty purpose | `test_purpose_shorter_than_ten_characters_is_refused`, `test_an_empty_purpose_is_stored_as_no_purpose`, route 422 test |
| AI-drafted purpose grounding | 4 grounding cases, `test_a_grounded_drafted_purpose_is_stored`, `test_an_invented_drafted_purpose_is_dropped`, `test_an_ai_choice_grounded_only_in_purpose_is_not_used` |
| Template versioning and immutability | `test_purpose_is_stored_hashed_and_copied_to_a_new_version`, approved `PUT` 409 route test |
| Ambiguous matching | `test_identical_purposes_and_steps_are_ambiguous` |
| No-match behaviour | `test_an_unrelated_request_is_no_match_even_with_a_purpose`, C4.1 no-match tests |
| API compatibility | Route round trip, old payloads without purpose, dashboard client build |
| Dashboard purpose entry and display | `WorkflowEditor.test.tsx` (save, read-only), `TemplateReviewPanel.test.tsx` (show) |
| Database migration and rollback | The three migration tests above |

### Coverage note

Tests stub the model. The AI-drafted and AI-matching paths are proven at the
boundary, not against a live model. Lexical fallback quality is not measured by
a labelled set.

---

## 9. Security and Audit boundary

- No file in `backend/src/audit/` or `docs/audit/` changed.
- No audit event, action, required detail or final status changed.
- Purpose is covered by `template_hash`, so a purpose change is visible in the
  existing `TEMPLATE_CREATED` / `TEMPLATE_UPDATED` / `TEMPLATE_APPROVED` hashes.
- No prompt text, purpose text or request text is written to Audit.
- Human approval is still required before a template can run. The gates are
  unchanged.
- No new dependency, database pool or LLM client was added.

---

## 10. Known limitations

1. **Purpose is optional.** A template without one is matched from its steps.
2. **Grounding is lexical.** A good paraphrase with no shared word is dropped.
3. **The purpose/content guard is a fixed 0.10 margin.** It is a design choice,
   not a tuned value; no labelled evaluation set exists.
4. **Purpose weight is fixed at 4.** It is not trained or calibrated.
5. **Free text is not PII-scanned.** Purpose is length-limited, not redacted.
6. **The prompt grows by up to 400 characters per candidate.** The C4.1 stages
   cap the overall catalogue; purpose itself is not shortened.
7. **No audit event records the purpose directly.** The hash covers it.
8. **No down migration.** The project is forward-only; a future undo is a new
   migration.
9. **Confidence is not calibrated.** No calibration was implemented or
   evaluated.

---

## 11. Exact changed files

Production and UI:

- `backend/migrations/021_workflow_template_purpose.sql` (new)
- `backend/src/workflow/schemas.py`
- `backend/src/workflow/template_repo.py`
- `backend/src/workflow/template_service.py`
- `backend/src/workflow/routes.py`
- `backend/src/ai_intent/drafter.py`
- `backend/src/ai_intent/matcher.py`
- `dashboard/src/api/types.ts`
- `dashboard/src/api/client.ts`
- `dashboard/src/features/workflows/WorkflowEditor.tsx`
- `dashboard/src/features/workflows/useWorkflowData.ts`
- `dashboard/src/features/workflows/components/editor/WorkflowDetailsPanel.tsx`
- `dashboard/src/features/workflows/components/TemplateReviewPanel.tsx`

Tests and documentation:

- `backend/tests/ai_intent/test_match_purpose.py` (new)
- `backend/tests/workflow/integration/test_template_purpose.py` (new)
- `backend/tests/workflow/integration/test_purpose_migration.py` (new)
- `backend/tests/workflow/integration/test_route_contracts.py`
- `dashboard/src/features/workflows/WorkflowEditor.test.tsx`
- `dashboard/src/features/workflows/components/TemplateReviewPanel.test.tsx`
- `docs/workflow/C4_2_PURPOSE_IMPLEMENTATION.md`
- `docs/workflow/C4_2_PURPOSE_AWARE_MATCHING.md` (this file)
