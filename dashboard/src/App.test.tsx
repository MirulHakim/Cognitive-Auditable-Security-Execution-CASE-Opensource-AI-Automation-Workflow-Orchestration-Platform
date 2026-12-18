import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";

const session = vi.hoisted(() => ({
  loading: false,
  member: {
    id: "u-admin",
    displayName: "Admin User",
    email: "admin@example.com",
    role: "admin",
    revokedAt: null,
  } as {
    id: string;
    displayName: string;
    email: string;
    role: "admin" | "operator" | "auditor";
    revokedAt: string | null;
  } | null,
  signOut: vi.fn(),
  can: () => true,
}));

vi.mock("./context/SessionContext", () => ({
  useSession: () => session,
}));

vi.mock("./hooks/usePresence", () => ({
  useHeartbeat: vi.fn(),
}));

vi.mock("./hooks/useAutoRefresh", () => ({
  useAutoRefresh: vi.fn(),
}));

vi.mock("./lib/liveRefresh", () => ({
  useWorkspaceChanged: vi.fn(),
  notifyWorkspaceChanged: vi.fn(),
}));

vi.mock("./api/client", () => ({
  getSetupStatus: vi.fn().mockResolvedValue({ setupCompleted: true }),
  listInstances: vi.fn().mockResolvedValue([]),
  listTemplates: vi.fn().mockResolvedValue([]),
}));

vi.mock("./features/auth/Login", () => ({
  default: () => <div data-testid="login">Sign in</div>,
}));

vi.mock("./components/Header", () => ({
  default: () => null,
}));

vi.mock("./components/Sidebar", () => ({
  default: () => null,
}));

vi.mock("./features/dashboard/DashboardView", () => ({
  default: (props: { onNavigateToRuns: () => void }) => (
    <div data-testid="dashboard-view">
      <button type="button" onClick={props.onNavigateToRuns}>
        Go to runs
      </button>
    </div>
  ),
}));

vi.mock("./features/runs/RunsView", () => ({
  default: (props: {
    openInstanceId: string | null;
    onOpenInstance: (id: string | null) => void;
  }) => (
    <div data-testid="runs-view" data-open-instance={props.openInstanceId ?? ""}>
      <button type="button" onClick={() => props.onOpenInstance("run-from-list")}>
        Open selected run
      </button>
      <button type="button" onClick={() => props.onOpenInstance(null)}>
        Close run
      </button>
    </div>
  ),
}));

vi.mock("./features/workflows/WorkflowsView", () => ({
  default: () => null,
}));

vi.mock("./features/workflows/WorkflowEditor", () => ({
  default: () => null,
}));

vi.mock("./features/documents/DocumentsView", () => ({
  default: () => null,
}));

vi.mock("./features/notifications/NotificationsView", () => ({
  default: () => null,
}));

vi.mock("./features/employees/EmployeeView", () => ({
  default: () => null,
}));

vi.mock("./features/integrations/IntegrationsView", () => ({
  default: () => null,
}));

vi.mock("./features/whitelist/WhitelistView", () => ({
  default: () => null,
}));

vi.mock("./features/settings/SettingsView", () => ({
  default: () => null,
}));

vi.mock("./features/audit/AuditView", () => ({
  default: () => null,
}));

vi.mock("./features/setup/SetupWizard", () => ({
  default: () => null,
  SetupWaiting: () => null,
}));

function signedInMember() {
  return {
    id: "u-admin",
    displayName: "Admin User",
    email: "admin@example.com",
    role: "admin" as const,
    revokedAt: null,
  };
}

beforeEach(() => {
  window.history.replaceState({}, "", "/");
  session.loading = false;
  session.member = signedInMember();
});

describe("App run routes", () => {
  it("opens a run directly from the URL and survives a refresh", async () => {
    window.history.replaceState({}, "", "/runs/run-direct");

    const first = render(<App />);
    expect(await screen.findByTestId("runs-view")).toHaveAttribute(
      "data-open-instance",
      "run-direct",
    );
    first.unmount();

    render(<App />);
    expect(await screen.findByTestId("runs-view")).toHaveAttribute(
      "data-open-instance",
      "run-direct",
    );
    expect(window.location.pathname).toBe("/runs/run-direct");
  });

  it("navigates from the dashboard to the runs list and opens a selected run", async () => {
    const user = userEvent.setup();
    render(<App />);

    await screen.findByTestId("dashboard-view");
    await user.click(screen.getByRole("button", { name: "Go to runs" }));

    const runs = await screen.findByTestId("runs-view");
    expect(window.location.pathname).toBe("/runs");
    expect(runs).toHaveAttribute("data-open-instance", "");

    await user.click(within(runs).getByRole("button", { name: "Open selected run" }));

    await waitFor(() =>
      expect(screen.getByTestId("runs-view")).toHaveAttribute(
        "data-open-instance",
        "run-from-list",
      ),
    );
    expect(window.location.pathname).toBe("/runs/run-from-list");

    await user.click(screen.getByRole("button", { name: "Close run" }));
    await waitFor(() =>
      expect(screen.getByTestId("runs-view")).toHaveAttribute(
        "data-open-instance",
        "",
      ),
    );
    expect(window.location.pathname).toBe("/runs");
  });

  it("keeps a deep-linked run behind sign-in", async () => {
    session.member = null;
    window.history.replaceState({}, "", "/runs/run-direct");

    render(<App />);

    expect(await screen.findByTestId("login")).toBeInTheDocument();
    expect(screen.queryByTestId("runs-view")).not.toBeInTheDocument();
  });
});
