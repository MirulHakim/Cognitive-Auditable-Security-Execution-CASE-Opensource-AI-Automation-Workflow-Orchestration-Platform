# Cleanup inventory — legacy, placeholder and unused surfaces

**Status:** recommendations only. Nothing was deleted, disconnected or moved.
**Date:** 2026-12-04

Sizes are from the working tree on this machine. Git tracking was checked with
`git ls-files`; all paths below were preserved.

## 1. Backend surfaces

| Item | What it is | Classification | Evidence | Recommendation | Owner / approval |
|---|---|---|---|---|---|
| `backend/src/secure_api/` (116 KB, 6 modules) | Sprint 2 "Secure API Layer" placeholder: `/api/v1/resources` CRUD, mock `get_user_context`, `DatabaseConnection` whose `connect/fetch/execute` are no-ops and whose `init_database` is never called | **Obsolete placeholder** | Mounted at `backend/server.py:275`; its only test is `backend/tests/secure_api/test_fixtures.py` (fixtures, no route tests); it does not use `app.state.database` | Remove the router and package, **or** port it to the shared async `Database` with real auth and tests. Do not leave a mock-auth CRUD API mounted in production. | Original secure-api owner + module lead; requires approval |
| `/api/resources` wording in older docs | The actual prefix is `/api/v1` (`APIRouter(prefix="/api/v1")`), paths `/api/v1/resources…` | **Documentation error** | `backend/src/secure_api/routes.py:27` | Corrected in `docs/workflow/PROGRESS.md`; no code change | Workflow docs owner (done) |
| `backend/src/secure_api/database.py` query templates | Reference SQL for a future resource store; refers to `resources`, `workspace_members` tables that are not in `backend/migrations/` | **Unused reference** | No caller; tables absent | Keep only if the owner ports the module; otherwise remove with the package | Secure-api owner |
| `_legacy/` (166 MB, untracked) | Archive: old `_legacy/backend/server.py` LangGraph prototype, `_legacy/dashboard/` old React copy including `dist`, `_legacy/template-module/` (nested `.git`), `_legacy/docs` | **Obsolete archive, intentionally preserved** | `git ls-files _legacy` → 0 files; nested repo means `git add -A` could add unintended history | Keep out of Git. Archive externally or add a root ignore entry; never `git add` the nested `.git`. | User/team; requires approval |
| `template-module/` (520 MB, untracked) | Original Node/Express server plus its FastAPI `api/` replacement, `node_modules`, `output`, logs and a nested `.env` (ignored only by its own nested `.gitignore`) | **Intentionally retained legacy fallback** | `UNIFICATION_PLAN.md` §1 says it is deleted only as the last step; no step has approved that; `git ls-files template-module` → 0 files | Retain until the team confirms the FastAPI app fully replaces it. Before any removal: stop its processes, confirm no dashboard proxy target, exclude `node_modules`/`.env` from Git, and get owner approval. | Previous module owner / team lead |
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
| `venv/` + `.venv/` (4,537 tracked files of 4,851) | **Tracked dependency trees** | Needs explicit approval for `git rm -r --cached` plus a `.gitignore` entry; do not rewrite history |
| `output/`, `samples/`, `screenshots/`, `api-dev.log`, `preview.log`, root PDFs, `.vscode/settings.json.local` | **Untracked user artifacts** | Add root ignore entries after approval; do not delete |
| `SAMANTHA PROMPT.txt` | **Untracked specification** | Decide whether to commit deliberately or ignore; currently read as the task boundary |
| `DEMO-SCRIPT.md` | **Untracked, stale demo guide** | Still targets `template-module/api` on port 8000; the current stack is `backend/` on 8000 + dashboard 5174. Preserved unchanged; use `RUNBOOK.md` for demos or update it deliberately |
| `PR-workflow-engine.md`, `PR-ai-intent.md`, `COMMIT-PLAN.md` | **Untracked historical notes** | Describe the earlier `template-module` state; preserved for history, not current setup instructions |
| `backend/migrations/001`–`014` | **Active schema** | `014_workflow_deliveries.sql` is the current Workflow ledger; never edit applied migrations |

## 4. Suggested order (after approval)

1. Remove or port `secure_api` (avoids a mounted mock-auth API).
2. Resolve the dead dashboard catalogue closure, keeping one source of truth.
3. Decide on the `template-module` retirement and root ignore rules.
4. Untrack dependency trees in a dedicated commit.
5. Only then consider archiving `_legacy/` outside the repository.

None of these is required for the Workflow Module to function today.
