import React from "react";
import { FiFileText, FiInfo, FiX } from "react-icons/fi";
import type { Template } from "../../../../api/types";

interface WorkflowDetailsPanelProps {
  name: string;
  template: Template | null;
  stepCount: number;
  dirty: boolean;
  /** C4.2: what this workflow is designed to accomplish. */
  purpose: string;
  /** True for an approved, archived or run-only workflow: purpose is frozen. */
  readOnly: boolean;
  onPurposeChange: (value: string) => void;
  /** Mobile only: hides the slide-over. The docked panel ignores this. */
  onHidePanel: () => void;
}

const STATUS_CLASS: Record<Template["reviewStatus"], string> = {
  APPROVED: "bg-success/10 text-success border-success/20",
  PENDING: "bg-warning/10 text-warning border-warning/20",
  REJECTED: "bg-danger/10 text-danger border-danger/20",
};

/**
 * The default right-hand panel content: whole-workflow facts. It deliberately
 * adds no new fields and no duplicate controls. Save, Start and versioning
 * stay in the header, which is the one place that owns them.
 */
export const WorkflowDetailsPanel: React.FC<WorkflowDetailsPanelProps> = ({
  name,
  template,
  stepCount,
  dirty,
  purpose,
  readOnly,
  onPurposeChange,
  onHidePanel,
}) => {
  const status = template?.reviewStatus ?? "DRAFT";
  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="workflow-details">
      <div className="flex items-center justify-between gap-2 border-b border-subtle px-4 py-3 shrink-0">
        <div className="flex items-center gap-2 min-w-0">
          <FiFileText className="w-4 h-4 text-accent-primary shrink-0" />
          <h2 className="text-sm font-semibold text-primary truncate">
            Workflow details
          </h2>
        </div>
        <button
          type="button"
          onClick={onHidePanel}
          aria-label="Close workflow panel"
          className="md:hidden p-1.5 rounded-lg text-muted hover:text-primary hover:bg-surface-hover"
        >
          <FiX className="w-4 h-4" />
        </button>
      </div>

      <div className="flex-1 overflow-y-auto p-4 space-y-4">
        <div>
          <p className="text-[10px] font-bold uppercase tracking-wider text-muted">
            Name
          </p>
          <p className="mt-1 text-sm font-semibold text-primary break-words">
            {name || "Untitled workflow"}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <span
            className={`px-1.5 py-0.5 rounded text-[10px] font-mono border ${
              template ? STATUS_CLASS[template.reviewStatus] : "bg-accent-primary/10 text-accent-primary border-accent-primary/20"
            }`}
          >
            {status}
          </span>
          {template && (
            <span className="px-1.5 py-0.5 rounded text-[10px] font-mono border border-subtle bg-surface-hover text-muted">
              v{template.version}
            </span>
          )}
          <span className="px-1.5 py-0.5 rounded text-[10px] font-mono border border-subtle bg-surface-hover text-muted">
            {stepCount} step{stepCount === 1 ? "" : "s"}
          </span>
        </div>

        <div>
          <label
            htmlFor="workflow-purpose"
            className="text-[10px] font-bold uppercase tracking-wider text-muted"
          >
            Purpose
          </label>
          <textarea
            id="workflow-purpose"
            value={purpose}
            readOnly={readOnly}
            onChange={(event) => onPurposeChange(event.target.value)}
            rows={3}
            maxLength={400}
            placeholder="What this workflow is for, e.g. Handle staff leave applications and send the decision letter."
            className="mt-1 w-full rounded-lg border border-subtle bg-background px-2.5 py-2 text-[11px] text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary/60 read-only:opacity-70"
          />
          <p className="mt-1 text-[10px] text-faint">
            The matcher reads this with the steps. 10 to 400 characters. Leave it empty if
            the purpose is not known.
          </p>
        </div>

        <dl className="space-y-2 text-[11px]">
          <div className="flex items-start justify-between gap-3">
            <dt className="text-muted shrink-0">Origin</dt>
            <dd className="font-mono text-secondary text-right break-all">
              {template?.origin ?? "—"}
            </dd>
          </div>
          <div className="flex items-start justify-between gap-3">
            <dt className="text-muted shrink-0">Template ID</dt>
            <dd className="font-mono text-[10px] text-secondary text-right break-all">
              {template?.templateId ?? "Not saved yet"}
            </dd>
          </div>
          {template && (
            <div className="flex items-start justify-between gap-3">
              <dt className="text-muted shrink-0">Updated</dt>
              <dd className="font-mono text-[10px] text-secondary text-right">
                {new Date(template.updatedAt).toLocaleString()}
              </dd>
            </div>
          )}
        </dl>

        {dirty && (
          <div className="rounded-lg border border-warning/30 bg-warning/10 px-3 py-2 text-[11px] text-warning flex items-start gap-2">
            <FiInfo className="w-3.5 h-3.5 mt-0.5 shrink-0" />
            <span>Unsaved changes. Save in the header to keep them.</span>
          </div>
        )}

        <p className="text-[10px] text-faint leading-relaxed">
          Select a node to see its settings. Click the empty canvas to return to
          these workflow details.
        </p>
      </div>
    </div>
  );
};

export default WorkflowDetailsPanel;
