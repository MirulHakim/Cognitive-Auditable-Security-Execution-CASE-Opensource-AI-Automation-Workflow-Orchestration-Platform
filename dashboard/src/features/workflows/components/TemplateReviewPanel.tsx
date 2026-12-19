import React, { useCallback, useEffect, useState } from "react";
import {
  FiAlertTriangle,
  FiCheckCircle,
  FiClock,
  FiX,
  FiXCircle,
  FiLayers,
  FiLock,
  FiEdit2,
} from "react-icons/fi";
import {
  ApiError,
  approveTemplate,
  createTemplateVersion,
  errorMessage,
  getTemplate,
  listTemplateVersions,
  rejectTemplate,
} from "../../../api/client";
import type { ReviewStatus, Template } from "../../../api/types";
import { formatDateTime } from "../../../lib/format";

interface TemplateReviewPanelProps {
  templateId: string;
  /** The session's `template:approve` permission. */
  canApprove: boolean;
  /** The session's `template:edit` permission. */
  canEdit: boolean;
  /** Opens this (editable) version in the canvas editor. */
  onEditTemplate?: (templateId: string) => void;
  onClose: () => void;
  /** Refreshes the list and shows a notice after a successful mutation. */
  onChanged: (message: string) => void;
}

const REVIEW_LABEL: Record<ReviewStatus, string> = {
  PENDING: "Pending review",
  APPROVED: "Approved",
  REJECTED: "Rejected",
};

const REVIEW_STYLE: Record<ReviewStatus, string> = {
  PENDING: "border-warning/40 bg-warning/10 text-warning",
  APPROVED: "border-success/30 bg-success/10 text-success",
  REJECTED: "border-danger/30 bg-danger/10 text-danger",
};

const REVIEW_ICON: Record<ReviewStatus, React.ComponentType<{ className?: string }>> = {
  PENDING: FiClock,
  APPROVED: FiCheckCircle,
  REJECTED: FiXCircle,
};

/** Plain words for a node type, so a reviewer need not read the canvas id. */
const STEP_TYPE_LABEL: Record<string, string> = {
  review: "Human review",
  validation: "Checks the details",
  approval: "Approval",
  intake: "Uploads a file",
  document: "Makes a document",
  notification: "Sends a notice",
  llm_agent: "AI answer",
  agent_react: "AI agent",
  logic_condition: "Decision",
  http_request: "Calls a website",
  db_query: "Reads the database",
  gmail: "Sends an email",
  telegram: "Sends a Telegram message",
  trigger_telegram: "Starts from Telegram",
  trigger_email: "Starts from email",
  trigger_cron: "Starts on a schedule",
  trigger_webhook: "Starts from a website call",
};

const CONFIG_LABEL: Record<string, string> = {
  templateId: "Template",
  templateName: "Template name",
  outputFormat: "File type",
  outputScope: "Saved to",
  filenamePattern: "File name",
  instructions: "AI guidance",
  instruction: "Instruction",
  recipientMode: "Who picks the destination",
  emailRecipient: "Email recipient",
  telegramChatId: "Telegram chat",
  subject: "Subject",
  body: "Message",
  telegramMessage: "Message",
  attachGenerated: "Attach the document",
  acceptedFileTypes: "Accepts files",
  senderScope: "Who can start it",
  whitelistEntryId: "Allowed sender",
  expression: "Condition",
  branches: "Branches",
  service: "Service",
  operation: "Action",
  temperature: "AI temperature",
  cronExpression: "Schedule",
  humanTime: "Schedule (plain words)",
  endpoint: "Address",
  method: "Method",
};

/** Config keys that only repeat what the row already shows. */
const HIDDEN_CONFIG = new Set(["name", "description", "mapping"]);

function friendlyType(type: string): string {
  const known = STEP_TYPE_LABEL[type];
  if (known) return known;
  const words = type.replace(/[_-]+/g, " ").trim();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : "Step";
}

