import type { ComponentType } from "react";
import {
  FiAlertTriangle,
  FiCheckCircle,
  FiClock,
  FiCpu,
  FiDatabase,
  FiFileText,
  FiFolder,
  FiGitBranch,
  FiGlobe,
  FiMail,
  FiRefreshCw,
  FiSend,
  FiShare2,
  FiTerminal,
  FiUploadCloud,
  FiUserCheck,
} from "react-icons/fi";

/**
 * The node vocabulary the editor draws.
 *
 * The server owns the catalogue (`GET /api/nodes`); this module is the typed
 * mirror used for icons, colours and the offline fallback, so the canvas still
 * renders while the API is unreachable or while the old Node server answers
 * without the endpoint.
 */

export type StepType =
  | "review"
  | "validation"
  | "approval"
  | "intake"
  | "document"
  | "notification"
  | "trigger_webhook"
  | "trigger_cron"
  | "trigger_email"
  | "trigger_telegram"
  | "llm_agent"
  | "agent_react"
  | "logic_condition"
  | "http_request"
  | "document_reader"
  | "db_query"
  | "gmail"
  | "telegram";

export type NodeCategory =
  | "triggers"
  | "manual"
  | "ai"
  | "logic"
  | "tools"
  | "database"
  | "integrations";

export type FieldKind =
  | "text"
  | "textarea"
  | "number"
  | "select"
  | "multiselect"
  | "chips"
  | "checkbox";

export interface NodeField {
  key: string;
  label: string;
  kind: FieldKind;
  options?: string[];
  /** Friendly text for a stored option value, e.g. case_input → The case details. */
  optionLabels?: Record<string, string>;
  default?: unknown;
  placeholder?: string;
  help?: string;
  min?: number;
  max?: number;
}

export interface NodeDefinition {
  type: StepType;
  category: NodeCategory;
  title: string;
  description: string;
  badge?: string;
  isTerminal?: boolean;
  acceptsInput?: boolean;
  defaults: Record<string, unknown>;
  fields: NodeField[];
}

export const CATEGORY_LABELS: Record<NodeCategory, string> = {
  triggers: "How it starts",
  manual: "People steps",
  ai: "AI steps",
  logic: "Decisions",
  tools: "Actions",
  database: "Files and data",
  integrations: "How it ends",
};

export const CATEGORY_ORDER: NodeCategory[] = [
  "triggers",
  "manual",
  "ai",
  "logic",
  "tools",
  "database",
  "integrations",
];

const ROLE_OPTIONS = ["", "officer", "approver", "coordinator"];
const ROLE_LABELS = {
  "": "Anyone",
  officer: "Officer",
  approver: "Approver",
  coordinator: "Coordinator",
};

const CASE_SOURCES = ["none", "case_input", "previous_step", "folder", "database"];
const CASE_SOURCE_LABELS = {
  none: "Nothing",
  case_input: "The case details",
  previous_step: "The step before",
  folder: "A folder",
  database: "The database",
};

interface NodeMeta {
  label: string;
  description: string;
  category: NodeCategory;
  icon: ComponentType<{ className?: string }>;
  color: string;
  badge?: string;
  isTerminal?: boolean;
}

const WARNING = "text-warning bg-warning/10 border-warning/20";
const DEMO = "text-demo bg-demo/10 border-demo/20";
const INFO = "text-info bg-info/10 border-info/20";
const SUCCESS = "text-success bg-success/10 border-success/20";
const ACCENT = "text-accent-primary bg-accent-primary/10 border-accent-primary/20";
const DANGER = "text-danger bg-danger/10 border-danger/20";

