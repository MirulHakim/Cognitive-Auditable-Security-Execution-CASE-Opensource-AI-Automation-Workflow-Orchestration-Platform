import { useEffect } from "react";

/**
 * One small app event for "something in the workspace just changed".
 *
 * A gate decision, a new run or a cancelled run changes the notification bell,
 * the runs list and the requests list. Those live in different components, so a
 * window event keeps them in step without a new store or a new dependency.
 * Polling stays as the safety net; this only removes the wait after a click.
 */
export const WORKSPACE_CHANGED_EVENT = "case:workspace-changed";

export function notifyWorkspaceChanged(): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new Event(WORKSPACE_CHANGED_EVENT));
}

export function useWorkspaceChanged(handler: () => void): void {
  useEffect(() => {
    window.addEventListener(WORKSPACE_CHANGED_EVENT, handler);
    return () => window.removeEventListener(WORKSPACE_CHANGED_EVENT, handler);
  }, [handler]);
}
