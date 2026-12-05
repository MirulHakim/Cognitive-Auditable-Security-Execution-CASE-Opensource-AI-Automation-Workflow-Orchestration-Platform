# Cleanup inventory — legacy, placeholder and unused surfaces

**Status:** Option B is executed (commit `1c97408`) and the Stage 2 cleanup is executed on
`feature/ai-intent-2` (2026-12-05) as **unstaged changes**. Rows marked *Done* were
untracked, ignored and removed from disk; rows marked *Removed* were tracked and deleted and
remain unstaged; every other row is still a recommendation only.
**Date:** 2026-12-04 · Stage 2 update: 2026-12-05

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

## 3. Repository hygiene

Stage 2 cleanup (approved and executed after the final pre-merge review) removed the tracked
demo assets and PR notes. Those removals are **unstaged deletions**: nothing was staged,
committed or pushed.

| Item | Classification | Current status |
|---|---|---|
| `PR-workflow-engine.md`, `PR-ai-intent.md` | **Removed (tracked deletion, Stage 2)** | Deleted from disk and still listed as `D` in `git status`. They described the retired `template-module` era; `RUNBOOK.md` is the current setup guide |
| `output/` (5 generated HTML documents) | **Removed (tracked deletion, Stage 2)** | Runtime output of earlier live runs, not source. Deleted from disk and still `D` in `git status`; `/output/` is now in `.gitignore`, so the HTML document path cannot re-add it |
| `samples/` (1 demo PDF) | **Removed (tracked deletion, Stage 2)** | Demo input only, unreferenced by code or tests. Deleted and still `D` in `git status`, with `/samples/` ignored |
| `screenshots/` (3 captures) | **Removed (tracked deletion, Stage 2)** | Demo captures, unreferenced by code or tests. Deleted and still `D` in `git status`, with `/screenshots/` ignored |
| `CODE-GUIDE.pdf`, `COMMIT-PLAN.md`, `DEMO-SCRIPT.md`, `RUNNING-THE-SOFTWARE.pdf` | **Deleted on disk, not committed** | Already missing before this cleanup and still missing; they remain **tracked in the branch** and appear as `D` in `git status`. Decide whether to commit the deletion or restore the files; nothing restores them automatically |
| `SAMANTHA PROMPT.txt` | **Tracked specification** | Tracked in this branch (committed by `f4bd2632`, absent from `develop`), not untracked. Kept as the task boundary |
| `backend/src/document_generators/managed/generated/` | **Ignored runtime data (new files)** | `.gitignore` now ignores this directory for new files, so a later `git add -A` cannot stage generated documents. The 13 Phase 7 documents stay on disk (they are the live-run evidence, not source), and the one upstream-tracked sample PDF inside it remains tracked because an ignore rule never untracks a file |
| `backend/src/document_generators/managed/templates/` | **Preserved** | Untouched and **not** ignored; its upstream-tracked sample template remains tracked. Uploaded templates keep working |
| `backend/tests/ai_file_writer.py` | **Removed (approved cleanup, 2026-12-05)** | Unreferenced interactive Ollama scratch script inside the test tree, never collected by pytest, with a hardcoded LAN IP. Deleted from disk and left as an unstaged `D`; it exists in `develop`, so its removal is an intentional divergence. The generated sample PDF under `managed/generated/` stays tracked by decision |
| `venv/` + `.venv/` (4,537 tracked files) | **Tracked dependency trees** | Present in official `develop` too. Needs explicit approval for `git rm -r --cached`; the root `.gitignore` already covers new files. Do not rewrite history |
| `api-dev.log`, `preview.log`, `.vscode/settings.json.local` | **Untracked, ignored** | Covered by `.gitignore` (`*.log`, line 43) and deleted from the index in `1c97408` |
| `backend/migrations/001`–`014` | **Active schema** | `014_workflow_deliveries.sql` is the current Workflow ledger; never edit applied migrations |

## 4. Suggested order (after approval)

**Done** — `template-module/` and `_legacy/` retirement, the root ignore rules (commit
`1c97408`), and the Stage 2 cleanup above (PR notes, `samples/`, `screenshots/`, `output/`
and the runtime-document ignore rule). The Stage 2 deletions are unstaged, pending a commit,
and so is the approved `backend/tests/ai_file_writer.py` removal.

Still open, each needing its owner's approval:

1. Remove or port `secure_api` (avoids a mounted mock-auth API).
2. Resolve the dead dashboard catalogue closure, keeping one source of truth.
3. Untrack dependency trees (`venv/`, `.venv/`) in a dedicated commit.
4. Decide the four root-document deletions: commit them, or restore the files.
   `SAMANTHA PROMPT.txt` is already tracked; whether it should ship is a separate decision.
5. Commit the 16 approved deletions and add the five untracked Phase 7 test files once the
   commit plan is approved. The generated sample under `managed/generated/` stays tracked.

None of these is required for the Workflow Module to function today.