/** Icon, colour and copy per node type — shared by the canvas and run detail. */
export const NODE_META: Record<StepType, NodeMeta> = {
  // manual human steps
  review: {
    label: "Review",
    description: "Someone looks at the case. The run keeps going.",
    category: "manual",
    icon: FiCheckCircle,
    color: WARNING,
    badge: "HUMAN",
  },
  validation: {
    label: "Check details",
    description: "Makes sure the case has the details it needs.",
    category: "manual",
    icon: FiRefreshCw,
    color: DEMO,
  },
  approval: {
    label: "Approval",
    description: "Waits for a person to say yes or no.",
    category: "manual",
    icon: FiUserCheck,
    color: WARNING,
    badge: "REVIEW",
  },
  intake: {
    label: "Upload file",
    description: "Waits for an upload, then reads the file.",
    category: "manual",
    icon: FiUploadCloud,
    color: DEMO,
    badge: "UPLOAD",
  },
  notification: {
    label: "Send a message",
    description: "Sends a test message by email or Telegram.",
    category: "manual",
    icon: FiAlertTriangle,
    color: SUCCESS,
  },
  document: {
    label: "Document",
    description: "Fills a document with the case and AI text.",
    category: "tools",
    icon: FiFileText,
    color: INFO,
    badge: "DOC",
  },
  // triggers
  trigger_webhook: {
    label: "Webhook",
    description: "Starts when another system sends data here.",
    category: "triggers",
    icon: FiGlobe,
    color: WARNING,
    badge: "POST",
  },
  trigger_cron: {
    label: "Schedule",
    description: "Starts on a day and time you choose.",
    category: "triggers",
    icon: FiClock,
    color: WARNING,
    badge: "SCHEDULE",
  },
  trigger_email: {
    label: "Email arrives",
    description: "Starts when an email arrives in the inbox.",
    category: "triggers",
    icon: FiMail,
    color: WARNING,
    badge: "EMAIL",
  },
  trigger_telegram: {
    label: "Telegram message",
    description: "Starts when someone messages the bot.",
    category: "triggers",
    icon: FiSend,
    color: WARNING,
    badge: "BOT",
  },
  // ai
  llm_agent: {
    label: "AI step",
    description: "The AI reads the case and writes an answer.",
    category: "ai",
    icon: FiCpu,
    color: ACCENT,
    badge: "AI",
  },
  agent_react: {
    label: "AI agent",
    description: "The AI works through the case in steps, then answers.",
    category: "ai",
    icon: FiTerminal,
    color: ACCENT,
    badge: "AUTO",
  },
  // logic
  logic_condition: {
    label: "If / else",
    description: "Sends the run one way or the other.",
    category: "logic",
    icon: FiGitBranch,
    color: DEMO,
  },
  // tools / data
  http_request: {
    label: "Send to a website",
    description: "Sends the case to another website.",
    category: "tools",
    icon: FiShare2,
    color: INFO,
  },
  document_reader: {
    label: "Read a folder",
    description: "Reads the files you allowed in a folder.",
    category: "database",
    icon: FiFolder,
    color: SUCCESS,
    badge: "FILES",
  },
  db_query: {
    label: "Look up records",
    description: "Looks up saved records. Read only.",
    category: "database",
    icon: FiDatabase,
    color: SUCCESS,
    badge: "DATA",
  },
  // integrations
  gmail: {
    label: "Gmail",
    description: "Sends the result by email.",
    category: "integrations",
    icon: FiMail,
    color: DANGER,
    badge: "END",
    isTerminal: true,
  },
  telegram: {
    label: "Telegram",
    description: "Sends the result on Telegram.",
    category: "integrations",
    icon: FiSend,
    color: INFO,
    badge: "END",
    isTerminal: true,
  },
};

const field = (
  key: string,
  label: string,
  kind: FieldKind = "text",
  extra: Partial<NodeField> = {},
): NodeField => ({ key, label, kind, ...extra });

/**
 * Offline mirror of the server catalogue. The editor prefers `/api/nodes` and
 * falls back to this list, so the canvas never renders an unknown node.
 */
