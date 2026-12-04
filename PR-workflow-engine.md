# PR 1 — feature/workflow-engine → develop

## Title

`Workflow engine module + console integration`

## Body

### What this is

Adds the workflow engine delivery in two parts:

1. **`dashboard/` — the console, wired to a real API** instead of local prototype state.
2. **`template-module/` — an approval-controlled workflow module** (TypeScript, Express, PostgreSQL, LangGraph), self-contained in its own folder with its own package, migrations and tests.

It is one PR because the console's runs/editor/audit views only make sense against the module's API contract, and the six console commits read as one story: proxy → data layer → runs → editor → audit → shell.

### Dashboard (`24 files, +4,786 / −2,668`)

- `src/api/client.ts` + `types.ts`: one HTTP layer that unwraps the server's `{ error: { code, message } }` envelope into readable messages.
- `src/context/SessionContext.tsx`: identity loaded once, `can(permission)` exposed so views stop hard-coding roles; the stored identity survives a 5xx/network outage and is cleared only on 401 — a dead backend no longer logs you out.
- `src/features/runs/*`: run list + run detail with the step timeline, the attachments that were read, and the approval gate actions.
- `src/features/workflows/WorkflowEditor.tsx`: drag-and-drop node graph. Nodes are dragged on a canvas, edges are SVG connectors, and the layout is persisted in the step JSON so a template reopens where it was left.
- `src/features/audit/*`: event list plus hash / previous-hash / verification state, so a broken chain is visible instead of implied.
- Shell: `App.tsx` routes the new views and gates tabs with the same permission strings the server enforces (`employees` needs `users:manage`); header notifications come from pending approvals instead of a hard-coded list.

### Template module (`71 files`)

Hand-built templates → Zod + business-rule validation → human approval → activation, then LangGraph execution with approval interrupts, a hash-chained audit trail, operator roles/permissions, and document steps that write real files into a contained output directory. `npm run migrate` applies idempotent SQL migrations; the LangGraph checkpointer persists paused runs across restarts.

### This branch is the **engine-only** build

`server/src/ai/` is deliberately absent. Natural-language drafting, AI-drafted document bodies and OCR intake ship in the stacked PR (`feature/ai-intent`). The engine degrades explicitly rather than half-working:

- `POST /api/templates/generate` → **`502 AI_GENERATION_FAILED`**, because `index.ts` installs an `UnavailableTemplateGenerator` instead of an Ollama adapter.
- `POST /api/instances/:id/intake` → **`503 FILE_READER_UNAVAILABLE`**, the existing default `UnavailableFileReader`, so uploads are refused with a message instead of silently doing nothing.
- `document` steps still produce files, but render the case input deterministically instead of asking a model for a body.
- `template-module/README.md` states all of this at the top on this branch.

To make that possible, one small refactor is included: `TemplateGenerator` + `AiGenerationError` now live in `services/templateService.ts`, and `DocumentContentSchema` + `DocumentContent` in `execution/documents.ts` — the layers that consume those contracts. `ai/` becomes a pure adapter folder that can be added or omitted, and the stacked PR is purely additive (no revert of engine work).

### How I tested it

On this exact commit (`ccf4914`), with the tree checked out:

```bash
cd dashboard && npm run build          # tsc -b && vite build
cd template-module && npm run typecheck # server + web, tsc --noEmit
npm run build                           # server tsc -p tsconfig.build.json + web vite build
npm test                                # vitest run
```

Results:

| Check | Result |
|---|---|
| `dashboard` build | pass — 57 modules, `dist/assets/index-BiNERThs.js` 424 kB |
| `template-module` typecheck | pass — server + web |
| `template-module` build | pass — server `dist/`, web `dist/` |
| `template-module` tests | **70/70 pass** across 5 files (`lifecycle`, `execution`, `roles`, `documents`, `validation`) |

Known caveat: Vite prints `Node.js 22.11.0 … requires 20.19+ or 22.12+`. It is a warning only; the build succeeds (Node 22.12+ removes it).

I did **not** run the migrations against the shared PostgreSQL, deploy anything, or exercise the UI in a browser on this branch.

### Review notes

- Start with `template-module/README.md`, then `server/src/services/templateService.ts` (lifecycle) and `server/src/execution/graph.ts` (LangGraph state machine).
- Console: `dashboard/src/api/client.ts` defines the contract everything else uses.
- `template-module/` is intentionally a separate package (own `package.json`, workspace `server` + `web`); it does not import from `backend/`.

### Follow-ups (not in this PR)

- The AI half (`feature/ai-intent`) — merges into this branch first.
- Rate limiting on `/generate` and per-operator quotas.
- Replacing the `x-operator-id` demo header with real session/JWT auth.
