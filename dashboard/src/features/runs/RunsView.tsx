import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { FiPlay, FiRefreshCw, FiArrowRight } from "react-icons/fi";
import {
  errorMessage,
  listInstances,
  listTemplates,
  startInstance,
} from "../../api/client";
import type { InstanceStatus, Template, WorkflowInstance } from "../../api/types";
import { formatDateTime, timeAgo } from "../../lib/format";
import { Select } from "../../components/Select";
import { useAutoRefresh } from "../../hooks/useAutoRefresh";
import { useSectionTour } from "../../components/tour/useTour";
import { RUNS_TOUR, TOUR_SECTIONS } from "../../components/tour/tourSteps";
import { notifyWorkspaceChanged, useWorkspaceChanged } from "../../lib/liveRefresh";
import IncomingRequests from "./IncomingRequests";
import { needsAttention, useIncomingRequests } from "./useIncomingRequests";
import RunDetail from "./RunDetail";

interface RunsViewProps {
  /** Run detail to show. Owned by App so the URL and the view stay in sync. */
  openInstanceId: string | null;
  onOpenInstance: (instanceId: string | null) => void;
  canStart: boolean;
  canRespond: boolean;
  canCancel: boolean;
}

const STATUS_STYLE: Record<InstanceStatus, string> = {
  RUNNING: "bg-info/10 text-info border-info/20",
  PAUSED: "bg-warning/10 text-warning border-warning/20",
  COMPLETED: "bg-success/10 text-success border-success/20",
  REJECTED: "bg-danger/10 text-danger border-danger/20",
  CANCELLED: "bg-surface-hover text-muted border-strong",
  FAILED: "bg-danger/10 text-danger border-danger/20",
};

export const StatusBadge: React.FC<{ status: InstanceStatus }> = ({ status }) => (
  <span
    className={`inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[11px] font-medium border ${STATUS_STYLE[status]}`}
  >
    <span className="w-1.5 h-1.5 rounded-full bg-current" />
    {status}
  </span>
);