export const FALLBACK_NODES: NodeDefinition[] = [
  {
    type: "trigger_webhook",
    category: "triggers",
    title: "Webhook",
    description: NODE_META.trigger_webhook.description,
    badge: "POST",
    acceptsInput: true,
    defaults: { httpMethod: "POST", endpointPath: "/webhook" },
    fields: [
      field("httpMethod", "Request type", "select", { options: ["POST", "GET"], default: "POST" }),
      field("endpointPath", "Web address", "text", {
        default: "/webhook",
        placeholder: "/webhook",
        help: "The last part of the link, e.g. /webhook.",
      }),
    ],
  },
  {
    type: "trigger_cron",
    category: "triggers",
    title: "Schedule",
    description: NODE_META.trigger_cron.description,
    badge: "SCHEDULE",
    defaults: { cronExpression: "0 9 * * 1-5", humanTime: "Every weekday @ 9:00 AM" },
    fields: [
      field("cronExpression", "Time code", "text", {
        default: "0 9 * * 1-5",
        placeholder: "0 9 * * 1-5",
        help: "When it runs. 0 9 * * 1-5 = 9:00 on weekdays.",
      }),
      field("humanTime", "In plain words", "text", { default: "Every weekday @ 9:00 AM" }),
    ],
  },
  {
    type: "trigger_email",
    category: "triggers",
    title: "Email arrives",
    description: NODE_META.trigger_email.description,
    badge: "EMAIL",
    defaults: { inbox: "inbound@workspace.local", subjectFilter: "" },
    fields: [
      field("inbox", "Inbox address", "text", { default: "inbound@workspace.local" }),
      field("subjectFilter", "Only if subject has", "text", {
        placeholder: "pothole",
        help: "Leave empty to accept every email.",
      }),
    ],
  },
  {
    type: "trigger_telegram",
    category: "triggers",
    title: "Telegram message",
    description: NODE_META.trigger_telegram.description,
    badge: "BOT",
    defaults: { command: "/start", chatId: "" },
    fields: [
      field("command", "Word to watch for", "text", {
        default: "/start",
        help: "The message that starts it.",
      }),
      field("chatId", "Chat to watch", "text", {
        placeholder: "-100123456",
        help: "Leave empty to watch every chat.",
      }),
    ],
  },
  {
    type: "review",
    category: "manual",
    title: "Review",
    description: NODE_META.review.description,
    badge: "HUMAN",
    defaults: { assignedRole: "" },
    fields: [
      field("assignedRole", "Who does it", "select", {
        options: ROLE_OPTIONS,
        optionLabels: ROLE_LABELS,
      }),
    ],
  },
  {
    type: "validation",
    category: "manual",
    title: "Check details",
    description: NODE_META.validation.description,
    defaults: { requiredFields: [] },
    fields: [
      field("requiredFields", "Details that must be filled in", "chips", {
        default: [],
        placeholder: "complainant",
        help: "One per entry. The run stops if one is empty.",
      }),
    ],
  },
  {
    type: "approval",
    category: "manual",
    title: "Approval",
    description: NODE_META.approval.description,
    badge: "REVIEW",
    defaults: { commentsRequired: false },
    fields: [
      field("assignedRole", "Who approves", "select", {
        options: ROLE_OPTIONS,
        optionLabels: ROLE_LABELS,
      }),
      field("commentsRequired", "Ask for a reason when rejected", "checkbox", { default: false }),
    ],
  },
  {
    type: "intake",
    category: "manual",
    title: "Upload file",
    description: NODE_META.intake.description,
    badge: "UPLOAD",
    acceptsInput: true,
    defaults: {
      acceptedFileTypes: ["pdf", "jpg", "png"],
      instruction: "Read the document and pick out the key facts.",
    },
    fields: [
      field("acceptedFileTypes", "Allowed file types", "multiselect", {
        options: ["pdf", "jpg", "jpeg", "png"],
        default: ["pdf", "jpg", "png"],
      }),
      field("instruction", "What to look for", "textarea", {
        default: "Read the document and pick out the key facts.",
      }),
    ],
  },
  {
    type: "notification",
    category: "manual",
    title: "Send a message",
    description: NODE_META.notification.description,
    defaults: { channel: "email", recipient: "", message: "" },
    fields: [
      field("channel", "Send by", "select", {
        options: ["email", "telegram"],
        optionLabels: { email: "Email", telegram: "Telegram" },
        default: "email",
      }),
      field("recipient", "Send to", "text", { placeholder: "name@workspace.local" }),
      field("message", "Message", "textarea"),
    ],
  },
  {
    type: "llm_agent",
    category: "ai",
    title: "AI step",
    description: NODE_META.llm_agent.description,
    badge: "AI",
    acceptsInput: true,
    defaults: {
      model: "qwen3.5:9b",
      temperature: 0.2,
      dataSource: "case_input",
      instruction: "Summarise the case and list the facts an approver must check.",
    },
    fields: [
      field("dataSource", "Read from", "select", {
        options: CASE_SOURCES,
        optionLabels: CASE_SOURCE_LABELS,
        default: "case_input",
      }),
      field("model", "AI model", "text", {
        default: "qwen3.5:9b",
        help: "The AI model to use.",
      }),
      field("temperature", "Creativity", "number", {
        default: 0.2,
        min: 0,
        max: 1,
        help: "0 = strict, 1 = free.",
      }),
      field("instruction", "What to do", "textarea", {
        default: "Summarise the case and list the facts an approver must check.",
      }),
    ],
  },
  {
    type: "agent_react",
    category: "ai",
    title: "AI agent",
    description: NODE_META.agent_react.description,
    badge: "AUTO",
    defaults: {
      model: "qwen3.5:9b",
      temperature: 0.2,
      maxIterations: 3,
      tools: ["case_lookup"],
      dataSource: "case_input",
      instruction: "Look into the case and suggest what to do next.",
    },
    fields: [
      field("dataSource", "Read from", "select", {
        options: CASE_SOURCES,
        optionLabels: CASE_SOURCE_LABELS,
        default: "case_input",
      }),
      field("model", "AI model", "text", {
        default: "qwen3.5:9b",
        help: "The AI model to use.",
      }),
      field("maxIterations", "Rounds", "number", {
        default: 3,
        min: 1,
        max: 6,
        help: "How many tries the AI gets.",
      }),
      field("tools", "Tools it may use", "chips", {
        default: ["case_lookup"],
        help: "Short names, one per entry.",
      }),
      field("instruction", "What to do", "textarea", {
        default: "Look into the case and suggest what to do next.",
      }),
    ],
  },
  {
    type: "logic_condition",
    category: "logic",
    title: "If / else",
    description: NODE_META.logic_condition.description,
    defaults: { expression: "complainant != ''", branches: ["True", "False"] },
    fields: [
      field("expression", "Condition", "text", {
        default: "complainant != ''",
        placeholder: "amount > 400",
        help: "For example: amount > 400",
      }),
      field("branches", "Branch names", "chips", { default: ["True", "False"] }),
    ],
  },
  {
    type: "document",
    category: "tools",
    title: "Document",
    description: NODE_META.document.description,
    badge: "DOC",
    defaults: {
      templateFormat: "HTML",
      title: "AI Generated Report",
      includeCaseInput: true,
      includeAIOutput: true,
    },
    fields: [
      field("templateFormat", "File type", "select", {
        options: ["HTML", "PDF", "DOCX"],
        default: "HTML",
      }),
      field("title", "Document title", "text", { default: "AI Generated Report" }),
      field("includeCaseInput", "Add case details", "checkbox", { default: true }),
      field("includeAIOutput", "Add AI answer", "checkbox", { default: true }),
    ],
  },
  {
    type: "http_request",
    category: "tools",
    title: "Send to a website",
    description: NODE_META.http_request.description,
    defaults: { method: "POST", endpoint: "https://api.example.com/v1/orders", mapping: [] },
    fields: [
      field("method", "Method", "select", { options: ["GET", "POST", "PUT", "PATCH"], default: "POST" }),
      field("endpoint", "Link", "text", { default: "https://api.example.com/v1/orders" }),
      field("mapping", "Fields to send", "chips", {
        placeholder: "case field -> their field",
        help: "One per entry: case field -> their field.",
      }),
    ],
  },
  {
    type: "document_reader",
    category: "database",
    title: "Read a folder",
    description: NODE_META.document_reader.description,
    badge: "FILES",
    acceptsInput: true,
    defaults: {
      folderPath: "",
      grantedFiles: ["invoice.pdf"],
      instruction: "Pick out the key numbers.",
    },
    fields: [
      field("folderPath", "Folder", "text", {
        default: "",
        help: "Leave empty to read the main folder.",
      }),
      field("grantedFiles", "Files to read", "chips", { default: ["invoice.pdf"] }),
      field("instruction", "What to look for", "textarea", {
        default: "Pick out the key numbers.",
      }),
    ],
  },
  {
    type: "db_query",
    category: "database",
    title: "Look up records",
    description: NODE_META.db_query.description,
    badge: "DATA",
    defaults: { table: "workflow_instances", filterColumn: "status", filterValue: "PAUSED", limit: 10 },
    fields: [
      field("table", "Table", "select", {
        options: [
          "workflow_templates",
          "workflow_instances",
          "step_runs",
          "audit_events",
          "template_reviews",
          "operators",
        ],
        optionLabels: {
          workflow_templates: "Templates",
          workflow_instances: "Runs",
          step_runs: "Run steps",
          audit_events: "Audit log",
          template_reviews: "Approvals",
          operators: "People",
        },
        default: "workflow_instances",
      }),
      field("filterColumn", "Column to check", "text", {
        default: "status",
        help: "A plain column of the table.",
      }),
      field("filterValue", "Equals", "text", { placeholder: "PAUSED" }),
      field("limit", "How many rows", "number", { default: 10, min: 1, max: 50 }),
    ],
  },
  {
    type: "gmail",
    category: "integrations",
    title: "Gmail",
    description: NODE_META.gmail.description,
    badge: "END",
    isTerminal: true,
    defaults: { emailRecipient: "", subject: "", body: "" },
    fields: [
      field("emailRecipient", "To", "text", { placeholder: "name@workspace.local" }),
      field("subject", "Subject", "text", { placeholder: "Case outcome" }),
      field("body", "Message", "textarea"),
    ],
  },
  {
    type: "telegram",
    category: "integrations",
    title: "Telegram",
    description: NODE_META.telegram.description,
    badge: "END",
    isTerminal: true,
    defaults: { telegramChatId: "", telegramMessage: "" },
    fields: [
      field("telegramChatId", "Chat", "text", { placeholder: "-100123456" }),
      field("telegramMessage", "Message", "textarea"),
    ],
  },
];

