# template-module → CASE Audit: mapping list

> **Superseded (December 2026). Kept as design history; no action needed.**
> The team did not take the §9 option (connect Audit to `template-module/api` in place). It
> followed `docs/workflow/UNIFICATION_PLAN.md` instead: the workflow code moved into
> `backend/src/workflow/`, and `template-module/` and the Node auth gateway were removed.
> Every goal of this document is met that way:
>
> - **One audit trail.** The workflow, security and ingress modules all write through
>   `AuditLogger` to `backend/src/audit`; the other two trails no longer exist.
> - **Dashboard** reads `/api/v1/audit` (events, verify, executions, verify-lineage, export).
> - **Q1** Gate 1 and Gate 2 are fixed engine steps (D7). **Q3** `FinalStatus` has `FAILED`
>   and `CANCELLED`. **Q4** role changes are `OPERATOR_ROLE_CHANGED`.
> - **F1/F2** export and the per-request (lineage) view are done.
> - **Standardization** is used: ingress calls `standardize_message` for Gmail and Telegram.
>
> File paths and line numbers below refer to `template-module/` as it was on 27 Nov 2026.

Status (original): draft for team discussion (27 Nov 2026). Nothing in the code has changed yet.

**Goal:** CASE should have one audit trail. Today `template-module/api` (the workflow FastAPI)
writes its own hash-chained `audit_events` table and serves its own `/api/audit`. The dashboard
reads that one. The Audit module in `backend/src/audit` (`/api/v1/audit`) gets nothing.

This document lists every place that has to change so the workflow engine records into the
Audit module instead. It follows `docs/workflow/UNIFICATION_PLAN.md` §6. That plan was written
for the old Node server; this version checks it against the current Python code.

---

## 1. Where the two systems differ

| | template-module/api today | Audit module (backend/src/audit) |
|---|---|---|
| Write call | `AuditStore.record(...)`, **sync** | `await audit.log_event(...)`, **async** (`AuditLogger` in `port.py`) |
| Table | `audit_events` (migration `005_audit_events.sql`) | `audit_events` too (backend migrations 001–003): **same name, different columns**, so they cannot share one database |
| Hash | `sha256(JSON.stringify([seq, recordedAt, …]))` | canonical JSON (`canonical.py`), per workspace |
| Action names | free text | must be in `AuditAction` (`catalogue.py`) |
| `details` | anything, including prompt text, emails, file names, case input | ids, counts, codes and hashes only. Required keys per action. `prompt`, `content`, `body`, … are rejected |
| Roles | `admin / operator / auditor / system` | `ADMIN / OPERATOR / AUDITOR / SYSTEM / AI` |
| Workspace | none | `workspace_id` required (`CASE_WORKSPACE_ID`) |
| Per-request trail | none | `execution_id` + `EXECUTION_CLOSED` + `seal_provenance` + `verify_lineage` |

---

## 2. Template events (`routes/templates.py`)

All of them: `target="template:<templateId>"`, `source="WEB_APP"`, `execution_id=None`.

`template_hash` = `sha256_hex({name, steps without "position"})`, using the helper in
`standardization/utils.py`, so every module hashes a template the same way.

| Line | Today | Log this instead | Required `details` | What has to change |
|---|---|---|---|---|
| 54 | `TEMPLATE_DRAFTED` `{prompt[:500], origin}` | `AI_TEMPLATE_DRAFTED`, actor `qwen3.5:9b`, role `AI` | `template_id`, `template_version`, `template_hash`, `prompt_hash` | **Stop storing the prompt text.** Store `sha256(prompt)` only |
| 65 | `TEMPLATE_CREATED` `{name, steps}` | `TEMPLATE_CREATED` | `template_id`, `template_version`, `template_hash`, `origin` (`MANUAL` / `AI_DRAFTED`) | Add the hash and origin; drop `name` |
| 86 | `TEMPLATE_EDITED` `{name, steps}` | `TEMPLATE_UPDATED` | `template_id`, `template_version`, `previous_hash`, `template_hash`, `changed_fields` | Hash before and after the edit. `changed_fields` holds field names only (`["name","steps"]`) |
| 97 | `TEMPLATE_DEACTIVATED` `{name}` | `TEMPLATE_DEACTIVATED` | `template_id`, `template_version`, `reason_code` | The API has no reason field. Use a fixed code, e.g. `MANUAL_DEACTIVATION` |
| 110 | `TEMPLATE_APPROVED` `{name, comments}` | `TEMPLATE_APPROVED` | `template_id`, `template_version`, `template_hash`, `self_approved` | `self_approved = (actor == template.createdBy)`. Comment text → `comment_hash` (optional) |
| 123 | `TEMPLATE_REJECTED` `{name, comments}` | `TEMPLATE_REJECTED` | `template_id`, `template_version`, `reason_code` (+ optional `comment_hash`) | The comment is free text and may contain personal data. Store `comment_hash` and a code such as `REJECTED_BY_REVIEWER` |
| 134 | `TEMPLATE_ACTIVATED` `{name}` | `TEMPLATE_ACTIVATED` | `template_id`, `template_version` | Drop `name` |

