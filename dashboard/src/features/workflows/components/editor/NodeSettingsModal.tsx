import React, { useEffect, useMemo, useRef, useState } from "react";
import { FiX, FiSave, FiZap, FiTrash2, FiFileText, FiStar, FiCheck, FiShield, FiUploadCloud, FiInfo } from "react-icons/fi";
import {
  LOGIC_MODE_OPTIONS,
  NODE_REGISTRY,
  type ConnectorService,
  type FieldMapping,
} from "../../constants/NodeRegistry";
import { Select } from "../../../../components/Select";
import { SearchSelect } from "../../../../components/SearchSelect";
import {
  errorMessage,
  listDocuments,
  listWhitelist,
  uploadWorkflowAttachment,
} from "../../../../api/client";
import type {
  DocumentFormat,
  DocumentScope,
  DocumentTemplate,
  NodeCapabilities,
  WhitelistEntry,
  WorkflowAttachment,
} from "../../../../api/types";
import type { CanvasNodeData } from "./nodes/TriggerNode";
import { ConditionBuilder } from "./ConditionBuilder";
import RecipientListField, { canonicalRecipient } from "./RecipientListField";
import { parseCondition } from "./conditionExpression";
import { branchProblem, routesFromWires, type BranchRoutes } from "./branchRoutes";
import type { CanvasEdge } from "../../WorkflowEditor";

/** A small ⓘ mark: the short text stays on screen, the detail shows on hover. */
const HelpIcon: React.FC<{ text: string }> = ({ text }) => (
  <span
    role="img"
    aria-label={text}
    title={text}
    className="ml-1 inline-flex align-middle text-faint hover:text-secondary cursor-help"
  >
    <FiInfo className="w-3 h-3" />
  </span>
);

interface SettingsConfig {
  title?: string;
  description?: string;
  templateFormat?: "PDF" | "Word";
  templateId?: string;
  templateName?: string;
  outputFormat?: DocumentFormat;
  outputScope?: DocumentScope;
  filenamePattern?: string;
  instructions?: string;
  /** AI step only: what the model must do with the case. Required by the server. */
  instruction?: string;
  /** AI step only: 0 = strict, 1 = free. */
  temperature?: number;
  isSecret?: boolean;
  operation?: string;
  method?: string;
  endpoint?: string;
  service?: ConnectorService;
  mapping?: FieldMapping[];
  aiSummary?: string;
  reviewDecision?: "approved" | "rejected";
  emailRecipient?: string | string[];
  subject?: string;
  body?: string;
  telegramChatId?: string | string[];
  telegramMessage?: string;
  recipientMode?: "manual" | "ai";
  attachments?: WorkflowAttachment[];
  /** File Intake only: the formats the run accepts at this step. */
  acceptedFileTypes?: string[];
  /** File Intake only: optional design-time sample. Never used as run input. */
  sample?: WorkflowAttachment;
  attachGenerated?: boolean;
  webhookUrl?: string;
  cronExpression?: string;
  humanTime?: string;
  senderScope?: "ANY_WHITELISTED" | "SPECIFIC_WHITELISTED";
  whitelistEntryId?: string;
  /** IF/ELSE only: "selection" or "branch". Anything else is informational. */
  mode?: string;
  /** IF/ELSE only: the check, in the backend's safe condition language. */
  expression?: string;
  /** IF/ELSE only: execution routes. A selection condition may not carry them. */
  routes?: Record<string, string>;
}

interface NodeSettingsModalProps {
  node: CanvasNodeData;
  onClose: () => void;
  onUpdateConfig: (id: string, patch: Record<string, unknown>) => void;
  /** Server flags from `GET /api/nodes`. Missing means everything is off. */
  capabilities?: NodeCapabilities;
  /** Every node on the canvas, so a branch can name its two paths and join. */
  nodes?: CanvasNodeData[];
  /** Every wire on the canvas, so a branch can read its Yes/No paths. */
  edges?: CanvasEdge[];
  /**
   * "panel" renders the same form inline in the docked right sidebar instead
   * of the overlay. Every edit already goes straight to the canvas node, so
   * the panel needs no Save footer; the modal keeps its existing footer.
   */
  variant?: "modal" | "panel";
}

const CAPABILITIES_OFF: NodeCapabilities = {
  selectionConditions: false,
  selectionConditionsConfigured: false,
  branchConditions: false,
};

/** Selected value for a mode this build does not recognise. Never saved. */
const UNKNOWN_MODE_VALUE = "__unsupported__";

const SERVICE_DEFAULTS: Record<ConnectorService, { operation: string; fields: string[] }> = {
  gmail: {
    operation: "Send Email",
    fields: ["emailRecipient", "subject", "body"],
  },
  telegram: {
    operation: "Send Message",
    fields: ["telegramChatId", "telegramMessage"],
  },
  "rest-api": {
    operation: "Send REST Call",
    fields: ["endpoint", "method"],
  },
};

const MAX_ATTACHMENTS = 5;

// A File Intake sample uses the same protected store as send attachments, but
// only the types the intake reader can actually read.
const SAMPLE_FILE_TYPES = new Set(["pdf", "docx", "xlsx", "jpg", "jpeg", "png"]);
const SAMPLE_MAX_BYTES = 10 * 1024 * 1024;


const formatBytes = (bytes: number): string =>
  bytes >= 1024 * 1024
    ? `${(bytes / (1024 * 1024)).toFixed(1)} MB`
    : `${Math.max(1, Math.round(bytes / 1024))} KB`;