export function nodeDefinition(
  type: StepType,
  catalog: NodeDefinition[] = FALLBACK_NODES,
): NodeDefinition | undefined {
  return catalog.find((node) => node.type === type) ?? FALLBACK_NODES.find((node) => node.type === type);
}

/** Short, human-readable settings summary shown on the canvas card. */
export function summariseConfig(type: StepType, config: Record<string, unknown> | undefined): string[] {
  const values = config ?? {};
  const pick = (key: string) => {
    const value = values[key];
    return value === undefined || value === null || value === "" ? "" : String(value);
  };
  switch (type) {
    case "llm_agent":
    case "agent_react":
      return [pick("model")].filter(Boolean);
    case "trigger_webhook":
      return [pick("httpMethod"), pick("endpointPath")].filter(Boolean);
    case "trigger_cron":
      return [pick("humanTime") || pick("cronExpression")].filter(Boolean);
    case "trigger_email":
      return [pick("inbox")].filter(Boolean);
    case "trigger_telegram":
      return [pick("command")].filter(Boolean);
    case "document":
      return [pick("templateFormat"), pick("title")].filter(Boolean);
    case "document_reader":
      return [pick("folderPath")].filter(Boolean);
    case "db_query":
      return [pick("table")].filter(Boolean);
    case "http_request":
      return [pick("method"), pick("endpoint")].filter(Boolean);
    case "logic_condition":
      return [pick("expression")].filter(Boolean);
    case "gmail":
      return [pick("emailRecipient")].filter(Boolean);
    case "telegram":
      return [pick("telegramChatId")].filter(Boolean);
    case "notification":
      return [pick("channel")].filter(Boolean);
    case "validation": {
      const required = values.requiredFields;
      return Array.isArray(required) && required.length > 0 ? [`requires ${required.join(", ")}`] : [];
    }
    default:
      return [];
  }
}
