import React from "react";
import type { WorkflowAttachment } from "../../../api/types";
import {
  FiGlobe,
  FiClock,
  FiMail,
  FiSend,
  FiCpu,
  FiTerminal,
  FiGitBranch,
  FiShare2,
  FiFileText,
  FiCheckSquare,
  FiUploadCloud,
  FiDatabase,
  FiPlay,
} from "react-icons/fi";

export type NodeCategory =
  | "triggers"
  | "ai"
  | "logic"
  | "tools"
  | "database"
  | "integrations";

export interface NodeDefinition {
  type: string;
  category: NodeCategory;
  title: string;
  description: string;
  icon: React.ComponentType<{ className?: string }>;
  color: string;
  badge?: string;
  /** Render order in the Node Catalog (lower = earlier). */
  order?: number;
  /** Terminal nodes (Gmail/Telegram) have no output port — chain ends here. */
  isTerminal?: boolean;
  /** Kept for existing templates, but not offered in the Node Library palette. */
  hidden?: boolean;
  /** Shown in the palette as a disabled card with this label (e.g. "Not available yet"). */
  unavailable?: string;
  defaultConfig?: Record<string, unknown>;
}

/* -----------------------------------------------------------------------
   Logic node schema
   -----------------------------------------------------------------------
   Drives LogicNode: `branches` renders one dynamic output port per entry
   (e.g. ["True", "False"] for IF/ELSE, named cases for Switch).
*/
export type LogicMode = "if-else" | "selection" | "branch";

/**
 * The IF/ELSE node answers two different questions and they are never
 * interchangeable:
 *
 *  - selection: does an incoming message belong to this workflow? Answered by
 *    the matching layer, before a run exists.
 *  - branch: which path does an already-approved run take? The engine evaluates
 *    it and only the chosen path runs. It names a TRUE step, a FALSE step and a
 *    join step, laid out on the canvas in that order.
 *
 * "" is the informational state every existing IF/ELSE step is already in:
 * the engine evaluates it, records the result and carries on.
 */
export const LOGIC_MODE_OPTIONS: {
  value: string;
  label: string;
  /** One short line shown under the choice. */
  hint?: string;
  /** The longer explanation, shown on hover. */
  help?: string;
  disabled?: boolean;
}[] = [
  {
    value: "selection",
    label: "Is this request for this workflow?",
    hint: "Only matching requests start this workflow.",
    help: "Checked before the workflow starts. A request that does not match is not sent to this workflow.",
  },
  {
    value: "",
    label: "Just check and note it",
    hint: "Records the answer. Nothing changes.",
    help: "The answer is saved in the run history, and the workflow carries on the same way either way.",
  },
  {
    value: "branch",
    label: "Choose which steps run next",
    hint: "Wire Yes and No to different steps on the canvas.",
    help: "If the check is yes, the steps wired to Yes run. If not, the steps wired to No run. Wire both paths into one shared step so the run carries on after them.",
  },
];

export interface LogicConfig {
  /** Branching strategy this node runs. */
  mode: LogicMode;
  /** Condition evaluated at runtime (if subject / switch subject). */
  expression: string;
  /** Labels of the dynamic output ports, one per branch. */
  branches: string[];
}

/* -----------------------------------------------------------------------
   Connector node schema
   -----------------------------------------------------------------------
   Drives ConnectorNode: branded service icon + editable, dynamic
   input-mapping rows.
*/
export type ConnectorService = "gmail" | "telegram" | "rest-api";

export interface FieldMapping {
  /** Field on the incoming payload. */
  source: string;
  /** Field expected by the external service. */
  target: string;
}

export interface ConnectorConfig {
  service: ConnectorService;
  /** Human-readable action, e.g. "Send Email". */
  operation: string;
  /** REST only: HTTP verb + target URL. */
  method?: string;
  endpoint?: string;
  /** Dynamic input-mapping rows rendered as editable fields. */
  mapping: FieldMapping[];
  /* Plain-English fields edited in the Node Settings panel. */
  /** "manual": the operator names the destination. "ai": the last AI step does. */
  recipientMode?: "manual" | "ai";
  emailRecipient?: string;
  subject?: string;
  body?: string;
  telegramChatId?: string;
  telegramMessage?: string;
  /** Documents uploaded while configuring this send. */
  attachments?: WorkflowAttachment[];
  /** Attach documents produced by a Document Generator node in this same workflow. */
  attachGenerated?: boolean;
}

export interface DocumentGeneratorConfig {
  /**
   * An uploaded template id, or CUSTOM_FORMAT to build a new document without
   * one. An empty value only survives on workflows saved before the library
   * existed and still runs the old generated-body path.
   */
  templateId?: string;
  templateName?: string;
  outputFormat?: "DOCX" | "XLSX" | "PDF" | "JSON" | "HTML" | "CSV" | "PPTX";
  outputScope?: "PERSONAL" | "WORKSPACE";
  filenamePattern?: string;
  instructions?: string;
  title?: string;
}

