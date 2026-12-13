/**
 * First-timer walkthrough content, one small list per dashboard section.
 *
 * A step's `id` is also the `data-tour` value on the element it explains. The
 * engine resolves that attribute at runtime, so a step whose target is not on
 * screen for this role (Auditors are read-only, Operators have no invite
 * control) is skipped instead of pointing at nothing.
 *
 * `roles` and `permission` narrow a step further before the walkthrough opens.
 * Use them for anything a role cannot do, so the card never sends a person to a
 * button the server would refuse.
 */

export type TourRole = "admin" | "operator" | "auditor";

export interface TourStep {
  /** Matches `data-tour="<id>"` on the landmark this step explains. */
  id: string;
  title: string;
  /** One or two plain sentences — the tour is a nudge, not documentation. */
  body: string;
  /** Preferred side of the target; the engine falls back when there is no room. */
  placement?: "top" | "bottom" | "left" | "right";
  /** Only these roles see the step. Absent means every role. */
  roles?: TourRole[];
  /** The step needs this permission. Absent means no permission check. */
  permission?: string;
}

/** Keep only the steps this signed-in person can use. */
export function stepsForRole(
  steps: TourStep[],
  viewer: { role: TourRole; can: (permission: string) => boolean },
): TourStep[] {
  return steps.filter((step) => {
    if (step.roles && !step.roles.includes(viewer.role)) return false;
    if (step.permission && !viewer.can(step.permission)) return false;
    return true;
  });
}

/** The shortest true description of the product. Used by the first-run card. */
export const CORE_LOOP =
  "A message arrives → a workflow starts → Gate 1 checks the plan → a document is made → Gate 2 checks the send → the audit trail records it.";

export const DASHBOARD_TOUR: TourStep[] = [
  {
    id: "dashboard-checklist",
    title: "Get started in four steps",
    body: "Connect a channel, allow a sender, approve a workflow, then start a run. Each line ticks itself when the workspace has it.",
    placement: "bottom",
    roles: ["admin", "operator"],
  },
  {
    id: "dashboard-metrics",
    title: "Workspace activity & metrics",
    body: "Active workflows, runs started today and anything waiting on a person are counted live from the CASE engine.",
    placement: "bottom",
  },
  {
    id: "dashboard-approvals",
    title: "Gate 1 and Gate 2 approvals",
    body: "A run pauses at Gate 1 for the plan and at Gate 2 for the outbound message. A person must approve or reject each gate.",
    placement: "bottom",
  },
];

export const WORKFLOWS_TOUR: TourStep[] = [
  {
    id: "workflows-overview",
    title: "Workflow templates",
    body: "A workflow (also called a template) is the saved set of steps. Create, edit or activate one here. Deactivating stops new runs and keeps the history.",
    placement: "bottom",
  },
  {
    id: "workflows-search",
    title: "Find and filter templates",
    body: "Search by name or step, filter by review state, then open a template to see its runs or edit the canvas.",
    placement: "bottom",
  },
  {
    id: "workflows-empty",
    title: "Create your first workflow",
    body: "Draw it on the canvas, or describe it and let the AI draft it. A new workflow stays PENDING until a person approves it.",
    placement: "bottom",
    roles: ["admin", "operator"],
  },
];

export const WORKFLOW_BUILDER_TOUR: TourStep[] = [
  {
    id: "builder-node-settings",
    title: "Trigger & whitelist scope",
    body: "Double-click a trigger card to choose whether it accepts anyone on your whitelist or one specific contact.",
    placement: "left",
    roles: ["admin", "operator"],
  },
  {
    id: "builder-add-node",
    title: "Document & delivery nodes",
    body: "Add a document node to fill a template, then a delivery node. DOCX, XLSX, PDF or JSON files reach Gmail or Telegram only after Gate 2.",
    placement: "bottom",
    roles: ["admin", "operator"],
  },
];

