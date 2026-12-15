# C4.2 — Template-Purpose-Aware AI Intent Matching

**Status:** implemented and verified.
**Date:** 2026-12-13
**Note:** this was the first implementation pass. The complete C4.2 record,
including the Phase 4 purpose/content guard and the Phase 5 test matrix, is
`docs/workflow/C4_2_PURPOSE_AWARE_MATCHING.md`.
**Branch:** `feature/ai-intent-2`
**Baseline:** C4.1 (`61cc470b`) merged into `develop` (`fd795626`) at `3f799134`.
**Scope:** template model, migration, service, API, AI drafter, matcher, dashboard.

No file in `backend/src/audit/` or `docs/audit/` was changed. No audit event,
audit field or audit rule was changed.

---

## 1. Summary

A workflow template now has an optional **purpose**: one sentence that says what
the workflow is designed to accomplish and which kind of request it handles.

Purpose is extra evidence for the matcher. It does not replace the step content
that C4.1 added. The matcher sends both to the model, and the deterministic
fallback scores both.

A purpose is optional so every template stored before C4.2 stays valid. A
template without a purpose is matched exactly as before.

---

## 2. Data model

Migration `backend/migrations/021_workflow_template_purpose.sql`:

```sql
ALTER TABLE workflow_templates ADD COLUMN IF NOT EXISTS purpose TEXT;
CHECK (purpose IS NULL OR char_length(btrim(purpose)) BETWEEN 10 AND 400)
```

- `NULL` means "no purpose".
- The column is added with a guarded `ADD COLUMN IF NOT EXISTS`, so it is safe
  to apply while the backend is running.
- `case_app` already has table-level `SELECT`/`INSERT`/`UPDATE`, so the new
  column needs no new grant.

### Validation rules

| Rule | Where |
|---|---|
| Optional; empty or whitespace-only becomes `NULL` | `normalise_purpose` |
| 10–400 characters after trimming | Pydantic field + service + SQL check |
| Whitespace collapsed to single spaces | `normalise_purpose` |
| Rejected with HTTP 422 and `path: "purpose"` | `_request_purpose` |

The rule is enforced three times: the HTTP model, the service boundary and the
database. The service also covers AI drafts and direct callers.

---

## 3. API and dashboard

### API

`POST /api/templates` and `PUT /api/templates/{id}` accept `purpose`
(string or `null`). `GET` responses include `purpose`.

No endpoint was added and no permission changed. The existing routes keep their
existing guards:

| Action | Route | Permission |
|---|---|---|
| Create with a purpose | `POST /api/templates` | `template:create` |
| Read a purpose | `GET /api/templates[/{id}]` | `template:read` |
| Edit a draft purpose | `PUT /api/templates/{id}` | `template:edit` |
| Review a purpose | `GET` + `POST /api/templates/{id}/approve` | `template:read` + `template:approve` |

An approved purpose follows the same D6 rule as the steps: `PUT` returns 409 and
a new version is the only path. A new version copies the purpose and starts
`PENDING`.

- `PUT` without a `purpose` key keeps the stored value.
- `PUT` with `"purpose": null` clears it.
- A `PUT` that changes only the purpose is valid.
- `purpose` is part of `changed_fields` in `TEMPLATE_UPDATED`.

`POST /api/templates/{id}/versions` copies the approved version's purpose into
the new version. A new version still starts `PENDING` and inactive.

### Dashboard

- `Workflow details` panel: editable purpose box (400 character limit) with the
  10-character rule in plain words. It is read-only for an approved, archived or
  run-only workflow.
- A purpose edit marks the workflow dirty and is saved with the normal Save
  button.
- The duplicate action copies the purpose.
- The review panel shows the purpose above the step list.
- `Template.purpose` is in `dashboard/src/api/types.ts`.

---

## 4. AI-drafted purpose

The drafter prompt now asks for `purpose` and says:

- build it only from facts in the request;
- never invent a purpose;
- ask for clarification when the request does not say enough.

The answer shape is:

```json
{
  "name": "...",
  "purpose": "Handle staff leave applications and send a decision letter.",
  "reason": "...",
  "steps": [ ... ]
}
```

### Grounding check

`grounded_purpose(purpose, prompt)` is a lexical check. At least two meaningful
words, or one word of five or more letters, must also appear in the user's
request. Generic words such as `workflow`, `template`, `handle`, `request` and
`process` do not count.

If the check fails, the purpose is removed and the template is stored without
one. The server never fills in a purpose. A missing purpose is honest; an
invented one would steer every future match.

This is a lexical check, not a semantic proof. A purpose that paraphrases the
request with no shared word is dropped even when a person would accept it.

---

## 5. Matching changes

### Prompt

Each candidate now carries `purpose` when it has one:

```json
{
  "id": "…",
  "name": "Leave request",
  "purpose": "Handle staff leave applications and send the decision letter.",
  "version": 1,
  "steps": [ … ]
}
```

The prompt says purpose tells the model what the workflow is designed to
accomplish; use it together with the steps, never instead of them. A template
without a purpose simply has no key, so the prompt does not pretend one exists.

### Deterministic fallback

| Field | Weight |
|---|---|
| Purpose | 4 |
| Template name | 3 |
| Step instruction | 3 |
| Step name / description / required fields | 2 |
| Step type / files / output / channel / data source / tools | 1 |

The existing rules are unchanged: IDF weights, weighted F1, `MATCH_THRESHOLD`
0.2, at least 2 shared tokens, and a 0.03 ambiguity margin. Purpose is one more
weighted field; it never bypasses those rules.

### Template hash

`compute_template_hash(steps, purpose=None)` includes the purpose only when one
is set. Consequences:

- every hash computed before C4.2 is unchanged;
- a template without a purpose keeps its old hash;
- a purpose edit changes the hash, so it cannot pass as the same approved
  content.

