# CASE dashboard — handover note for planning a better new-user tutorial

Written 13 December 2026. This note gives a planner (for example Gemini) the full
context of the CASE dashboard: every section, its purpose, who may use it, and
how the current first-run walkthrough works. It ends with constraints, an
inventory of what already exists, and a suggested tutorial path.

It describes the code that exists today. No section here is a wish list unless
it says "planned".

---

## 1. What CASE is, in one paragraph

CASE (Cognitive-Auditable Security Execution) is a workflow automation platform.
A person writes an email to Gmail or a message to a Telegram bot. CASE reads it,
the AI picks a workflow template or drafts a new one, and the run pauses at two
human gates. Gate 1 checks the plan. Gate 2 checks the outbound message and the
recipient. Only after Gate 2 does CASE fill a DOCX, XLSX, PDF or JSON document
and send it. Every step writes to a tamper-evident audit chain.

The dashboard is the operator screen for that engine. It has ten screens plus a
notification bell.

---

## 2. Who logs in, and what each role may do

Three roles. Permissions are a list per role, not a ranking.

| Role | May read | May change | Notes |
| --- | --- | --- | --- |
| Auditor | templates, runs, audit trail | nothing | May export the audit trail. Read-only everywhere else. |
| Operator | same reads | create / edit / approve / deactivate / delete templates, start / answer / cancel runs | The main daily user. |
| Admin | same reads | all operator actions plus `users:manage` | Invites and revokes people. Cannot export the audit trail: that stays with the auditor. |

Consequences for a tutorial:

- The sidebar hides **Employees** from anyone without `users:manage`.
- The workflow editor hides Start from anyone without `workflow:start`, and
  when the template is archived, not approved, inactive, or has unsaved
  changes. Save is visible to every role today; the server refuses it for an
  auditor (403), so a tutorial should still not point an auditor at it.
- An auditor sees "Only an operator or admin can answer this gate — auditors are
  read-only" inside a run.
- A tutorial must never show a control that this role cannot see. The current
  engine skips a step whose target is absent, but a nicer tutorial should say
  why, or branch by role.

---

## 3. First run today

1. **Root administrator setup** (`/setup`). Three steps, admin only:
   1. Workspace identity (workspace name and similar basics).
   2. AI engine — Ollama base URL and model.
   3. Outbound email — SMTP mailbox for invitations, or "Skip for now" (invite
      links then go to the backend log).
   Other members see a waiting screen until setup is complete.
2. **Sign in.** Email/password, then Google sign-in where configured. Session
   cookies are rotating; the dashboard stores no token.
3. **Landing.** The dashboard opens. On a fresh workspace every list is empty:
   no templates, no runs, no documents. This empty state is the real first-run
   screen and the best place to start a new tutorial.
4. **Existing walkthrough.** Each section can show a small card tour (see §6).
   It is a nudge, not teaching material: 1–3 short tips per page.

---

## 4. The screens

Order below is the sidebar order, then Settings and notifications.

### 4.1 Dashboard — `/`

**Purpose:** the live overview.

- Four metric cards, all computed from real data: Active workflows, Runs started
  today, Awaiting approval (paused runs, flagged "Needs a decision"), Rejected
  runs.
- The workflow table: status, last run, version, review state. Row actions:
  activate/deactivate, rename, duplicate, export JSON, delete.
- A team list with online presence dots (presence is polled every 15 s).
- "Open runs" button.

**A new user must learn:** what a workflow is, that "Awaiting approval" means a
person must act, and that the numbers are live, not a report.

**Empty state:** zero cards and empty tables. A tutorial should offer "create
your first workflow" or "connect a channel" rather than explain a full table.

### 4.2 Workflows — `/workflows`

**Purpose:** the template library and lifecycle.

- Search by name, description or step name. Filter by status: all, active,
  inactive, archived.
- Rows group versions of one workflow by lineage. The list shows the newest
  version, with "v2 of 3" style labels.