export const DOCUMENTS_TOUR: TourStep[] = [
  {
    id: "documents-scope",
    title: "Personal vs. workspace library",
    body: "Personal documents are yours alone. Workspace templates are shared with the organisation.",
    placement: "bottom",
  },
  {
    id: "documents-upload",
    title: "Upload templates with {{placeholders}}",
    body: "Upload a .docx, .xlsx, .pdf or .json file. Each {{placeholder}} is a field the AI fills in later.",
    placement: "bottom",
    roles: ["admin", "operator"],
  },
  {
    id: "documents-files",
    title: "Test, preview and download",
    body: "Fill a template with sample values, then preview or download the files that runs generated. Preview never sends anything.",
    placement: "bottom",
  },
];

export const WHITELIST_TOUR: TourStep[] = [
  {
    id: "whitelist-layers",
    title: "Who may start a run",
    body: "The whitelist holds the Gmail addresses, @domains and Telegram ids that may trigger a workflow. Anything else is blocked.",
    placement: "bottom",
  },
  {
    id: "whitelist-test",
    title: "Workspace rules & test simulator",
    body: "Workspace rules are organisation-wide and managed by admins. Use Test Ingress to check whether a sender would be allowed, without sending a message.",
    placement: "bottom",
  },
];

export const INTEGRATIONS_TOUR: TourStep[] = [
  {
    id: "integrations-start",
    title: "Connect one channel to begin",
    body: "A workflow cannot receive anything until Telegram or Gmail is connected. Connect one card below.",
    placement: "bottom",
  },
  {
    id: "integrations-vault",
    title: "Telegram & Gmail credentials",
    body: "Paste a Telegram Bot Token or Gmail App Password. CASE verifies it live, then seals it with AES-256-GCM. The browser never reads it back.",
    placement: "bottom",
  },
];

export const AUDIT_TOUR: TourStep[] = [
  {
    id: "audit-filters",
    title: "Filter & inspect events",
    body: "Search tamper-evident records across ingress, approvals, documents and deliveries, then open one to inspect its hash chain.",
    placement: "bottom",
  },
  {
    id: "audit-hashes",
    title: "Privacy-preserving hashes",
    body: "Sender and recipient identifiers are stored as SHA-256 hashes, so raw personal data never enters the audit log.",
    placement: "bottom",
  },
];

export const OPERATORS_TOUR: TourStep[] = [
  {
    id: "operators-directory",
    title: "Team directory & roles",
    body: "Everyone in the workspace and their role. Admin and Operator can act. Auditor can read the audit trail and change nothing.",
    placement: "bottom",
  },
  {
    id: "operators-invite",
    title: "Invite team members",
    body: "Send an email invitation and choose the role the new teammate starts with.",
    placement: "left",
    permission: "users:manage",
  },
];

export const SETTINGS_TOUR: TourStep[] = [
  {
    id: "settings-appearance",
    title: "Appearance & profile",
    body: "Switch between the Warm Paper light theme and Dark mode, and keep your display name and contact number current.",
    placement: "left",
  },
  {
    id: "settings-workspace",
    title: "Workspace, Ollama & SMTP settings",
    body: "Admins can rename the workspace, point CASE at an Ollama model, and set the mailbox that sends invitations.",
    placement: "bottom",
    roles: ["admin"],
  },
];

export const RUNS_TOUR: TourStep[] = [
  {
    id: "runs-tabs",
    title: "Runs and inbound requests",
    body: "Runs shows every execution. Requests shows the Gmail and Telegram messages from the last 24 hours, including ones that started no run. Both refresh on their own every few seconds.",
    placement: "bottom",
  },
  {
    id: "runs-attention",
    title: "Needs attention",
    body: "The badge counts requests still processing, failed, or finished without starting a run. A blocked sender is the whitelist working, so it is not counted.",
    placement: "bottom",
  },
  {
    id: "runs-start",
    title: "Start a run yourself",
    body: "Pick an approved, active workflow, add case input, then start. A manual run begins at its first step and pauses at each gate.",
    placement: "bottom",
    permission: "workflow:start",
  },
  {
    id: "runs-table",
    title: "Watch a run",
    body: "Open a row to see every step. This list refreshes itself every few seconds, so a run moves without a click.",
    placement: "top",
  },
];

