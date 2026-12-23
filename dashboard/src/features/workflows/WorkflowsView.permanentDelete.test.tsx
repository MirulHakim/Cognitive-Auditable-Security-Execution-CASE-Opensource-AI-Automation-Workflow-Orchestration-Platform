import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Template } from "../../api/types";
import WorkflowsView from "./WorkflowsView";
import { useWorkflowData } from "./useWorkflowData";

vi.mock("./useWorkflowData", () => ({
  useWorkflowData: vi.fn(),
}));

vi.mock("../../context/SessionContext", () => ({
  useSession: () => ({
    member: { id: "u-1" },
    permissions: ["template:delete", "template:edit"],
    profile: null,
    loading: false,
    error: null,
    signOut: vi.fn(),
    refresh: vi.fn(),
    refreshProfile: vi.fn(),
    can: (permission: string) => permission === "template:delete" || permission === "template:edit",
  }),
}));

vi.mock("../../components/tour/useTour", () => ({
  useSectionTour: () => ({ replay: vi.fn() }),
}));

const template: Template = {
  templateId: "t-1",
  lineageId: "l-1",
  name: "Refund approval",
  version: 1,
  steps: [
    {
      id: "notice-1",
      name: "Notify the case",
      type: "notification",
      description: "",
      config: {},
    },
  ],
  origin: "MANUAL",
  isActive: true,
  createdBy: "u-1",
  createdAt: "2026-12-04T10:00:00Z",
  updatedAt: "2026-12-04T10:00:00Z",
  reviewStatus: "APPROVED",
  reviewedBy: "u-1",
  reviewComments: null,
  reviewedAt: "2026-12-04T10:00:00Z",
};

const row = {
  id: "t-1",
  name: "Refund approval",
  description: "v1 · 1 step · Manual · APPROVED",
  status: "active" as const,
  lastRun: "Never",
  createdAt: "2026-12-04T10:00:00Z",
  triggerType: "Manual",
  reviewStatus: "APPROVED" as const,
  version: 1,
  versionCount: 1,
  archived: false,
};

function mockData(permanentDelete = vi.fn()) {
  vi.mocked(useWorkflowData).mockReturnValue({
    templates: [template],
    archivedTemplates: [],
    instances: [],
    members: [],
    rows: [row],
    archivedRows: [],
    loading: false,
    error: null,
    notice: null,
    setNotice: vi.fn(),
    setError: vi.fn(),
    refresh: vi.fn(),
    toggleActive: vi.fn(),
    rename: vi.fn(),
    duplicate: vi.fn(),
    remove: vi.fn(),
    archive: vi.fn(),
    permanentDelete,
    exportJson: vi.fn(),
    byId: (id: string) => (id === "t-1" ? template : undefined),
  });
  return permanentDelete;
}

describe("WorkflowsView permanent delete", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("requires explicit confirmation before calling Permanent Delete", async () => {
    const permanentDelete = mockData();
    const user = userEvent.setup();
    render(<WorkflowsView />);

    await user.click(
      screen.getByRole("button", { name: "Actions for Refund approval" }),
    );
    await user.click(screen.getByText("Permanently Delete"));

    expect(screen.getByText("Permanently delete workflow")).toBeInTheDocument();
    expect(
      screen.getByText(/every version in this workflow/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/historical executions, audit records and generated documents will remain/i),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Permanently delete" }),
    );

    expect(permanentDelete).toHaveBeenCalledWith(template);
  });

  it("does not confirm when the operator cancels", async () => {
    const permanentDelete = mockData();
    const user = userEvent.setup();
    render(<WorkflowsView />);

    await user.click(
      screen.getByRole("button", { name: "Actions for Refund approval" }),
    );
    await user.click(screen.getByText("Permanently Delete"));
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(permanentDelete).not.toHaveBeenCalled();
  });
});