export const RunsView: React.FC<RunsViewProps> = ({
  openInstanceId,
  onOpenInstance,
  canStart,
  canRespond,
  canCancel,
}) => {
  const [instances, setInstances] = useState<WorkflowInstance[]>([]);
  const [templates, setTemplates] = useState<Template[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [startOpen, setStartOpen] = useState(false);
  const [templateId, setTemplateId] = useState("");
  const [rows, setRows] = useState<{ key: string; value: string }[]>([
    { key: "", value: "" },
  ]);
  const [busy, setBusy] = useState(false);

  // One load at a time: a poll never stacks on a request already in flight.
  const inFlight = useRef(false);

  /** `quiet` is the background poll: no spinner, no error banner over good data. */
  const fetchData = useCallback((quiet: boolean) => {
    if (inFlight.current) return;
    inFlight.current = true;
    Promise.all([
      listInstances(),
      listTemplates({ status: "APPROVED", is_active: "true" }),
    ])
      .then(([nextInstances, nextTemplates]) => {
        setInstances(nextInstances);
        setTemplates(nextTemplates);
        setTemplateId((current) => current || nextTemplates[0]?.templateId || "");
        setError(null);
      })
      .catch((caught) => {
        if (!quiet) setError(errorMessage(caught));
      })
      .finally(() => {
        inFlight.current = false;
        if (!quiet) setLoading(false);
      });
  }, []);

  const load = useCallback((quiet: boolean) => {
    if (inFlight.current) return;
    if (!quiet) setLoading(true);
    fetchData(quiet);
  }, [fetchData]);

  const refresh = useCallback(() => load(false), [load]);

  useEffect(() => {
    fetchData(false);
  }, [fetchData]);

  // Runs change while the operator watches this list: keep it current.
  useAutoRefresh(() => load(true), 8_000);

  // A gate answer or a new request in another screen refreshes this list at once.
  const refreshQuiet = useCallback(() => load(true), [load]);
  useWorkspaceChanged(refreshQuiet);

  // Polled on both tabs: the badge stays current, and a request that
  // finishes refreshes the runs list.
  const [tab, setTab] = useState<"runs" | "requests">("runs");
  const requests = useIncomingRequests(refresh);
  const attention = requests.items.filter(needsAttention).length;

  // Hold the walkthrough until the list has data: a card that opens on
  // skeletons finds no targets and would mark the section seen for nothing.
  useSectionTour(TOUR_SECTIONS.runs, RUNS_TOUR, {
    enabled: !openInstanceId && !loading,
  });

  const waitingLabel = useMemo(
    () => (instance: WorkflowInstance) => {
      // The two gates take a step position, so a template step at cursor n is
      // step n + 2 and the total counts both gates.
      const total = instance.steps.length + 2;
      if (instance.currentStep === "gate_1") return "Approval gate 1";
      if (instance.currentStep === "gate_2") return "Approval gate 2";
      const step = instance.steps.find((entry) => entry.id === instance.currentStep);
      return step
        ? `Step ${instance.cursorIndex + 2} of ${total}: ${step.name}`
        : "—";
    },
    [],
  );

  const start = async () => {
    if (!templateId) return;
    setBusy(true);
    setError(null);
    try {
      const input: Record<string, string> = {};
      rows.forEach((row) => {
        if (row.key.trim()) input[row.key.trim()] = row.value;
      });
      const detail = await startInstance({ templateId, input });
      setStartOpen(false);
      setRows([{ key: "", value: "" }]);
      setNotice(
        `${detail.instance.templateName} is ${
          detail.instance.status === "PAUSED"
            ? `waiting at step ${detail.instance.cursorIndex + 1}`
            : detail.instance.status.toLowerCase()
        }.`,
      );
      onOpenInstance(detail.instance.instanceId);
      notifyWorkspaceChanged();
      refresh();
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  if (openInstanceId) {
    return (
      <RunDetail
        instanceId={openInstanceId}
        canRespond={canRespond}
        canCancel={canCancel}
        onBack={() => {
          onOpenInstance(null);
          refresh();
        }}
        onNotice={setNotice}
      />
    );
  }

  return (
    <div className="p-4 sm:p-6 lg:p-8 space-y-5 max-w-7xl mx-auto w-full">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-bold text-primary tracking-tight">Workflow Runs</h1>
          <p className="text-xs text-muted mt-1">
            Start an approved template with case data, watch each step, and answer
            approval gates.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={refresh}
            className="inline-flex min-h-11 flex-1 sm:flex-none items-center justify-center gap-1.5 px-3 py-2 rounded-lg border border-strong bg-surface hover:bg-surface-hover text-xs font-medium text-secondary"
          >
            <FiRefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
            Refresh
          </button>
          {canStart && (
            <button
              type="button"
              onClick={() => setStartOpen(true)}
              data-tour="runs-start"
              className="inline-flex min-h-11 flex-1 sm:flex-none items-center justify-center gap-1.5 px-3.5 py-2 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast font-semibold text-xs shadow-sm shadow-accent-primary/40"
            >
              <FiPlay className="w-3.5 h-3.5" />
              Start run
            </button>
          )}
        </div>
      </div>

      {error && (
        <div className="rounded-lg border border-danger/30 bg-danger/10 px-4 py-3 text-xs text-danger">
          {error}
        </div>
      )}
      {notice && (
        <div className="rounded-lg border border-success/30 bg-success/10 px-4 py-3 text-xs text-success">
          {notice}
        </div>
      )}

      <div
        role="tablist"
        aria-label="Runs or inbound requests"
        data-tour="runs-tabs"
        className="flex items-center gap-1.5 border-b border-subtle"
      >
        {(
          [
            { id: "runs", label: "Runs" },
            { id: "requests", label: "Requests" },
          ] as const
        ).map((entry) => (
          <button
            key={entry.id}
            type="button"
            role="tab"
            aria-selected={tab === entry.id}
            onClick={() => setTab(entry.id)}
            className={`-mb-px inline-flex min-h-11 sm:min-h-9 items-center gap-2 border-b-2 px-3 py-1.5 text-xs font-semibold transition-colors ${
              tab === entry.id
                ? "border-accent-primary text-accent-primary"
                : "border-transparent text-muted hover:text-secondary"
            }`}
          >
            {entry.label}
            {entry.id === "requests" && attention > 0 && (
              <span
                data-testid="requests-badge"
                data-tour="runs-attention"
                aria-label={`${attention} need attention`}
                className="inline-flex min-w-5 items-center justify-center rounded-full bg-warning/15 px-1.5 text-[10px] font-bold text-warning"
              >
                {attention}
              </span>
            )}
          </button>
        ))}
      </div>

      {tab === "requests" ? (
        <IncomingRequests
          items={requests.items}
          error={requests.error}
          onOpenInstance={onOpenInstance}
        />
      ) : (
      <div
        data-tour="runs-table"
        className="bg-surface border border-subtle rounded-xl overflow-hidden shadow-sm"
      >
        <p className="px-4 pt-2 text-[10px] text-faint md:hidden">
          Swipe sideways to see every column.
        </p>
        <div className="overflow-x-auto overscroll-x-contain">
        <table className="w-full min-w-[720px] text-left border-collapse">
          <thead>
            <tr className="border-b border-subtle text-[11px] uppercase tracking-wider text-muted bg-surface-sunken/30">
              <th className="py-3 px-4 font-medium">Status</th>
              <th className="py-3 px-4 font-medium">Template</th>
              <th className="py-3 px-4 font-medium">Waiting on</th>
              <th className="py-3 px-4 font-medium">Started</th>
              <th className="py-3 px-4 font-medium text-right">Actions</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-subtle/60 text-xs">
            {instances.length === 0 ? (
              <tr>
                <td colSpan={5} className="py-10 text-center text-faint">
                  {loading ? "Loading runs…" : "No runs yet."}
                </td>
              </tr>
            ) : (
              instances.map((instance) => (
                <tr key={instance.instanceId} className="hover:bg-surface-sunken/40">
                  <td className="py-3 px-4">
                    <StatusBadge status={instance.status} />
                  </td>
                  <td className="py-3 px-4">
                    <div className="font-medium text-secondary">{instance.templateName}</div>
                    <div className="font-mono text-[10px] text-faint">
                      {instance.instanceId.slice(0, 8)}… · v{instance.templateVersion}
                    </div>
                  </td>
                  <td className="py-3 px-4 text-muted">
                    {instance.status === "PAUSED" ? waitingLabel(instance) : "—"}
                  </td>
                  <td className="py-3 px-4 text-muted">
                    {timeAgo(instance.createdAt)}
                    <div className="text-[10px] text-faint">
                      {formatDateTime(instance.createdAt)}
                    </div>
                  </td>
                  <td className="py-3 px-4 text-right">
                    <button
                      type="button"
                      onClick={() => {
                        setNotice(null);
                        onOpenInstance(instance.instanceId);
                      }}
                      className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md border border-subtle text-[11px] text-secondary hover:bg-surface-hover hover:text-primary"
                    >
                      Open
                      <FiArrowRight className="w-3 h-3" />
                    </button>
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
        </div>
      </div>
      )}

      {startOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm p-4">
          <div className="bg-surface border border-subtle rounded-2xl w-[calc(100vw-2rem)] max-w-lg max-h-[90dvh] overflow-y-auto shadow-2xl p-5 space-y-3">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold text-primary">Start a workflow run</h3>
              <button
                type="button"
                onClick={() => setStartOpen(false)}
                className="text-xs text-muted hover:text-primary"
              >
                Close
              </button>
            </div>

            {templates.length === 0 ? (
              <p className="text-xs text-muted">
                No approved, active templates yet — approve one first.
              </p>
            ) : (
              <>
                <label className="block">
                  <span className="text-[10px] font-bold uppercase tracking-wider text-muted">
                    Template
                  </span>
                  <Select
                    value={templateId}
                    onChange={setTemplateId}
                    ariaLabel="Workflow template"
                    className="mt-1 w-full"
                    options={templates.map((template) => ({
                      value: template.templateId,
                      label: `${template.name} (v${template.version})`,
                    }))}
                  />
                </label>

                <div>
                  <span className="text-[10px] font-bold uppercase tracking-wider text-muted">
                    Case input (feeds document steps)
                  </span>
                  <div className="mt-1 space-y-2">
                    {rows.map((row, index) => (
                      <div key={index} className="flex gap-2">
                        <input
                          value={row.key}
                          placeholder="field"
                          onChange={(event) =>
                            setRows((current) =>
                              current.map((entry, i) =>
                                i === index ? { ...entry, key: event.target.value } : entry,
                              ),
                            )
                          }
                          className="w-36 bg-background border border-subtle rounded-lg px-2.5 py-1.5 text-xs text-primary"
                        />
                        <input
                          value={row.value}
                          placeholder="value"
                          onChange={(event) =>
                            setRows((current) =>
                              current.map((entry, i) =>
                                i === index ? { ...entry, value: event.target.value } : entry,
                              ),
                            )
                          }
                          className="flex-1 bg-background border border-subtle rounded-lg px-2.5 py-1.5 text-xs text-primary"
                        />
                      </div>
                    ))}
                  </div>
                  <button
                    type="button"
                    onClick={() => setRows((current) => [...current, { key: "", value: "" }])}
                    className="mt-2 px-3 py-1 rounded-lg border border-strong text-[11px] text-secondary hover:bg-surface-hover"
                  >
                    Add field
                  </button>
                </div>

                <div className="flex flex-col-reverse gap-2 pt-1 sm:flex-row sm:justify-end">
                  <button
                    type="button"
                    onClick={() => setStartOpen(false)}
                    className="inline-flex min-h-11 w-full sm:w-auto items-center justify-center px-3 py-2 rounded-lg border border-strong text-xs text-secondary hover:bg-surface-hover"
                  >
                    Cancel
                  </button>
                  <button
                    type="button"
                    onClick={() => void start()}
                    disabled={busy || !templateId}
                    className="inline-flex min-h-11 w-full sm:w-auto items-center justify-center gap-1.5 px-3.5 py-2 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast text-xs font-semibold disabled:opacity-50"
                  >
                    <FiPlay className="w-3.5 h-3.5" />
                    {busy ? "Starting…" : "Start run"}
                  </button>
                </div>
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );
};

export default RunsView;