// TODO[BACKEND]: This is the static client-side node catalog (types,
// categories, defaultConfig seeds). Long-term, merge it with a server-served
// catalog (GET /api/nodes) so org-specific connectors and versioned
// definitions stay in PostgreSQL rather than shipping in the JS bundle.
export const NODE_REGISTRY: NodeDefinition[] = [
  // The canvas entry point (START_NODE_TYPE in StartNode.tsx). Offered first in
  // the palette while the canvas has none; it is never saved as a step.
  {
    type: "start",
    category: "triggers",
    title: "Start",
    badge: "ENTRY",
    order: -1,
    description: "Every run begins here. Add it first.",
    icon: FiPlay,
    color: "text-success bg-success/10 border-success/20",
  },

  // Triggers (D-capsule nodes)
  {
    type: "trigger-webhook",
    category: "triggers",
    title: "Webhook Trigger",
    badge: "POST",
    hidden: true,
    description:
      "Listens for incoming HTTP POST payloads from external systems.",
    icon: FiGlobe,
    color: "text-warning bg-warning/10 border-warning/20",
    defaultConfig: {
      httpMethod: "POST",
      endpointPath: "/webhook",
    },
  },
  {
    type: "trigger-cron",
    category: "triggers",
    title: "Schedule / Cron",
    badge: "SCHEDULE",
    hidden: true,
    description: "Triggers on a repeating cron interval or scheduled cadence.",
    icon: FiClock,
    color: "text-warning bg-warning/10 border-warning/20",
    defaultConfig: {
      cronExpression: "0 9 * * 1-5",
      humanTime: "Every weekday @ 9:00 AM",
    },
  },
  {
    type: "trigger-email",
    category: "triggers",
    title: "Email Received",
    badge: "IMAP",
    description: "Monitors an inbox address for inbound email messages.",
    icon: FiMail,
    color: "text-warning bg-warning/10 border-warning/20",
    defaultConfig: {
      senderScope: "ANY_WHITELISTED",
      whitelistEntryId: "",
    },
  },
  {
    type: "trigger-telegram",
    category: "triggers",
    title: "Telegram Bot",
    badge: "BOT API",
    description:
      "Triggers on incoming commands or messages to your Telegram bot.",
    icon: FiSend,
    color: "text-warning bg-warning/10 border-warning/20",
    defaultConfig: {
      senderScope: "ANY_WHITELISTED",
      whitelistEntryId: "",
    },
  },

  // AI Agents (Future modules)
  // Inside NODE_REGISTRY in NodeRegistry.ts
  {
    type: "agent-llm",
    category: "ai",
    title: "LLM Reasoner",
    description: "Prompts an AI model to reason, summarize, or extract schema.",
    icon: FiCpu,
    color: "text-accent-primary bg-accent-primary/10 border-accent-primary/20",
    badge: "MODEL",
    // Only what the server reads for an AI step: the model comes from
    // Workspace Settings and the case details are always sent.
    defaultConfig: {
      temperature: 0.2,
      instruction:
        "Summarise the case and list the facts an approver must check.",
    },
  },
  {
    type: "agent-tool-use",
    category: "ai",
    title: "AI agent",
    // Runs the same single AI call as the LLM Reasoner, so it is no longer
    // offered. Kept for workflows that already use it.
    hidden: true,
    description:
      "The AI works through the case in steps, then answers.",
    icon: FiTerminal,
    color: "text-accent-primary bg-accent-primary/10 border-accent-primary/20",
    badge: "AUTONOMOUS",
    // Runs the same single AI call as the LLM Reasoner; no rounds or tools.
    defaultConfig: {
      temperature: 0.2,
      instruction: "Look into the case and suggest what to do next.",
    },
  },

  // Logic & Branching
  {
    type: "logic-condition",
    category: "logic",
    title: "Condition",
    description: "Checks something, then decides what happens next.",
    icon: FiGitBranch,
    color: "text-demo bg-demo/10 border-demo/20",
    defaultConfig: {
      mode: "if-else",
      // The safe DSL the backend understands, not JavaScript.
      expression: "subject != ''",
      branches: ["True", "False"],
    } satisfies Partial<LogicConfig>,
  },
  {
    type: "document-generator",
    category: "tools",
    title: "Document Generator",
    description:
      "Fills an uploaded template or builds a structured document from case data.",
    icon: FiFileText,
    color: "text-info bg-info/10 border-info/20",
    badge: "DOC",
    order: 80,
    defaultConfig: {
      templateId: "CUSTOM_FORMAT",
      templateName: "",
      outputFormat: "DOCX",
            outputScope: "PERSONAL",
      // Blank means Auto: CASE names each file from the request itself.
      filenamePattern: "",
      instructions: "",
      title: "AI Generated Report",
    } satisfies Partial<DocumentGeneratorConfig>,
  },

  // Connectors
  {
    type: "connector-http",
    category: "tools",
    title: "HTTP Request",
    hidden: true,
    description: "Dispatches authenticated REST requests to external APIs.",
    icon: FiShare2,
    color: "text-info bg-info/10 border-info/20",
    defaultConfig: {
      service: "rest-api",
      operation: "Dispatch REST Call",
      method: "POST",
      endpoint: "https://api.example.com/v1/orders",
      mapping: [
        { source: "payload.id", target: "order_id" },
        { source: "payload.amount", target: "total" },
      ],
    } satisfies Partial<ConnectorConfig>,
  },
  {
    type: "connector-gmail",
    category: "integrations",
    title: "Gmail",
    description: "Sends email through a linked Gmail account (end of chain).",
    icon: FiMail,
    color: "text-danger bg-danger/10 border-danger/20",
    badge: "END",
    isTerminal: true,
    order: 90,
    defaultConfig: {
      service: "gmail",
      operation: "Send Email",
      recipientMode: "manual",
      emailRecipient: "",
      subject: "",
      body: "",
      attachments: [],
      attachGenerated: true,
      mapping: [],
    } satisfies Partial<ConnectorConfig>,
  },
  {
    type: "connector-telegram",
    category: "integrations",
    title: "Telegram",
    description: "Sends a message through your Telegram bot (end of chain).",
    icon: FiSend,
    color: "text-info bg-info/10 border-info/20",
    badge: "END",
    isTerminal: true,
    order: 91,
    defaultConfig: {
      service: "telegram",
      operation: "Send Message",
      recipientMode: "manual",
      telegramChatId: "",
      telegramMessage: "",
      attachments: [],
      attachGenerated: true,
      mapping: [],
    } satisfies Partial<ConnectorConfig>,
  },

  // Manual FastAPI steps rendered by ManualStepNode (one input, one output).
  {
    type: "review",
    category: "logic",
    title: "Human Review",
    // The engine's two approval gates already stop every run for a person, so
    // this step is no longer offered. Kept for workflows that already use it.
    hidden: true,
    description: "Someone looks at the case. The run keeps going.",
    icon: FiCheckSquare,
    color: "text-warning bg-warning/10 border-warning/20",
    badge: "REVIEW",
    order: 65,
    defaultConfig: {
      description: "Someone looks at the case. The run keeps going.",
    },
  },
  {
    type: "validation",
    category: "logic",
    title: "Check Information",
    // No longer offered (see Human Review). Kept for existing workflows.
    hidden: true,
    description: "Checks the case details before the run continues.",
    icon: FiCheckSquare,
    color: "text-demo bg-demo/10 border-demo/20",
    badge: "CHECK",
    order: 66,
    defaultConfig: {
      description: "Checks the case details before the run continues.",
    },
  },
  {
    type: "intake",
    // Sits under an AI step's left (before) port, like a data source.
    category: "database",
    title: "File intake",
    description: "Asks for a file, then the AI reads it. Connect under an AI step.",
    icon: FiUploadCloud,
    color: "text-info bg-info/10 border-info/20",
    badge: "UPLOAD",
    order: 67,
    defaultConfig: {
      description: "Asks for a file, then the AI reads it.",
      acceptedFileTypes: ["pdf", "docx", "xlsx", "txt", "csv", "jpg", "jpeg", "png"],
      instruction: "Read the uploaded document and extract the key details.",
    },
  },
  {
    type: "notification",
    category: "integrations",
    title: "Notification",
    // Only simulates a send; Gmail and Telegram send for real. No longer
    // offered. Kept for workflows that already use it.
    hidden: true,
    description: "Sends a simulated message to email or Telegram.",
    icon: FiSend,
    color: "text-success bg-success/10 border-success/20",
    badge: "SEND",
    order: 68,
    defaultConfig: {
      description: "Sends a simulated message to email or Telegram.",
      channel: "email",
    },
  },
  {
    type: "db_query",
    category: "database",
    title: "Database query",
    hidden: true,
    description: "Reads a safe, read-only table from the case database.",
    icon: FiDatabase,
    color: "text-demo bg-demo/10 border-demo/20",
    badge: "SQL",
    order: 69,
    defaultConfig: {
      description: "Reads a safe, read-only table from the case database.",
      table: "workflow_templates",
    },
  },
];