/** One setting as a short sentence a non-technical reviewer can read. */
function readableValue(key: string, value: unknown): string | null {
  if (key === "recipientMode") {
    return value === "ai" ? "The AI picks who gets it" : "Set in the workflow";
  }
  if (key === "outputScope") {
    return value === "WORKSPACE" ? "Workspace" : "Personal";
  }
  if (key === "templateId") {
    return value === "CUSTOM_FORMAT" ? "Built from the case data" : "A chosen template";
  }
  if (key === "filenamePattern") {
    const text = String(value ?? "").trim();
    // The old default named nothing; the server now reads it as auto.
    if (!text || text.toLowerCase() === "document_{{name}}") {
      return "Named from the request";
    }
    return text;
  }
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (Array.isArray(value)) {
    const parts = value
      .map((item) =>
        typeof item === "string" || typeof item === "number"
          ? String(item)
          : item && typeof item === "object"
            ? `${Object.keys(item).length} fields`
            : "",
      )
      .filter(Boolean);
    return parts.length ? parts.join(" / ") : null;
  }
  if (value && typeof value === "object") {
    const count = Object.keys(value).length;
    return count ? `${count} settings` : null;
  }
  const text = String(value ?? "").trim();
  return text || null;
}

function readableConfig(config: Record<string, unknown>): { label: string; value: string }[] {
  const rows: { label: string; value: string }[] = [];
  for (const [key, value] of Object.entries(config ?? {})) {
    if (key.startsWith("__") || HIDDEN_CONFIG.has(key)) continue;
    const text = readableValue(key, value);
    if (!text) continue;
    rows.push({
      label: CONFIG_LABEL[key] ?? key.replace(/[_-]+/g, " "),
      value: text,
    });
  }
  return rows;
}

/**
 * One step: the plain summary is always visible, the settings open on a click.
 * The raw JSON stays in a second dropdown for the people who need it, so it
 * never greets a reviewer who just wants to know what the workflow does.
 */
const StepReviewRow: React.FC<{
  step: Template["steps"][number];
  index: number;
}> = ({ step, index }) => {
  const [open, setOpen] = useState(false);
  const rows = readableConfig(step.config ?? {});
  const summary = (step.description || step.instruction || "").trim();

  return (
    <li className="rounded-lg border border-subtle">
      <button
        type="button"
        onClick={() => setOpen((current) => !current)}
        aria-expanded={open}
        className="flex w-full items-start gap-2 p-3 text-left hover:bg-surface-hover/40"
      >
        <span className="w-5 shrink-0 text-[11px] font-semibold text-faint">
          {index + 1}
        </span>
        <span className="min-w-0 flex-1">
          <span className="flex flex-wrap items-center gap-2">
            <span className="text-xs font-medium text-primary">{step.name}</span>
            <span className="rounded border border-subtle bg-surface-hover px-1.5 py-0.5 text-[10px] text-muted">
              {friendlyType(step.type)}
            </span>
          </span>
          {summary && (
            <span className="mt-0.5 block text-[11px] text-muted">{summary}</span>
          )}
        </span>
        <span className="ml-auto shrink-0 text-[10px] font-medium text-accent-primary">
          {open ? "Hide details" : "Details"}
        </span>
      </button>

      {open && (
        <div className="space-y-2 border-t border-subtle p-3">
          {rows.length > 0 ? (
            <dl className="grid gap-2 text-xs sm:grid-cols-2">
              {rows.map((row) => (
                <div key={row.label}>
                  <dt className="text-[10px] uppercase tracking-wider text-faint">
                    {row.label}
                  </dt>
                  <dd className="mt-0.5 break-words text-secondary">{row.value}</dd>
                </div>
              ))}
            </dl>
          ) : (
            <p className="text-[11px] text-faint">No settings for this step.</p>
          )}

          <details className="rounded-lg border border-subtle bg-surface-sunken/40 p-2">
            <summary className="cursor-pointer text-[10px] font-medium text-faint hover:text-secondary">
              Technical details (JSON)
            </summary>
            <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap break-words font-mono text-[10px] leading-relaxed text-secondary">
              {JSON.stringify(step.config, null, 2)}
            </pre>
          </details>
        </div>
      )}
    </li>
  );
};

