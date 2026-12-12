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
  const [template, setTemplate] = useState<Template | null>(null);
  const [versions, setVersions] = useState<Template[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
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

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const detail = await getTemplate(templateId);
      setTemplate(detail);
      await loadVersions();
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setLoading(false);
    }
  }, [templateId, loadVersions]);

  useEffect(() => {
    setTemplate(null);
    void load();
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
    <div className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/60 backdrop-blur-sm p-4 sm:p-6">
      <div className="w-full max-w-3xl my-4 bg-surface border border-subtle rounded-2xl shadow-2xl overflow-hidden">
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
                  {template.steps.map((step, index) => {
                    const config = Object.entries(step.config ?? {});
                    return (
                      <li key={step.id} className="rounded-lg border border-subtle p-3">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="w-5 text-[11px] font-semibold text-faint">
                            {index + 1}
                          </span>
                          <span className="text-xs font-medium text-primary">{step.name}</span>
                          <span className="px-1.5 py-0.5 rounded border border-subtle bg-surface-hover text-[10px] text-muted">
                            {step.type}
                          </span>
                          {step.assignedRole && (
                            <span className="text-[10px] text-faint">
                              role: {step.assignedRole}
                            </span>
                          )}
                          {step.channel && (
                            <span className="text-[10px] text-faint">
                              channel: {step.channel}
                            </span>
                          )}
                        </div>
                        {step.description && (
                          <p className="mt-1 text-xs text-muted">{step.description}</p>
                        )}
                        {step.acceptedFileTypes && step.acceptedFileTypes.length > 0 && (
                          <p className="mt-1 text-[10px] text-faint">
                            Accepts {step.acceptedFileTypes.join(" / ")}
                          </p>
                        )}
                        {step.instruction && (
                          <p className="mt-1 text-[11px] text-muted">
                            Instruction: {step.instruction}
                          </p>
                        )}
                        {config.length > 0 && (
                          <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-subtle bg-surface-sunken/40 p-2 font-mono text-[10px] leading-relaxed text-secondary">
                            {JSON.stringify(step.config, null, 2)}
                          </pre>
                        )}
                      </li>
                    );
                  })}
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
