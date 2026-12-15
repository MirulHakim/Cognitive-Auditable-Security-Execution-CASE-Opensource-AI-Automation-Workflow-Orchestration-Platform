import React, { useState } from "react";
import { FiChevronDown, FiChevronRight, FiShield } from "react-icons/fi";
import { errorMessage, getAuditExecution, verifyLineage } from "../../../api/client";
import type {
  AuditEvent,
  AuditExecution,
  AuditExecutionDetail,
  AuditIntegrity,
  AuditLineageResult,
  AuditOutcome,
} from "../../../api/types";
import { formatDateTime, shortHash } from "../../../lib/format";

/**
 * "Group by request": one row per job (one execution_id) and one row per
 * single event (an event with no execution_id, e.g. AUDIT_INTEGRITY_VERIFIED).
 *
 * Everything shown comes from the audit trail itself — events and sealed
 * provenance records — never from the workflow module's own state, so this
 * screen stays correct whatever the workflow does next.
 */

interface AuditGroupedListProps {
  events: AuditEvent[];
  executions: AuditExecution[];
  searchQuery: string;
  outcome: "" | AuditOutcome;
  canVerify: boolean;
  resolveActor: (id: string) => string;
  onSelectRecord: (event: AuditEvent, previous: AuditEvent | null, next: AuditEvent | null) => void;
}

type Row =
  | { kind: "single"; key: string; at: string; event: AuditEvent }
  | { kind: "job"; key: string; at: string; job: AuditExecution; channel: string | null };

const PILL = "inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[11px] font-medium border whitespace-nowrap";
const TONE = {
  success: "bg-success/10 text-success border-success/20",
  danger: "bg-danger/10 text-danger border-danger/20",
  warning: "bg-warning/10 text-warning border-warning/20",
  muted: "bg-surface-hover text-muted border-strong",
};

const INTEGRITY: Record<AuditIntegrity, { label: string; tone: string }> = {
  NOT_SEALED: { label: "Not sealed", tone: TONE.warning },
  NOT_VERIFIED: { label: "Not checked", tone: TONE.muted },
  LINEAGE_VALID: { label: "Lineage valid", tone: TONE.success },
  LINEAGE_INVALID: { label: "Lineage invalid", tone: TONE.danger },
};

/** Outcome of a job, from its sealed final_status (null while it is still open). */
function jobOutcome(job: AuditExecution): { label: string; tone: string; filter: AuditOutcome } {
  if (!job.summary) return { label: "In progress", tone: TONE.warning, filter: "PENDING" };
  const status = job.summary.result;
  if (status === "DELIVERED") return { label: "Success", tone: TONE.success, filter: "SUCCESS" };
  if (status.startsWith("REJECTED")) return { label: "Rejected", tone: TONE.danger, filter: "FAILURE" };
  const label = status.charAt(0) + status.slice(1).toLowerCase();
  return { label, tone: TONE.danger, filter: "FAILURE" };
}

const UUID_PATTERN = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi;

/**
 * The audit trail stores ids, never names (privacy, and a sealed record must not
 * change when someone renames a thing). For reading only: a member id becomes
 * their display name, any other id is shortened. The full text stays available
 * as the stage's tooltip.
 */
function readable(text: string, resolveActor: (id: string) => string): string {
  return text.replace(UUID_PATTERN, (id) => {
    const name = resolveActor(id);
    return name !== id ? name : `${id.slice(0, 8)}…`;
  });
}

/** The channel of a job = the source of its earliest event loaded on this page. */
function channelOf(executionId: string, events: AuditEvent[]): string | null {
  let first: AuditEvent | null = null;
  for (const event of events) {
    if (event.executionId === executionId && (first === null || event.sequence < first.sequence)) {
      first = event;
    }
  }
  return first?.source ?? null;
}