- A stats bar counts active / inactive / archived.
- Actions: open the canvas, review a draft, activate, deactivate, rename,
  duplicate, export JSON, delete.
- Two delete paths: deactivate (keeps history) and permanent delete of the whole
  lineage (guarded by a confirm modal, "Archived" list first).
- **Generate with AI:** describe the workflow in words; the AI drafts steps.
  An inbound request that matches no template is drafted automatically by the
  ingress flow, and the draft waits for review like any other.
- **Review a draft** opens the review panel: the step list (collapsed rows,
  click to expand), readable config, raw JSON behind a nested closed panel,
  approval / rejection with comments, and a review history. This is where a
  template becomes approved.

**Lifecycle a tutorial must teach:**

`draft / new` → `PENDING` (saved, needs a person) → `APPROVED` (frozen; active)
→ `inactive` (deactivated) → `archived` → permanent delete.

An approved template cannot be edited in place: the editor says "Create new
version". Only an approved **and** active template can start a run.

**Empty state:** "no workflows yet" plus the two creation paths (manual canvas,
AI draft).

### 4.3 Workflow builder — `/workflows/:id` (full screen canvas)

**Purpose:** draw and configure one workflow.

- Canvas with a start node, steps and edges. Pan, zoom, fullscreen, and drag a
  card to move it.
- Node library grouped as: **Triggers** (webhook, schedule, email arrives,
  Telegram message), **AI** (AI step, AI agent), **Manual** (review, check
  details, approval, upload file, send a message), **Tools** (document), plus
  logic nodes such as If/else.
- Double-click a card to open its settings. Trigger cards carry the whitelist
  scope: anyone on the whitelist, or one specific contact.
- Document nodes choose a stored template, output format, and a file name
  pattern. A blank pattern means CASE names the file from the request.
