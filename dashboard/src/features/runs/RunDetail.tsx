import React, { useCallback, useEffect, useState } from "react";
import {
  FiArrowLeft,
  FiCheckCircle,
  FiXCircle,
  FiClock,
  FiFileText,
  FiAlertTriangle,
  FiRefreshCw,
  FiUploadCloud,
  FiX,
  FiGlobe,
  FiMail,
  FiSend,
  FiCpu,
  FiTerminal,
  FiGitBranch,
  FiShare2,
  FiDatabase,
  FiEdit2,
  FiShield,
  FiDownload,
} from "react-icons/fi";
import { fallbackText, reasonText } from "./reasonCodes";
import {
  cancelInstance,
  downloadInstanceDocument,
  errorMessage,
  getInstance,
  listWhitelist,
  openInstanceDocument,
  respondInstance,
  uploadIntake,
} from "../../api/client";
import type {
  AiDecision,
  DeliveryAccountState,
  DeliveryPreview,
  InstanceDetail,
  StepRunStatus,
  StepType,
  WhitelistEntry,
  WorkflowProvenance,
} from "../../api/types";
import { formatDateTime } from "../../lib/format";
import { useAutoRefresh } from "../../hooks/useAutoRefresh";
import { useSectionTour } from "../../components/tour/useTour";
import { RUN_DETAIL_TOUR, TOUR_SECTIONS } from "../../components/tour/tourSteps";
import { notifyWorkspaceChanged } from "../../lib/liveRefresh";
import { WorkflowEditor } from "../workflows/WorkflowEditor";
import { StatusBadge } from "./RunsView";

interface RunDetailProps {
  instanceId: string;
  canRespond: boolean;
  canCancel: boolean;
  onBack: () => void;
  onNotice?: (message: string) => void;
}

const RUN_STATUS_LABEL: Record<StepRunStatus, string> = {
  COMPLETED: "Completed",
  APPROVED: "Approved",
  REJECTED: "Rejected",
  SIMULATED: "Simulated — nothing sent",
  FAILED: "Failed",
};

const RUN_STATUS_STYLE: Record<StepRunStatus, string> = {
  COMPLETED: "border-success/30 bg-success/10 text-success",
  APPROVED: "border-success/30 bg-success/10 text-success",
  REJECTED: "border-danger/30 bg-danger/10 text-danger",
  SIMULATED: "border-demo/30 bg-demo/10 text-demo",
  FAILED: "border-danger/30 bg-danger/10 text-danger",
};

const PROVENANCE_LABEL: Record<WorkflowProvenance["status"], string> = {
  SEALED: "Sealed in the audit trail",
  FAILED: "Seal failed",
  UNKNOWN: "Not sealed by this process",
};

const PROVENANCE_STYLE: Record<WorkflowProvenance["status"], string> = {
  SEALED: "border-success/30 bg-success/10 text-success",
  FAILED: "border-danger/30 bg-danger/10 text-danger",
  UNKNOWN: "border-strong bg-surface-hover text-muted",
};

/**
 * Gate 2: why the Gmail account that will send cannot be used. The server
 * refuses the approval in each case; this only tells the reviewer first.
 */
const ACCOUNT_BLOCK_TEXT: Record<DeliveryAccountState, string> = {
  OK: "",
  MISSING:
    "The operator who started this run has no connected Gmail account. Connect Gmail in Integrations before you approve.",
  REJECTED:
    "Gmail rejected the stored app password for the operator who started this run. Reconnect Gmail in Integrations before you approve.",
  UNREACHABLE: "CASE could not reach Gmail to check the account. Try again in a moment.",
};

const STEP_ICON: Partial<Record<StepType, React.ComponentType<{ className?: string }>>> = {
  review: FiCheckCircle,
  validation: FiRefreshCw,
  approval: FiClock,
  intake: FiUploadCloud,
  document: FiFileText,
  notification: FiAlertTriangle,
  trigger_webhook: FiGlobe,
  trigger_cron: FiClock,
  trigger_email: FiMail,
  trigger_telegram: FiSend,
  llm_agent: FiCpu,
  agent_react: FiTerminal,
  logic_condition: FiGitBranch,
  http_request: FiShare2,
  db_query: FiDatabase,
  gmail: FiMail,
  telegram: FiSend,
};

const TERMINAL = ["COMPLETED", "REJECTED", "CANCELLED", "FAILED"];

function uploadButtonLabel(uploading: boolean): string {
  if (uploading) return "Reading file…";
  return "Upload & read file";
}

function intakeHint(chosen: boolean, uploading: boolean): string {
  if (uploading) return "Reading the file…";
  if (!chosen) return "Choose one document to continue.";
  return "Ready. The run continues once the upload is read.";
}

