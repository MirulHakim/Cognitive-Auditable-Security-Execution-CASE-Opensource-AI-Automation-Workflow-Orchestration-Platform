import React, { useCallback, useEffect, useState } from "react";
import {
  FiLock,
  FiSearch,
  FiChevronRight,
  FiCheckCircle,
  FiAlertTriangle,
  FiRefreshCw,
} from "react-icons/fi";
import {
  errorMessage,
  exportAudit,
  listAuditEvents,
  listAuditExecutions,
  listMembers,
  verifyAudit,
} from "../../../api/client";
import { AuditGroupedList } from "./AuditGroupedList";
import { useSession } from "../../../context/SessionContext";
import { useSectionTour } from "../../../components/tour/useTour";
import { AUDIT_TOUR, TOUR_SECTIONS } from "../../../components/tour/tourSteps";
import type {
  AuditEvent,
  AuditExecution,
  AuditOutcome,
  AuditVerification,
  Member,
} from "../../../api/types";
import { formatDateTime, humanizeAction, shortHash } from "../../../lib/format";
import { Select } from "../../../components/Select";

interface AuditTrailListProps {
  onSelectRecord: (
    event: AuditEvent,
    previous: AuditEvent | null,
    next: AuditEvent | null,
    isLatest: boolean,
  ) => void;
}

const OUTCOME_STYLE: Record<AuditOutcome, string> = {
  SUCCESS: "bg-success/10 text-success border-success/20",
  FAILURE: "bg-danger/10 text-danger border-danger/20",
  PENDING: "bg-warning/10 text-warning border-warning/20",
};

const OUTCOME_LABEL: Record<AuditOutcome, string> = {
  SUCCESS: "Success",
  FAILURE: "Failure",
  PENDING: "Pending",
};

/**
 * Audit trail — the real, append-only, hash-chained event log served by
 * GET /api/audit. Grouping is dropped: every stored event is one record, and
 * the chain (prev_hash → hash) is what links them.
 */
