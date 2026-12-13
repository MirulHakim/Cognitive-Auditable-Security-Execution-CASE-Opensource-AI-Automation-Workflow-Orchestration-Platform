import { useEffect, useRef, useState } from "react";
import { errorMessage, listIngressRequests } from "../../api/client";
import type { IngressRequest } from "../../api/types";

/** Poll quickly while something is being processed, slowly otherwise. */
const BUSY_POLL_MS = 5_000;
const IDLE_POLL_MS = 15_000;

/** Outcomes where the whitelist refused the sender. */
export const BLOCK_LABEL: Record<string, string> = {
  BLOCKED_NOT_WHITELISTED: "the sender is not on the whitelist",
  BLOCKED_INVALID_SENDER: "the sender could not be read",
};

/**
 * A request the operator should look at: still being processed, or ended
 * without a run for a reason other than a whitelist block. A request that
 * started a run is already in the runs list, and a blocked sender is the
 * whitelist doing its job.
 */
export function needsAttention(item: IngressRequest): boolean {
  if (item.status === "CLAIMED") return true;
  if (item.status === "FAILED" || item.status === "DEAD_LETTER") return true;
  if (item.executionIds.length > 0) return false;
  return !(item.outcome && item.outcome in BLOCK_LABEL);
}

/**
 * Polls the caller's inbound Telegram/Gmail requests. The Runs page keeps it
 * running on either tab, so the Requests tab badge stays current and the runs
 * list refreshes when a request finishes.
 */
export function useIncomingRequests(onSettled?: () => void): {
  items: IngressRequest[];
  error: string | null;
} {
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

  return { items, error };
}
