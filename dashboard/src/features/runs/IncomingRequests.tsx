import React, { useEffect, useRef, useState } from "react";
import {
  FiAlertTriangle,
  FiArrowRight,
  FiCheckCircle,
  FiLoader,
  FiMail,
  FiSend,
  FiSlash,
} from "react-icons/fi";
import { errorMessage, listIngressRequests } from "../../api/client";
import type { IngressRequest, IngressRequestStage } from "../../api/types";
import { formatDateTime, timeAgo } from "../../lib/format";

interface IncomingRequestsProps {
  /** Open the run a request started. */
  onOpenInstance: (instanceId: string) => void;
  /** A request finished processing: the runs list may have a new row. */
  onSettled?: () => void;
  /** How many requests to show; the newest first. */
  limit?: number;
}

/** Poll quickly while something is being processed, slowly otherwise. */
const BUSY_POLL_MS = 5_000;
const IDLE_POLL_MS = 15_000;

const STAGE_LABEL: Record<IngressRequestStage, string> = {
  CLASSIFYING: "The AI is reading the request and looking for a template…",
  DRAFTING: "No template matched. The AI is drafting a new one…",
  STARTING_RUN: "Starting the run…",
  PROCESSING: "Processing…",
};

const BLOCK_LABEL: Record<string, string> = {
  BLOCKED_NOT_WHITELISTED: "the sender is not on the whitelist",
  BLOCKED_INVALID_SENDER: "the sender could not be read",
};

function readable(label: string | null): string | null {
  return label ? label.replace(/[_-]+/g, " ").trim() : null;
}

function clock(iso: string | null): string {
  if (!iso) return "";
  return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

const Outcome: React.FC<{
  item: IngressRequest;
  onOpenInstance: (instanceId: string) => void;
}> = ({ item, onOpenInstance }) => {
  if (item.status === "CLAIMED") {
    if (item.stalled) {
      return (
        <span className="flex items-center gap-1.5 text-warning">
          <FiAlertTriangle className="h-3.5 w-3.5 shrink-0" />
          Taking longer than expected. It will be retried automatically
          {item.retryAt ? ` at ${clock(item.retryAt)}` : ""}.
        </span>
      );
    }
    return (
      <span className="flex items-center gap-1.5 text-info">
        <FiLoader className="h-3.5 w-3.5 shrink-0 animate-spin" />
        {STAGE_LABEL[item.stage ?? "PROCESSING"]}
      </span>
    );
  }

  if (item.status === "COMPLETED" && item.executionIds.length > 0) {
    return (
      <span className="flex flex-wrap items-center gap-2 text-success">
        <FiCheckCircle className="h-3.5 w-3.5 shrink-0" />
        Run started, waiting at Gate 1.
        {item.executionIds.map((id) => (
          <button
            key={id}
            type="button"
            onClick={() => onOpenInstance(id)}
            className="inline-flex items-center gap-1 rounded-md border border-success/30 px-2 py-0.5 text-[11px] font-medium hover:bg-success/10"
          >
            Open <FiArrowRight className="h-3 w-3" />
          </button>
        ))}
      </span>
    );
  }

  if (item.status === "COMPLETED" && item.outcome === "NO_MATCH") {
    return (
      <span className="flex items-center gap-1.5 text-warning">
        <FiAlertTriangle className="h-3.5 w-3.5 shrink-0" />
        No template matched and the AI could not draft one. Draft it by hand on
        the Workflows page.
      </span>
    );
  }

  if (item.status === "COMPLETED") {
    const why = (item.outcome && BLOCK_LABEL[item.outcome]) || item.outcome || "unknown";
    return (
      <span className="flex items-center gap-1.5 text-muted">
        <FiSlash className="h-3.5 w-3.5 shrink-0" />
        Not processed: {why}.
      </span>
    );
  }

  return (
    <span className="flex items-center gap-1.5 text-danger">
      <FiAlertTriangle className="h-3.5 w-3.5 shrink-0" />
      {item.status === "DEAD_LETTER"
        ? `Gave up after ${item.attempts} attempts`
        : "Failed, will be retried"}
      {item.error ? ` (${item.error})` : ""}.
    </span>
  );
};

/**
 * Inbound Telegram/Gmail requests, from the moment they arrive.
 *
 * A run only exists once a template is chosen or drafted, which can take a
 * while for an unmatched request. This panel shows each request before that,
 * and one that ended without a run, so nothing happens only in the audit log.
 */
export const IncomingRequests: React.FC<IncomingRequestsProps> = ({
  onOpenInstance,
  onSettled,
  limit = 5,
}) => {
  const [items, setItems] = useState<IngressRequest[]>([]);
  const [error, setError] = useState<string | null>(null);
  const processing = useRef<Set<string>>(new Set());
  const settled = useRef(onSettled);

  useEffect(() => {
    settled.current = onSettled;
  }, [onSettled]);

  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;

    const load = async () => {
      let busy = false;
      try {
        const next = await listIngressRequests();
        if (cancelled) return;
        setItems(next);
        setError(null);
        const nowProcessing = new Set(
          next.filter((item) => item.status === "CLAIMED").map((item) => item.id),
        );
        // A request that was processing and is not any more may have started
        // a run: let the runs list refresh.
        const finished = [...processing.current].some((id) => !nowProcessing.has(id));
        processing.current = nowProcessing;
        busy = nowProcessing.size > 0;
        if (finished) settled.current?.();
      } catch (caught) {
        if (cancelled) return;
        setError(errorMessage(caught));
      }
      if (!cancelled) {
        timer = window.setTimeout(load, busy ? BUSY_POLL_MS : IDLE_POLL_MS);
      }
    };

    void load();
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, []);

  if (error && items.length === 0) return null;
  if (items.length === 0) return null;

  return (
    <section
      data-testid="incoming-requests"
      className="bg-surface border border-subtle rounded-xl shadow-sm"
    >
      <div className="px-4 py-3 border-b border-subtle">
        <h2 className="text-sm font-semibold text-primary">Incoming requests</h2>
        <p className="text-[11px] text-muted">
          Telegram and Gmail messages from the last 24 hours, including ones
          still being processed. Message content is not shown here.
        </p>
      </div>
      <ul className="divide-y divide-subtle/60">
        {items.slice(0, limit).map((item) => {
          const Icon = item.channel === "GMAIL" ? FiMail : FiSend;
          const intent = readable(item.intentLabel);
          return (
            <li
              key={item.id}
              data-testid="incoming-request"
              className="flex flex-col gap-1 px-4 py-3 text-xs sm:flex-row sm:items-center sm:gap-4"
            >
              <div className="flex min-w-0 items-center gap-2 sm:w-56 sm:shrink-0">
                <Icon className="h-4 w-4 shrink-0 text-muted" />
                <div className="min-w-0">
                  <p className="truncate font-medium text-secondary">
                    {item.label}
                    {intent ? ` · ${intent}` : ""}
                  </p>
                  <p
                    className="text-[10px] text-faint"
                    title={formatDateTime(item.receivedAt)}
                  >
                    {timeAgo(item.receivedAt)}
                    {item.attempts > 1 ? ` · attempt ${item.attempts}` : ""}
                  </p>
                </div>
              </div>
              <div className="min-w-0 flex-1">
                <Outcome item={item} onOpenInstance={onOpenInstance} />
              </div>
            </li>
          );
        })}
      </ul>
    </section>
  );
};

export default IncomingRequests;