---

## 3. Run events (`services.py`, `InstanceService`)

All of them: `target="execution:<instanceId>"`, `execution_id=<instanceId>`, `source="WEB_APP"`.

| Line | Today | Log this instead | Required `details` | What has to change |
|---|---|---|---|---|
| 276 `start()` | `WORKFLOW_STARTED` `{templateId, steps, input}` | 1. `JOB_RECEIVED` (`source=WEB_APP`)<br>2. `TEMPLATE_MANUALLY_SELECTED`<br>3. `TEMPLATE_INSTANTIATED`<br>4. `GATE1_SUBMITTED` | 2: `ai_template_id: null`, `template_id`, `template_version`, `source_template_hash`<br>3: `template_id`, `template_version`, `working_copy_id` (= instance id), `revision: 0`, `content_hash` | **Stop storing the case `input`** (personal data). One event becomes four. See open question Q1 for where Gate 1 goes |
| — (missing) | — | `EXECUTION_STARTED` after Gate 1 | `approved_template_hash`, `executed_template_hash` | New. Both hashes come from the step snapshot |
| 311 `respond()` | `APPROVAL_GRANTED` / `APPROVAL_REJECTED` `{stepId, comments}` | `GATE1_APPROVED` / `GATE1_REJECTED`, or `GATE2_APPROVED` / `GATE2_REJECTED` | Gate 1: `revision`, `approved_template_hash`<br>Gate 2: `document_hash`<br>(+ optional `comment_hash`) | Comments → `comment_hash`. Depends on Q1 |
| 321 (reject path) | no event | `EXECUTION_CLOSED` (`REJECTED_GATE1` / `REJECTED_GATE2`), then `seal_provenance` | `final_status` | New |
| 391 `submit_intake()` | `WORKFLOW_INPUT_READ` `{stepId, fileName, bytes, method, aiSummary}` | `ATTACHMENT_EXTRACTED` | `attachment_count: 1`, `file_hashes: [sha256(data)]`, `extracted_chars: len(text)` | **Drop `fileName`.** Hash the bytes |
| — (missing, intake AI summary) | — | `AI_CONTENT_GENERATED`, role `AI` | free-form (ids/counts only) | New |
| — (missing, `runner.py` document step) | — | `DOCUMENT_GENERATED` | free-form, include `document_hash` | New. Must come after `GATE1_APPROVED` |
| — (missing, `runner.py` gmail/telegram) | — | `JOB_DELIVERED` | free-form, e.g. `recipient_hash` | New. Must come after `GATE2_APPROVED`. These nodes are simulated today, so it is logged only if they really send |
| — (missing, `StepFailed`) | — | `EXECUTION_FAILED`, then `EXECUTION_CLOSED` (`FAILED`) + seal | `final_status` | New |
| 435 `cancel()` | `WORKFLOW_CANCELLED` `{at}` | `EXECUTION_CANCELLED`, then `EXECUTION_CLOSED` (`CANCELLED`) + seal | `reason_code` · `final_status` | Add a fixed code, e.g. `CANCELLED_BY_OPERATOR` |
| 457 `_after()` | `WORKFLOW_COMPLETED` `{steps}` | `EXECUTION_CLOSED` (`DELIVERED`) + seal | `final_status` | See Q3 |

**Order is checked by `verify_lineage`:** `EXECUTION_STARTED`, `ATTACHMENT_EXTRACTED`,
`AI_CONTENT_GENERATED` and `DOCUMENT_GENERATED` must come after `GATE1_APPROVED`, and
`JOB_DELIVERED` after `GATE2_APPROVED`.

---

## 4. Member events (`routes/operators.py`)