function formatFileSize(bytes: number): string {
  return bytes >= 1024 * 1024
    ? `${(bytes / (1024 * 1024)).toFixed(1)} MB`
    : `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

/**
 * The ingress layer names a Telegram sender "tg:<id>", so an AI answer can
 * carry that form. The whitelist and the Bot API use the bare id, so drop
 * the prefix before showing, matching or sending a Telegram destination.
 */
function cleanRecipient(channel: string, value: string): string {
  const text = (value ?? "").trim();
  if (channel === "TELEGRAM" && text.toLowerCase().startsWith("tg:")) {
    return text.slice(3).trim().replace(/^@/, "");
  }
  return text;
}

/**
 * Gate 2 destinations the reviewer can pick. Exact whitelist entries come
 * first in list order, and the AI's suggestion is put before them so the top
 * option is always the recommendation. A domain rule is not an address, so it
 * never becomes an option of its own.
 */
function recipientOptions(
  delivery: DeliveryPreview,
  entries: WhitelistEntry[],
): string[] {
  const allowed = entries
    .filter((entry) => entry.channel === delivery.channel && entry.matchType === "EXACT")
    .map((entry) => entry.identifier);
  const resolved = (delivery.recipients ?? []).length
    ? (delivery.recipients ?? [])
        .map((item) => cleanRecipient(delivery.channel, item.recipient))
        .filter(Boolean)
    : [
        cleanRecipient(
          delivery.channel,
          delivery.suggestedRecipient ?? delivery.recipient ?? "",
        ),
      ].filter(Boolean);
  const ordered = [
    ...resolved,
    ...allowed.filter(
      (value) => !resolved.some((item) => item.toLowerCase() === value.toLowerCase()),
    ),
  ];
  return Array.from(new Set(ordered));
}

/** True when a value matches an EXACT rule, or a Gmail domain rule. */
function isWhitelistedRecipient(
  delivery: DeliveryPreview,
  entries: WhitelistEntry[],
  value: string,
): boolean {
  const candidate = cleanRecipient(delivery.channel, value).toLowerCase();
  if (!candidate) return false;
  return entries.some((entry) => {
    if (entry.channel !== delivery.channel) return false;
    const identifier = entry.identifier.trim().toLowerCase();
    if (entry.matchType === "EXACT") return identifier === candidate;
    return delivery.channel === "GMAIL" && candidate.endsWith(identifier);
  });
}

/** "0.87" -> "0.87"; an unreadable value is not shown as a number. */
function scoreText(value: string | null | undefined): string | null {
  if (!value) return null;
  const number = Number(value);
  if (!Number.isFinite(number)) return null;
  return Math.min(1, Math.max(0, number)).toFixed(2);
}

/**
 * Gate 1: why the AI picked this template and how sure it was, so the approver
 * can judge the choice before any step runs.
 */
const AiDecisionCard: React.FC<{ decision: AiDecision; templateName: string }> = ({
  decision,
  templateName,
}) => {
  const byKeywords = decision.method === "TOKENS";
  // Shown only when keyword matching decided because the model call failed.
  const fallbackNotice = byKeywords ? fallbackText(decision.fallbackReason) : null;
  const basis =
    decision.confidenceBasis ?? (byKeywords ? "LEXICAL_SIMILARITY" : "MODEL_ESTIMATE");
  const evidenceBased = basis === "MATCHING_EVIDENCE";
  const modelScore = scoreText(
    decision.modelConfidence ?? (byKeywords || evidenceBased ? null : decision.confidence),
  );
  const similarity = scoreText(
    decision.lexicalSimilarity ?? (byKeywords ? decision.confidence : null),
  );
  // Only an evidence-based score uses `confidence` directly; the model estimate
  // stays beside it in `modelConfidence`.
  const evidenceScore = scoreText(evidenceBased ? decision.confidence : null);
  const scoreMargin = scoreText(decision.scoreMargin);
  if (decision.drafted) {
    return (
      <div
        data-testid="ai-decision"
        className="mt-3 rounded-lg border border-accent-primary/30 bg-surface p-4"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[10px] uppercase tracking-wider text-faint flex items-center gap-1.5">
            <FiCpu className="w-3.5 h-3.5" />
            New template drafted by the AI
          </span>
          {/* No percentage here: on a no-match the model's confidence is how
              sure it is that nothing fits, not how close the best template was. */}
          <span className="rounded-full border border-subtle px-2 py-0.5 text-[11px] text-muted">
            Draft · needs approval
          </span>
        </div>
        <p className="mt-2 text-sm font-medium text-primary">
          {decision.draftName || templateName}
        </p>
        {decision.intentLabel && (
          <p className="mt-0.5 text-[11px] text-muted">Request type: {decision.intentLabel}</p>
        )}
        {decision.noMatchExplanation && (
          <p className="mt-2 text-xs text-secondary">
            <span className="font-semibold">Why no existing template: </span>
            {decision.noMatchExplanation}
          </p>
        )}
        {/* Unknown codes stay hidden: the code must never be shown as-is. */}
        {reasonText(decision.reasonCode) && (
          <p className="mt-1 text-xs text-secondary">
            <span className="font-semibold">Why no automatic match: </span>
            {reasonText(decision.reasonCode)}
          </p>
        )}
        {decision.explanation && (
          <p className="mt-1 text-xs text-secondary">
            <span className="font-semibold">Why this draft: </span>
            {decision.explanation}
          </p>
        )}
        {((decision.missingDetails?.length ?? 0) > 0 || decision.clarificationQuestion) && (
          <div
            data-testid="ai-missing-details"
            className="mt-2 rounded-md border border-warning/30 bg-warning/10 p-2 text-xs text-warning"
          >
            {(decision.missingDetails?.length ?? 0) > 0 && (
              <p>
                <span className="font-semibold">The AI thinks these details are missing: </span>
                {decision.missingDetails?.join(", ")}
              </p>
            )}
            {decision.clarificationQuestion && (
              <p className="mt-0.5">
                <span className="font-semibold">Question for the sender: </span>
                {decision.clarificationQuestion}
              </p>
            )}
            <p className="mt-1 text-[10px] opacity-80">
              Check whether you need these before approving.
            </p>
          </div>
        )}
        <p className="mt-2 text-[10px] text-faint">
          This draft runs once, for this request only. Approve it on the Workflows
          page before later requests can use it.
        </p>
      </div>
    );
  }
  return (
    <div
      data-testid="ai-decision"
      className="mt-3 rounded-lg border border-accent-primary/30 bg-surface p-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-[10px] uppercase tracking-wider text-faint flex items-center gap-1.5">
          <FiCpu className="w-3.5 h-3.5" />
          {byKeywords ? "Chosen by keyword match" : "Chosen by the AI"}
        </span>
        <span className="rounded-full border border-success/40 px-2 py-0.5 text-[11px] font-semibold text-success">
          Match accepted
        </span>
      </div>
      <p className="mt-2 text-sm font-medium text-primary">{templateName}</p>
      {decision.intentLabel && (
        <p className="mt-0.5 text-[11px] text-muted">Request type: {decision.intentLabel}</p>
      )}
      {/* No percentage: neither score is a calibrated probability. */}
      <div className="mt-2 space-y-0.5 text-[11px] text-secondary">
        {basis === "MODEL_ESTIMATE" && modelScore && (
          <p>
            <span className="font-semibold">AI self-rated confidence: </span>
            {modelScore} — an uncalibrated model estimate, not a probability.
          </p>
        )}
        {basis === "LEXICAL_SIMILARITY" && similarity && (
          <p>
            <span className="font-semibold">Keyword similarity: </span>
            {similarity} — word overlap with this workflow, not a probability.
          </p>
        )}
        {basis === "MODEL_ESTIMATE" && similarity && (
          <p>
            <span className="font-semibold">Word overlap with this workflow: </span>
            {similarity}.
          </p>
        )}
        {evidenceBased && evidenceScore && (
          <p>
            <span className="font-semibold">Matching evidence score: </span>
            {evidenceScore} — built from template fit, matched terms and the lead over
            other workflows, not a probability.
          </p>
        )}
        {evidenceBased && modelScore && (
          <p>
            <span className="font-semibold">AI self-rated confidence: </span>
            {modelScore} — an uncalibrated model estimate, not a probability.
          </p>
        )}
        {evidenceBased && similarity && (
          <p>
            <span className="font-semibold">Template fit: </span>
            {similarity} — word overlap with this workflow, not a probability.
          </p>
        )}
        {evidenceBased && scoreMargin && (
          <p>
            <span className="font-semibold">Lead over the next best workflow: </span>
            {scoreMargin}.
          </p>
        )}
        {typeof decision.matchedTerms === "number" && decision.matchedTerms > 0 && (
          <p>
            <span className="font-semibold">Evidence: </span>
            {decision.matchedTerms} request term{decision.matchedTerms === 1 ? "" : "s"} also
            occur in this workflow's steps and settings.
          </p>
        )}
      </div>
      {decision.explanation && (
        <p className="mt-2 text-xs text-secondary">
          <span className="font-semibold">Why: </span>
          {decision.explanation}
        </p>
      )}
      {fallbackNotice && (
        <p
          data-testid="ai-fallback-note"
          className="mt-2 rounded-md border border-warning/30 bg-warning/10 p-2 text-xs text-warning"
        >
          {fallbackNotice}
        </p>
      )}
    </div>
  );
};

export const RunDetail: React.FC<RunDetailProps> = ({
  instanceId,
  canRespond,
  canCancel,
  onBack,
  onNotice,
}) => {
  const [detail, setDetail] = useState<InstanceDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [docError, setDocError] = useState<string | null>(null);
  // Which document step is downloading now, so only its button shows progress.
  const [downloadingStep, setDownloadingStep] = useState<string | null>(null);
  const [comments, setComments] = useState("");
  const [busy, setBusy] = useState(false);
  // One document per intake operation. A new pick replaces the old one.
  const [intakeFile, setIntakeFile] = useState<File | null>(null);
  const [uploading, setUploading] = useState(false);
  // Gate 1 only: the canvas editor, editing this run's steps (not its template).
  const [editingSteps, setEditingSteps] = useState(false);
  // Gate 2 only: the whitelist the dropdown offers, and the reviewer's choice
  // per terminal step. No choice means the AI or configured destination.
  const [whitelist, setWhitelist] = useState<WhitelistEntry[]>([]);
  const [choices, setChoices] = useState<
    Record<string, { mode: "ai" | "manual"; value?: string }>
  >({});

  const refresh = useCallback(() => {
    setError(null);
    getInstance(instanceId)
      .then(setDetail)
      .catch((caught) => setError(errorMessage(caught)));
  }, [instanceId]);

  useEffect(() => {
    setDetail(null);
    refresh();
  }, [refresh]);

  const pollRefresh = useCallback(async () => {
    try {
      const next = await getInstance(instanceId);
      setDetail(next);
      setError(null);
    } catch {
      // Keep what is on screen; the next tick tries again.
    }
  }, [instanceId]);

  // A running run moves on its own. Poll while it can still change, and stop
  // once it is finished so a closed run costs nothing.
  useAutoRefresh(
    pollRefresh,
    5_000,
    detail === null || !TERMINAL.includes(detail.instance.status),
  );

  // The gates only exist once the detail has loaded, so the walkthrough waits
  // for it. A run without a gate simply has fewer targets and fewer steps.
  useSectionTour(TOUR_SECTIONS.runDetail, RUN_DETAIL_TOUR, {
    enabled: detail !== null,
  });

  const previewKey =
    detail?.pendingApproval && detail.pendingApproval.kind === "approval"
      ? (detail.pendingApproval.deliveries ?? [])
          .map((item) => item.stepId ?? item.channel)
          .join("|")
      : "";

  useEffect(() => {
    if (!previewKey) {
      setWhitelist([]);
      return;
    }
    let cancelled = false;
    listWhitelist()
      .then((result) => {
        if (!cancelled) {
          setWhitelist([...result.workspaceEntries, ...result.personalEntries]);
        }
      })
      .catch(() => {
        if (!cancelled) setWhitelist([]);
      });
    return () => {
      cancelled = true;
    };
  }, [previewKey]);

  /** Only steps where the reviewer explicitly picked a replacement target. */
  const chosenDeliveries = (): Record<string, string> => {
    const pending = detail?.pendingApproval;
    if (!pending || pending.kind !== "approval" || !pending.deliveries) return {};
    const result: Record<string, string> = {};
    pending.deliveries.forEach((delivery) => {
      if (!delivery.stepId) return;
      const saved = choices[delivery.stepId];
      const mode = saved?.mode ?? (delivery.mode === "ai" ? "ai" : "manual");
      if (mode !== "manual" || !saved?.value) return;
      const value = cleanRecipient(delivery.channel, saved.value);
      if (value) result[delivery.stepId] = value;
    });
    return result;
  };

  const respond = async (approved: boolean) => {
    if (!approved && !comments.trim()) {
      setError("A rejection needs a reason.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const deliveries = approved ? chosenDeliveries() : {};
      const updated = await respondInstance(instanceId, {
        approved,
        comments: comments.trim() || undefined,
        ...(Object.keys(deliveries).length > 0 ? { deliveries } : {}),
      });
      setDetail(updated);
      setComments("");
      // The bell and the runs list show the new status now, not on the next tick.
      notifyWorkspaceChanged();
      onNotice?.(
        approved
          ? `Run continued — now ${updated.instance.status.toLowerCase()}.`
          : "Run rejected at the gate; no later step executed.",
      );
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  const submitIntake = async () => {
    if (!intakeFile) {
      setDocError("Choose a file first.");
      return;
    }
    // A second click while the first upload runs must not send the file twice.
    if (uploading) return;
    setUploading(true);
    setDocError(null);
    try {
      const updated = await uploadIntake(instanceId, intakeFile);
      setDetail(updated);
      setIntakeFile(null);
      notifyWorkspaceChanged();
      onNotice?.(
        `File read — the run continued to ${updated.instance.status.toLowerCase()}.`,
      );
    } catch (caught) {
      // Keep the chosen file so the operator can retry at once.
      setDocError(errorMessage(caught));
    } finally {
      setUploading(false);
    }
  };

  const cancel = async () => {
    setBusy(true);
    setError(null);
    try {
      const updated = await cancelInstance(instanceId);
      setDetail(updated);
      notifyWorkspaceChanged();
      onNotice?.("Run cancelled; its history was kept.");
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  const openDocument = async (stepId: string) => {
    setDocError(null);
    try {
      await openInstanceDocument(instanceId, stepId);
    } catch (caught) {
      setDocError(errorMessage(caught));
    }
  };

  /** Save the run's generated file with the name the server gives it. */
  const saveDocument = async (stepId: string, fallbackName: string) => {
    setDocError(null);
    setDownloadingStep(stepId);
    try {
      await downloadInstanceDocument(instanceId, stepId, fallbackName);
    } catch (caught) {
      setDocError(errorMessage(caught));
    } finally {
      setDownloadingStep(null);
    }
  };

  if (!detail && !error) {
    return <p className="p-6 text-xs text-muted">Loading run…</p>;
  }

  if (!detail) {
    return (
      <div className="p-6 space-y-3">
        <button
          type="button"
          onClick={onBack}
          className="inline-flex items-center gap-1.5 text-xs text-muted hover:text-primary"
        >
          <FiArrowLeft className="w-3.5 h-3.5" />
          Back to runs
        </button>
        <div className="rounded-lg border border-danger/30 bg-danger/10 px-4 py-3 text-xs text-danger">
          {error}
        </div>
      </div>
    );
  }

  const { instance, stepRuns, pendingApproval, provenance } = detail;
  const runsByStep = new Map(stepRuns.map((run) => [run.stepId, run]));
  // Count only the steps the timeline lists. The step runs also hold the two
  // gates ("gate_1"/"gate_2"), which are not template steps, so counting all
  // step runs showed more steps than the template has.
  const stepsRun = instance.steps.filter((step) => runsByStep.has(step.id)).length;
  // The newest generated file. Its Download button sits at the top of the page,
  // so a reviewer can read the file before Gate 2 sends it on.
  const documentRun = [...stepRuns]
    .reverse()
    .find((run) => typeof run.result.file === "string" && run.result.file.length > 0);
  const documentStepName = documentRun
    ? (instance.steps.find((step) => step.id === documentRun.stepId)?.name ??
      documentRun.stepId)
    : "";
  const isTerminal = TERMINAL.includes(instance.status);
  // The friendly sender fields are shown beside `sender`, not as their own rows.
  const FRIENDLY_SENDER_KEYS = new Set(["sender_name", "sender_username"]);
  const inputEntries = Object.entries(instance.input).filter(
    ([key]) => !FRIENDLY_SENDER_KEYS.has(key),
  );
  const inputText = (key: string): string =>
    typeof instance.input[key] === "string" ? (instance.input[key] as string) : "";
  const senderFriendly = [inputText("sender_username"), inputText("sender_name")]
    .filter(Boolean)
    .join(" · ");
  const atGate1 =
    instance.status === "PAUSED" &&
    pendingApproval?.kind === "approval" &&
    pendingApproval.step.id === "gate_1";
  const revision = instance.workingCopyRevision ?? 0;

  if (editingSteps && atGate1) {
    // The same canvas editor as the Workflows page, editing this run only.
    return (
      <div className="fixed inset-0 z-40 bg-background">
        <WorkflowEditor
          workingCopy={{
            instanceId: instance.instanceId,
            name: instance.templateName,
            steps: instance.steps,
            revision,
          }}
          onBack={() => setEditingSteps(false)}
          onWorkingCopySaved={(updated) => {
            setDetail(updated);
            setEditingSteps(false);
            const saved = updated.instance.workingCopyRevision ?? 0;
            onNotice?.(
              saved > revision
                ? `Steps saved for this run (revision ${saved}). Review them, then approve Gate 1.`
                : "No step changed, so nothing was saved.",
            );
          }}
        />
      </div>
    );
  }

  return (
    <div className="p-4 sm:p-6 lg:p-8 space-y-5 max-w-6xl mx-auto w-full">
      <button
        type="button"
        onClick={onBack}
        className="inline-flex items-center gap-1.5 text-xs text-muted hover:text-primary"
      >
        <FiArrowLeft className="w-3.5 h-3.5" />
        Back to runs
      </button>

      <header className="rounded-xl border border-subtle bg-surface p-5 shadow-sm">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h1 className="text-lg font-bold text-primary tracking-tight">
              {instance.templateName}
            </h1>
            <p className="mt-1 break-all font-mono text-[10px] text-faint">{instance.instanceId}</p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <StatusBadge status={instance.status} />
            {documentRun && (
              <button
                type="button"
                onClick={() =>
                  void saveDocument(
                    documentRun.stepId,
                    typeof documentRun.result.fileName === "string"
                      ? documentRun.result.fileName
                      : documentStepName,
                  )
                }
                disabled={downloadingStep === documentRun.stepId}
                title={`Download the document made by "${documentStepName}"`}
                className="inline-flex min-h-9 items-center gap-1.5 rounded-lg border border-strong bg-surface-hover/60 px-3 py-1.5 text-xs font-medium text-secondary hover:bg-surface-hover disabled:opacity-60"
              >
                <FiDownload className="h-3.5 w-3.5" />
                {downloadingStep === documentRun.stepId
                  ? "Downloading…"
                  : "Download document"}
              </button>
            )}
          </div>
        </div>
        <dl className="mt-4 grid gap-4 text-xs sm:grid-cols-3">
          <div>
            <dt className="text-[10px] uppercase tracking-wider text-faint">Template version</dt>
            <dd className="mt-0.5 text-secondary">v{instance.templateVersion}</dd>
          </div>
          <div>
            <dt className="text-[10px] uppercase tracking-wider text-faint">Started by</dt>
            <dd className="mt-0.5 font-mono text-secondary">
              {instance.createdBy ?? "—"}
            </dd>
          </div>
          <div>
            <dt className="text-[10px] uppercase tracking-wider text-faint">Started</dt>
            <dd className="mt-0.5 text-secondary">{formatDateTime(instance.createdAt)}</dd>
          </div>
        </dl>
      </header>

      {error && (
        <div className="rounded-lg border border-danger/30 bg-danger/10 px-4 py-3 text-xs text-danger">
          {error}
        </div>
      )}
      {docError && (
        <div className="rounded-lg border border-danger/30 bg-danger/10 px-4 py-3 text-xs text-danger">
          {docError}
        </div>
      )}

      <section className="rounded-xl border border-subtle bg-surface p-5 shadow-sm">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <h2 className="text-sm font-semibold text-primary flex items-center gap-2">
            <FiShield className="w-4 h-4" /> Provenance &amp; seal
          </h2>
          <span
            className={`px-2 py-0.5 rounded-full text-[11px] font-medium border ${PROVENANCE_STYLE[provenance.status]}`}
          >
            {PROVENANCE_LABEL[provenance.status]}
          </span>
        </div>

        {provenance.status === "SEALED" ? (
          <dl className="mt-3 grid gap-3 text-xs sm:grid-cols-2">
            <div>
              <dt className="text-[10px] uppercase tracking-wider text-faint">
                Provenance record
              </dt>
              <dd className="mt-0.5 break-all font-mono text-secondary">
                {provenance.provenanceId ?? "—"}
              </dd>
            </div>
            <div>
              <dt className="text-[10px] uppercase tracking-wider text-faint">
                Seal attempts
              </dt>
              <dd className="mt-0.5 text-secondary">{provenance.attempts ?? 1}</dd>
            </div>
          </dl>
        ) : (
          <p className="mt-2 text-xs text-muted">
            {provenance.detail ??
              (provenance.status === "FAILED"
                ? "Sealing did not succeed; the run's own outcome is unchanged."
                : "No seal result is available for this run yet.")}
          </p>
        )}
      </section>

      {pendingApproval && instance.status === "PAUSED" && pendingApproval.kind === "intake" && (
        <section
          data-testid="intake-step"
          data-tour="run-intake"
          className="rounded-xl border border-demo/40 bg-demo/10 p-5"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-demo flex items-center gap-2">
              <FiUploadCloud className="w-4 h-4" />
              File intake — step {pendingApproval.stepNumber} of {pendingApproval.totalSteps}
            </h2>
            <span className="px-2 py-0.5 rounded-full text-[11px] font-medium border border-demo/40 text-demo">
              Run paused — upload required
            </span>
          </div>

          <div className="mt-3 rounded-lg border border-demo/30 bg-surface p-4">
            <p className="text-sm font-medium text-primary">{pendingApproval.step.name}</p>
            <p className="mt-1 text-xs text-muted">{pendingApproval.step.description}</p>
            {pendingApproval.instruction && (
              <p className="mt-1 text-[11px] text-demo">
                AI will read: {pendingApproval.instruction}
              </p>
            )}
            <p className="mt-1 text-[10px] text-faint uppercase tracking-wider">
              Accepts {pendingApproval.acceptedFileTypes.join(" / ")}
            </p>
            <p className="mt-1 text-[10px] text-faint">
              One file per intake, 15 MB maximum. PDFs use their text layer.
              JPG/PNG use OCR (English and Malay). Word, Excel, text and CSV are
              read directly.
            </p>
          </div>

          {canRespond ? (
            <>
              <div className="mt-3 flex flex-col sm:flex-row sm:items-center gap-2">
                <input
                  type="file"
                  aria-label="Execution document"
                  accept={pendingApproval.acceptedFileTypes
                    .map((type) => `.${type === "jpeg" ? "jpg" : type}`)
                    .join(",")}
                  onChange={(event) => {
                    // One pick replaces the previous choice.
                    setIntakeFile(event.target.files?.[0] ?? null);
                    setDocError(null);
                    // Allow the same file to be picked again after a removal.
                    event.target.value = "";
                  }}
                  disabled={uploading}
                  className="block w-full text-xs text-secondary file:mr-3 file:rounded-lg file:border file:border-strong file:bg-surface file:px-3 file:py-1.5 file:text-xs file:font-medium file:text-secondary hover:file:bg-surface-hover"
                />
                <button
                  type="button"
                  onClick={() => void submitIntake()}
                  disabled={intakeFile === null || uploading}
                  className="inline-flex items-center justify-center gap-1.5 px-3.5 py-2 rounded-lg bg-demo hover:opacity-90 text-white text-xs font-semibold disabled:opacity-50 shrink-0"
                >
                  <FiUploadCloud className="w-3.5 h-3.5" />
                  {uploadButtonLabel(uploading)}
                </button>
              </div>

              {intakeFile && (
                <div
                  className="mt-2 flex items-center justify-between gap-2 rounded border border-subtle bg-surface px-2 py-1 text-[11px] text-secondary"
                  data-testid="intake-file"
                >
                  <span className="min-w-0 truncate">
                    {intakeFile.name} ({formatFileSize(intakeFile.size)})
                  </span>
                  <button
                    type="button"
                    aria-label={`Remove ${intakeFile.name}`}
                    onClick={() => {
                      setIntakeFile(null);
                      setDocError(null);
                    }}
                    disabled={uploading}
                    className="shrink-0 rounded px-1 text-faint hover:text-danger disabled:opacity-50"
                  >
                    <FiX className="w-3 h-3" />
                  </button>
                </div>
              )}

              <p className="mt-2 text-[11px] text-demo/80">
                {intakeHint(intakeFile !== null, uploading)}
              </p>
            </>
          ) : (
            <p className="mt-3 text-xs text-demo">
              Only an operator or admin can upload this file — auditors are read-only.
            </p>
          )}
        </section>
      )}

      {pendingApproval && instance.status === "PAUSED" && pendingApproval.kind === "approval" && (
        <section
          data-tour={atGate1 ? "run-gate1" : "run-gate2"}
          className="rounded-xl border border-warning/40 bg-warning/10 p-5"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-warning flex items-center gap-2">
              <FiClock className="w-4 h-4" />
              Approval gate — step {pendingApproval.stepNumber} of{" "}
              {pendingApproval.totalSteps}
            </h2>
            <span className="px-2 py-0.5 rounded-full text-[11px] font-medium border border-warning/40 text-warning">
              Waiting for a decision
            </span>
          </div>

          <div className="mt-3 rounded-lg border border-warning/30 bg-surface p-4">
            <p className="text-sm font-medium text-primary">{pendingApproval.step.name}</p>
            <p className="mt-1 text-xs text-muted">{pendingApproval.step.description}</p>
            {pendingApproval.step.assignedRole && (
              <p className="mt-1 text-[10px] text-faint">
                Role: {pendingApproval.step.assignedRole}
              </p>
            )}
          </div>

          {pendingApproval.aiDecision && (
            <AiDecisionCard
              decision={pendingApproval.aiDecision}
              templateName={instance.templateName}
            />
          )}

          {atGate1 && (revision > 0 || canRespond) && (
            <div
              data-testid="working-copy"
              className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-warning/30 bg-surface p-3"
            >
              <p className="text-xs text-secondary">
                {revision > 0
                  ? `The steps of this run were edited at Gate 1 (revision ${revision}). The template is not changed.`
                  : "You can change this run's steps before approving. The template is not changed."}
              </p>
              {canRespond && (
                <button
                  type="button"
                  onClick={() => setEditingSteps(true)}
                  disabled={busy}
                  className="inline-flex min-h-9 items-center justify-center gap-1.5 rounded-lg border border-strong bg-surface-hover/60 px-3 py-1.5 text-xs font-medium text-secondary hover:bg-surface-hover disabled:opacity-60"
                >
                  <FiEdit2 className="h-3.5 w-3.5" />
                  Edit steps
                </button>
              )}
            </div>
          )}

          {pendingApproval.account && pendingApproval.account.state !== "OK" && (
            <p
              data-testid="gmail-account"
              className="mt-3 rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-[11px] font-medium text-danger"
            >
              {ACCOUNT_BLOCK_TEXT[pendingApproval.account.state]}
            </p>
          )}

          {pendingApproval.deliveries && pendingApproval.deliveries.length > 0 && (
            <div className="mt-3 space-y-2">
              {pendingApproval.deliveries.map((delivery, index) => {
                const key = delivery.stepId ?? `${delivery.channel}-${index}`;
                const options = recipientOptions(delivery, whitelist);
                const saved = choices[key];
                const mode = saved?.mode ?? (delivery.mode === "ai" ? "ai" : "manual");
                const value = cleanRecipient(
                  delivery.channel,
                  saved?.value ?? options[0] ?? delivery.recipient ?? "",
                );
                const selectedListed = isWhitelistedRecipient(delivery, whitelist, value);
                const suggestion = cleanRecipient(
                  delivery.channel,
                  delivery.suggestedRecipient ?? delivery.recipient ?? "",
                );
                const suggestionListed = isWhitelistedRecipient(
                  delivery,
                  whitelist,
                  suggestion,
                );
                const channelLabel =
                  delivery.channel === "GMAIL" ? "email address" : "Telegram chat id";
                // A whitelist label, when one matches this exact recipient, so
                // the reviewer can recognize the destination at a glance.
                const recipientValue = cleanRecipient(
                  delivery.channel,
                  delivery.recipient ?? "",
                );
                // The server checks the resolved destination with the same
                // whitelist the approval runs. Show that answer for whichever
                // destination is in play: the resolved one, or the reviewer's pick.
                const pickedValue = cleanRecipient(
                  delivery.channel,
                  saved?.value ?? "",
                );
                // True while the send still targets the destination the server
                // checked: on Auto, or with no pick, or the same pick.
                const keepsResolved =
                  mode !== "manual" ||
                  !pickedValue ||
                  pickedValue.toLowerCase() === recipientValue.toLowerCase();
                const blockedNow = delivery.allowed === false && keepsResolved;
                const recipientLabel = whitelist.find(
                  (entry) =>
                    entry.channel === delivery.channel &&
                    entry.matchType === "EXACT" &&
                    entry.identifier.trim().toLowerCase() ===
                      recipientValue.toLowerCase(),
                )?.label;
                const targets = (delivery.recipients ?? []).length
                  ? (delivery.recipients ?? []).map((item) => ({ ...item }))
                  : [
                      {
                        recipient: delivery.recipient ?? "",
                        label: recipientLabel,
                        rationale: delivery.rationale,
                        allowed: delivery.allowed,
                        reasonCode: delivery.reasonCode,
                      },
                    ];
                const targetCount = delivery.recipientCount ?? targets.length;
                const isMulti = targets.length > 1;
                const labelFor = (target: { recipient: string; label?: string | null }) =>
                  target.label ??
                  whitelist.find(
                    (entry) =>
                      entry.channel === delivery.channel &&
                      entry.matchType === "EXACT" &&
                      entry.identifier.trim().toLowerCase() ===
                        cleanRecipient(delivery.channel, target.recipient).toLowerCase(),
                  )?.label ??
                  null;
                return (
                  <div key={key} className="rounded-lg border border-warning/30 bg-surface p-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="text-[10px] uppercase tracking-wider text-faint">
                        Will be sent
                      </span>
                      <span className="rounded-full border border-subtle px-2 py-0.5 text-[10px] text-muted">
                        {delivery.channel} · {mode === "manual" ? "chosen by you" : "AI-chosen"}
                      </span>
                      {isMulti && (
                        <span
                          data-testid={`target-count-${key}`}
                          className="rounded-full border border-warning/40 bg-warning/10 px-2 py-0.5 text-[10px] font-semibold text-warning"
                        >
                          {targetCount} recipients
                        </span>
                      )}
                    </div>

                    {delivery.resolved ? (
                      <>
                        <p className="mt-1.5 text-[11px] text-muted">
                          {delivery.mode === "ai"
                            ? "AI suggested recipient"
                            : "Recipient set in the workflow"}
                          :{" "}
                          <span
                            data-testid={`suggested-${key}`}
                            className="font-medium text-primary break-all"
                          >
                            {cleanRecipient(delivery.channel, delivery.recipient ?? "")}
                          </span>
                          {recipientLabel && (
                            <span className="ml-2 text-[11px] text-muted">
                              {recipientLabel}
                            </span>
                          )}
                          {isMulti && (
                            <span className="ml-2 text-[11px] text-warning">
                              and {targets.length - 1} more
                            </span>
                          )}
                        </p>
                        {isMulti && (
                          <div
                            data-testid={`recipient-list-${key}`}
                            className="mt-2 rounded-lg border border-warning/30 bg-warning/[0.06] p-2.5"
                          >
                            <p className="text-[11px] font-semibold text-warning">
                              Multiple recipients ({targetCount}) — review every target before
                              approving.
                            </p>
                            {delivery.rationale && (
                              <p className="mt-1 text-[10px] text-muted">
                                Why these recipients: {delivery.rationale}
                              </p>
                            )}
                            <ol className="mt-2 space-y-1.5">
                              {targets.map((target, targetIndex) => {
                                const shown = cleanRecipient(
                                  delivery.channel,
                                  target.recipient,
                                );
                                const friendly = labelFor(target);
                                const blocked = target.allowed === false;
                                return (
                                  <li
                                    key={`${shown}-${targetIndex}`}
                                    data-testid={`recipient-${key}-${targetIndex}`}
                                    className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 text-[11px]"
                                  >
                                    <span className="text-faint">{targetIndex + 1}.</span>
                                    <span className="break-all font-medium text-primary">
                                      {shown}
                                    </span>
                                    <span className="text-[10px] uppercase tracking-wider text-faint">
                                      {delivery.channel === "GMAIL" ? "Email" : "Telegram"}
                                    </span>
                                    {friendly && (
                                      <span className="text-muted">{friendly}</span>
                                    )}
                                    {blocked && (
                                      <span className="font-medium text-danger">
                                        Not whitelisted
                                      </span>
                                    )}
                                    {target.rationale && (
                                      <span className="w-full text-[10px] text-muted">
                                        {target.rationale}
                                      </span>
                                    )}
                                  </li>
                                );
                              })}
                            </ol>
                          </div>
                        )}
                        {blockedNow && (
                          <p
                            data-testid={`blocked-${key}`}
                            className="mt-1.5 rounded-lg border border-danger/30 bg-danger/10 px-2.5 py-2 text-[11px] font-medium text-danger"
                          >
                            {isMulti
                              ? "One or more recipients are not on the workspace or personal whitelist. Gate 2 approval will be refused until every target is listed or you choose a whitelisted destination."
                              : "This destination is not on the workspace or personal whitelist. Gate 2 approval will be refused until a listed destination is chosen."}
                          </p>
                        )}
                        {delivery.subject && (
                          <p className="mt-0.5 text-[11px] text-muted">
                            Subject: {delivery.subject}
                          </p>
                        )}
                        {delivery.bodyPreview && (
                          <pre className="mt-1.5 max-h-28 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-subtle bg-surface-sunken/40 p-2 font-mono text-[10px] text-secondary">
                            {delivery.bodyPreview}
                          </pre>
                        )}
                        {delivery.attachments && delivery.attachments.length > 0 && (
                          <p className="mt-1.5 text-[11px] text-muted">
                            Uploaded attachments: {delivery.attachments.join(", ")}
                          </p>
                        )}
                        {delivery.workflowDeliverables && delivery.workflowDeliverables.length > 0 && (
                          <p className="mt-1.5 text-[11px] font-medium text-success">
                            Will be attached: {delivery.workflowDeliverables.join(", ")}
                          </p>
                        )}
                      </>
                    ) : (
                      <p className="mt-1.5 text-[11px] text-danger">
                        {delivery.error ?? "The destination could not be resolved."}
                      </p>
                    )}

                    {canRespond && delivery.resolved && (
                      <div className="mt-2.5 rounded-lg border border-subtle bg-surface-sunken/40 p-2.5">
                        <div
                          role="group"
                          aria-label={`Destination mode for ${delivery.channel}`}
                          className="flex flex-wrap gap-1.5"
                        >
                          <button
                            type="button"
                            aria-pressed={mode !== "manual"}
                            onClick={() =>
                              setChoices((prev) => ({ ...prev, [key]: { mode: "ai" } }))
                            }
                            className={`min-h-8 rounded-lg border px-2.5 py-1 text-[11px] font-medium ${
                              mode !== "manual"
                                ? "border-accent-primary/50 bg-accent-primary/10 text-accent-primary"
                                : "border-strong text-secondary hover:bg-surface-hover"
                            }`}
                          >
                            {delivery.mode === "ai" ? "AI / Auto" : "Workflow default"}
                          </button>
                          <button
                            type="button"
                            aria-pressed={mode === "manual"}
                            onClick={() =>
                              setChoices((prev) => ({
                                ...prev,
                                [key]: { mode: "manual", value },
                              }))
                            }
                            className={`min-h-8 rounded-lg border px-2.5 py-1 text-[11px] font-medium ${
                              mode === "manual"
                                ? "border-accent-primary/50 bg-accent-primary/10 text-accent-primary"
                                : "border-strong text-secondary hover:bg-surface-hover"
                            }`}
                          >
                            Choose recipient
                          </button>
                        </div>

                        <label className="mt-2 block text-[11px] text-muted">
                          {isMulti
                            ? `Replace all ${targetCount} recipients with one whitelisted ${channelLabel}`
                            : `Send to a whitelisted ${channelLabel}`}
                          <select
                            value={value}
                            disabled={mode !== "manual"}
                            onChange={(event) =>
                              setChoices((prev) => ({
                                ...prev,
                                [key]: { mode: "manual", value: event.target.value },
                              }))
                            }
                            className="mt-1 w-full rounded-lg border border-strong bg-background px-2 py-1.5 text-xs text-primary [color-scheme:dark] focus:outline-none focus:border-accent-primary disabled:opacity-60"
                          >
                            {options.length === 0 && (
                              <option value="" className="bg-surface text-primary">
                                No whitelisted destinations yet
                              </option>
                            )}
                            {options.map((option, optionIndex) => (
                              <option
                                key={option}
                                value={option}
                                className="bg-surface text-primary"
                              >
                                {optionIndex === 0 ? `Recommended — ${option}` : option}
                              </option>
                            ))}
                          </select>
                        </label>
                        {mode !== "manual" && (
                          <p className="mt-1.5 text-[11px] text-faint">
                            The AI or workflow choice is used. Switch to Choose recipient to
                            send somewhere else.
                          </p>
                        )}

                        {delivery.allowed === undefined && mode === "manual" && value && !selectedListed && (
                          <p className="mt-1.5 text-[11px] text-warning">
                            This destination is not on the workspace or personal whitelist.
                            Approving will be refused. Pick a whitelisted one.
                          </p>
                        )}
                        {delivery.allowed === undefined && delivery.mode === "ai" && !suggestionListed && (
                          <p className="mt-1.5 text-[11px] text-demo">
                            The AI chose a destination that is not on the whitelist. Pick a
                            whitelisted one before you approve.
                          </p>
                        )}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}

          {canRespond ? (
            <>
              <textarea
                value={comments}
                onChange={(event) => setComments(event.target.value)}
                rows={2}
                placeholder="Comments (required to reject)"
                className="mt-3 w-full bg-background border border-warning/40 rounded-lg px-3 py-2 text-xs text-primary focus:outline-none focus:border-warning"
              />
              <div className="mt-3 flex flex-col-reverse gap-2 sm:flex-row">
                <button
                  type="button"
                  onClick={() => void respond(true)}
                  disabled={busy}
                  className="inline-flex min-h-11 w-full sm:w-auto items-center justify-center gap-1.5 px-3.5 py-2 rounded-lg bg-success hover:bg-success-fill text-white text-xs font-semibold disabled:opacity-60"
                >
                  <FiCheckCircle className="w-3.5 h-3.5" />
                  Approve &amp; continue
                </button>
                <button
                  type="button"
                  onClick={() => void respond(false)}
                  disabled={busy}
                  className="inline-flex min-h-11 w-full sm:w-auto items-center justify-center gap-1.5 px-3.5 py-2 rounded-lg border border-danger/40 text-danger hover:bg-danger/10 text-xs font-semibold disabled:opacity-60"
                >
                  <FiXCircle className="w-3.5 h-3.5" />
                  Reject run
                </button>
              </div>
            </>
          ) : (
            <p className="mt-3 text-xs text-warning">
              Only an operator or admin can answer this gate — auditors are read-only.
            </p>
          )}
        </section>
      )}

      {inputEntries.length > 0 && (
        <section className="rounded-xl border border-subtle bg-surface p-5 shadow-sm">
          <h2 className="text-sm font-semibold text-primary">Case input</h2>
          <dl className="mt-3 grid gap-x-6 gap-y-2 text-xs sm:grid-cols-2">
            {inputEntries.map(([key, value]) => (
              <div key={key} className="flex gap-2">
                <dt className="w-36 shrink-0 text-muted">{key}</dt>
                <dd className="min-w-0 flex-1 break-words text-secondary">
                  {value}
                  {key === "sender" && senderFriendly && (
                    <span className="ml-2 text-[11px] text-muted" data-testid="sender-friendly">
                      {senderFriendly}
                    </span>
                  )}
                </dd>
              </div>
            ))}
          </dl>
        </section>
      )}

      <section
        data-tour="run-timeline"
        className="rounded-xl border border-subtle bg-surface p-5 shadow-sm"
      >
        <h2 className="text-sm font-semibold text-primary">
          Execution timeline ({stepsRun} of {instance.steps.length} steps run)
        </h2>
        <ol className="mt-3 space-y-3">
          {instance.steps.map((step, index) => {
            const run = runsByStep.get(step.id);
            const isCurrent = instance.status === "PAUSED" && instance.currentStep === step.id;
            const file = run?.result.file;
            const hasDocument = typeof file === "string" && file.length > 0;
            // What the reader extracted from an intake upload, so the operator can
            // see the evidence the run continued on.
            const readText = typeof run?.result.text === "string" ? run.result.text : "";
            const readFileName =
              typeof run?.result.fileName === "string" ? run.result.fileName : "the uploaded file";
            // How the file was read, and how much a person should trust it.
            // A confidence number is a hint, never proof the text is right.
            const readMethod =
              typeof run?.result.method === "string" ? run.result.method : "";
            const readLanguage =
              typeof run?.result.language === "string" ? run.result.language : "";
            const readRequested =
              typeof run?.result.languagesRequested === "string"
                ? run.result.languagesRequested
                : "";
            const readFallback = run?.result.languageFallback === true;
            const readConfidence =
              typeof run?.result.confidence === "number" ? run.result.confidence : null;
            const readLowConfidence = run?.result.lowConfidence === true;
            const readTruncated = run?.result.truncated === true;
            const readChars =
              typeof run?.result.chars === "number" ? run.result.chars : null;
            const readTotalChars =
              typeof run?.result.totalChars === "number" ? run.result.totalChars : null;
            // The step result stores only the start of a long reading. Say so,
            // so the operator never thinks the whole document is on screen.
            const readingCap =
              readChars !== null && readText.length < readChars
                ? `Showing first ${readText.length.toLocaleString()} of ${readChars.toLocaleString()} characters.`
                : null;
            const Icon = STEP_ICON[step.type] ?? FiFileText;

            return (
              <li
                key={step.id}
                className={`flex gap-3 rounded-lg border p-3 ${
                  isCurrent ? "border-warning/40 bg-warning/5" : "border-subtle"
                }`}
              >
                <span className="w-6 shrink-0 text-xs font-semibold text-faint">
                  {index + 1}
                </span>
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <Icon className="w-3.5 h-3.5 text-muted" />
                    <span className="text-xs font-medium text-primary">{step.name}</span>
                    <span className="px-1.5 py-0.5 rounded border border-subtle bg-surface-hover text-[10px] text-muted">
                      {step.type}
                    </span>
                    {run ? (
                      <span
                        className={`px-2 py-0.5 rounded-full border text-[10px] ${RUN_STATUS_STYLE[run.status]}`}
                      >
                        {RUN_STATUS_LABEL[run.status]}
                        {run.performedBy ? ` · ${run.performedBy}` : ""}
                      </span>
                    ) : isCurrent ? (
                      <span className="px-2 py-0.5 rounded-full border border-warning/40 bg-warning/10 text-[10px] text-warning">
                        Waiting at this step
                      </span>
                    ) : (
                      <span className="px-2 py-0.5 rounded-full border border-subtle text-[10px] text-faint">
                        Not run yet
                      </span>
                    )}
                    {hasDocument && (
                      <span className="inline-flex flex-wrap items-center gap-1.5">
                        <button
                          type="button"
                          onClick={() => void openDocument(step.id)}
                          className="px-2 py-0.5 rounded border border-accent-primary/40 text-[10px] text-accent-primary hover:bg-accent-primary/10"
                        >
                          Open document
                        </button>
                      </span>
                    )}
                  </div>
                  <p className="mt-1 text-xs text-muted">{step.description}</p>
                  {readText && (
                    <div className="mt-2 rounded-lg border border-subtle bg-surface-sunken/40 p-2.5">
                      <p className="text-[10px] uppercase tracking-wider text-faint">
                        Read from {readFileName}
                      </p>
                      <pre className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap break-words font-mono text-[10px] leading-relaxed text-secondary">
                        {readText}
                      </pre>
                      {readingCap && (
                        <p
                          className="mt-1 text-[10px] text-warning"
                          data-testid="reading-capped"
                        >
                          {readingCap}
                        </p>
                      )}
                      <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[10px] text-faint">
                        <span className="uppercase tracking-wider">
                          {readMethod === "ocr" ? "OCR" : readMethod || "Text"}
                        </span>
                        {readLanguage && <span>Language: {readLanguage}</span>}
                        {readFallback && readRequested && (
                          <span className="text-warning">
                            Requested {readRequested}; read with {readLanguage}
                          </span>
                        )}
                        {readConfidence !== null ? (
                          <span className={readLowConfidence ? "text-warning" : ""}>
                            Confidence: {readConfidence.toFixed(1)}%
                            {readLowConfidence ? " (low — check the text)" : ""}
                          </span>
                        ) : (
                          readMethod === "ocr" && (
                            <span className="text-warning">
                              Confidence: not reported — check the text
                            </span>
                          )
                        )}
                        {readTruncated && readChars !== null && readTotalChars !== null ? (
                          <span className="text-warning">
                            Truncated: first {readChars.toLocaleString()} of{" "}
                            {readTotalChars.toLocaleString()} characters
                          </span>
                        ) : (
                          readTotalChars !== null && (
                            <span>{readTotalChars.toLocaleString()} characters</span>
                          )
                        )}
                      </div>
                      {readMethod === "ocr" && (
                        <p className="mt-1 text-[10px] text-faint">
                          OCR text can contain errors. Read it before you approve the run.
                        </p>
                      )}
                    </div>
                  )}
                  {(() => {
                    const rawResult = (run?.result ?? {}) as Record<string, any>;
                    const outcome =
                      rawResult.delivery && typeof rawResult.delivery === "object"
                        ? (rawResult.delivery as Record<string, any>)
                        : rawResult;
                    const targets = Array.isArray(outcome.targets)
                      ? (outcome.targets as Array<Record<string, any>>)
                      : [];
                    if (targets.length === 0) return null;
                    const count = Number(outcome.recipientCount ?? targets.length);
                    const delivered = Number(outcome.deliveredCount ?? 0);
                    const simulated = outcome.mode === "simulated";
                    return (
                      <div
                        data-testid={`delivery-outcome-${step.id}`}
                        className="mt-2 rounded-lg border border-subtle bg-surface-sunken/40 p-2.5"
                      >
                        <p className="text-[10px] uppercase tracking-wider text-faint">
                          {simulated
                            ? `Simulated send to ${count} recipient${count === 1 ? "" : "s"} — nothing sent`
                            : `${delivered} of ${count} recipient${count === 1 ? "" : "s"} delivered`}
                        </p>
                        <ul className="mt-1 space-y-0.5">
                          {targets.map((target, targetIndex) => {
                            const status = String(target.status ?? "UNKNOWN");
                            const hash = String(target.recipientHash ?? "");
                            return (
                              <li
                                key={targetIndex}
                                data-testid={`delivery-target-${step.id}-${targetIndex}`}
                                className="flex flex-wrap items-baseline gap-x-2 text-[10px]"
                              >
                                <span className="text-secondary">
                                  Recipient {Number(target.index ?? targetIndex + 1)}
                                </span>
                                <span
                                  className={
                                    status === "DELIVERED"
                                      ? "font-medium text-success"
                                      : status === "SIMULATED"
                                        ? "text-demo"
                                        : "font-medium text-danger"
                                  }
                                >
                                  {status}
                                </span>
                                {target.errorCode && (
                                  <span className="text-danger">{String(target.errorCode)}</span>
                                )}
                                {hash && (
                                  <span className="font-mono text-faint" title={hash}>
                                    {hash.slice(0, 10)}…
                                  </span>
                                )}
                              </li>
                            );
                          })}
                        </ul>
                      </div>
                    );
                  })()}
                </div>
              </li>
            );
          })}
        </ol>
      </section>

      {!isTerminal && canCancel && (
        <button
          type="button"
          onClick={() => void cancel()}
          disabled={busy}
          data-tour="run-cancel"
          className="min-h-11 w-full sm:w-auto px-4 py-2 rounded-lg border border-strong bg-surface text-xs text-secondary hover:bg-surface-hover disabled:opacity-60"
        >
          Cancel run
        </button>
      )}
    </div>
  );
};

export default RunDetail;
