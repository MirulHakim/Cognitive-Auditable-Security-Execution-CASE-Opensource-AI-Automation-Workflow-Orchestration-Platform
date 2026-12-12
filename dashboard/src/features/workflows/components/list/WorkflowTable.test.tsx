import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { WorkflowTable, type WorkflowItem } from "./WorkflowTable";

const row: WorkflowItem = {
  id: "t-1",
  name: "Refund approval",
  description: "3 steps · Manual · APPROVED",
  status: "active",
  lastRun: "2 minutes ago",
  createdAt: "2026-12-04T10:00:00Z",
  triggerType: "Manual",
  reviewStatus: "APPROVED",
};

function renderTable(canMutate: boolean, onToggleStatus = vi.fn()) {
  return render(
    <WorkflowTable
      workflows={[row]}
      canMutate={canMutate}
      onToggleStatus={onToggleStatus}
      onDuplicate={vi.fn()}
      onExportJson={vi.fn()}
      onDelete={vi.fn()}
      onNavigateToWorkflows={vi.fn()}
      onReview={vi.fn()}
    />,
  );
}

describe("WorkflowTable", () => {
  it("lists templates with their status and review entry", () => {
    renderTable(true);

    expect(screen.getByText("Active Workflows (1)")).toBeInTheDocument();
    expect(screen.getByText("Refund approval")).toBeInTheDocument();
    expect(screen.getByText("active")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Review" })).toBeInTheDocument();
  });

  it("lets an operator toggle the template status", async () => {
    const onToggle = vi.fn();
    const user = userEvent.setup();
    renderTable(true, onToggle);

    await user.click(
      screen.getByRole("switch", { name: "Toggle status for Refund approval" }),
    );

    expect(onToggle).toHaveBeenCalledWith("t-1");
  });

  it("hides mutations for an auditor but keeps the read-only review", () => {
    renderTable(false);

    expect(
      screen.queryByRole("switch", { name: "Toggle status for Refund approval" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Actions for Refund approval" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Review" })).toBeInTheDocument();
  });

  it("hides Rename and Deactivate for a pending draft, and offers both when approved", async () => {
    const user = userEvent.setup();
    const baseProps = {
      canMutate: true,
      onToggleStatus: vi.fn(),
      onDuplicate: vi.fn(),
      onExportJson: vi.fn(),
      onDelete: vi.fn(),
      onNavigateToWorkflows: vi.fn(),
      onRename: vi.fn(),
    };

    const { unmount } = render(<WorkflowTable workflows={[row]} {...baseProps} />);
    await user.click(
      screen.getByRole("button", { name: "Actions for Refund approval" }),
    );
    expect(screen.queryByText("Rename")).not.toBeInTheDocument();
    // Only an approved template can be deactivated (P3.2 F6).
    expect(screen.getByText("Deactivate")).toBeInTheDocument();
    expect(screen.queryByText("Delete")).not.toBeInTheDocument();
    unmount();

    render(
      <WorkflowTable
        workflows={[{ ...row, status: "inactive", reviewStatus: "PENDING" }]}
        {...baseProps}
      />,
    );
    await user.click(
      screen.getByRole("button", { name: "Actions for Refund approval" }),
    );
    expect(screen.getByText("Rename")).toBeInTheDocument();
    expect(screen.queryByText("Deactivate")).not.toBeInTheDocument();
  });

  it("flags a rejected template and does not offer its status toggle", () => {
    render(
      <WorkflowTable
        workflows={[{ ...row, status: "inactive", reviewStatus: "REJECTED" }]}
        canMutate
        onToggleStatus={vi.fn()}
        onDuplicate={vi.fn()}
        onExportJson={vi.fn()}
        onDelete={vi.fn()}
        onNavigateToWorkflows={vi.fn()}
      />,
    );

    expect(screen.getByText("Rejected")).toBeInTheDocument();
    expect(screen.queryByRole("switch")).not.toBeInTheDocument();
  });
});