export const AuditGroupedList: React.FC<AuditGroupedListProps> = ({
  events,
  executions,
  searchQuery,
  outcome,
  canVerify,
  resolveActor,
  onSelectRecord,
}) => {
  const [expanded, setExpanded] = useState<string | null>(null);
  const [details, setDetails] = useState<Record<string, AuditExecutionDetail>>({});
  const [loadingId, setLoadingId] = useState<string | null>(null);
  const [verifyingId, setVerifyingId] = useState<string | null>(null);
  const [results, setResults] = useState<Record<string, AuditLineageResult>>({});
  const [errors, setErrors] = useState<Record<string, string>>({});

  const query = searchQuery.trim().toLowerCase();
  const rows: Row[] = [
    ...events
      .filter((event) => event.executionId === null)
      .map((event): Row => ({ kind: "single", key: event.id, at: event.recordedAt, event })),
    ...executions.map(
      (job): Row => ({
        kind: "job",
        key: job.executionId,
        at: job.lastEventAt,
        job,
        channel: channelOf(job.executionId, events),
      }),
    ),
  ]
    .filter((row) => {
      if (row.kind === "single") {
        const event = row.event;
        const matchesSearch =
          query.length === 0 ||
          event.action.toLowerCase().includes(query) ||
          resolveActor(event.actorId).toLowerCase().includes(query) ||
          event.targetId.toLowerCase().includes(query);
        return matchesSearch && (outcome === "" || event.outcome === outcome);
      }
      const job = row.job;
      const text = [
        job.executionId,
        job.lastAction,
        job.summary?.objective,
        job.summary?.decision,
        job.summary?.result,
        ...(job.summary?.approvals ?? []),
      ]
        .join(" ")
        .toLowerCase();
      return (query.length === 0 || text.includes(query)) && (outcome === "" || jobOutcome(job).filter === outcome);
    })
    .sort((a, b) => b.at.localeCompare(a.at));

  const jobCount = rows.filter((row) => row.kind === "job").length;
  const singleCount = rows.length - jobCount;

  const toggle = async (executionId: string) => {
    if (expanded === executionId) {
      setExpanded(null);
      return;
    }
    setExpanded(executionId);
    if (details[executionId]) return;
    setLoadingId(executionId);
    try {
      const detail = await getAuditExecution(executionId);
      setDetails((current) => ({ ...current, [executionId]: detail }));
    } catch (caught) {
      setErrors((current) => ({ ...current, [executionId]: errorMessage(caught) }));
    } finally {
      setLoadingId(null);
    }
  };

  const verify = async (executionId: string) => {
    setVerifyingId(executionId);
    setErrors((current) => ({ ...current, [executionId]: "" }));
    try {
      const result = await verifyLineage(executionId);
      setResults((current) => ({ ...current, [executionId]: result }));
    } catch (caught) {
      setErrors((current) => ({ ...current, [executionId]: errorMessage(caught) }));
    } finally {
      setVerifyingId(null);
    }
  };

  const integrityOf = (job: AuditExecution): AuditIntegrity => {
    const result = results[job.executionId];
    if (result) return result.valid ? "LINEAGE_VALID" : "LINEAGE_INVALID";
    return job.integrity;
  };

  return (
    <div className="space-y-3">
      <div className="text-[11px] text-faint px-1">
        {jobCount} job{jobCount === 1 ? "" : "s"} and {singleCount} single event
        {singleCount === 1 ? "" : "s"}
      </div>

      <div className="bg-surface border border-subtle rounded-xl overflow-hidden shadow-sm">
        <div className="overflow-x-auto overscroll-x-contain">
          <div className="min-w-[860px]">
            <div className="grid grid-cols-[minmax(0,1fr)_90px_150px_110px_130px] gap-3 px-4 py-3 border-b border-subtle text-[11px] text-muted bg-surface-sunken/30 uppercase tracking-wider font-medium">
              <span>Activity (Objective → Decision → Approval → Result)</span>
              <span>Records</span>
              <span>Last update</span>
              <span>Outcome</span>
              <span>Integrity</span>
            </div>

            {rows.length === 0 && (
              <p className="py-10 text-center text-xs text-faint">No audit records match.</p>
            )}

            {rows.map((row) => {
              if (row.kind === "single") {
                const event = row.event;
                const outcomeTone =
                  event.outcome === "SUCCESS" ? TONE.success : event.outcome === "FAILURE" ? TONE.danger : TONE.warning;
                return (
                  <button
                    key={row.key}
                    type="button"
                    onClick={() => onSelectRecord(event, null, null)}
                    className="w-full text-left grid grid-cols-[minmax(0,1fr)_90px_150px_110px_130px] gap-3 px-4 py-3 border-b border-subtle/60 hover:bg-surface-hover/40 text-xs"
                  >
                    <span className="min-w-0 pl-9">
                      <span
                        className={`block font-mono text-[12px] font-medium ${
                          event.outcome === "FAILURE" ? "text-danger" : "text-secondary"
                        }`}
                      >
                        {event.action}
                      </span>
                      <span className="block text-[11px] text-faint mt-0.5 truncate">
                        {resolveActor(event.actorId)} · {event.targetType || "workspace"} · single event
                      </span>
                    </span>
                    <span className="text-muted">1 record</span>
                    <span className="text-muted whitespace-nowrap">{formatDateTime(event.recordedAt)}</span>
                    <span>
                      <span className={`${PILL} ${outcomeTone}`}>
                        <span className="w-1.5 h-1.5 rounded-full bg-current" />
                        {event.outcome === "SUCCESS" ? "Success" : event.outcome === "FAILURE" ? "Failure" : "Pending"}
                      </span>
                    </span>
                    <span className="text-[11px] text-faint">— (chain check)</span>
                  </button>
                );
              }

              const job = row.job;
              const isOpen = expanded === job.executionId;
              const result = jobOutcome(job);
              const integrity = INTEGRITY[integrityOf(job)];
              const detail = details[job.executionId];
              const lineage = results[job.executionId];
              const error = errors[job.executionId];
              const stages = job.summary
                ? [
                    { title: "Objective", full: job.summary.objective },
                    { title: "Decision", full: job.summary.decision },
                    { title: "Approval", full: job.summary.approvals.join(" · ") || "None" },
                    { title: "Result", full: job.summary.result },
                  ].map((stage) => ({ ...stage, text: readable(stage.full, resolveActor) }))
                : [];

              return (
                <div key={row.key} className="border-b border-subtle/60">
                  {/* The whole row opens and closes the job, like a single event's row opens it.
                      The chevron button keeps it reachable by keyboard. */}
                  <div
                    onClick={() => void toggle(job.executionId)}
                    className="grid grid-cols-[minmax(0,1fr)_90px_150px_110px_130px] gap-3 px-4 py-3 text-xs cursor-pointer hover:bg-surface-hover/40 transition-colors"
                  >
                    <div className="flex gap-3 min-w-0">
                      <button
                        type="button"
                        onClick={(clicked) => {
                          clicked.stopPropagation(); // the row would toggle it straight back
                          void toggle(job.executionId);
                        }}
                        aria-expanded={isOpen}
                        aria-label={`${isOpen ? "Collapse" : "Expand"} job ${job.executionId}`}
                        className="shrink-0 w-6 h-6 mt-0.5 inline-flex items-center justify-center rounded-md border border-strong bg-surface hover:bg-surface-hover text-muted"
                      >
                        {isOpen ? <FiChevronDown className="w-3.5 h-3.5" /> : <FiChevronRight className="w-3.5 h-3.5" />}
                      </button>
                      <div className="min-w-0 space-y-2">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="font-mono text-[12px] font-semibold text-primary">
                            JOB {job.executionId.slice(0, 8)}
                          </span>
                          {row.channel && (
                            <span className="px-1.5 py-0.5 rounded border border-strong bg-surface-hover text-[10px] font-medium tracking-wide text-muted">
                              {row.channel}
                            </span>
                          )}
                        </div>
                        {stages.length > 0 ? (
                          <div className="flex flex-nowrap items-center gap-1.5 overflow-x-auto overscroll-x-contain pb-1">
                            {stages.map((stage, index) => (
                              <div key={stage.title} className="flex shrink-0 items-center gap-1.5">
                                <div title={stage.full} className="px-2.5 py-1.5 rounded-lg bg-surface-sunken">
                                  <div className="text-[10px] font-semibold uppercase tracking-wider text-muted">
                                    {stage.title}
                                  </div>
                                  <div className="text-[12px] text-primary leading-snug mt-0.5 whitespace-nowrap">
                                    {stage.text}
                                  </div>
                                </div>
                                {index < stages.length - 1 && (
                                  <span className="text-faint" aria-hidden="true">
                                    →
                                  </span>
                                )}
                              </div>
                            ))}
                          </div>
                        ) : (
                          <p className="text-muted">
                            Not sealed yet · last action <span className="font-mono">{job.lastAction}</span>
                          </p>
                        )}
                      </div>
                    </div>
                    <span className="text-muted">
                      {job.eventCount} record{job.eventCount === 1 ? "" : "s"}
                    </span>
                    <span className="text-muted whitespace-nowrap">{formatDateTime(job.lastEventAt)}</span>
                    <span>
                      <span className={`${PILL} ${result.tone}`}>
                        <span className="w-1.5 h-1.5 rounded-full bg-current" />
                        {result.label}
                      </span>
                    </span>
                    <span>
                      <span className={`${PILL} ${integrity.tone}`}>{integrity.label}</span>
                    </span>
                  </div>

                  {isOpen && (
                    <div className="mr-4 mb-4 ml-[52px] p-4 rounded-xl border border-subtle bg-background space-y-3 text-xs">
                      {loadingId === job.executionId && <p className="text-faint">Loading this job…</p>}

                      {detail && (
                        <div className="flex flex-col lg:flex-row lg:items-start justify-between gap-3">
                          {detail.seal ? (
                            <dl className="grid grid-cols-1 sm:grid-cols-3 gap-3 flex-1">
                              <div>
                                <dt className="text-faint">Sealed at</dt>
                                <dd className="text-primary mt-0.5">{formatDateTime(detail.seal.sealedAt)}</dd>
                              </div>
                              <div>
                                <dt className="text-faint">lineage_hash</dt>
                                <dd className="font-mono text-primary mt-0.5">{shortHash(detail.seal.lineageHash)}</dd>
                              </div>
                              <div>
                                <dt className="text-faint">record_hash</dt>
                                <dd className="font-mono text-primary mt-0.5">{shortHash(detail.seal.recordHash)}</dd>
                              </div>
                            </dl>
                          ) : (
                            <p className="text-muted flex-1">
                              Not sealed yet. The provenance record is written when the job closes.
                            </p>
                          )}
                          {canVerify && detail.seal && (
                            <button
                              type="button"
                              onClick={() => void verify(job.executionId)}
                              disabled={verifyingId === job.executionId}
                              className="inline-flex min-h-11 items-center justify-center gap-2 px-4 py-2 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast font-semibold disabled:opacity-60 shrink-0"
                            >
                              <FiShield className="w-4 h-4" />
                              {verifyingId === job.executionId ? "Verifying…" : "Verify lineage"}
                            </button>
                          )}
                        </div>
                      )}

                      {error && (
                        <p className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-danger">{error}</p>
                      )}

                      {lineage && lineage.valid && (
                        <p className="rounded-lg border border-success/30 bg-success/10 px-3 py-2 text-success">
                          <strong>Lineage valid</strong> · {lineage.eventsChecked} events checked · checked{" "}
                          {formatDateTime(lineage.verifiedAt)}. Logged as LINEAGE_VERIFIED.
                        </p>
                      )}
                      {lineage && !lineage.valid && (
                        <div className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 space-y-1">
                          <p className="text-danger font-semibold">
                            Lineage invalid · {lineage.problems.length} problem
                            {lineage.problems.length === 1 ? "" : "s"}
                          </p>
                          <ul className="space-y-1">
                            {lineage.problems.map((problem, index) => (
                              <li key={`${problem.reason}-${index}`} className="text-primary">
                                <span className="font-mono text-danger">{problem.reason}</span>
                                {problem.seq !== null && <span className="text-muted"> · seq {problem.seq}</span>}
                                {problem.detail && <span className="text-muted"> · {problem.detail}</span>}
                              </li>
                            ))}
                          </ul>
                          <p className="text-[11px] text-danger">Logged as LINEAGE_VERIFICATION_FAILED.</p>
                        </div>
                      )}

                      {detail && (
                        <ul className="rounded-lg border border-subtle bg-surface divide-y divide-subtle/60">
                          {detail.events.map((event, index) => (
                            <li key={event.id}>
                              <button
                                type="button"
                                onClick={() =>
                                  onSelectRecord(event, detail.events[index - 1] ?? null, detail.events[index + 1] ?? null)
                                }
                                className="w-full text-left grid grid-cols-[56px_minmax(0,1fr)_140px_160px_180px] gap-3 px-3 py-2 hover:bg-surface-hover/40"
                              >
                                <span className="font-mono text-faint">#{event.sequence}</span>
                                <span className="font-mono text-accent-primary truncate">{event.action}</span>
                                <span className="text-secondary truncate">{resolveActor(event.actorId)}</span>
                                <span className="text-muted whitespace-nowrap">{formatDateTime(event.recordedAt)}</span>
                                <span className="font-mono text-faint whitespace-nowrap">{shortHash(event.hash)}</span>
                              </button>
                            </li>
                          ))}
                        </ul>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      </div>
    </div>
  );
};

export default AuditGroupedList;