/**
 * The complete review experience for one generated template.
 *
 * Shows every step and its configuration, the origin and review state, the
 * reviewer's comments, and the version lineage. A pending draft can be approved
 * or rejected (a reason is required); a rejected draft can never be approved.
 * An approved template is frozen (D6), so changes start a new version through
 * the existing `POST /api/templates/{id}/versions` route.
 */
export const TemplateReviewPanel: React.FC<TemplateReviewPanelProps> = ({
  templateId,
  canApprove,
  canEdit,
  onEditTemplate,
  onClose,
  onChanged,
}) => {
  const [templateState, setTemplateState] = useState<{
    forTemplateId: string;
    template: Template | null;
  }>({ forTemplateId: templateId, template: null });
  const template =
    templateState.forTemplateId === templateId ? templateState.template : null;
  const setTemplate = useCallback(
    (next: Template) =>
      setTemplateState({ forTemplateId: templateId, template: next }),
    [templateId],
  );
  const [versions, setVersions] = useState<Template[]>([]);
  const [loadingFor, setLoadingFor] = useState<string | null>(null);
  const loading = loadingFor !== templateId;
  const [errorState, setErrorState] = useState<{
    forTemplateId: string;
    error: string | null;
  }>({ forTemplateId: templateId, error: null });
  const error =
    errorState.forTemplateId === templateId ? errorState.error : null;
  const [actionError, setActionError] = useState<string | null>(null);
  const [approveComments, setApproveComments] = useState("");
  const [rejectReason, setRejectReason] = useState("");
  const [busy, setBusy] = useState(false);

  const loadVersions = useCallback(async () => {
    try {
      setVersions(await listTemplateVersions(templateId));
    } catch {
      // Lineage is supplementary: the review still works without it.
      setVersions([]);
    }
  }, [templateId]);

  const load = useCallback(() => {
    getTemplate(templateId)
      .then((detail) => {
        setErrorState({ forTemplateId: templateId, error: null });
        setTemplate(detail);
        return loadVersions();
      })
      .catch((caught) => {
        setErrorState({
          forTemplateId: templateId,
          error: errorMessage(caught),
        });
      })
      .finally(() => {
        setLoadingFor(templateId);
      });
  }, [templateId, loadVersions, setTemplate]);

  useEffect(() => {
    load();
  }, [load]);

  const approve = async () => {
    if (!template) return;
    setBusy(true);
    setActionError(null);
    try {
      const updated = await approveTemplate(
        template.templateId,
        approveComments.trim() || undefined,
      );
      setTemplate(updated);
      setApproveComments("");
      await loadVersions();
      onChanged(`${updated.name} approved and active — later requests may match it.`);
    } catch (caught) {
      setActionError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  const reject = async () => {
    if (!template) return;
    if (!rejectReason.trim()) {
      setActionError("A rejection needs a reason.");
      return;
    }
    setBusy(true);
    setActionError(null);
    try {
      const updated = await rejectTemplate(template.templateId, rejectReason.trim());
      setTemplate(updated);
      setRejectReason("");
      await loadVersions();
      onChanged(`${updated.name} rejected — no run can use it.`);
    } catch (caught) {
      setActionError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  const createVersion = async () => {
    if (!template) return;
    setBusy(true);
    setActionError(null);
    try {
      const created = await createTemplateVersion(template.templateId);
      setTemplate(created);
      await loadVersions();
      onChanged(
        created.reviewStatus === "PENDING"
          ? `Version ${created.version} of ${created.name} created — it needs review.`
          : `Version ${created.version} of ${created.name} created.`,
      );
      // Straight to the new PENDING version, which is the row the user edits.
      onEditTemplate?.(created.templateId);
    } catch (caught) {
      if (caught instanceof ApiError && caught.details.reviewStatus) {
        setActionError(
          `${errorMessage(caught)} (Current status: ${caught.details.reviewStatus}.)`,
        );
      } else {
        setActionError(errorMessage(caught));
      }
    } finally {
      setBusy(false);
    }
  };

  const openVersion = async (versionId: string) => {
    setBusy(true);
    setActionError(null);
    try {
      const detail = await getTemplate(versionId);
      setTemplate(detail);
      setApproveComments("");
      setRejectReason("");
    } catch (caught) {
      setActionError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  const StatusIcon = template ? REVIEW_ICON[template.reviewStatus] : FiClock;

  return (
    <div
      data-testid="review-overlay"
      onClick={onClose}
      className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/60 backdrop-blur-sm p-4 sm:p-6"
    >
      <div
        // A click inside the panel must never reach the overlay behind it.
        onClick={(event) => event.stopPropagation()}
        className="w-full max-w-3xl my-4 bg-surface border border-subtle rounded-2xl shadow-2xl overflow-hidden"
      >
        <div className="sticky top-0 z-10 flex items-start justify-between gap-3 border-b border-subtle bg-surface p-4">
          <div className="min-w-0">
            <h2 className="truncate text-sm font-semibold text-primary">
              {template?.name ?? "Template review"}
            </h2>
            <p className="mt-0.5 text-[11px] text-muted">
              Inspect every step, the review history and the version lineage.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-lg text-muted hover:text-primary hover:bg-surface-hover"
            aria-label="Close review"
          >
            <FiX className="w-4 h-4" />
          </button>
        </div>

        <div className="p-4 space-y-4">
          {loading && <p className="text-xs text-muted">Loading review…</p>}
          {error && (
            <div className="rounded-lg border border-danger/30 bg-danger/10 px-4 py-3 text-xs text-danger">
              {error}
            </div>
          )}

          {template && (
            <>
              <section className="rounded-xl border border-subtle p-4">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <StatusIcon className="w-4 h-4 text-muted" />
                    <span
                      className={`px-2 py-0.5 rounded-full border text-[11px] font-medium ${REVIEW_STYLE[template.reviewStatus]}`}
                    >
                      {REVIEW_LABEL[template.reviewStatus]}
                    </span>
                    <span
                      className={`px-2 py-0.5 rounded-full border text-[11px] font-medium ${
                        template.isActive
                          ? "border-success/30 bg-success/10 text-success"
                          : "border-strong bg-surface-hover text-muted"
                      }`}
                    >
                      {template.isActive ? "Active" : "Inactive"}
                    </span>
                  </div>
                  <span className="text-[10px] uppercase tracking-wider text-faint">
                    {template.origin === "AI_DRAFTED" ? "AI drafted" : "Manual"}
                  </span>
                </div>

                {template.purpose && (
                  <div className="mt-3 rounded-lg border border-subtle bg-surface-hover/40 px-3 py-2.5">
                    <p className="text-[10px] uppercase tracking-wider text-faint">Purpose</p>
                    <p className="mt-0.5 text-xs text-secondary break-words">{template.purpose}</p>
                  </div>
                )}

                <dl className="mt-3 grid gap-3 text-xs sm:grid-cols-2">
                  <div>
                    <dt className="text-[10px] uppercase tracking-wider text-faint">Version</dt>
                    <dd className="mt-0.5 text-secondary">v{template.version}</dd>
                  </div>
                  <div>
                    <dt className="text-[10px] uppercase tracking-wider text-faint">
                      Based on version
                    </dt>
                    <dd className="mt-0.5 text-secondary">
                      {template.basedOnVersion ? `v${template.basedOnVersion}` : "—"}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[10px] uppercase tracking-wider text-faint">
                      Created by
                    </dt>
                    <dd className="mt-0.5 break-all font-mono text-secondary">
                      {template.createdBy ?? "—"}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[10px] uppercase tracking-wider text-faint">Updated</dt>
                    <dd className="mt-0.5 text-secondary">
                      {formatDateTime(template.updatedAt)}
                    </dd>
                  </div>
                </dl>

                {template.reviewStatus === "REJECTED" && (
                  <div className="mt-3 rounded-lg border border-danger/30 bg-danger/10 px-3 py-2.5 text-xs text-danger">
                    <p className="font-semibold">Rejection reason</p>
                    <p className="mt-0.5 break-words">
                      {template.reviewComments?.trim() ||
                        "No reason was recorded by the server."}
                    </p>
                    <p className="mt-1.5 text-[11px] text-danger/80">
                      A rejected template cannot be approved. Edit the draft so it
                      returns to the review queue, or start a new version from an
                      approved template.
                    </p>
                  </div>
                )}

                {template.reviewStatus === "APPROVED" && (
                  <p className="mt-3 flex items-start gap-1.5 rounded-lg border border-subtle bg-surface-hover/40 px-3 py-2.5 text-[11px] text-muted">
                    <FiLock className="w-3.5 h-3.5 shrink-0 mt-0.5" />
                    <span>
                      This approved template is frozen — its steps cannot be edited
                      in place. Changes start a new version.
                    </span>
                  </p>
                )}
              </section>

              <section className="rounded-xl border border-subtle p-4">
                <h3 className="text-sm font-semibold text-primary">
                  Steps ({template.steps.length})
                </h3>
                <ol className="mt-3 space-y-2.5">
                  {template.steps.map((step, index) => (
                    <StepReviewRow key={step.id} step={step} index={index} />
                  ))}
                </ol>
              </section>

              {template.reviewStatus === "PENDING" && canApprove && (
                <section className="rounded-xl border border-warning/40 bg-warning/10 p-4 space-y-3">
                  <h3 className="text-sm font-semibold text-warning">
                    Review decision
                  </h3>
                  <textarea
                    value={approveComments}
                    onChange={(event) => setApproveComments(event.target.value)}
                    rows={2}
                    placeholder="Approval comments (optional)"
                    className="w-full bg-background border border-subtle rounded-lg px-3 py-2 text-xs text-primary focus:outline-none focus:border-warning"
                  />
                  <textarea
                    value={rejectReason}
                    onChange={(event) => setRejectReason(event.target.value)}
                    rows={2}
                    placeholder="Reason for rejecting (required to reject)"
                    className="w-full bg-background border border-subtle rounded-lg px-3 py-2 text-xs text-primary focus:outline-none focus:border-danger"
                  />
                  <div className="flex flex-col-reverse gap-2 sm:flex-row">
                    <button
                      type="button"
                      onClick={() => void reject()}
                      disabled={busy}
                      className="inline-flex min-h-11 w-full items-center justify-center gap-1.5 px-3.5 py-2 rounded-lg border border-danger/40 text-danger hover:bg-danger/10 text-xs font-semibold disabled:opacity-60 sm:w-auto"
                    >
                      <FiXCircle className="w-3.5 h-3.5" />
                      Reject draft
                    </button>
                    <button
                      type="button"
                      onClick={() => void approve()}
                      disabled={busy}
                      className="inline-flex min-h-11 w-full items-center justify-center gap-1.5 px-3.5 py-2 rounded-lg bg-success hover:bg-success-fill text-white text-xs font-semibold disabled:opacity-60 sm:w-auto"
                    >
                      <FiCheckCircle className="w-3.5 h-3.5" />
                      Approve draft
                    </button>
                  </div>
                </section>
              )}

              {template.reviewStatus === "PENDING" && !canApprove && (
                <p className="rounded-lg border border-warning/30 bg-warning/10 px-3 py-2 text-xs text-warning">
                  Only an admin or operator can approve this draft — auditors are
                  read-only.
                </p>
              )}

              {canEdit && onEditTemplate && template.reviewStatus !== "APPROVED" && (
                <div className="flex flex-col gap-2 sm:flex-row sm:justify-end">
                  <button
                    type="button"
                    onClick={() => onEditTemplate(template.templateId)}
                    disabled={busy}
                    className="inline-flex min-h-11 items-center justify-center gap-1.5 px-3.5 py-2 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast text-xs font-semibold disabled:opacity-60"
                  >
                    <FiEdit2 className="w-3.5 h-3.5" />
                    Open in editor
                  </button>
                </div>
              )}

              {template.reviewStatus !== "PENDING" && canEdit && (
                <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-end">
                  {template.reviewStatus === "APPROVED" && (
                    <p className="text-[11px] text-faint sm:mr-auto">
                      Approved versions are frozen. A new version starts PENDING and
                      inactive until a person approves it again.
                    </p>
                  )}
                  <button
                    type="button"
                    onClick={() => void createVersion()}
                    disabled={busy || template.reviewStatus !== "APPROVED"}
                    className="inline-flex min-h-11 items-center justify-center gap-1.5 px-3.5 py-2 rounded-lg border border-strong bg-surface text-xs text-secondary hover:bg-surface-hover disabled:opacity-50"
                  >
                    <FiLayers className="w-3.5 h-3.5" />
                    Create new version
                  </button>
                </div>
              )}

              {template.reviewStatus === "REJECTED" && (
                <p className="flex items-start gap-1.5 text-[11px] text-danger">
                  <FiAlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
                  <span>
                    Approval is blocked for rejected drafts; the server would
                    answer 409. Edit the draft or start a new version instead.
                  </span>
                </p>
              )}

              {actionError && (
                <div className="rounded-lg border border-danger/30 bg-danger/10 px-4 py-3 text-xs text-danger">
                  {actionError}
                </div>
              )}

              <section className="rounded-xl border border-subtle p-4">
                <h3 className="flex items-center gap-1.5 text-sm font-semibold text-primary">
                  <FiLayers className="w-4 h-4" /> Version history
                </h3>
                <p className="mt-0.5 text-[11px] text-muted">
                  Every version with this name; the newest is first.
                </p>
                {versions.length === 0 ? (
                  <p className="mt-2 text-xs text-faint">No versions found.</p>
                ) : (
                  <ul className="mt-3 divide-y divide-subtle/60">
                    {versions.map((version) => {
                      const current = version.templateId === template.templateId;
                      return (
                        <li
                          key={version.templateId}
                          className="flex flex-wrap items-center justify-between gap-2 py-2"
                        >
                          <button
                            type="button"
                            onClick={() => void openVersion(version.templateId)}
                            className="min-w-0 flex-1 text-left"
                          >
                            <span className="text-xs font-medium text-secondary hover:text-accent-primary">
                              v{version.version}
                              {current ? " (viewing)" : ""}
                            </span>
                            <span className="ml-2 text-[10px] text-faint">
                              {version.reviewStatus} · {version.isActive ? "active" : "inactive"}
                              {version.basedOnVersion
                                ? ` · based on v${version.basedOnVersion}`
                                : ""}
                            </span>
                            <span className="block text-[10px] text-faint">
                              {formatDateTime(version.createdAt)}
                            </span>
                          </button>
                          <span
                            className={`px-2 py-0.5 rounded-full border text-[10px] font-medium ${REVIEW_STYLE[version.reviewStatus]}`}
                          >
                            {REVIEW_LABEL[version.reviewStatus]}
                          </span>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </section>

              <section className="rounded-xl border border-subtle p-4">
                <h3 className="text-sm font-semibold text-primary">Review history</h3>
                {template.reviews && template.reviews.length > 0 ? (
                  <ul className="mt-2 space-y-2">
                    {template.reviews.map((review) => (
                      <li
                        key={review.reviewId}
                        className="rounded-lg border border-subtle p-2.5 text-xs"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span
                            className={`px-1.5 py-0.5 rounded-full border text-[10px] font-medium ${REVIEW_STYLE[review.status]}`}
                          >
                            {REVIEW_LABEL[review.status]}
                          </span>
                          <span className="text-[10px] text-faint">
                            {formatDateTime(review.createdAt)}
                          </span>
                        </div>
                        {review.comments && (
                          <p className="mt-1 break-words text-muted">{review.comments}</p>
                        )}
                        <p className="mt-1 break-all font-mono text-[10px] text-faint">
                          by {review.reviewedBy ?? "system / author"}
                        </p>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p className="mt-2 text-xs text-faint">No review records yet.</p>
                )}
              </section>
            </>
          )}
        </div>
      </div>
    </div>
  );
};

export default TemplateReviewPanel;
