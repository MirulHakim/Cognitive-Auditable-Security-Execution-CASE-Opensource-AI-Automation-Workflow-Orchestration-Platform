import { useEffect, useRef } from "react";

/**
 * Runs `task` again on a timer, so a screen stays current without a click.
 *
 * The timer pauses work while the tab is hidden and runs once when the tab
 * comes back, so a background tab does no needless requests and a returning
 * operator sees fresh data at once. Pass `enabled = false` to stop it, for
 * example when a run has finished and nothing can change any more.
 */
export function useAutoRefresh(
  task: () => void | Promise<void>,
  intervalMs: number,
  enabled = true,
): void {
  const latest = useRef(task);

  useEffect(() => {
    latest.current = task;
  }, [task]);

  useEffect(() => {
    if (!enabled) return;
    let stopped = false;
    let timer: number | undefined;

    const schedule = () => {
      if (!stopped) timer = window.setTimeout(tick, intervalMs);
    };

    const tick = () => {
      if (!stopped && document.visibilityState === "visible") void latest.current();
      schedule();
    };

    schedule();

    const onVisible = () => {
      if (stopped || document.visibilityState !== "visible") return;
      window.clearTimeout(timer);
      void latest.current();
      schedule();
    };
    document.addEventListener("visibilitychange", onVisible);

    return () => {
      stopped = true;
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [intervalMs, enabled]);
}