export const NodeSettingsModal: React.FC<NodeSettingsModalProps> = ({
  node,
  onClose,
  onUpdateConfig,
  capabilities = CAPABILITIES_OFF,
  nodes = [],
  edges,
  variant = "modal",
}) => {
  const isPanel = variant === "panel";
  const [activeTab, setActiveTab] = useState<"general" | "advanced">("general");
  const config = (node.config ?? {}) as SettingsConfig;

  const definition = useMemo(() => {
    return NODE_REGISTRY.find((item) => item.type === node.type) || {
      title: "Node",
      description: "",
      icon: FiZap,
      color: "text-accent-primary",
    };
  }, [node.type]);

  const IconComponent = definition.icon;
  const isConnector = node.type.startsWith("connector-");
  const isTrigger = node.type.startsWith("trigger-");
  const isAgent = node.type.startsWith("agent-");
  const isLogic = node.type.startsWith("logic-");
  const isDocumentGenerator = node.type === "document-generator";

  const serviceDefaults = isConnector && config.service ? SERVICE_DEFAULTS[config.service] : null;

  // A message trigger may accept anyone who passes the whitelist, or exactly
  // one whitelisted contact. The contacts come from the existing
  // GET /api/whitelist endpoint, filtered to this node's channel.
  const isMessageTrigger = node.type === "trigger-email" || node.type === "trigger-telegram";
  const isRecipientConnector =
    isConnector && (config.service === "gmail" || config.service === "telegram");
  const whitelistChannel: "GMAIL" | "TELEGRAM" = isMessageTrigger
    ? node.type === "trigger-email"
      ? "GMAIL"
      : "TELEGRAM"
    : config.service === "gmail"
      ? "GMAIL"
      : "TELEGRAM";
  const senderScope = config.senderScope ?? "ANY_WHITELISTED";
  const needsWhitelist = isRecipientConnector ||
    (isMessageTrigger && senderScope === "SPECIFIC_WHITELISTED");
  const [whitelistEntries, setWhitelistEntries] = useState<WhitelistEntry[]>([]);
  const [whitelistError, setWhitelistError] = useState<string | null>(null);
  const [documentTemplates, setDocumentTemplates] = useState<DocumentTemplate[]>([]);
  const [canManageWorkspaceDocs, setCanManageWorkspaceDocs] = useState(false);
  const [documentTemplatesError, setDocumentTemplatesError] = useState<string | null>(null);

  useEffect(() => {
    if (!isDocumentGenerator) return;
    let cancelled = false;
    setDocumentTemplatesError(null);
    listDocuments()
      .then((payload) => {
        if (cancelled) return;
        setDocumentTemplates([...payload.workspaceTemplates, ...payload.personalTemplates]);
        setCanManageWorkspaceDocs(payload.canManageWorkspace);
      })
      .catch((error) => {
        if (cancelled) return;
        setDocumentTemplates([]);
        setDocumentTemplatesError(errorMessage(error));
      });
    return () => {
      cancelled = true;
    };
  }, [isDocumentGenerator]);

  useEffect(() => {
    if (!needsWhitelist) return;
    let cancelled = false;
    setWhitelistError(null);
    listWhitelist()
      .then((payload) => {
        if (cancelled) return;
        setWhitelistEntries(
          [...payload.workspaceEntries, ...payload.personalEntries].filter(
            (entry) => entry.channel === whitelistChannel && entry.matchType === "EXACT",
          ),
        );
      })
      .catch((error) => {
        if (cancelled) return;
        setWhitelistEntries([]);
        setWhitelistError(errorMessage(error));
      });
    return () => {
      cancelled = true;
    };
  }, [needsWhitelist, whitelistChannel]);

  useEffect(() => {
    // Escape closes the overlay. The docked panel is always visible, so it
    // must not lose the selection on a stray key press.
    if (isPanel) return;
    const escapeClose = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", escapeClose);
    return () => document.removeEventListener("keydown", escapeClose);
  }, [onClose, isPanel]);

  const handleSave = () => {
    onClose();
  };

  // UI-REGION: Node Settings Drawer — config form persistence point.
  // Every edit (input mapping rows, trigger and connector fields) flows
  // through updateFieldValue →
  // onUpdateConfig to the canvas node. WorkflowEditor.save() serializes the
  // node config into WorkflowStep.config and persists it with the template.
  const updateFieldValue = (key: string, value: unknown) => {
    onUpdateConfig(node.id, { [key]: value });
  };

  // Documents uploaded for a terminal Gmail/Telegram node. The upload happens
  // now (the file is stored server-side); only its metadata travels with the
  // template, and delivery reads the bytes again just before sending.
  const attachmentInputRef = useRef<HTMLInputElement>(null);
  const [uploadingAttachments, setUploadingAttachments] = useState(false);
  const [attachmentError, setAttachmentError] = useState<string | null>(null);

  const handleAttachmentUpload = async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    const current = config.attachments || [];
    const room = MAX_ATTACHMENTS - current.length;
    if (room <= 0) {
      setAttachmentError(`At most ${MAX_ATTACHMENTS} documents can be attached.`);
      return;
    }
    setUploadingAttachments(true);
    setAttachmentError(null);
    const uploaded: WorkflowAttachment[] = [];
    try {
      for (const file of Array.from(files).slice(0, room)) {
        uploaded.push(await uploadWorkflowAttachment(file));
      }
      if (files.length > room) {
        setAttachmentError(`Only the first ${MAX_ATTACHMENTS} documents were kept.`);
      }
      if (uploaded.length > 0) {
        updateFieldValue("attachments", [...current, ...uploaded]);
      }
    } catch (error) {
      setAttachmentError(errorMessage(error));
    } finally {
      setUploadingAttachments(false);
      if (attachmentInputRef.current) attachmentInputRef.current.value = "";
    }
  };

  // File Intake sample: optional design-time reference. The bytes live in the
  // protected attachments folder; only this node's metadata is stored, under
  // `sample`. Execution never reads it.
  const sampleInputRef = useRef<HTMLInputElement>(null);
  const [uploadingSample, setUploadingSample] = useState(false);
  const [sampleError, setSampleError] = useState<string | null>(null);

  const handleSampleUpload = async (files: FileList | null) => {
    const file = files?.[0];
    if (!file) return;
    const extension = file.name.split(".").pop()?.toLowerCase() ?? "";
    if (!SAMPLE_FILE_TYPES.has(extension)) {
      setSampleError("Upload a PDF, Word, Excel, JPG or PNG file.");
      if (sampleInputRef.current) sampleInputRef.current.value = "";
      return;
    }
    if (file.size > SAMPLE_MAX_BYTES) {
      setSampleError("The sample must be 10 MB or smaller.");
      if (sampleInputRef.current) sampleInputRef.current.value = "";
      return;
    }
    setUploadingSample(true);
    setSampleError(null);
    try {
      const uploaded = await uploadWorkflowAttachment(file);
      updateFieldValue("sample", uploaded);
    } catch (error) {
      setSampleError(errorMessage(error));
    } finally {
      setUploadingSample(false);
      if (sampleInputRef.current) sampleInputRef.current.value = "";
    }
  };

  const renderTextField = (key: string, label: string, value?: string, placeholder?: string, mono?: boolean) => (
    <div className="mb-3">
      <label className="block text-[11px] uppercase tracking-wider text-muted font-semibold mb-1.5">{label}</label>
      <input
        type="text"
        value={(config[key as keyof SettingsConfig] as string) || value || ""}
        onChange={(e) => updateFieldValue(key, e.target.value)}
        placeholder={placeholder}
        spellCheck={false}
        className={`w-full bg-background border border-strong rounded-lg px-3 py-2 text-xs text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary transition-colors ${
          mono ? "font-mono" : ""
        }`}
      />
    </div>
  );

  const renderConnectorFields = () => {
    if (!serviceDefaults) return null;

    if (config.service === "gmail" || config.service === "telegram") {
      const isGmail = config.service === "gmail";
      const recipientChannel = isGmail ? "GMAIL" : "TELEGRAM";
      const recipientMode = config.recipientMode === "ai" ? "ai" : "manual";
      const attachments = config.attachments || [];
      const recipientLabels: Record<string, string> = {};
      whitelistEntries.forEach((entry) => {
        if (entry.channel === recipientChannel && entry.matchType === "EXACT" && entry.label) {
          recipientLabels[canonicalRecipient(recipientChannel, entry.identifier)] = entry.label;
        }
      });
      const jsonContract = isGmail
        ? '{"to": ["name@example.com", "second@example.com"], "recipients": [{"address": "name@example.com", "label": "Name"}], "subject": "...", "body": "...", "rationale": "..."}'
        : '{"chat_id": ["-100123456", "@username"], "recipients": [{"chat_id": "-100123456", "label": "Name"}], "text": "...", "rationale": "..."}';
      const attachGenerated = config.attachGenerated !== false;
      return (
        <div>
          <div className="mb-3">
            <label className="block text-[11px] uppercase tracking-wider text-muted font-semibold mb-1.5">
              Who picks the destination
            </label>
            <Select
              value={recipientMode}
              ariaLabel="Who picks the destination"
              className="w-full"
              options={[
                { value: "manual", label: "I choose the recipient and message" },
                { value: "ai", label: "The AI chooses both" },
              ]}
              onChange={(next) =>
                updateFieldValue("recipientMode", next === "ai" ? "ai" : "manual")
              }
            />
            <p className="text-[11px] text-faint mt-1.5">
              {recipientMode === "manual"
                ? "You set the destination below. The final approval shows it again before anything is sent."
                : "The last AI step decides the destination and writes the message. It must end its answer with JSON. Final approval shows the recipient and files."}
            </p>
          </div>

          {recipientMode === "manual" ? (
            isGmail ? (
              <>
                <RecipientListField
                  channel="GMAIL"
                  label="Recipient Email Addresses"
                  placeholder="recipient@example.com"
                  value={config.emailRecipient}
                  labels={recipientLabels}
                  onChange={(values) => updateFieldValue("emailRecipient", values)}
                />
                {renderTextField("subject", "Email Subject", "", "Quarterly Report Ready")}
                {renderTextField("body", "Email Body", "", "Hello,\n\nYour report is attached...")}
              </>
            ) : (
              <>
                <RecipientListField
                  channel="TELEGRAM"
                  label="Telegram Chats or Usernames"
                  placeholder="@channel, -100123456 or tg:123456"
                  value={config.telegramChatId}
                  labels={recipientLabels}
                  onChange={(values) => updateFieldValue("telegramChatId", values)}
                />
                {renderTextField("telegramMessage", "Message Text", "", "Alert: System status updated!")}
              </>
            )
          ) : (
            <div className="mb-3 rounded-lg border border-accent-primary/25 bg-accent-primary/[0.06] p-2.5">
              <p className="text-[11px] font-semibold text-accent-primary">
                Ask the AI step to end with this JSON
              </p>
              <pre className="mt-1.5 overflow-x-auto whitespace-pre-wrap break-all font-mono text-[10px] text-secondary">
                {jsonContract}
              </pre>
              <p className="mt-1.5 text-[10px] text-faint">
                The AI may return one recipient or a list, with optional labels and rationale.
                Gate 2 shows every detected recipient before anything is sent. If the AI names
                no recipient the run fails at the send instead of guessing.
              </p>
            </div>
          )}

          <label className="mt-4 flex min-h-11 cursor-pointer items-start gap-2.5 rounded-lg border border-subtle bg-surface-sunken/40 p-3">
            <input
              type="checkbox"
              checked={attachGenerated}
              onChange={(event) => updateFieldValue("attachGenerated", event.target.checked)}
              className="mt-0.5 h-4 w-4 shrink-0 accent-accent-primary"
            />
            <span className="min-w-0">
              <span className="block text-xs font-semibold text-primary">
                Attach generated document from this workflow
              </span>
              <span className="mt-0.5 block text-[11px] text-muted">
                Includes files produced by Document Generator nodes earlier in this run.
                Static uploads below are always kept.
              </span>
            </span>
          </label>

          <div className="mt-4">
            <label className="block text-[11px] uppercase tracking-wider text-muted font-semibold mb-1.5">
              Additional uploaded files
            </label>
            <input
              ref={attachmentInputRef}
              type="file"
              multiple
              accept=".pdf,.doc,.docx,.xlsx,.csv,.txt,.png,.jpg,.jpeg"
              className="hidden"
              onChange={(event) => void handleAttachmentUpload(event.target.files)}
            />
            <button
              type="button"
              onClick={() => attachmentInputRef.current?.click()}
              disabled={uploadingAttachments || attachments.length >= MAX_ATTACHMENTS}
              className="flex min-h-11 w-full items-center justify-center gap-2 rounded-lg border border-dashed border-accent-primary/40 bg-accent-primary/[0.06] px-3 py-2.5 text-xs font-semibold text-accent-primary transition-colors hover:border-accent-primary hover:bg-accent-primary/10 disabled:cursor-not-allowed disabled:opacity-60"
            >
              <FiUploadCloud className="h-4 w-4" />
              {uploadingAttachments ? "Uploading…" : "Upload documents"}
            </button>
            <p className="mt-1.5 text-[11px] text-faint">
              PDF, Word, Excel, CSV, text or images · up to {MAX_ATTACHMENTS} files, 10 MB each.
            </p>
            {attachmentError && (
              <p className="mt-1.5 text-[11px] text-danger">{attachmentError}</p>
            )}
            {attachments.length > 0 && (
              <ul className="mt-2 space-y-1.5">
                {attachments.map((attachment) => (
                  <li
                    key={attachment.id}
                    className="flex items-center gap-2 rounded-lg border border-subtle bg-surface-sunken/50 px-3 py-2"
                  >
                    <FiFileText className="h-3.5 w-3.5 shrink-0 text-success" />
                    <span className="min-w-0 flex-1 truncate text-xs text-secondary">
                      {attachment.name}
                    </span>
                    <span className="shrink-0 text-[10px] text-faint">
                      {formatBytes(attachment.bytes)}
                    </span>
                    <button
                      type="button"
                      onClick={() =>
                        updateFieldValue(
                          "attachments",
                          attachments.filter((item) => item.id !== attachment.id),
                        )
                      }
                      className="shrink-0 text-faint transition-colors hover:text-danger"
                      title="Remove document"
                    >
                      <FiTrash2 className="h-3.5 w-3.5" />
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className="mt-3 flex items-start gap-2 rounded-lg border border-success/25 bg-success/[0.06] p-2.5">
            <FiShield className="w-3.5 h-3.5 text-success shrink-0 mt-0.5" />
            <p className="text-[11px] text-secondary leading-relaxed">
              Credentials are pulled automatically from your Integration Vault and
              decrypted only for the send — they are never stored on this workflow.
            </p>
          </div>
        </div>
      );
    }

    // REST — advanced endpoint editing in Advanced tab
    return (
      <div>
        {renderTextField("operation", "Operation Description", serviceDefaults.operation, serviceDefaults.operation)}
        <p className="text-[11px] text-faint">Configure authentication, endpoint, and payload mapping in the Advanced tab.</p>
      </div>
    );
  };

  // Two sender-scope modes for a message trigger. The whitelist gate still
  // runs first on the server; this only narrows which workflow may start.
  const renderAllowedSenders = () => {
    const scopeValue =
      senderScope === "SPECIFIC_WHITELISTED" ? "SPECIFIC_WHITELISTED" : "ANY_WHITELISTED";
    // The row shows the assigned name and, under it, the account it points at;
    // both (plus the id) are searchable in the picker.
    const contactOptions = whitelistEntries.map((entry) => {
      const name = entry.label?.trim();
      return {
        value: entry.id,
        label: name || entry.identifier,
        detail: name ? entry.identifier : undefined,
      };
    });
    return (
      <div className="mb-4">
        <label className="block text-[11px] uppercase tracking-wider text-muted font-semibold mb-1.5">
          Allowed Senders
        </label>
        <Select
          value={scopeValue}
          ariaLabel="Allowed senders"
          className="w-full"
          options={[
            { value: "ANY_WHITELISTED", label: "Anyone in Whitelist" },
            { value: "SPECIFIC_WHITELISTED", label: "Specific Person in Whitelist" },
          ]}
          onChange={(next) => {
            updateFieldValue("senderScope", next);
            if (next === "ANY_WHITELISTED") updateFieldValue("whitelistEntryId", "");
          }}
        />
        <p className="text-[11px] text-faint mt-1.5">
          Every sender must still pass the workspace or personal whitelist before
          this workflow can start.
        </p>
        {scopeValue === "SPECIFIC_WHITELISTED" && (
          <div className="mt-3 space-y-2">
            {contactOptions.length > 0 ? (
              <SearchSelect
                value={config.whitelistEntryId ?? ""}
                ariaLabel="Whitelisted sender"
                className="w-full"
                placeholder="Choose a whitelisted contact"
                searchPlaceholder="Search name, email, number or username"
                emptyLabel="No whitelisted contact matches that search"
                options={contactOptions}
                onChange={(next) => updateFieldValue("whitelistEntryId", next)}
              />
            ) : (
              <p className="text-[11px] text-faint">
                No exact {whitelistChannel === "GMAIL" ? "Gmail" : "Telegram"} contacts
                are on the whitelist yet. Domain rules allow anyone at that domain, so
                they can only be used with “Anyone in Whitelist”.
              </p>
            )}
            {whitelistError && <p className="text-[11px] text-danger">{whitelistError}</p>}
            <a
              href="/whitelist"
              target="_blank"
              rel="noreferrer"
              className="inline-flex min-h-11 items-center gap-1.5 text-[11px] font-semibold text-accent-primary hover:text-accent-primary-hover"
            >
              Add or review contacts on the Whitelist page
            </a>
          </div>
        )}
      </div>
    );
  };

  const renderGeneralTab = () => {
    if (isConnector) return renderConnectorFields();

    if (isTrigger) {
      return (
        <div>
          {isMessageTrigger && renderAllowedSenders()}
          {node.type === "trigger-webhook" && renderTextField("description", "Description", "Receives incoming HTTP POST data", "", false)}
          {node.type === "trigger-cron" && (
            <>
              {renderTextField("cronExpression", "Schedule (cron)", "", "0 9 * * 1-5", true)}
              {renderTextField("humanTime", "Plain-English Schedule", "", "Every weekday at 9:00 AM")}
            </>
          )}
        </div>
      );
    }

    // The server reads only `instruction` and `temperature` for an AI step: it
    // always sends the case details and always uses the model chosen in
    // Workspace Settings, so no model or data-source field is offered here.
    if (isAgent) {
      const instruction = config.instruction ?? "";
      const temperature =
        typeof config.temperature === "number" ? config.temperature : 0.2;
      return (
        <div className="space-y-4">
          <div>
            <label
              htmlFor={`${node.id}-instruction`}
              className="block text-[11px] uppercase tracking-wider text-muted font-semibold mb-1.5"
            >
              Instruction
            </label>
            <textarea
              id={`${node.id}-instruction`}
              value={instruction}
              onChange={(event) => updateFieldValue("instruction", event.target.value)}
              rows={5}
              maxLength={4000}
              placeholder="Summarise the case and list the facts an approver must check."
              className="w-full rounded-lg border border-strong bg-background px-3 py-2 text-xs text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary"
            />
            {instruction.trim() ? (
              <p className="mt-1.5 text-[10px] text-faint">
                The AI reads this together with the case details.
              </p>
            ) : (
              <p className="mt-1.5 text-[10px] text-danger">
                This AI step needs an instruction.
              </p>
            )}
          </div>
          <div>
            <label
              htmlFor={`${node.id}-temperature`}
              className="block text-[11px] uppercase tracking-wider text-muted font-semibold mb-1.5"
            >
              Creativity
            </label>
            <input
              id={`${node.id}-temperature`}
              type="number"
              min={0}
              max={1}
              step={0.1}
              value={temperature}
              onChange={(event) => {
                const next = Number(event.target.value);
                if (Number.isFinite(next)) {
                  updateFieldValue("temperature", Math.min(1, Math.max(0, next)));
                }
              }}
              className="w-24 rounded-lg border border-strong bg-background px-3 py-2 text-xs text-primary focus:outline-none focus:border-accent-primary"
            />
            <p className="mt-1.5 text-[10px] text-faint">0 = strict, 1 = free.</p>
          </div>
          <p className="text-[10px] text-faint">
            The AI model is set in Workspace Settings.
          </p>
        </div>
      );
    }

    if (isLogic) {
      const mode = String(config.mode ?? "").trim();
      const isSelection = mode === "selection";
      const isBranch = mode === "branch";
      // The value this editor has always written, and no value at all, are the
      // informational state. Anything else comes from another version of the
      // editor: show it as unsupported and keep it unchanged unless the operator
      // picks something else.
      const isInformational = mode === "if-else" || mode === "";
      const isUnknown = !isSelection && !isBranch && !isInformational;
      const modeOptions = isUnknown
        ? [
            ...LOGIC_MODE_OPTIONS,
            {
              value: UNKNOWN_MODE_VALUE,
              label: `Unsupported mode (${mode}) — kept as is`,
              disabled: true,
            },
          ]
        : LOGIC_MODE_OPTIONS;
      const selectedMode = isSelection
        ? "selection"
        : isBranch
          ? "branch"
          : isUnknown
            ? UNKNOWN_MODE_VALUE
            : "";
      const selectedOption = LOGIC_MODE_OPTIONS.find(
        (option) => option.value === selectedMode,
      );
      const checkHelp = isSelection
        ? "Before a workflow starts, only where the request came from, its subject or its message can be checked. Text must match exactly, including capital letters."
        : "Pick what to look at and the rule. Text must match exactly, including capital letters. Use Other for a detail read from an uploaded document, such as amount.";

      return (
        <div>
          <div className="mb-3">
            <label
              htmlFor="logic-node-mode"
              className="block text-[11px] uppercase tracking-wider text-muted font-semibold mb-1.5"
            >
              What should it do?
            </label>
            <select
              id="logic-node-mode"
              aria-label="What should it do?"
              value={selectedMode}
              onChange={(event) => {
                const next = event.target.value;
                if (next === UNKNOWN_MODE_VALUE) return;
                if (next === "selection") {
                  // A selection condition never routes the run, so a stale
                  // routes map is removed in the same edit.
                  updateFieldValue("mode", "selection");
                  updateFieldValue("routes", undefined);
                  // Selection may read only source, subject and body.
                  const field = parseCondition(String(config.expression ?? ""))?.field;
                  if (!field || !["source", "subject", "body"].includes(field)) {
                    updateFieldValue("expression", "subject != ''");
                  }
                } else if (next === "branch") {
                  updateFieldValue("mode", "branch");
                  updateFieldValue("routes", {});
                } else if (next === "") {
                  updateFieldValue("mode", "if-else");
                  updateFieldValue("routes", undefined);
                }
              }}
              className="w-full min-h-11 bg-background border border-strong rounded-lg px-3 py-2 text-xs text-primary focus:outline-none focus:border-accent-primary transition-colors"
            >
              {modeOptions.map((option) => (
                <option
                  key={option.value || "none"}
                  value={option.value}
                  disabled={option.disabled}
                >
                  {option.label}
                </option>
              ))}
            </select>
            {selectedOption?.hint && (
              <p className="mt-1.5 text-[11px] text-muted">
                {selectedOption.hint}
                {selectedOption.help && <HelpIcon text={selectedOption.help} />}
              </p>
            )}
          </div>

          <div className="mb-3">
            <p className="block text-[11px] uppercase tracking-wider text-muted font-semibold mb-1.5">
              What to check
              <HelpIcon text={checkHelp} />
            </p>
            <ConditionBuilder
              expression={String(config.expression ?? "")}
              selection={isSelection}
              onChange={(next) => updateFieldValue("expression", next)}
            />
          </div>

          {isSelection && !capabilities.selectionConditions && (
            <p
              role="status"
              className="rounded-lg border border-warning/40 bg-warning/10 p-3 text-[11px] text-warning"
            >
              Saved, but not applied yet: this check is turned off on this server.
            </p>
          )}

          {isUnknown && (
            <p
              role="status"
              className="rounded-lg border border-subtle bg-surface-hover p-3 text-[11px] text-muted"
            >
              This step uses a mode this dashboard does not understand. It is kept
              unchanged unless you pick another option above.
            </p>
          )}

          {isBranch && (
            <div className="space-y-3">
              <p className="block text-[11px] uppercase tracking-wider text-muted font-semibold">
                Paths
                <HelpIcon text="Draw a wire from Yes and from No on the canvas. Both paths must then lead to one shared step, where the run carries on." />
              </p>
              {(() => {
                // Read from the wires when the canvas gives them; an older
                // workflow loaded without wires shows its stored routes.
                const routes: BranchRoutes | null =
                  (edges ? routesFromWires(node.id, edges) : null) ??
                  ((config.routes ?? null) as BranchRoutes | null);
                const stepName = (id?: string) => {
                  const step = nodes.find((candidate) => candidate.id === id);
                  if (!step) return "Not connected";
                  const stepConfig = (step.config ?? {}) as Record<string, unknown>;
                  return String(
                    stepConfig.name ||
                      stepConfig.title ||
                      NODE_REGISTRY.find((item) => item.type === step.type)?.title ||
                      step.id,
                  );
                };
                const problem = branchProblem(routes);
                return (
                  <>
                    <dl
                      data-testid="branch-summary"
                      className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1.5 rounded-lg border border-subtle bg-surface-sunken/60 p-3 text-xs"
                    >
                      <dt className="text-muted">Yes →</dt>
                      <dd className="text-primary">{stepName(routes?.true)}</dd>
                      <dt className="text-muted">No →</dt>
                      <dd className="text-primary">{stepName(routes?.false)}</dd>
                      <dt className="text-muted">Then →</dt>
                      <dd className="text-primary">{stepName(routes?.join)}</dd>
                    </dl>
                    {problem && (
                      <p role="status" className="text-[11px] text-warning">
                        {problem}
                      </p>
                    )}
                  </>
                );
              })()}
            </div>
          )}
        </div>
      );
    }

    if (node.type === "approval-human") {
      return (
        <div className="space-y-4">
          {/* AI Request Summary — synthesized intent, shown before the
              operator reviews whitelisted payloads (e.g. long emails). */}
          <div className="rounded-lg border border-accent-primary/25 bg-accent-primary/[0.07] p-3.5">
            <div className="flex items-center gap-1.5 text-accent-primary mb-1.5">
              <FiStar className="w-3.5 h-3.5 fill-current shrink-0" />
              <span className="text-[11px] font-semibold uppercase tracking-wider">
                AI Request Summary
              </span>
            </div>
            <p className="text-xs text-secondary leading-relaxed">
              {config.aiSummary ||
                "Finance Ops requested release of the Q3 vendor payment of $12,450 to Northwind Traders. The AI verified the invoice against the purchase order and found no policy conflicts. Recommended action: approve."}
            </p>
            <p className="text-[10px] text-faint mt-2 flex items-center gap-1.5">
              <span className="w-1.5 h-1.5 rounded-full bg-success shrink-0" />
              Sender verified against whitelist · email condensed from 1,240 words
            </p>
          </div>

          <p className="text-xs text-muted">
            This step pauses workflow execution until a human reviews and clicks <strong className="text-primary">Approve</strong> or <strong className="text-primary">Reject</strong>.
          </p>
          {renderTextField("description", "Reviewer Instructions", "Review the AI output and approve or reject.", "")}
        </div>
      );
    }

    if (isDocumentGenerator) {
      const selectedTemplate = documentTemplates.find(
        (template) => template.id === config.templateId,
      );
      const isCustomFormat = config.templateId === "CUSTOM_FORMAT";
      const legacyFormat =
        config.templateFormat === "Word" ? "DOCX" : config.templateFormat || "DOCX";
      const templateOptions = [
        {
          value: "CUSTOM_FORMAT",
          label: "Custom structured document",
          detail: "AI writes the content; no template upload",
        },
        ...documentTemplates.map((template) => ({
          value: template.id,
          label: template.name,
          detail: `${template.scope === "WORKSPACE" ? "Workspace" : "Personal"} · ${template.format} · ${template.placeholderCount} field${template.placeholderCount === 1 ? "" : "s"}`,
        })),
      ];
      const detected = selectedTemplate?.placeholders ?? [];
      return (
        <div className="space-y-4">
          <div>
            <label className="block text-[11px] uppercase tracking-wider text-muted font-semibold mb-1.5">
              Template
            </label>
            <SearchSelect
              value={config.templateId ?? ""}
              ariaLabel="Document template"
              className="w-full"
              placeholder="Choose a template"
              searchPlaceholder="Search templates by name or format"
              emptyLabel="No template matches that search"
              options={templateOptions}
              onChange={(next) => {
                const template = documentTemplates.find((item) => item.id === next);
                onUpdateConfig(node.id, {
                  templateId: next,
                  templateName: template?.name ?? "",
                  ...(template ? { outputFormat: template.format } : {}),
                });
              }}
            />
            {documentTemplatesError && (
              <p className="mt-1.5 text-[11px] text-danger">{documentTemplatesError}</p>
            )}
            <a
              href="/documents"
              target="_blank"
              rel="noreferrer"
              className="mt-1.5 inline-flex min-h-11 items-center gap-1.5 text-[11px] font-semibold text-accent-primary hover:text-accent-primary-hover"
            >
              <FiFileText className="h-3.5 w-3.5" />
              Upload a template in Documents
            </a>
          </div>

          {selectedTemplate ? (
            <div className="rounded-lg border border-info/25 bg-info/[0.06] p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-[10px] font-semibold uppercase tracking-wider text-info">
                  Detected placeholders
                </span>
                <span className="rounded border border-info/20 px-1.5 py-0.5 font-mono text-[9px] text-info">
                  {selectedTemplate.format} · {selectedTemplate.placeholderCount}
                </span>
              </div>
              <div className="mt-2 flex max-h-28 flex-wrap gap-1 overflow-y-auto">
                {detected.length === 0 ? (
                  <span className="text-[11px] text-muted">
                    No placeholders detected. The AI will fill the template body.
                  </span>
                ) : (
                  detected.map((field) => (
                    <span
                      key={field.key}
                      title={field.hint || field.label}
                      className="max-w-full truncate rounded border border-info/20 bg-surface px-1.5 py-0.5 font-mono text-[9px] text-secondary"
                    >
                      {`{{${field.key}}}`}
                    </span>
                  ))
                )}
              </div>
              {selectedTemplate.loops.length > 0 && (
                <p className="mt-2 text-[10px] text-faint">
                  Repeating blocks:{" "}
                  {selectedTemplate.loops.map((loop) => loop.name).join(", ")}
                </p>
              )}
            </div>
          ) : (
            <p className="text-[11px] text-faint">
              {isCustomFormat
                ? "No upload needed. The AI maps the case facts into structured content and the server assembles the selected file type."
                : "This step still points at the older generated report. Choose a template or Custom structured document above."}
            </p>
          )}

          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="block text-[11px] uppercase tracking-wider text-muted font-semibold mb-1.5">
                File type
              </label>
              <Select
                value={
                  selectedTemplate?.format ??
                  (isCustomFormat ? config.outputFormat : legacyFormat) ??
                  "DOCX"
                }
                ariaLabel="Output file type"
                className="w-full"
                disabled={Boolean(selectedTemplate) || !isCustomFormat}
                options={["DOCX", "XLSX", "PDF", "JSON"].map((format) => ({
                  value: format,
                  label: format,
                }))}
                onChange={(next) => updateFieldValue("outputFormat", next as DocumentFormat)}
              />
            </div>
            <div>
              <label className="block text-[11px] uppercase tracking-wider text-muted font-semibold mb-1.5">
                Save to
              </label>
              <Select
                value={config.outputScope ?? "PERSONAL"}
                ariaLabel="Document output scope"
                className="w-full"
                options={[
                  { value: "PERSONAL", label: "Personal" },
                  {
                    value: "WORKSPACE",
                    label: canManageWorkspaceDocs ? "Workspace" : "Workspace (admin run)",
                  },
                ]}
                onChange={(next) => updateFieldValue("outputScope", next as DocumentScope)}
              />
            </div>
          </div>

          <div className="mb-3">
            <label className="block text-[11px] uppercase tracking-wider text-muted font-semibold mb-1.5">
              File name
            </label>
            <input
              type="text"
              // A saved node may still hold the old default. It names nothing,
              // so show it as blank: the field means auto when empty.
              value={
                (config.filenamePattern ?? "").trim().toLowerCase() === "document_{{name}}"
                  ? ""
                  : config.filenamePattern ?? ""
              }
              onChange={(event) => updateFieldValue("filenamePattern", event.target.value)}
              placeholder="Auto — named from the request"
              spellCheck={false}
              className="w-full bg-background border border-strong rounded-lg px-3 py-2 text-xs text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary transition-colors font-mono"
            />
            <p className="mt-1.5 text-[10px] text-faint">
              Leave this blank to let CASE name each file from its incoming
              request, for example Invoice_Acme_Logistics.pdf. Set a pattern to
              override it, such as Invoice_{"{{"}customer_name{"}}"}. The extension is added
              from the file type.
            </p>
          </div>
          <div>
            <label className="block text-[11px] uppercase tracking-wider text-muted font-semibold mb-1.5">
              AI mapping guidance
            </label>
            <textarea
              value={config.instructions ?? ""}
              onChange={(event) => updateFieldValue("instructions", event.target.value)}
              rows={3}
              maxLength={4000}
              placeholder="Use the invoice number and line items from the email. Leave totals unchanged."
              className="w-full rounded-lg border border-strong bg-background px-3 py-2 text-xs text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary"
            />
            <p className="mt-1.5 text-[10px] text-faint">
              The AI only returns JSON for these fields. Binary assembly, tables,
              formulas and PDF rendering stay deterministic on the server.
            </p>
          </div>
        </div>
      );
    }

    if (node.type === "intake") {
      const sample = config.sample;
      const intakeInstruction =
        typeof config.instruction === "string" ? config.instruction : "";
      return (
        <div className="space-y-4">
          {/* What the run does at this step. The same values travel with the
              saved workflow and are shown again in Runs when the run pauses. */}
          <div className="rounded-lg border border-subtle bg-surface p-3.5">
            <p className="text-[11px] font-semibold uppercase tracking-wider text-muted">
              Run configuration
            </p>
            <p className="mt-1.5 text-[11px] leading-relaxed text-muted">
              A document is required. The run stays paused at this step until
              someone uploads a file that can be read.
            </p>

            <div className="mt-3">
              <span className="mb-1.5 block text-[11px] font-semibold uppercase tracking-wider text-muted">
                Accepted files
              </span>
              {/* No choice to make: every format the reader can read is
                  accepted (saved as INTAKE_FILE_TYPES in WorkflowEditor). */}
              <p className="text-[11px] text-secondary">
                Any PDF, Word, Excel or image (JPG, PNG).
                <HelpIcon text="PDFs use their text layer. Images are read with OCR in English and Malay. Word and Excel are read directly." />
              </p>
            </div>

            <div className="mt-3">
              <label
                htmlFor={`${node.id}-intake-instruction`}
                className="mb-1.5 block text-[11px] font-semibold uppercase tracking-wider text-muted"
              >
                What to look for
              </label>
              <textarea
                id={`${node.id}-intake-instruction`}
                value={intakeInstruction}
                onChange={(event) =>
                  updateFieldValue("instruction", event.target.value)
                }
                rows={3}
                maxLength={4000}
                placeholder="Read the signed form and pick out the key facts."
                className="w-full rounded-lg border border-strong bg-background px-3 py-2 text-xs text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary"
              />
              <p className="mt-1.5 text-[10px] text-faint">
                The AI reads the uploaded document with this instruction. Runs
                shows the same text before the upload.
              </p>
            </div>
          </div>

          <div className="rounded-lg border border-info/25 bg-info/[0.06] p-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-[11px] font-semibold uppercase tracking-wider text-info">
                Sample Document (Optional)
              </span>
              <span className="rounded border border-info/20 px-1.5 py-0.5 font-mono text-[9px] text-info">
                OPTIONAL
              </span>
            </div>
            <p className="mt-1.5 text-[11px] text-muted leading-relaxed">
              Upload a sample document to help configure this File Intake step.
              You can skip this and upload the actual document when running the
              workflow.
            </p>

            <input
              ref={sampleInputRef}
              type="file"
              className="hidden"
              accept=".pdf,.docx,.xlsx,.jpg,.jpeg,.png"
              aria-label="Sample document"
              onChange={(event) => void handleSampleUpload(event.target.files)}
            />
            <button
              type="button"
              onClick={() => sampleInputRef.current?.click()}
              disabled={uploadingSample}
              className="mt-3 flex min-h-11 w-full items-center justify-center gap-2 rounded-lg border border-dashed border-info/40 bg-info/[0.06] px-3 py-2.5 text-xs font-semibold text-info transition-colors hover:border-info hover:bg-info/10 disabled:cursor-not-allowed disabled:opacity-60"
            >
              <FiUploadCloud className="h-4 w-4" />
              {uploadingSample
                ? "Uploading…"
                : sample
                  ? "Replace sample"
                  : "Upload sample"}
            </button>
            <p className="mt-1.5 text-[10px] text-faint">
              PDF, Word, Excel, JPG or PNG · up to 10 MB. Uploading is optional.
            </p>
            {sampleError && (
              <p role="alert" className="mt-1.5 text-[11px] text-danger">
                {sampleError}
              </p>
            )}
            {sample ? (
              <div className="mt-2 flex items-center gap-2 rounded-lg border border-subtle bg-surface px-3 py-2">
                <FiFileText className="h-3.5 w-3.5 shrink-0 text-success" />
                <span
                  className="min-w-0 flex-1 truncate text-[11px] text-secondary"
                  title={sample.name}
                >
                  {sample.name}
                </span>
                <span className="shrink-0 text-[10px] text-faint">
                  {formatBytes(sample.bytes)}
                </span>
                <button
                  type="button"
                  onClick={() => {
                    setSampleError(null);
                    onUpdateConfig(node.id, { sample: undefined });
                  }}
                  className="shrink-0 text-faint transition-colors hover:text-danger"
                  title="Remove sample"
                >
                  <FiTrash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            ) : (
              <p className="mt-2 text-[11px] text-faint italic">
                No sample uploaded. The run will still ask for the real document.
              </p>
            )}
          </div>
          {renderTextField("description", "Description", definition.description, "")}
        </div>
      );
    }

    return (
      <div>
        {renderTextField("description", "Description", definition.description, "")}
      </div>
    );
  };

  const renderAdvancedTab = () => {
    if (isConnector) {
      return (
        <div className="space-y-4">
          {config.service === "rest-api" && (
            <>
              {renderTextField("endpoint", "Endpoint URL", "", "https://api.example.com/v1/...", true)}
              <div className="mb-3">
                <label className="block text-[11px] uppercase tracking-wider text-muted font-semibold mb-1.5">HTTP Method</label>
                <div className="flex gap-2">
                  {["GET", "POST", "PUT", "DELETE"].map((m) => (
                    <button
                      key={m}
                      type="button"
                      onClick={() => updateFieldValue("method", m)}
                      className={`px-3 py-1.5 rounded border text-xs font-mono font-medium transition-colors ${
                        (config.method || "POST") === m
                          ? "border-success bg-success/10 text-success"
                          : "border-subtle text-muted hover:text-secondary"
                      }`}
                    >
                      {m}
                    </button>
                  ))}
                </div>
              </div>
            </>
          )}

          <div>
            <label className="text-[11px] uppercase tracking-wider text-muted font-semibold flex justify-between items-center mb-2">
              Field Mapping
              <button
                type="button"
                className="text-accent-primary hover:text-accent-primary-hover transition-colors text-[11px] normal-case"
                onClick={() => {
                  const mapping = [...(config.mapping || []), { source: "", target: "" }];
                  onUpdateConfig(node.id, { mapping });
                }}
              >
                + Add Field
              </button>
            </label>
            {(config.mapping || []).map((row, index) => (
              <div key={index} className="flex items-center gap-2 mb-2">
                <input
                  type="text"
                  value={row.source}
                  onChange={(e) => {
                    const mapping = [...(config.mapping || [])];
                    mapping[index] = { ...mapping[index], source: e.target.value };
                    onUpdateConfig(node.id, { mapping });
                  }}
                  placeholder="From AI"
                  className="flex-1 min-w-0 bg-background border border-strong rounded px-2 py-1.5 text-[11px] text-primary focus:outline-none focus:border-accent-primary font-mono"
                />
                <span className="text-faint">→</span>
                <input
                  type="text"
                  value={row.target}
                  onChange={(e) => {
                    const mapping = [...(config.mapping || [])];
                    mapping[index] = { ...mapping[index], target: e.target.value };
                    onUpdateConfig(node.id, { mapping });
                  }}
                  placeholder="To Service"
                  className="flex-1 min-w-0 bg-background border border-strong rounded px-2 py-1.5 text-[11px] text-primary focus:outline-none focus:border-accent-primary font-mono"
                />
                <button
                  type="button"
                  onClick={() => {
                    const mapping = (config.mapping || []).filter((_, i) => i !== index);
                    onUpdateConfig(node.id, { mapping });
                  }}
                  className="text-faint hover:text-danger transition-colors"
                  title="Remove"
                >
                  <FiTrash2 className="w-3.5 h-3.5" />
                </button>
              </div>
            ))}
            {(!config.mapping || config.mapping.length === 0) && (
              <p className="text-[11px] text-faint italic">No custom mapping. Payload passes through untouched.</p>
            )}
          </div>
        </div>
      );
    }

    return (
      <div className="text-xs text-muted">
        <p className="mb-2">Technical configuration for this node type.</p>
        <pre className="bg-background border border-subtle rounded-lg p-3 font-mono text-[11px] overflow-auto max-h-48">
          {JSON.stringify(node.config || {}, null, 2)}
        </pre>
      </div>
    );
  };

  return (
    <div
      data-testid={isPanel ? "node-settings-panel" : "node-settings-modal"}
      className={
        isPanel
          ? "flex h-full min-h-0 flex-col bg-surface"
          : "fixed inset-0 z-50 flex items-end sm:items-center justify-end sm:justify-center p-0 sm:p-4"
      }
    >
      {!isPanel && (
        <div className="fixed inset-0 bg-background/80 backdrop-blur-sm" onClick={onClose} />
      )}
      <div
        data-tour="builder-node-settings"
        className={
          isPanel
            ? "flex min-h-0 flex-1 flex-col"
            : "relative w-full sm:max-w-lg bg-surface border border-subtle rounded-t-2xl sm:rounded-2xl shadow-2xl flex flex-col max-h-[90dvh] z-10"
        }
      >
        <div className="p-4 border-b border-subtle flex items-center justify-between shrink-0">
          <div className="flex items-center gap-3">
            <div className={`h-10 w-10 rounded-xl border flex items-center justify-center shrink-0 ${definition.color}`}>
              <IconComponent className="w-5 h-5" />
            </div>
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <span className="text-sm font-semibold text-primary truncate">{definition.title}</span>
                <span className="text-[10px] font-mono px-1.5 py-0.5 rounded border border-strong/40 text-muted shrink-0">
                  {node.id.slice(-6)}
                </span>
              </div>
              <p className="text-[11px] text-muted truncate">{definition.description}</p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-lg text-muted hover:text-primary hover:bg-surface-hover transition-colors shrink-0"
            title="Close"
          >
            <FiX className="w-4 h-4" />
          </button>
        </div>

        <div className="flex border-b border-subtle bg-surface-sunken/30 shrink-0">
          {(["general", "advanced"] as const).map((tab) => (
            <button
              key={tab}
              type="button"
              onClick={() => setActiveTab(tab)}
            className={`min-h-11 px-4 py-2.5 text-xs font-medium border-b-2 transition-colors ${
                activeTab === tab
                  ? "border-accent-primary text-accent-primary bg-accent-primary/5"
                  : "border-transparent text-muted hover:text-secondary"
              }`}
            >
              {tab === "general" ? "General" : "Advanced"}
            </button>
          ))}
        </div>

        <div className="p-4 overflow-y-auto flex-1">
          {activeTab === "general" ? renderGeneralTab() : renderAdvancedTab()}
        </div>

        {!isPanel && (
        <div className="p-3 border-t border-subtle flex flex-col-reverse sm:flex-row sm:flex-wrap sm:justify-end gap-2 shrink-0 bg-surface-sunken/30">
          {node.type === "approval-human" ? (
            <>
              <button
                type="button"
                onClick={onClose}
                className="inline-flex min-h-11 w-full sm:w-auto items-center justify-center px-4 py-2 rounded-lg border border-subtle text-xs font-medium text-muted hover:text-secondary hover:bg-surface-hover transition-colors"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={() => {
                  updateFieldValue("reviewDecision", "rejected");
                  onClose();
                }}
                className="inline-flex min-h-11 w-full sm:w-auto items-center justify-center gap-1.5 px-4 py-2 rounded-lg border border-danger/50 text-danger hover:bg-danger/10 font-semibold text-xs transition-colors"
              >
                <FiX className="w-3.5 h-3.5" />
                Reject
              </button>
              <button
                type="button"
                onClick={() => {
                  updateFieldValue("reviewDecision", "approved");
                  onClose();
                }}
                className="inline-flex min-h-11 w-full sm:w-auto items-center justify-center gap-1.5 px-4 py-2 rounded-lg bg-success hover:bg-success/85 text-black font-semibold text-xs transition-colors shadow-sm shadow-success/40"
              >
                <FiCheck className="w-3.5 h-3.5 stroke-[3]" />
                Approve
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                onClick={onClose}
                className="inline-flex min-h-11 w-full sm:w-auto items-center justify-center px-4 py-2 rounded-lg border border-subtle text-xs font-medium text-muted hover:text-secondary hover:bg-surface-hover transition-colors"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={handleSave}
                className="inline-flex min-h-11 w-full sm:w-auto items-center justify-center gap-1.5 px-4 py-2 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast font-semibold text-xs transition-colors shadow-sm shadow-accent-primary/40"
              >
                <FiSave className="w-3.5 h-3.5" />
                Save Settings
              </button>
            </>
                    )}
        </div>
        )}
      </div>
    </div>
  );
};


export default NodeSettingsModal;