- Header: workflow name, save state ("Unsaved changes", "PENDING — not active
  until a person approves it", "Approved and frozen — create a new version to
  change it", "Archived — read-only"), a panel toggle on small screens, Save /
  "Create new version", Start, page-guide `?`, Add node.
- Start is hidden without `workflow:start`. When it is shown but blocked, the
  hover title gives the reason: archived, not approved, inactive, unsaved
  changes, or no loaded template.

**A new user must learn:** a trigger starts the run, a document node makes the
file, a delivery node sends it, and Gate 2 always sits before send.

### 4.4 Documents — `/documents`

**Purpose:** the document library, personal and workspace.

- Tabs: Personal (only you) and Workspace (shared). Format filter: all, DOCX,
  XLSX, PDF, JSON.
- **Templates:** upload a `.docx`, `.xlsx`, `.pdf` or `.json` file. CASE finds
  the `{{placeholders}}` and any repeating blocks. Cards show format, size,
  placeholders, upload date.
- Template actions: test-generate with sample values, download, delete.
- **Generated documents:** files that runs produced. Each row shows its source
  template badge, format and size. Actions: Preview (plain text in a modal,
  capped and marked if truncated), Download, Delete (confirm modal).
- The list refreshes itself every 15 s, so a file from a run appears without a
  click.

**A new user must learn:** `{{placeholder}}` is the contract between the template
and the AI, personal is private, workspace is shared, and Preview is safe (it
does not download or send).

### 4.5 Runs — `/runs`

**Purpose:** start runs, watch them, and answer gates.

- Two tabs. **Runs**: table of Status, Template (+ short id, version), Waiting
  on (step name), Started, Open. **Requests**: inbound Gmail/Telegram messages
  from the last 24 h, with a badge count for items that need attention
  (processing, failed, dead-letter, or ended without a run).
- "Start run": pick an approved active template, add key/value case input, start.
- The list and the request poll refresh together: runs every 8 s, requests every
  4 s while one is processing and 10 s when idle.
- Refresh button still exists as a manual fallback.

**Run detail — `/runs/:id`:**

- Status badge, timeline of every step with its result, actor and time.
- Case input card.
- Gate 1 panel: the AI's template choice, confidence, why it chose it, and the
  plan. The reviewer approves or rejects with a comment. Gate 1 also allows
  editing the run's steps for this run only.
- Gate 2 panel: preview of each delivery (channel, recipient, message,
  attachment name), a whitelist-backed recipient dropdown per delivery, and
  approve / reject. This is the last stop before send.
- Intake step: upload the file the run waits for, then CASE reads it (text or
  OCR) and shows the extracted text, method, confidence and truncation warning.
- Cancel run while it is not finished. "Open document" opens a generated file.
- Polls every 5 s while the run can still change, and stops when it is finished.

**A new user must learn:** a pause is not a failure — it waits for a person.
Gate 1 = plan, Gate 2 = send. Nothing leaves the workspace before Gate 2.

### 4.6 Employees — `/employees` (admin only)

**Purpose:** the team and its roles.

- Roster with search and role filter, plus live presence.
- Invite by email as Operator or Auditor. Pending invitations can be withdrawn.
- Change a role; revoke an account (its sessions end at once).

**A new user must learn:** who can approve, who can only read, and that an
auditor is deliberately read-only.

### 4.7 Audit Trail — `/audit`

**Purpose:** the proof.

- Filterable list of events: ingress, standardization, AI decisions, template
  actions, gates, document generation, delivery, security.
- Open one event for its details, and the hash-chain inspector for previous /
  next links.
- "Verify chain" runs the integrity check. Export is for auditors.
- Sender and recipient values are stored as SHA-256 hashes; raw personal data
  never enters the log.

**A new user must learn:** every gate decision and every delivery has a row, the
chain proves nothing was edited, and hashes protect privacy.

**Known gap for planning:** deleting a generated document writes no audit row
yet, because the action is not in the audit catalogue. The exact change is in
`docs/workflow/AUDIT_HANDOVER_DOCUMENT_ACTIONS.md`. Do not promise "every action
is recorded" in a tutorial until that lands.

### 4.8 Integrations — `/integrations`

**Purpose:** connect the channels that start runs.

- Telegram Bot Token card and Gmail App Password card. The gateway verifies each
  value live, then seals it with AES-256-GCM. The browser only ever sees
  "connected" and a label, never the secret.
- Disconnect removes the stored credential.
- An ingress listener panel shows whether each connected channel is actually
  polling, separate from "connected".

**A new user must learn:** a workflow cannot receive anything until a channel is
connected, and the secret is write-only.

### 4.9 Whitelist — `/whitelist`

**Purpose:** decide who may trigger a run.

- Personal entries and workspace entries. Channels: Gmail, Telegram. Match
  types include exact address and domain.
- Workspace rules are admin-managed; personal rules belong to the signed-in
  operator.
- **Test Ingress simulator:** type a sender and channel, and see whether it
  would be allowed, and by which rule. Blocked senders are audited as rejected
  ingress, not as errors.

**A new user must learn:** an unknown sender is blocked by design, and the
simulator answers "why was I blocked?" without sending a real message.

### 4.10 Settings — `/settings`

**Purpose:** personal and workspace configuration.

- Profile: display name, contact number (saved to the gateway), avatar upload
  (local preview today).
- Appearance: Light, Dark, System. The light theme is "Warm Paper".
- Admin only: workspace settings, Ollama model, invitation mailbox (the same
  values the setup wizard collects).
- Active Session: sign out, with a confirm dialog.

### 4.11 Notifications — bell in the header, page at `/notifications`

**Purpose:** tell the operator that something waits.

- Not built on a push channel. It is derived from real state: runs in `PAUSED`
  and templates in `PENDING`. It polls every 8 s now, so items appear without a
  click.
- Clicking a row opens the run or the workflows screen. "View all" opens the
  page. Clearing a notification hides it; the same item returns only after it
  left the server list and came back.

**A new user must learn:** the bell is a to-do list, not a message log.

---

## 5. Cross-cutting behaviour a tutorial may mention

- **Auto refresh:** screens update themselves now. Runs list 8 s, run detail 5 s
  while live, requests 4 s busy / 10 s idle, notifications 8 s, dashboard and
  workflows 15 s, documents 15 s, presence 15 s. Polling pauses while the tab is
  hidden and runs once when it returns. The Refresh buttons remain.
- **Deep links:** every screen has a URL. `/workflows/<id>` and `/runs/<id>`
  reopen the canvas and the run detail.
- **Permissions hide controls**, never disable a dead button silently.
- **Errors** are shown as a red banner on the page, not a toast that disappears.
- **Mobile:** below 768 px the sidebar becomes a slide-out drawer; tables scroll
  sideways and say so.

---

## 6. The current tutorial engine (what exists today)

Read this before proposing a new design, so the plan builds on it instead of
replacing it.

**Files**

| File | Role |
| --- | --- |
| `dashboard/src/components/tour/tourSteps.ts` | The content. One `TourStep[]` per section, plus `TOUR_SECTIONS` keys: `dashboard`, `workflows`, `workflow-builder`, `documents`, `whitelist`, `integrations`, `audit`, `operators`, `settings`, `runs`, `run-detail`, `notifications`. A step may carry `roles` and `permission`; `stepsForRole()` drops the rest. `GLOSSARY` holds the term list. |
| `dashboard/src/components/tour/useTour.ts` | `useSectionTour(section, steps)` registers the steps and auto-opens the tour 400 ms after the view mounts, once per account. It also returns `replay()`. |
| `dashboard/src/components/tour/TourContext.tsx` | `TourProvider`: holds the active tour, the registry and completion state. Persists completion to the operator row. |
| `dashboard/src/components/tour/SectionTour.tsx` | The floating card. Finds the element with `data-tour="<id>"`, places the card next to it, and skips a step whose target is not on screen. |
| `dashboard/src/components/tour/PageGuideButton.tsx` | The `?` button that replays the current page's tour. |
| `dashboard/src/components/tour/Glossary.tsx` | The header book button and its term drawer (bottom sheet on phones). |
| `dashboard/src/features/dashboard/components/FirstRunChecklist.tsx` | The live four-step checklist on the dashboard. Reads the vault, the whitelist, the template list and the run list. Dismissal is kept per account in `localStorage`. |
| `dashboard/src/components/onboarding/OnboardingHint.tsx` | The shared "what to do next" panel used by empty Workflows, Documents, Integrations and Whitelist screens. |
| `dashboard/src/api/client.ts` | `completeTutorial(section)` → `POST /api/auth/tutorials/complete`, idempotent. |

**How it works**

1. A view calls `useSectionTour(TOUR_SECTIONS.x, X_TOUR)`.
2. After 400 ms, if `member.completedTutorials` does not contain that key, the
   card opens.
3. Each step points at a `data-tour` landmark already in the page, for example
   `dashboard-metrics`, `workflows-search`, `builder-add-node`,
   `documents-upload`, `audit-hashes`, `whitelist-test`, `integrations-vault`,
   `operators-invite`, `settings-workspace`.
4. Finish or skip calls `completeTutorial(section)`. It is stored per account, so
   a teammate on another browser never sees it twice, and a new teammate starts
   with every section unseen.
5. A step whose target is missing for this role is skipped, not shown empty.

**Limits to know about**

- The card teaches 1–3 tips per screen. It does not follow the user across
  screens; each screen is its own section and its own completion key.
- Completion is per section, so a review flow that spans Workflows → Run detail
  is two tours today, not one.
- There is no sample workspace. A tour on an empty screen points at the empty
  state and the checklist, not at filled tables.
- Steps that depend on live state (a gate panel, an attention badge, an empty
  list) are skipped when their target is absent. That is intended, but it means
  a first visit can show fewer steps than the content file lists.
- The checklist ticks only from server state. Nothing is simulated.

---

## 7. Constraints for a new tutorial

These are project rules, not preferences.

1. **Do not change the audit module.** `backend/src/audit/` and `docs/audit/` are
   read-only here. A tutorial may explain the audit trail; it must not invent
   events.
2. **Use real data and real controls.** No fake buttons on a live page. A guided
   "click here" must point at the real element, and must respect permissions.
3. **Do not promise what the app does not do.** Example: document deletion is
   not audited yet (see §4.7). Example: an approved template cannot be edited in
   place; it needs a new version.
4. **English, simple and active.** Short sentences. Name a term the first time,
   then use it.
5. **Mobile matters.** The drawer at 375 px, sideways-scrolling tables, and the
   editor's collapsible panel must not be hidden by an overlay card.
6. **No new service or dependency** unless the project already uses it. The app
   is React + Vite + Tailwind on the frontend, FastAPI + Postgres behind it.
7. **Reuse the tour plumbing** (`useSectionTour`, `data-tour`, the completion
   endpoint) rather than a second system, unless the plan replaces it on purpose
   and says what happens to stored completion keys.

---

## 8. Suggested content for a better first-run tutorial

A proposal to evaluate, not a decision.

**A. Start with a checklist, not a modal.** Built: `FirstRunChecklist` on the
dashboard reads live state (channel connected, whitelist rule, approved
workflow, one run). It hides per account, and the four labels link to the screen
that completes each one. An auditor never sees it, because every step is an
action they cannot take.

**B. One guided flow for the core loop.** The single most valuable lesson is:

`channel connected → whitelisted sender → template → run → Gate 1 → document →
Gate 2 → delivery → audit rows`

Walk it once with the smallest real example: one Telegram message, one review
step, one document node, one Telegram delivery. Stop at Gate 1 and let the user
approve. Stop at Gate 2 and let the user send. That is the product in one pass.

**C. The two missing section tours.** Built: `RUNS_TOUR` (tabs, attention badge
when one exists, Start run for `workflow:start`, the live table) and
`RUN_DETAIL_TOUR` (timeline, Gate 1, Gate 2, intake when present, cancel for
`workflow:cancel`). Both wait for data before they open.

**D. Branch by role.** Built in part: `TourStep.roles` and `.permission` filter
the steps before the card opens, so an auditor never sees Start or Cancel and an
operator never sees the admin-only settings step. The auditor-first tour through
the audit trail is still a good next addition.

**E. Teach the vocabulary once.** Built: the header book button opens a glossary
of workflow, run, Gate 1, Gate 2, placeholder, lineage, whitelist and the audit
trail. Copy still explains a term at first mention on each screen.

**F. Make the empty states teachable.** Built: empty Workflows offers Create or
Draft with AI, empty Documents offers Upload, Integrations explains the first
connection above the cards, and an empty personal whitelist focuses the add
form. A tutorial that opens on a fully populated demo workspace would mislead
the first real user.

**G. Keep skip and replay.** Per-account completion, a visible "Skip", and the
`?` page guide already work and people rely on them.

---

## 9. Where to look while planning

- Screens and routes: `dashboard/src/App.tsx`, `dashboard/src/lib/routing.ts`,
  `dashboard/src/components/Sidebar.tsx`.
- Tour content and engine: `dashboard/src/components/tour/`.
- Page landmarks: search for `data-tour` under `dashboard/src/features/`.
- Node names and one-line meanings: `dashboard/src/lib/nodeCatalog.ts`.
- Roles and permissions: `backend/src/security/models.py`.
- API surface: `dashboard/src/api/client.ts`, `dashboard/src/api/types.ts`.
- Document naming and preview: `backend/src/workflow/document_engine.py`,
  `backend/src/workflow/document_routes.py`.
- Audit actions available today: `backend/src/audit/catalogue.py` (read only).

**Checks after a tutorial change:**

```bash
cd dashboard
npm run build
npx vitest run src/features
```

The build must pass. There are currently no unit tests for the tour engine, so a
change there needs a manual pass: sign in with a fresh account and walk each
section at desktop width and at 375 px.
