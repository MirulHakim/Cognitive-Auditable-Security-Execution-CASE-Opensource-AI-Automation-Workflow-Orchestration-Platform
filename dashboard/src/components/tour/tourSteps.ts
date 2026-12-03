/**
 * First-timer walkthrough content, one small list per dashboard section.
 *
 * A step's `id` is also the `data-tour` value on the element it explains. The
 * engine resolves that attribute at runtime, so a step whose target is not on
 * screen for this role (Auditors are read-only, Operators have no invite
 * control) is skipped instead of pointing at nothing.
 */

export interface TourStep {
  /** Matches `data-tour="<id>"` on the landmark this step explains. */
  id: string;
  title: string;
  /** One or two plain sentences — the tour is a nudge, not documentation. */
  body: string;
  /** Preferred side of the target; the engine falls back when there is no room. */
  placement?: "top" | "bottom" | "left" | "right";
}

export const DASHBOARD_TOUR: TourStep[] = [
  {
    id: "dashboard-metrics",
    title: "Workspace activity & metrics",
    body: "Active workflows, runs started today and anything waiting on a person are counted live from the CASE engine.",
    placement: "bottom",
  },
  {
    id: "dashboard-approvals",
    title: "Human-in-the-loop approvals (Gate 1 & Gate 2)",
    body: "Review AI-drafted plans and outbound messages here before anything leaves the workspace. A run pauses until someone approves or rejects it.",
    placement: "bottom",
  },
];

export const WORKFLOWS_TOUR: TourStep[] = [
  {
    id: "workflows-overview",
    title: "Workflow templates",
    body: "Create, edit or activate workflows triggered by Gmail, Telegram, webhooks or schedules. Deactivating one stops new runs and keeps the history.",
    placement: "bottom",
  },
  {
    id: "workflows-search",
    title: "Find and filter templates",
    body: "Search by name, filter by review state, then open a template to see its runs or edit the canvas.",
    placement: "bottom",
  },
];

export const WORKFLOW_BUILDER_TOUR: TourStep[] = [
  {
    id: "builder-node-settings",
    title: "Trigger & whitelist scope",
    body: "Double-click a trigger card to choose whether it accepts anyone on your whitelist or one specific contact.",
    placement: "left",
  },
  {
    id: "builder-add-node",
    title: "Document & delivery nodes",
    body: "Add document and delivery steps from the node library. DOCX, XLSX, PDF or JSON files only reach Gmail or Telegram after Gate 2 is approved.",
    placement: "bottom",
  },
];

export const DOCUMENTS_TOUR: TourStep[] = [
  {
    id: "documents-scope",
    title: "Personal vs. workspace library",
    body: "Switch between documents only you can see and templates the whole organisation shares.",
    placement: "bottom",
  },
  {
    id: "documents-upload",
    title: "Upload templates with {{placeholders}}",
    body: "Upload a .docx, .xlsx, .pdf or .json file — CASE finds its {{placeholders}} so the AI knows what to fill in.",
    placement: "bottom",
  },
  {
    id: "documents-files",
    title: "Test & download",
    body: "Preview-fill a template with sample values, or download the files your workflow runs generated.",
    placement: "bottom",
  },
];

export const WHITELIST_TOUR: TourStep[] = [
  {
    id: "whitelist-layers",
    title: "My personal whitelist",
    body: "Add the Gmail addresses, @domains or Telegram IDs allowed to trigger your own integrations.",
    placement: "bottom",
  },
  {
    id: "whitelist-test",
    title: "Workspace rules & test simulator",
    body: "Workspace rules are org-wide and managed by admins. Use Test Ingress to check whether a sender would be allowed or blocked.",
    placement: "bottom",
  },
];

export const INTEGRATIONS_TOUR: TourStep[] = [
  {
    id: "integrations-vault",
    title: "Connect Telegram & Gmail",
    body: "Link your Telegram Bot Token or Gmail App Password. Each credential is verified live, then encrypted at rest with AES-256-GCM.",
    placement: "bottom",
  },
];

export const AUDIT_TOUR: TourStep[] = [
  {
    id: "audit-filters",
    title: "Filter & inspect events",
    body: "Search tamper-evident records across ingress, approvals, document generation and deliveries, then open one to inspect its hash chain.",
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
    body: "Everyone in the workspace and their role: Admin, Operator or Auditor. Auditors can read the audit trail but change nothing.",
    placement: "bottom",
  },
  {
    id: "operators-invite",
    title: "Invite team members",
    body: "Send an email invitation and choose the role the new teammate starts with.",
    placement: "left",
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
} as const;
