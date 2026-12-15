import React from "react";
import { FiActivity, FiAlertCircle } from "react-icons/fi";
import type { IngressListenerStatus, IngressStatus } from "../../../api/types";

interface IngressListenerStatusPanelProps {
  status: IngressStatus | null;
  error: string | null;
}

/**
 * Listener health, not connectivity: a connected credential can still sit
 * behind an unauthorised token or a Telegram polling conflict, and an idle
 * listener that polls successfully is healthy rather than broken. The server
 * decides `healthy`; this panel only renders it.
 */
const stateStyles: Record<
  IngressListenerStatus["state"],
  { dot: string; text: string; label: string }
> = {
  ACTIVE: { dot: "bg-success", text: "text-success", label: "Polling" },
  IDLE: { dot: "bg-success", text: "text-success", label: "Idle — healthy" },
  ERROR: { dot: "bg-danger", text: "text-danger", label: "Erroring" },
  UNAUTHORIZED: { dot: "bg-danger", text: "text-danger", label: "Unauthorized" },
  CONFLICT: { dot: "bg-warning", text: "text-warning", label: "Polling conflict" },
  DISCONNECTED: { dot: "bg-surface-hover", text: "text-muted", label: "Not connected" },
  DISABLED: { dot: "bg-surface-hover", text: "text-muted", label: "Disabled" },
};

const formatWhen = (value: string | null): string => {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString();
};

const ListenerRow: React.FC<{ listener: IngressListenerStatus }> = ({
  listener,
}) => {
  const style = stateStyles[listener.state] ?? stateStyles.DISCONNECTED;
  const pending = listener.queue.claimed + listener.queue.failed;
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 py-2.5 border-b border-subtle/60 last:border-0">
      <div className="flex items-center gap-2.5 min-w-0">
        <span
          className={`w-2 h-2 rounded-full shrink-0 ${
            listener.healthy ? style.dot : "bg-danger"
          }`}
          aria-hidden="true"
        />
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <span className="text-xs font-semibold text-primary">
              {listener.label}
            </span>
            <span className={`text-[10px] font-mono ${style.text}`}>
              {listener.healthy ? style.label : `${style.label} · unhealthy`}
            </span>
          </div>
          <p className="text-[10px] text-muted mt-0.5 truncate">
            Last poll {formatWhen(listener.lastPollAt)} · last success{" "}
            {formatWhen(listener.lastSuccessAt)}
          </p>
        </div>
      </div>
      <div className="text-right shrink-0">
        {listener.lastErrorCode ? (
          <span className="text-[10px] font-mono text-danger">
            {listener.lastErrorCode}
          </span>
        ) : (
          <span className="text-[10px] font-mono text-muted">no errors</span>
        )}
        <p className="text-[10px] text-muted mt-0.5">
          {pending > 0
            ? `${pending} message${pending === 1 ? "" : "s"} pending`
            : "queue clear"}
          {listener.queue.deadLetter > 0
            ? ` · ${listener.queue.deadLetter} dead-lettered`
            : ""}
        </p>
      </div>
    </div>
  );
};

export const IngressListenerStatusPanel: React.FC<
  IngressListenerStatusPanelProps
> = ({ status, error }) => {
  if (error) {
    return (
      <div className="bg-surface border border-subtle rounded-xl p-4 text-xs text-muted flex items-center gap-2">
        <FiAlertCircle className="w-4 h-4 shrink-0 text-warning" />
        Listener health is unavailable: {error}
      </div>
    );
  }
  if (!status) return null;

  return (
    <div className="bg-surface border border-subtle rounded-xl p-4 shadow-sm">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <FiActivity className="w-4 h-4 text-accent-primary" />
          <h3 className="text-sm font-semibold text-primary">Listener Health</h3>
          <span className="text-[10px] font-mono px-2 py-0.5 rounded border bg-surface-hover text-muted border-strong">
            {status.enabled ? "Automated intake on" : "Automated intake off"}
          </span>
        </div>
        <span className="text-[10px] font-mono text-muted">
          Gmail requires DKIM + SPF: {status.reliability.gmailAuthRequired ? "on" : "off"}
        </span>
      </div>
      <div className="mt-2">
        {status.listeners.length === 0 ? (
          <p className="py-2.5 text-xs text-muted">
            No listeners are configured for this account.
          </p>
        ) : (
          status.listeners.map((listener) => (
            <ListenerRow key={listener.channel} listener={listener} />
          ))
        )}
      </div>
      <p className="text-[10px] text-muted mt-2">
        A listener that is idle but polling successfully is healthy. Lease{" "}
        {status.reliability.leaseSeconds}s · retries up to{" "}
        {status.reliability.maxClaimAttempts} · checked{" "}
        {formatWhen(status.checkedAt)}
      </p>
    </div>
  );
};

export default IngressListenerStatusPanel;
