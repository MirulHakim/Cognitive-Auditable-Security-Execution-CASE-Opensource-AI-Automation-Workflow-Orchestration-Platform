# Commit plan — two PR branches into `MirulHakim/...:develop`

> **Current state (2026-12-04).** This file records how the two FYP branches were
> prepared — it is history, not setup instructions. Since then `develop` has moved
> to `16bfd4fe`, the local `feature/ai-intent` branch is 8 commits ahead of it
> (including `f4bd2632`), and the workflow module runs inside the one FastAPI app
> (`backend/src/workflow`, `backend/src/ai_intent`). `template-module/` is no
> longer tracked and no longer on disk (commit `1c97408`). Use `RUNBOOK.md` to run
> the platform.

Both branches were built on `origin/develop` at the time (`93df8a8`) and are stacked:

```
origin/develop
└── feature/workflow-engine   7 commits   dashboard console + the workflow module (engine only)
    └── feature/ai-intent     1 commit    adds drafting, AI document bodies, OCR intake
```

```
git log --oneline origin/develop..feature/workflow-engine
git log --oneline feature/workflow-engine..feature/ai-intent
```

## `feature/workflow-engine`

| Commit | Contents |
|---|---|
| `chore(dashboard): proxy /api through the dev server` | `dashboard/vite.config.ts` |
| `feat(dashboard): typed API client and session context` | `src/api/*`, `src/context/SessionContext.tsx`, `src/lib/format.ts`, `Login.tsx`, `main.tsx` |
| `feat(dashboard): runs list and run detail timeline` | `src/features/runs/*` |
| `feat(dashboard): drag-and-drop workflow graph editor` | `WorkflowEditor.tsx`, `WorkflowsView.tsx`, `useWorkflowData.ts`, `components/list/*` |
| `feat(dashboard): audit trail console with hash-chain inspector` | `src/features/audit/*` |
| `feat(dashboard): role-aware shell, employees and settings` | `App.tsx`, `Header.tsx`, `Sidebar.tsx`, `DashboardView.tsx`, `EmployeeView.tsx`, `EmployeeList.tsx`, `SettingsView.tsx` |
| `feat(template-module): workflow engine for approval-controlled templates` | the whole `template-module/` module, minus `server/src/ai/` |

The module's engine build is self-contained: hand-built templates, Zod +
business-rule validation, human approval before activation, LangGraph execution
with approval interrupts, hash-chained audit, roles/permissions, document steps
that write real files. Without the AI adapters `/generate` answers
`502 AI_GENERATION_FAILED`, document steps render the case input, and upload
steps are refused — all stated in the module README on this branch.

## `feature/ai-intent`

One commit on top of `feature/workflow-engine`:
`feat(template-module): AI intent — drafting, document bodies and OCR intake`

Adds `server/src/ai/{generator,documentContent,fileReader}.ts` (+ the wiring in
`server/src/index.ts` and the README note removal): structured-output template
drafting over Ollama with a clarification path for vague requests, AI-drafted
document bodies with deterministic fallback, and PDF text / embedded-image /
tesseract OCR intake.

Because it is stacked, open the PR **against `feature/workflow-engine`**, not
`develop`, then retarget it to `develop` after the first PR merges (or
`git rebase --onto develop feature/workflow-engine feature/ai-intent`). If you
would rather have two independent PRs, create a second fork branch for
`feature/ai-intent` and mark the PR as depending on the first.

## Publishing

```bash
git remote add fork https://github.com/<you>/Cognitive-Auditable-Security-Execution-CASE-Opensource-AI-Automation-Workflow-Orchestration-Platform.git
git push fork feature/workflow-engine feature/ai-intent
```

Nothing was pushed from here.

## Switching your working tree between branches

`backend/`, `dashboard/`, `docs/` and `backend/migrations/` are tracked and
current, so a checkout no longer needs anything moved aside.

The retired module's history is preserved in two places: its own repository
(`Philosamphy/template-module-CASE`, `main` is `6719363`), and commit `f4bd2632`
in this repo, where all 28,414 of its files are still readable
(`git show f4bd2632:template-module/...`).

## Tracked state

That earlier "not committed" list no longer applies. What the repository tracks
today:

| Path | State |
|---|---|
| `backend/`, `dashboard/`, `docs/`, `backend/migrations/` | Tracked and current, including `backend/src/audit/*` and `docs/audit/*`. The local tree contains **every** file on `develop` (0 missing) plus the FYP additions. |
| `template-module/`, `_legacy/` | Untracked and ignored in `1c97408`; deleted from disk afterwards. |
| `venv/`, `.venv/` | Tracked dependency trees inherited from `develop` — a publishing concern, see `docs/workflow/CLEANUP_INVENTORY.md`. |
| `output/`, `samples/`, `screenshots/`, root PDFs | Tracked, committed by the `f4bd2632` add-all. |
| `api-dev.log`, `preview.log`, `.vscode/settings.json.local` | Untracked and ignored. |

## Checks (template-module era)

- `template-module` engine state: `tsc` clean, 70/70 vitest tests pass.
- `template-module` engine+AI state: `tsc` clean, 70/70 vitest tests pass.
- Both branch trees were diffed against those tested states and are identical.
- Dashboard files on the branch are unchanged from the working tree apart from
  the two package files above; the console typechecks and builds in the working
  tree. The branch itself was not checked out and built.
