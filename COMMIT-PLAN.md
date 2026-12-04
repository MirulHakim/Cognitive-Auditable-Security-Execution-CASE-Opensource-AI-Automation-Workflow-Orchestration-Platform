# Commit plan — two PR branches into `MirulHakim/...:develop`

Both branches are built on `origin/develop` (`93df8a8`) and are stacked:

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

## Switching your working tree to the branches

The untracked copies of `develop` folders are in the way of a checkout, and they
are stale or generated, so move them aside once:

```bash
mkdir _legacy
mv backend docs dashboard venv package-lock.json template-module _legacy/
# then either delete _legacy/ or keep it: your template-module git repo is in there

git checkout feature/workflow-engine
cd dashboard && npm install          # node_modules for the console
cd ../template-module && npm install # module dependencies
```

If you want to keep working on the module in its own repo instead, its history
is untouched (`main` is still `6719363`) — `_legacy/template-module` is that repo.

## Not committed

| Path | Why |
|---|---|
| `backend/`, `docs/` | Older snapshots: they have **fewer** files than `develop` (no `backend/src/audit/*`, no `docs/audit/*`) and nothing `develop` lacks. Committing them would delete the audit module. |
| `venv/` | Generated environment. |
| `dashboard/package.json`, `dashboard/package-lock.json` | Only real change is the Windows-only `@rolldown/binding-win32-x64-msvc`. |
| `package-lock.json` (root) | 179-byte stub. |
| `api-dev.log`, `CODE-GUIDE.pdf`, `screenshots/` | Local log and generated artifacts. |
| `template_module/template_module.sql` | Another module's SQL dump. |

## Checks

- `template-module` engine state: `tsc` clean, 70/70 vitest tests pass.
- `template-module` engine+AI state: `tsc` clean, 70/70 vitest tests pass.
- Both branch trees were diffed against those tested states and are identical.
- Dashboard files on the branch are unchanged from the working tree apart from
  the two package files above; the console typechecks and builds in the working
  tree. The branch itself was not checked out and built.
