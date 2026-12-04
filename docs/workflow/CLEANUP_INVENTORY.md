# Cleanup inventory — legacy, placeholder and unused surfaces

**Status:** Option B is executed (commit `1c97408`). Rows marked *Done* were
untracked, ignored and removed from disk; every other row is still a
recommendation only.
**Date:** 2026-12-04

Sizes are from the working tree on this machine. Git tracking was checked with
`git ls-files`.

## 1. Backend surfaces

| Item | What it is | Classification | Evidence | Recommendation | Owner / approval |
|---|---|---|---|---|---|
| `backend/src/secure_api/` (116 KB, 6 modules) | Sprint 2 "Secure API Layer" placeholder: `/api/v1/resources` CRUD, mock `get_user_context`, `DatabaseConnection` whose `connect/fetch/execute` are no-ops and whose `init_database` is never called | **Obsolete placeholder** | Mounted at `backend/server.py:275`; its only test is `backend/tests/secure_api/test_fixtures.py` (fixtures, no route tests); it does not use `app.state.database` | Remove the router and package, **or** port it to the shared async `Database` with real auth and tests. Do not leave a mock-auth CRUD API mounted in production. | Original secure-api owner + module lead; requires approval |
| `/api/resources` wording in older docs | The actual prefix is `/api/v1` (`APIRouter(prefix="/api/v1")`), paths `/api/v1/resources…` | **Documentation error** | `backend/src/secure_api/routes.py:27` | Corrected in `docs/workflow/PROGRESS.md`; no code change | Workflow docs owner (done) |
| `backend/src/secure_api/database.py` query templates | Reference SQL for a future resource store; refers to `resources`, `workspace_members` tables that are not in `backend/migrations/` | **Unused reference** | No caller; tables absent | Keep only if the owner ports the module; otherwise remove with the package | Secure-api owner |
| `_legacy/` (166 MB) | Archive: old `_legacy/backend/` LangGraph prototype, `_legacy/dashboard/` old React copy including `dist`, `_legacy/template-module/` (nested `.git`), `_legacy/docs` | **Removed — obsolete archive** | Absent from `develop`; every `_legacy/backend` file has a live `backend/` counterpart (47 byte-identical, 14 earlier revisions); nested repo `main` `6719363` still equals its GitHub remote, with a clean tree and no stashes | Untracked and ignored (`.gitignore:39`) in `1c97408`, then deleted from disk. Any file is recoverable from `f4bd2632`. | Done |
| `template-module/` (520 MB) | Original Node/Express server plus its FastAPI `api/` replacement, `node_modules`, `output`, logs and a nested `.env` | **Removed — superseded by `backend/`** | Absent from `develop` (0 of 4,829 tracked paths); the `UNIFICATION_PLAN.md` §9 step 6 precondition is met (`backend/src/security/routes.py` serves `/api/operators`); no Compose, `start-dev`, dashboard or workflow reference remains | Untracked and ignored (`.gitignore:38`) in `1c97408`, then deleted from disk. All 28,414 tracked files are recoverable from `f4bd2632`. | Done |
| `backend/src/audit/` and `docs/audit/` | Audit Module (not Workflow-owned) | **Other module owner** | Protected by the mandatory rules | No changes; the three missing actions are handed off in `AUDIT_HANDOFF.md` | Audit owner |

## 2. Dashboard surfaces

| Item | What it is | Classification | Evidence | Recommendation | Owner / approval |
|---|---|---|---|---|---|
| `dashboard/src/api/nodes.ts` (4 KB) | Fetches `GET /api/nodes` with a fallback catalogue | **Unreferenced** | No import outside its own file; it imports `lib/nodeCatalog.ts` | Keep temporarily as the intended server-catalogue client, or remove with its closure after approval | Dashboard owner |
| `dashboard/src/lib/nodeCatalog.ts` (20 KB) | Offline mirror of the node catalogue | **Unreferenced outside the dead closure** | Imported only by `api/nodes.ts`, `NodeSettingsFields.tsx`, `StepNode.tsx`; none of those is imported by a screen | Remove as a set, or wire the editor to `GET /api/nodes` and keep one source of truth | Dashboard owner |
| `dashboard/src/features/workflows/components/StepNode.tsx` | Unused node renderer | **Unreferenced** | No imports | Remove with the closure, or use it in the editor | Dashboard owner |
| `dashboard/src/features/workflows/components/NodeSettingsFields.tsx` | Unused field renderer | **Unreferenced** | No imports | Same | Dashboard owner |
| `dashboard/src/features/workflows/components/AIGeneratorChatModal.tsx` | Older AI modal | **Unreferenced** | No imports; `WorkflowsView` uses its own generate dialog | Remove after confirming no planned reuse | Dashboard owner |
| `RequestDraftModal.tsx`, `TemplateReviewPanel.tsx` | Operator draft request, review/reject/version panel | **Intentionally retained, wired** | Imported by `WorkflowsView.tsx` | Keep | Workflow/dashboard owner |
| `/api/nodes`, `/api/nodes/health` | Backend catalogue and model health routes | **Active API, currently unused by the dashboard** | No dashboard caller (comments only); route tests cover health | Keep as a public contract; use them when the editor moves to the server catalogue | Workflow owner |
| `dashboard/src/components/tour/*`, `usePresence.ts`, `features/notifications/*` | Shared/other-module surfaces | **Other module / shared** | Used by `App`/`Sidebar`/security features | No action | Respective owners |

## 3. Repository hygiene (no action taken)

| Item | Classification | Recommendation |
|---|---|---|
| `venv/` + `.venv/` (4,537 tracked files) | **Tracked dependency trees** | Needs explicit approval for `git rm -r --cached`; the root `.gitignore` already covers new files. Do not rewrite history |
| `output/`, `samples/`, `screenshots/`, root PDFs | **Tracked generated artifacts** | Committed by the `f4bd2632` add-all. Untrack them in a dedicated commit if they should not ship, otherwise keep them as demo assets |
| `api-dev.log`, `preview.log`, `.vscode/settings.json.local` | **Untracked, now ignored** | Covered by `.gitignore` (`*.log`, line 43) and deleted from the index in `1c97408` |
| `SAMANTHA PROMPT.txt` | **Untracked specification** | Decide whether to commit deliberately or ignore; currently read as the task boundary |
| `DEMO-SCRIPT.md` | **Tracked demo guide (updated)** | Now starts the unified stack (`start-dev`, `backend/` on 8000, dashboard 5174, Google sign-in, `/health`), matching `RUNBOOK.md` |
| `PR-workflow-engine.md`, `PR-ai-intent.md`, `COMMIT-PLAN.md` | **Tracked historical notes** | Describe the earlier `template-module` era and now say so; use `RUNBOOK.md` for current setup |
| `backend/migrations/001`–`014` | **Active schema** | `014_workflow_deliveries.sql` is the current Workflow ledger; never edit applied migrations |

## 4. Suggested order (after approval)

**Done** — `template-module/` and `_legacy/` retirement, plus the root ignore
rules (commit `1c97408`).

Still open, each needing its owner's approval:

1. Remove or port `secure_api` (avoids a mounted mock-auth API).
2. Resolve the dead dashboard catalogue closure, keeping one source of truth.
3. Untrack dependency trees (`venv/`, `.venv/`) in a dedicated commit.

None of these is required for the Workflow Module to function today.