| Line | Today | Proposal |
|---|---|---|
| 46 | `MEMBER_RESTORED` `{email, role}` | `WHITELIST_ADDED` (security, Amirul) |
| 57 | `MEMBER_INVITED` `{email, role}` | `WHITELIST_ADDED` |
| 82 | `MEMBER_ROLE_CHANGED` `{from, to}` | no catalogue action yet. Decide with Amirul (Q4) |
| 106 | `MEMBER_REVOKED` `{email}` | `WHITELIST_REMOVED` |

All four store the **email** today. Use the member id or `sha256(email)` instead.
These are owned by security (Amirul). The auth gateway (`template-module/server/src/auth-gateway`)
also has its own `audit.ts`, which is out of scope for this list.

---

## 5. Files removed or changed in template-module/api

| File | Action |
|---|---|
| `app/audit.py` | delete (`AuditStore`, own hash, own verifier) |
| `app/routes/audit.py` | delete (`/api/audit`) |
| `migrations/005_audit_events.sql` | **keep** for now: the auth gateway writes its own events into this table (§12.1) |
| `app/deps.py` | pass `app.state.audit_service` (an `AuditLogger` + `ProvenanceSealer`) instead of `AuditStore` |
| `app/main.py` | drop `audit_routes`; start with `audit_lifespan` |
| `app/services.py`, `app/routes/templates.py`, `app/routes/operators.py` | every call from §2–§4 |
| `tests/test_contract.py` | drop the test that pins the Node hash |
| `*.log`, `__pycache__/` (29 files) | remove from git and add to `.gitignore` |

Only `src/audit/port.py`, `catalogue.py` and `errors.py` are imported (plan §6 rule).
Tests use `MemoryAuditLogger` (`.events`, `.sealed`).

---

## 6. Dashboard changes

| File | Today | After |
|---|---|---|
| `dashboard/src/api/client.ts:571` | `GET /api/audit?…` | `GET /api/v1/audit/events?…` |
| `client.ts:576` | `GET /api/audit/events/:id` | `GET /api/v1/audit/events/:id` |
| `client.ts:582` | `POST /api/audit/verify` | `POST /api/v1/audit/verify` |
| (new) | — | `GET /api/v1/audit/executions`, `POST /executions/:id/verify-lineage`, `POST /export` |
| `dashboard/src/api/types.ts:257` | `AuditEvent`, `AuditPage`, `AuditVerification` | new shapes (below) |

Response shape: the Audit API wraps everything in
`{ success, data, error, metadata }`, with the page numbers in `metadata`
(`total`, `limit`, `offset`). The template-module API returns the object directly.

| Dashboard field today | Audit API field |
|---|---|
| `id` | `event_id` |
| `sequence` | `seq` |
| `recordedAt` | `event_timestamp` |
| `actorId` / `actorRole` | `actor_id` / `actor_role` (uppercase) |
| `action`, `outcome`, `details` | same names |
| `targetType` / `targetId` | `target_type` / `target_id` |
| `prevHash` / `hash` | `previous_hash` / `current_hash` |
| — | new: `event_type`, `source`, `execution_id`, `workspace_id` |
| verify: `verified`, `checked`, `brokenAt`, `headHash` | `status`, `events_checked`, `broken_at_seq`, `head_hash` |

Two options: change the components to the new names, or map once in `client.ts` so the
components stay as they are. **Mapping in `client.ts` is the smaller change.**

Login already works: the auth gateway sends `x-mock-user`, `x-mock-role` and `x-mock-workspace`
to every request (`auth-gateway/middleware.ts:161-165`), and the gateway already sends `/api/v1/*`
to `FASTAPI_BASE_URL`.

---

## 7. Open questions for the team

**Q1. Where are Gate 1 and Gate 2?** In template-module, `approval` is an ordinary step a
template can put anywhere, and steps before it (review, validation, even `document`) run straight
away. The Audit module expects a fixed shape: Gate 1 approves the plan **before** anything runs,
and Gate 2 approves the document **before** it is delivered. The proposal (plan D7): the engine
always pauses for Gate 1 right after `start()`, and the first `approval` step after a `document`
step is Gate 2. Without this, `verify_lineage` fails for most runs.

**Q2. Sync vs async, and Pattern A.** template-module uses sync `psycopg` and sync routes.
`log_event` is async and, for Pattern A, has to run inside the same transaction as the template
change. Options: (a) make the template routes and repos async (cleanest, more work), or
(b) log right after the commit (Pattern B) and accept that a failed audit write does not roll the
change back. (b) is faster; it should be written down as a known limit.