export const RUN_DETAIL_TOUR: TourStep[] = [
  {
    id: "run-timeline",
    title: "One row per step",
    body: "Each step shows its result, who ran it and when. A document step offers Open document. The Download document button at the top of the page saves the file, so you can read it before Gate 2 sends it on. The page polls while the run is live and stops when it finishes.",
    placement: "top",
  },
  {
    id: "run-gate1",
    title: "Gate 1 checks the plan",
    body: "Before any work, a person reads the AI's template choice, the reason and the steps. Approve, or reject with a comment. Gate 1 can also edit this run's steps without changing the template.",
    placement: "bottom",
  },
  {
    id: "run-gate2",
    title: "Gate 2 checks the send",
    body: "Review the message, the recipient, and the file that will be attached. Nothing leaves the workspace until a person approves Gate 2.",
    placement: "bottom",
  },
  {
    id: "run-intake",
    title: "Upload the file the run waits for",
    body: "An intake step pauses the run. Upload the document, then CASE reads it. Check the extracted text and its confidence before you continue.",
    placement: "bottom",
  },
  {
    id: "run-cancel",
    title: "Cancel a run",
    body: "Cancel stops a run that is still live and records the reason in the audit trail. A finished run cannot be cancelled.",
    placement: "top",
    permission: "workflow:cancel",
  },
];

export const NOTIFICATIONS_TOUR: TourStep[] = [
  {
    id: "notifications-list",
    title: "Your to-do list",
    body: "Each row is a run paused at a gate or a template waiting for review. Select one to jump to it. This list refreshes itself every 8 seconds.",
    placement: "bottom",
  },
  {
    id: "notifications-clear",
    title: "Clear what you handled",
    body: "Clearing hides the rows you finished. They return only if the same run or template needs a person again later.",
    placement: "bottom",
  },
];

/** Completion keys. Stable strings — they are stored on the operator row. */
export const TOUR_SECTIONS = {
  dashboard: "dashboard",
  workflows: "workflows",
  workflowBuilder: "workflow-builder",
  documents: "documents",
  whitelist: "whitelist",
  integrations: "integrations",
  audit: "audit",
  operators: "operators",
  settings: "settings",
  runs: "runs",
  runDetail: "run-detail",
  notifications: "notifications",
} as const;

/** Short definitions, shown in the header glossary. Introduced once each. */
export const GLOSSARY: { term: string; definition: string }[] = [
  {
    term: "Workflow (template)",
    definition:
      "The saved set of steps: trigger, AI and document steps, gates, and the send. A template may have many versions.",
  },
  {
    term: "Run",
    definition:
      "One execution of a workflow, for one request or manual start. Each run keeps its own steps, results and history.",
  },
  {
    term: "Gate 1",
    definition:
      "The first human check. A person reads the AI's plan and approves or rejects it before any work is done.",
  },
  {
    term: "Gate 2",
    definition:
      "The last check before send. A person approves the message, the recipient and the attached document.",
  },
  {
    term: "Placeholder",
    definition:
      "A field in a document template, written as {{name}}. The AI or the case input fills it in.",
  },
  {
    term: "Lineage",
    definition:
      "All versions of one workflow. A new version stays in the same lineage, so its runs and history stay together.",
  },
  {
    term: "Whitelist",
    definition:
      "The senders that may trigger a workflow: Gmail addresses, @domains or Telegram ids. Others are blocked.",
  },
  {
    term: "Audit trail",
    definition:
      "The append-only record of every important action, chained with hashes so a change would be visible.",
  },
];
