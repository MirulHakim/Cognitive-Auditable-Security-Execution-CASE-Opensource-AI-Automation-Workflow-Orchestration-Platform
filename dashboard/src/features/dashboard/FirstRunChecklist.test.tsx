import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Template, WorkflowInstance } from "../../api/types";
import { checklistStorageKey, FirstRunChecklist } from "./components/FirstRunChecklist";

const api = vi.hoisted(() => ({
  getVaultStatus: vi.fn(),
  listWhitelist: vi.fn(),
}));

vi.mock("../../api/client", () => api);

const approved = {
  templateId: "t-1",
  name: "Invoice flow",
  reviewStatus: "APPROVED",
} as Template;

const run = { instanceId: "run-1" } as WorkflowInstance;

function renderChecklist(overrides: {
  templates?: Template[];
  instances?: WorkflowInstance[];
  onNavigate?: (target: string) => void;
} = {}) {
  return render(
    <FirstRunChecklist
      memberId="member-1"
      templates={overrides.templates ?? []}
      instances={overrides.instances ?? []}
      onNavigate={overrides.onNavigate ?? (() => undefined)}
    />,
  );
}

describe("FirstRunChecklist", () => {
  beforeEach(() => {
    window.localStorage.clear();
    api.getVaultStatus.mockReset();
    api.listWhitelist.mockReset();
    api.getVaultStatus.mockResolvedValue({
      telegram: { connected: false, label: null, updatedAt: null },
      gmail: { connected: false, label: null, updatedAt: null },
    });
    api.listWhitelist.mockResolvedValue({
      personalEntries: [],
      workspaceEntries: [],
      canManageWorkspace: false,
    });
  });

  it("shows the four setup steps and sends the person to the right screen", async () => {
    const user = userEvent.setup();
    const onNavigate = vi.fn();
    renderChecklist({ onNavigate });

    expect(screen.getByText("Get started")).toBeInTheDocument();
    expect(screen.getByText(/0 of 4 done/)).toBeInTheDocument();
    expect(screen.getByText(/Gate 1 checks the plan/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Connect/ }));
    expect(onNavigate).toHaveBeenCalledWith("integrations");
  });

  it("ticks a step from real workspace state", async () => {
    renderChecklist({ templates: [approved], instances: [run] });

    await waitFor(() => expect(screen.getByText(/2 of 4 done/)).toBeInTheDocument());
    // A done step has no action button; the two open steps still offer one.
    expect(screen.queryByRole("button", { name: /^Workflows$/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Open runs$/ })).toBeNull();
  });

  it("counts a connected channel and a whitelist rule", async () => {
    api.getVaultStatus.mockResolvedValue({
      telegram: { connected: true, label: "ops_bot", updatedAt: null },
      gmail: { connected: false, label: null, updatedAt: null },
    });
    api.listWhitelist.mockResolvedValue({
      personalEntries: [{ id: "w-1" }],
      workspaceEntries: [],
      canManageWorkspace: false,
    });

    renderChecklist();

    await waitFor(() => expect(screen.getByText(/2 of 4 done/)).toBeInTheDocument());
  });

  it("stays hidden after Hide, on this account only", async () => {
    const user = userEvent.setup();
    const first = renderChecklist();

    await user.click(screen.getByRole("button", { name: "Hide" }));

    expect(screen.queryByText("Get started")).toBeNull();
    expect(window.localStorage.getItem(checklistStorageKey("member-1"))).toBe("1");
    first.unmount();

    const second = renderChecklist();
    expect(screen.queryByText("Get started")).toBeNull();
    second.unmount();

    // Another account on the same browser still sees its own checklist.
    render(
      <FirstRunChecklist
        memberId="member-2"
        templates={[]}
        instances={[]}
        onNavigate={() => undefined}
      />,
    );
    expect(screen.getByText("Get started")).toBeInTheDocument();
  });
});