**Q3. A run with no delivery step.** `FinalStatus` has `DELIVERED`, `REJECTED_GATE1`,
`REJECTED_GATE2`, `UNSUPPORTED`, `FAILED` and `CANCELLED`. A run that only writes a document
and stops has no `JOB_DELIVERED`. Should it close as `DELIVERED`, or does Audit add `COMPLETED`?

**Q4. `MEMBER_ROLE_CHANGED`.** The catalogue has no action for a role change. Add one (security
event, owned by Amirul), or leave role changes out of the trail?

**Q5. One server.** `template-module/api` and `backend/` both listen on port 8000. Moving the
routers into `backend/src/workflow/` (plan §2) gives one FastAPI app and one database, as the team
decided on 15 Nov. Until then, one of them has to move port.

**Q6. Old data.** Events already in template-module's `audit_events` cannot be moved into the
new chain (their hashes would change). Proposal: start fresh for the demo.

---

## 8. Suggested order

1. Agree Q1–Q6.
2. Audit side (Ain): add whatever Q3/Q4 decide to `catalogue.py`, with tests.
3. Workflow side (Sam): template events (§2), then run events (§3), each with
   `MemoryAuditLogger` tests.
4. Dashboard (§6): switch to `/api/v1/audit`.
5. Remove template-module's own audit (§5).
6. End-to-end check: one run from the dashboard → `POST /api/v1/audit/executions/<id>/verify-lineage` returns `VALID`.

---

## 9. Proposed option: keep `template-module/api` where it is and connect Audit to it

The unification plan moves the workflow code into `backend/src/workflow/`. Since both sides
are now Python FastAPI, there is a smaller way to reach "one server, one database, one audit
trail" that keeps Sam's code where it is.

### 9.1 How template-module/api differs from the plan today

| Plan says | template-module/api today | Impact |
|---|---|---|
| Code in `backend/src/workflow/` and `ai_intent/` | separate FastAPI app in `template-module/api/` | medium: acceptable with this option |
| One DB through `storage/database.py` | own DB (`template_module`) and own connection | medium |
| Log through the `AuditLogger` port | own `AuditStore` and own `audit_events` table | **high** |
| Gate 1 / Gate 2 fixed in the engine; no `approval` step type (D7) | `approval` is an ordinary step that can go anywhere | **high**: `verify_lineage` fails |
| Approved template → new version, `/versions` endpoint (D6) | no `/versions` endpoint | low |
| LangGraph + Postgres checkpointer | plain runner (`execution/runner.py`) | low: does not affect Audit |
| Use `backend/src/document_generators/` | own `documents.py` | low |
| AI matcher: `StandardMessage` → template (S3) | missing; email/telegram triggers are placeholders | medium |
| `FAILED` status, `EXECUTION_CLOSED`, provenance seal | missing | high (for Audit) |
| Migrations with `GRANT`s for `case_app` | connects as superuser `postgres` | medium |

Already as planned: routes and JSON shapes for the dashboard, roles, D1 (self-approval allowed),
cancel as `CANCELLED`, business rules.

### 9.2 Things that affect Audit and Standardization now

1. **docker-compose port.** Commit `451f273` changed the host port from `5432` to `5433` and
   added `POSTGRES_DB: template_module`. Audit's integration tests default to `5432`
   (`backend/tests/audit/integration/conftest.py:38`), and the comments in `docker-compose.yml`
   and `storage/database.py` still say `5432`. Agree on one port and update every place that names it.
2. **Same table name.** Both sides create `audit_events` in the `public` schema with different
   columns. Safe only while the databases are separate.
3. **`db_query` can read the audit table.** `audit_events` is in `QUERYABLE_TABLES`
   (`app/schemas.py:95`). Remove it before the databases are merged, so a workflow cannot read the audit trail.
4. **Standardization** is untouched but unused: no matcher takes a `StandardMessage` yet.

### 9.3 How to connect

```
dashboard ──/api──▶ auth gateway ──▶ template-module/api  (one FastAPI app, port 8000)
                                       ├── /api/templates, /api/instances, … (Sam, unchanged paths)
                                       ├── /api/v1/audit/…                    (Ain's router, mounted)
                                       └── one PostgreSQL database
                                           public.* = Sam's and the gateway's tables
                                           audit.*  = Audit's tables
```