export const AuditTrailList: React.FC<AuditTrailListProps> = ({ onSelectRecord }) => {
  useSectionTour(TOUR_SECTIONS.audit, AUDIT_TOUR);
  const [events, setEvents] = useState<AuditEvent[]>([]);
  const [total, setTotal] = useState(0);
  const [members, setMembers] = useState<Member[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const [outcome, setOutcome] = useState<"" | AuditOutcome>("");
  const [verification, setVerification] = useState<AuditVerification | null>(null);
  const [verifying, setVerifying] = useState(false);
  const [exporting, setExporting] = useState<"JSON" | "PDF" | null>(null);
  const [executions, setExecutions] = useState<AuditExecution[]>([]);
  const [view, setView] = useState<"grouped" | "records">("grouped");
  // Display only: the backend enforces each permission on its own.
  const { can } = useSession();
  const canExport = can("audit:export");
  const canVerify = can("audit:verify");

  const fetchAudit = useCallback(() => {
    Promise.all([
      // 500 is the audit API's page limit; the grouped view needs the single
      // events (no execution_id) from this page.
      listAuditEvents({ limit: 500 }),
      listAuditExecutions({ limit: 100 }),
      listMembers().catch(() => []),
    ])
      .then(([page, jobs, memberList]) => {
        setEvents(page.events);
        setTotal(page.total);
        setExecutions(jobs.executions);
        setMembers(memberList);
        setError(null);
      })
      .catch((caught) => setError(errorMessage(caught)))
      .finally(() => setLoading(false));
  }, []);

  const load = useCallback(() => {
    setLoading(true);
    fetchAudit();
  }, [fetchAudit]);

  useEffect(() => {
    fetchAudit();
  }, [fetchAudit]);

  const verify = async () => {
    setVerifying(true);
    try {
      setVerification(await verifyAudit());
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setVerifying(false);
    }
  };

  // The file comes from the backend, which logs AUDIT_EXPORTED before sending it.
  const exportFile = async (format: "JSON" | "PDF") => {
    setExporting(format);
    try {
      const { blob, fileName } = await exportAudit(format);
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = fileName;
      anchor.click();
      URL.revokeObjectURL(url);
      setError(null);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setExporting(null);
    }
  };

  const resolveActor = (id: string): string =>
    members.find(
      (member) =>
        member.id === id || member.email.toLowerCase() === id.toLowerCase(),
    )?.displayName ?? id;

  // Neighbours come from the chain order (sequence), never from the rows on
  // screen: a filter or the grouped view would show the wrong ones.
  const selectRecord = (event: AuditEvent) => {
    const bySequence = (sequence: number) =>
      events.find((candidate) => candidate.sequence === sequence) ?? null;
    const newest = events.reduce((max, candidate) => Math.max(max, candidate.sequence), 0);
    onSelectRecord(
      event,
      bySequence(event.sequence - 1),
      bySequence(event.sequence + 1),
      event.sequence === newest,
    );
  };

  const filtered = events.filter((event) => {
    const query = searchQuery.trim().toLowerCase();
    const matchesSearch =
      query.length === 0 ||
      event.action.toLowerCase().includes(query) ||
      event.actorId.toLowerCase().includes(query) ||
      resolveActor(event.actorId).toLowerCase().includes(query) ||
      event.targetId.toLowerCase().includes(query);
    const matchesOutcome = outcome === "" || event.outcome === outcome;
    return matchesSearch && matchesOutcome;
  });

  return (
    <div className="p-4 sm:p-6 lg:p-8 max-w-7xl mx-auto w-full text-primary space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-start justify-between gap-4">
        <div className="max-w-2xl">
          <h1 className="text-xl font-bold text-primary tracking-wide">Audit Trail</h1>
          <p className="text-xs text-muted mt-1 leading-relaxed">
            Append-only. Every template, run and membership action is stored as its
            own record, and each record holds the SHA-256 hash of the one before it,
            so changing or deleting any record breaks the chain.
          </p>
        </div>
        {canExport && (
          <div className="flex flex-col sm:flex-row gap-2 w-full sm:w-auto shrink-0">
            {(["JSON", "PDF"] as const).map((format) => (
              <button
                key={format}
                type="button"
                onClick={() => void exportFile(format)}
                disabled={exporting !== null}
                className="inline-flex min-h-11 w-full items-center justify-center gap-2 px-3 py-2 rounded-lg border border-strong bg-surface hover:bg-surface-hover text-xs font-medium text-secondary transition-colors disabled:opacity-60 sm:w-auto"
              >
                <FiLock className="w-3.5 h-3.5" />
                <span>{exporting === format ? "Exporting…" : `Export report (${format})`}</span>
              </button>
            ))}
          </div>
        )}
      </div>

      {error && (
        <div className="rounded-lg border border-danger/30 bg-danger/10 px-4 py-3 text-xs text-danger">
          {error}
        </div>
      )}

      <div
        data-tour="audit-hashes"
        className={`rounded-xl p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3 border shadow-sm ${
          verification === null
            ? "bg-surface border-subtle"
            : verification.verified
              ? "bg-success/10 border-success/30"
              : "bg-danger/10 border-danger/30"
        }`}
      >
        <div className="flex min-w-0 items-start gap-3">
          {verification === null ? (
            <FiLock className="w-5 h-5 text-muted mt-0.5 shrink-0" />
          ) : verification.verified ? (
            <FiCheckCircle className="w-5 h-5 text-success mt-0.5 shrink-0" />
          ) : (
            <FiAlertTriangle className="w-5 h-5 text-danger mt-0.5 shrink-0" />
          )}
          <div className="min-w-0">
            <h3
              className={`text-sm font-semibold ${
                verification === null
                  ? "text-primary"
                  : verification.verified
                    ? "text-success"
                    : "text-danger"
              }`}
            >
              {verification === null
                ? "Chain integrity not checked yet"
                : verification.verified
                  ? `Hash chain intact: all ${verification.checked} events verified`
                  : `Chain broken at event #${verification.brokenAt}`}
            </h3>
            <p className="text-xs text-muted mt-0.5">
              {verification === null
                ? "Run verification to recompute every SHA-256 link from the database rows."
                : verification.verified
                  ? `Checked ${formatDateTime(verification.checkedAt)} · head ${shortHash(verification.headHash)}`
                  : `Checked ${formatDateTime(verification.checkedAt)} · the stored hash no longer matches the recomputed one.`}
            </p>
          </div>
        </div>
        <button
          type="button"
          onClick={() => void verify()}
          disabled={verifying}
          className="inline-flex min-h-11 w-full items-center justify-center gap-1.5 px-3 py-2 rounded-lg border border-strong bg-surface hover:bg-surface-hover text-xs font-medium text-secondary transition-colors disabled:opacity-60 sm:w-auto shrink-0"
        >
          <FiRefreshCw className={`w-3.5 h-3.5 ${verifying ? "animate-spin" : ""}`} />
          {verifying ? "Verifying…" : "Verify integrity"}
        </button>
      </div>

      <div
        data-tour="audit-filters"
        className="flex flex-col md:flex-row items-stretch md:items-center gap-3"
      >
        <div
          role="group"
          aria-label="Audit view"
          className="inline-flex shrink-0 rounded-lg border border-strong bg-surface overflow-hidden"
        >
          {(
            [
              ["grouped", "Group by request"],
              ["records", "Show every record"],
            ] as const
          ).map(([value, label]) => (
            <button
              key={value}
              type="button"
              aria-pressed={view === value}
              onClick={() => setView(value)}
              className={`min-h-11 px-3 text-xs font-medium whitespace-nowrap transition-colors ${
                view === value
                  ? "bg-accent-primary text-accent-contrast"
                  : "text-secondary hover:bg-surface-hover"
              }`}
            >
              {label}
            </button>
          ))}
        </div>
        <div className="relative flex-1 w-full min-w-0">
          <FiSearch className="absolute left-3 top-1/2 -translate-y-1/2 text-faint w-4 h-4" />
          <input
            type="text"
            value={searchQuery}
            onChange={(event) => setSearchQuery(event.target.value)}
            placeholder="Search action, actor or target"
            className="w-full bg-surface border border-subtle rounded-lg pl-9 pr-3 py-2 text-xs text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary/50"
          />
        </div>
        <Select
          value={outcome}
          onChange={(next) => setOutcome(next as "" | AuditOutcome)}
          ariaLabel="Filter by outcome"
          className="w-full md:w-44"
          options={[
            { value: "", label: "All outcomes" },
            { value: "SUCCESS", label: "Success" },
            { value: "FAILURE", label: "Failure" },
            { value: "PENDING", label: "Pending" },
          ]}
        />
        <button
          type="button"
          onClick={load}
          className="inline-flex min-h-11 w-full md:w-auto items-center justify-center gap-1.5 px-3 py-2 rounded-lg border border-strong bg-surface hover:bg-surface-hover text-xs text-secondary"
        >
          <FiRefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
          Refresh
        </button>
      </div>

      {view === "grouped" ? (
        <AuditGroupedList
          events={events}
          executions={executions}
          searchQuery={searchQuery}
          outcome={outcome}
          canVerify={canVerify}
          resolveActor={resolveActor}
          onSelectRecord={selectRecord}
        />
      ) : (
      <>
      <div className="text-[11px] text-faint px-1">
        Showing {filtered.length} of {total} recorded event{total === 1 ? "" : "s"}
      </div>

      <div className="bg-surface border border-subtle rounded-xl overflow-hidden shadow-sm">
        <p className="px-4 pt-2 text-[10px] text-faint md:hidden">
          Swipe sideways to see every column.
        </p>
        <div className="overflow-x-auto overscroll-x-contain">
        <table className="w-full min-w-[760px] text-left border-collapse">
          <thead>
            <tr className="border-b border-subtle text-[11px] text-muted bg-surface-sunken/30 uppercase tracking-wider">
              <th className="py-3 px-4 font-medium w-full">Event</th>
              <th className="py-3 px-4 font-medium whitespace-nowrap">Actor</th>
              <th className="py-3 px-4 font-medium whitespace-nowrap">Time</th>
              <th className="py-3 px-4 font-medium whitespace-nowrap">Outcome</th>
              <th className="py-3 px-4 font-medium whitespace-nowrap">Hash</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-subtle/60 text-xs">
            {filtered.length === 0 ? (
              <tr>
                <td colSpan={5} className="py-10 text-center text-faint">
                  {loading
                    ? "Loading audit records…"
                    : "No audit records yet — actions in this workspace will appear here."}
                </td>
              </tr>
            ) : (
              filtered.map((event) => {
                return (
                  <tr
                    key={event.id}
                    onClick={() => selectRecord(event)}
                    className="hover:bg-surface-hover/40 transition-colors cursor-pointer group"
                  >
                    <td className="py-3 px-4">
                      <div className="flex items-start gap-2">
                        <FiChevronRight className="w-4 h-4 text-faint/50 mt-0.5 shrink-0 group-hover:text-accent-primary" />
                        <div className="min-w-0">
                          <div className="flex items-center gap-2 flex-wrap">
                            <span className="font-mono text-[10px] text-faint">
                              EVT-{String(event.sequence).padStart(5, "0")}
                            </span>
                            <span className="font-medium text-secondary group-hover:text-primary">
                              {humanizeAction(event.action)}
                            </span>
                            <span className="px-1.5 py-0.5 rounded bg-surface-hover border border-subtle text-[10px] text-muted font-mono">
                              {event.action}
                            </span>
                          </div>
                          <p className="text-[11px] text-faint mt-0.5 truncate">
                            {event.targetType || "workspace"}
                            {event.targetId ? ` · ${event.targetId.slice(0, 14)}` : ""}
                          </p>
                        </div>
                      </div>
                    </td>
                    <td className="py-3 px-4 align-top">
                      <div className="text-secondary">{resolveActor(event.actorId)}</div>
                      <div className="text-[10px] text-faint">{event.actorRole}</div>
                    </td>
                    <td className="py-3 px-4 align-top text-muted whitespace-nowrap">
                      {formatDateTime(event.recordedAt)}
                    </td>
                    <td className="py-3 px-4 align-top whitespace-nowrap">
                      <span
                        className={`inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[11px] font-medium border ${OUTCOME_STYLE[event.outcome]}`}
                      >
                        <span className="w-1.5 h-1.5 rounded-full bg-current" />
                        {OUTCOME_LABEL[event.outcome]}
                      </span>
                    </td>
                    <td className="py-3 px-4 align-top font-mono text-[10px] text-faint whitespace-nowrap">
                      {shortHash(event.hash)}
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
        </div>
      </div>
      </>
      )}
    </div>
  );
};

export default AuditTrailList;
