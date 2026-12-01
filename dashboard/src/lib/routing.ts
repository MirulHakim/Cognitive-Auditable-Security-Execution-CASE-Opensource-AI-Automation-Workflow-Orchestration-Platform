import type { NavItem } from "../components/Sidebar";

/**
 * The dashboard is a real path per view, so a refresh (or a pasted link) lands
 * on the same screen instead of falling back to Dashboard. Navigation state
 * still lives in React; these helpers only translate between the two.
 *
 * Auth is deliberately not part of routing: App parses the path but renders
 * nothing but Login until SessionContext has a verified member, and every API
 * call is already protected by the session cookie, JWT and RBAC.
 */

export const TAB_PATHS: Record<NavItem, string> = {
  dashboard: "/",
  notifications: "/notifications",
  workflows: "/workflows",
  documents: "/documents",
  runs: "/runs",
  employees: "/employees",
  audit: "/audit",
  integrations: "/integrations",
  whitelist: "/whitelist",
  settings: "/settings",
};

const TAB_BY_PATH: Record<string, NavItem> = {
  "/": "dashboard",
  "/notifications": "notifications",
  "/workflows": "workflows",
  "/documents": "documents",
  "/runs": "runs",
  "/employees": "employees",
  "/audit": "audit",
  "/integrations": "integrations",
  "/whitelist": "whitelist",
  "/settings": "settings",
};

export interface AppRoute {
  tab: NavItem;
  /** Open workflow canvas; `"new"` means an unsaved workflow. */
  workflowId: string | null;
  /** Open run detail. */
  runId: string | null;
}

export function pathForTab(tab: NavItem): string {
  return TAB_PATHS[tab];
}

export function pathForWorkflow(workflowId: string): string {
  return `/workflows/${encodeURIComponent(workflowId)}`;
}

export function pathForRun(instanceId: string): string {
  return `/runs/${encodeURIComponent(instanceId)}`;
}

/** Unknown paths fall back to Dashboard; the view never guesses a resource. */
export function routeForPath(pathname: string): AppRoute {
  const clean = (pathname || "/").replace(/\/+$/, "") || "/";
  let segments: string[];
  try {
    segments = clean.split("/").filter(Boolean).map(decodeURIComponent);
  } catch {
    return { tab: "dashboard", workflowId: null, runId: null };
  }

  if (segments[0] === "workflows" && segments.length === 2) {
    return { tab: "workflows", workflowId: segments[1], runId: null };
  }
  if (segments[0] === "runs" && segments.length === 2) {
    return { tab: "runs", workflowId: null, runId: segments[1] };
  }

  const path = segments.length === 0 ? "/" : `/${segments[0]}`;
  return {
    tab: TAB_BY_PATH[path] ?? "dashboard",
    workflowId: null,
    runId: null,
  };
}

/** Push a path (back/forward work); replace keeps history clean for redirects. */
export function setPath(path: string, replace = false): void {
  if (window.location.pathname === path) return;
  if (replace) window.history.replaceState({}, "", path);
  else window.history.pushState({}, "", path);
}