1. **Mount Audit in Sam's app.** In `app/main.py`, wrap the existing lifespan with
   `audit_lifespan` and `include_router(src.audit.routes.router)`. The `backend/` folder goes on
   the import path, the same way `tests/test_contract.py` already does it. One server, one port.
2. **Replace `AuditStore` with a small adapter.** Sam's routes are sync (`def`), and FastAPI runs
   them in a worker thread. From there, `anyio.from_thread.run(audit.log_event, ...)` can call the
   async `log_event`. **Sam's repos and routes do not have to become async.** Template events are
   then logged right after the commit (Pattern B, see Q2).
3. **One database, as planned (AUDIT_MODULE_PLAN §12.1 #12).** Audit's tables go in their own
   schema, `audit`, because `public.audit_events` is already used by the gateway (§12.1). Audit's
   SQL files and repository do not change: the connection URL sets `search_path=audit`. Audit
   connects as `case_app`, so the protection triggers cannot be bypassed.
4. **Still required in Sam's code** (Audit rejects the calls otherwise): the `details` changes in
   §2–§3, the missing events, and the gate change (Q1 / D7).
5. **Later:** the AI matcher (S3) connects Standardization. Moving the folder into `backend/` can
   happen after the demo, or never.

### 9.4 Proof of concept first

Before changing all 17 call sites: mount Audit, add the adapter, and convert **one** event
(`TEMPLATE_CREATED`) end to end: create a template from the dashboard, see it at
`/api/v1/audit/events`, and run `/api/v1/audit/verify`. If that works, the rest is the same pattern.

---

## 10. Time estimate

This whole integration is **Audit Phase 6 ("Plug in")** in `AUDIT_MODULE_PLAN.md` §11. Audit
Phases 0–5 (including the read API and export) are already done and merged. To avoid confusing the
two numberings, the integration steps below are called **I0–I6**.

Working days, assuming Q1–Q6 are agreed first and both people work on it.

| Step | Work | Who | Days |
|---|---|---|---|
| I0 | Agree Q1–Q6, fix the docker-compose port | team | 0.5–1 |
| I1 | Proof of concept (§9.4): mount, adapter, audit DB URL, gateway routing (§12.2), one event | Ain (+ Sam to review) | 1 |
| I2 | Template events (§2), 7 call sites + tests | Sam or Ain | 1 |
| I3 | Gate 1 / Gate 2 in the runner (D7) + run events (§3) + tests | Sam | 2–3 |
| I4 | Dashboard audit page → `/api/v1/audit` (§6) | Ain (+ Amirul for `types.ts`) | 1 |
| I5 | Remove template-module's own audit (§5), `.gitignore`, RUNBOOK | Sam | 0.5 |
| I6 | End-to-end check + fixes | both | 1 |
| | **Backend + minimal dashboard switch** | | **7–8.5 working days of effort**; about **5 calendar days** with I2–I3 and I4 in parallel |

I3 is the biggest piece and the most uncertain, because it changes how a run behaves and the
dashboard's run page. I4 can run in parallel with I2–I3.

### 10.1 Frontend work not counted above

I4 only points the existing audit page at the new API. The dashboard has no screen yet for
most of what the Audit module offers, and D7 changes other pages too.

| # | Work | File(s) | Who | Days | Priority |
|---|---|---|---|---|---|
| F1 | "Export report" calls `POST /api/v1/audit/export` (JSON + PDF). Today it only saves the events already in the browser, so the export is not logged (`AUDIT_EXPORTED`) and has no file hash | `features/audit/components/AuditTrailList.tsx:120-135` | Ain | 0.5 | must |
| F2 | Requests view: list `GET /executions`, one request's events + provenance record, a "Verify lineage" button | new component under `features/audit/` | Ain | 1.5–2 | should (it is what makes Audit more than a log) |
| F3 | Run page: Gate 1 / Gate 2 labels from `pendingApproval.gate`, new `FAILED` status | `features/runs/RunDetail.tsx`, `RunsView.tsx`, `api/types.ts` | Sam | 0.5–1 | must if I3 is done |
| F4 | Editor: remove the `approval` node from the palette (D7) | `NodeRegistry.ts`, `NodeCatalog.tsx`, `nodes/ApprovalNode.tsx` | Amirul | 0.5 | must if I3 is done |
| F5 | Past verifications list (`GET /verifications`) | `features/audit/` | Ain | 0.5 | nice to have |
| | **Total frontend extra** | | | **3–4.5** | |

### 10.2 Full total

| Scope | Effort | Calendar (people working in parallel) |
|---|---|---|
| Backend + minimal switch (I0–I6) | 7–8.5 days | ~5 days |
| + F1, F3, F4 (must) | +1.5–2 days | ~6 days |
| + F2 (requests / lineage view) | +1.5–2 days | ~7 days |
| + F5 | +0.5 day | ~7 days |
| **Everything** | **about 11–13 days** | **about 7–8 calendar days** |

Starting Monday 1 Dec, everything lands around 9–10 Dec, which leaves only a few days before week 10.
Suggested cut line if needed: do I0–I6 + F1, F3, F4 first; F2 next; F5 only if time is left.

**If time runs out (minimum cut):** I0–I2 + I4 + I5 (about 4 days) already give one server, one audit trail,
and template events in the dashboard. Without I3, run events are recorded but
`verify_lineage` will not return `VALID`. Write that down as a known limitation.

---

## 11. Scope: who owns what

The rule: **Audit makes the connection work. It does not rework the other modules.**
Each module stays with its owner. Audit only touches the places in other people's code that
*call* Audit, and only with the owner's agreement.

### 11.1 Three layers

| Layer | What | Who changes it |
|---|---|---|
| **Audit's own** | `backend/src/audit` (Phases 0–5 done; Phase 6 = this document), `backend/src/standardization`, the dashboard Audit page (I4, F1, F2, F5) | Ain |
| **Connection points** in template-module/api | the 17 `audit.record(...)` calls → `log_event` (§2–§4); mounting Audit in `main.py`; the adapter that replaces `AuditStore`; removing `audit.py` and `routes/audit.py`; removing `audit_events` from `QUERYABLE_TABLES` | Ain may prepare them; **Sam reviews and approves (PR)** |
| **Owners' own logic** | Sam: runner and node handlers, AI drafting, business rules, documents, intake/OCR. Amirul: Google login, sessions, invitations, vault, dashboard editor | Owner only. Bugs found there are reported, not fixed by Audit |

### 11.2 The boundary case: Gate 1 / Gate 2 (I3)

The gates are engine logic, so they are Sam's. Audit's part (gate events in the catalogue,
gate-order check in `verify_lineage`) is already done. If I3 is not finished, the report says:
*"Audit is ready for gate events; the engine does not emit them yet."* Audit's own scope is still complete.

### 11.3 Amirul's auth gateway has a third audit trail

`template-module/server/src/auth-gateway/audit.ts` records 8 events (`ROOT_ADMIN_INITIALIZED`,
`OPERATOR_INVITED`, `OPERATOR_INVITATION_WITHDRAWN`, `INVITATION_ACCEPTED`,
`AUTHENTICATION_SUCCESS`, `AUTHENTICATION_FAILED`, `AUTHENTICATION_LOGOUT`, `OPERATOR_REVOKED`)
into the old Node audit chain. So today there are **three** audit trails: Node (gateway),
template-module/api, and Audit.

The gateway is Node, so it cannot import `src/audit`, and the Audit API is read-only by design.
Connecting it would need a small internal write endpoint (about 1 day, plus a decision on how the
gateway authenticates to it). **Proposal: out of scope for the demo**, listed as future work.
If the team wants it, the matching catalogue actions are `AUTH_FAILED`, `WHITELIST_ADDED` and
`WHITELIST_REMOVED`. The others need new entries.

### 11.4 Standardization

`standardize_message(...)` is meant to be called by Ingress (Amirul) and its output used by the
AI matcher (Sam, plan S3). Neither exists yet. Audit/Standardization's part is to keep
`standardize_message` ready and documented. The connection itself waits for those two modules.

### 11.5 Ain's scope in numbers

I1 + I2 + I4 + F1 + F2 (+ F5 if time) + I6 together: about **5–6 days with AI help**.
I3 and I5 belong to Sam (Ain may prepare them as a PR for Sam to review). F3 is Sam's, F4 is Amirul's.

---

## 12. Findings from a full read of template-module/api (27 Nov)

All of `template-module/api` was read (about 4,000 lines: app, execution, routes, migrations, tests),
plus the parts of the auth gateway and dashboard that route requests. The dev log shows Sam's API
already runs a full flow end to end (create → approve → run → respond → intake → document).

### 12.1 Blocker: `audit_events` is already taken in the workflow database

The auth gateway (Node, `template-module/server/src/auth-gateway/index.ts:139`) writes its own
events through `PostgresAuditLog` into `audit_events` in the **same database** as Sam's tables
(the gateway also has foreign keys to Sam's `operators` table, so those two must share a database).
Audit's migration `001_audit_tables.sql` creates a table with the same name and different columns,
so Audit's tables cannot go into that database's `public` schema.

To keep the planned single database, Audit's tables go in a schema called `audit` (§9.3 step 3).
This needs:

* A one-time `CREATE SCHEMA audit`, owned by `case_owner`, with `USAGE` granted to `case_app`.
* Audit's URLs (migrations and app) set `search_path=audit`, so the existing SQL files create and
  read `audit.audit_events` without being edited.
* `audit_lifespan` to read its own URL (`AUDIT_DATABASE_URL`), because Sam's `config.py` already
  uses `DATABASE_URL` for a connection without that `search_path`. A small change in
  `src/audit/routes.py`, which is Audit's own code.

### 12.2 Gateway routing needs a config change

The gateway (port 8080) sends `/api/v1/*` to `FASTAPI_BASE_URL` and everything else to
`LEGACY_NODE_API_URL`, and refuses to start if the two are the same URL
(`auth-gateway/config.ts:174`). In `.env.example`, `LEGACY_NODE_API_URL` is still the old Node
workflow API (`:8001`). Sam's dev log shows the dashboard talking to her API directly
(`VITE_API_PROXY=http://127.0.0.1:8000`), which bypasses the gateway.

When Audit is mounted inside Sam's app, both kinds of path go to the same server (`:8000`). Options
to test in I1: point `LEGACY_NODE_API_URL` at `:8000` and leave `FASTAPI_BASE_URL` unset with a
prefix list that matches nothing, or a one-line change in the gateway (Amirul) to allow the two
URLs to be equal. Without the gateway, Audit's mock auth also needs the `X-Mock-*` headers,
which only the gateway adds.

### 12.3 Workspace id must match

The gateway sends `x-mock-workspace` = `AUTH_WORKSPACE_ID` (default
`6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b`). Events written by the workflow must use the **same** value
as `CASE_WORKSPACE_ID`, or the dashboard will show an empty audit page.

### 12.4 Things in Sam's code that matter for the mapping

| Finding | Where | Effect on Audit |
|---|---|---|
| A failed step leaves the run **`PAUSED`**, not failed; there is no `FAILED` status in the DB check | `execution/runner.py:57-73`, `002_workflow_instances.sql:12` | `EXECUTION_FAILED` needs a new status (migration + runner change, Sam) |
| Approval and intake are both "gates" in the runner; any number of `approval` steps | `runner.py:39` | confirms Q1 |
| Template routes log **after** the service commits | `routes/templates.py` | already Pattern B, matches Q2 option (b) |
| Document handler returns the file path and size, but no hash | `documents.py:183-191` | add `sha256(file)` for `DOCUMENT_GENERATED` / Gate 2 |
| Operator ids are short text (`ops-admin`, `op-1a2b3c4d`) | `repos.py:153` | fine as Audit `actor` |
| Roles are lowercase (`admin`) | `auth.py` | adapter uppercases them |
| Sync `psycopg` connection pool, sync routes (the intake route is `async`) | `db.py`, `routes/instances.py:62` | the adapter must work from both; `anyio.from_thread.run` only from sync routes, `await` in the async one |
| LLM and file reader outputs are stored in `step_runs.result` (full text) | `handlers.py`, `services.py:383` | fine: that is workflow data, not audit data. Audit stores hashes and counts only |
| `db_query` can read `audit_events` | `schemas.py:95` | remove before demo (§9.2) |
| Both migration runners use a table called `schema_migrations` | `app/migrate.py`, `src/storage/migrate.py` | no clash with two databases |

### 12.5 Smaller things (not blocking, tell Sam)

* `requirements.txt` has no `openpyxl` or `pytesseract`/`Pillow`, but the code imports them
  (Excel reader, OCR). They fail only when those nodes run.
* There is no `.env.example` in `template-module/api`, though its README tells you to copy one.
* `LAUNCH-AND-DEMO.md` still describes the Node server (`npm run dev:server`, `npm run dev:web`,
  "51 tests").
* Logs and `__pycache__` are committed (§5).