---

## 6. Versioning and immutability

No lifecycle rule changed.

- A new manual or AI template is `PENDING` and inactive.
- An approved template is still frozen. `PUT` returns 409; the only path is a
  new version.
- A new version copies the purpose, starts `PENDING`, and keeps `based_on_version`
  and the lineage.
- No existing row or version is overwritten.
- Archiving and permanent deletion are unchanged.

---

## 7. Tests

### New focused tests

`backend/tests/ai_intent/test_match_purpose.py` (16 tests):

- the prompt carries each purpose, and omits the key when absent;
- purpose does not remove step content from the prompt;
- purpose separates two workflows with the same name and the same steps;
- purpose raises the fallback score when the steps stay the same;
- a template without a purpose still matches;
- the drafter prompt asks for a grounded purpose;
- four grounding cases, including an invented purpose;
- a purpose shorter than 10 characters is refused;
- an empty purpose becomes `None`;
- purpose changes the hash, and no purpose keeps the legacy hash;
- a grounded AI purpose is stored;
- an invented AI purpose is dropped.

`backend/tests/workflow/integration/test_route_contracts.py` adds one HTTP test:

- a short purpose is 422;
- create returns the purpose and `GET` returns it again;
- a draft `PUT` may change the purpose;
- after approval the same `PUT` is 409;
- a new version copies the purpose and is `PENDING`.

`dashboard/src/features/workflows/WorkflowEditor.test.tsx` adds two tests:

- a pending draft shows its purpose and saves an edited one;
- an approved template shows the purpose read-only.

`dashboard/src/features/workflows/components/TemplateReviewPanel.test.tsx` now
asserts that the reviewer sees the AI-drafted purpose before approval.

`backend/tests/workflow/integration/test_template_purpose.py` (2 tests):

- purpose is stored, hashed, updated on a draft, and copied to a new version;
- a template without a purpose keeps the pre-C4.2 hash.

### Results

| Check | Result |
|---|---|
| Focused unit + integration purpose tests | **18 passed** |
| Route contract + purpose integration files | **20 passed** |
| `tests/ai_intent` + `tests/workflow -m "not integration"` | **525 passed, 204 deselected** |
| `test_template_purpose.py` with the real database | **2 passed** |
| `test_ai_audit_lifecycle.py` alone | **8 passed** |
| Dashboard `npm test` | **200 passed in 24 files** |
| Dashboard `npm run build` (`tsc -b` + vite) | **exit 0** (one >500 kB chunk warning, pre-existing) |

A combined run of four integration files gave 29 passed / 1 failed. The failure
was `test_ai_audit_lifecycle.py::test_one_draft_per_request_and_a_run_links_its_own_template`,
whose final check counts orphan `AI_*` audit rows in the whole test database.
An AI-draft test in an earlier file leaves such rows, so the check depends on
file order. The same file passes alone (8/8), and it was not changed. This is a
test-isolation issue, not a C4.2 behaviour change.

---

## 8. Exact changed files

| File | Change |
|---|---|
| `backend/migrations/021_workflow_template_purpose.sql` | New nullable `purpose` column, check constraint, comment |
| `backend/src/workflow/schemas.py` | Purpose constants, `normalise_purpose`, fields on create/update models |
| `backend/src/workflow/template_repo.py` | `purpose` in SELECT, JSON, insert, update, hash backfill |
| `backend/src/workflow/template_service.py` | Purpose in create/update/version/approve/hash; AI purpose grounding |
| `backend/src/workflow/routes.py` | Create route passes `purpose` |
| `backend/src/ai_intent/drafter.py` | Purpose in prompts and drafts; `grounded_purpose` |
| `backend/src/ai_intent/matcher.py` | Purpose in prompt catalogue, weight 4, fallback |
| `dashboard/src/api/types.ts` | `Template.purpose` |
| `dashboard/src/api/client.ts` | `purpose` on create/update payloads |
| `dashboard/src/features/workflows/WorkflowEditor.tsx` | Purpose state, load, save, version save |
| `dashboard/src/features/workflows/components/editor/WorkflowDetailsPanel.tsx` | Purpose editor |
| `dashboard/src/features/workflows/components/TemplateReviewPanel.tsx` | Purpose shown to the reviewer |
| `dashboard/src/features/workflows/useWorkflowData.ts` | Duplicate copies the purpose |
| `backend/tests/ai_intent/test_match_purpose.py` | New unit tests |
| `backend/tests/workflow/integration/test_template_purpose.py` | New integration tests |
| `docs/workflow/C4_2_PURPOSE_IMPLEMENTATION.md` | This report |

---

## 9. Unresolved limitations

1. **Purpose is optional.** A template without one is matched from its steps, as
   before. There is no prompt to require it.
2. **Free text is not PII-scanned.** An operator or model could write personal
   data into a purpose. It is length-limited but not redacted.
3. **Grounding is lexical.** The AI purpose check uses shared words, not meaning,
   so a good paraphrase can be dropped.
4. **Purpose weight is fixed.** Weight 4 is a design choice, not a tuned value.
   No labelled evaluation set exists.
5. **The prompt grows.** Each purpose adds up to 400 characters per candidate.
   The C4.1 compaction stages still cap the catalogue, but a purpose is not
   shortened by them.
6. **Audit does not record purpose.** The existing audit contract was not
   changed. `template_hash` covers it, so a purpose change is still visible as a
   different hash.

---

## 10. Scope confirmation

- No audit file, event, field or rule changed.
- No security permission or role changed.
- No new dependency was added.
- No second database pool or LLM client was added.
- No Git history command was run. Nothing was staged, committed, pushed, reset,
  rebased, stashed, cleaned or switched.
- The pre-existing untracked files were not touched.
