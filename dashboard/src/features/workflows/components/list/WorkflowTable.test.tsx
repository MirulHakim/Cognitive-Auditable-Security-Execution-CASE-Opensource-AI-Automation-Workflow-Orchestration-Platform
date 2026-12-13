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

function renderTable(
  canMutate: boolean,
  onToggleStatus = vi.fn(),
  onArchive = vi.fn(),
  onPermanentDelete?: (id: string) => void,
) {
  return render(
    <WorkflowTable
      workflows={[row]}
      canMutate={canMutate}
      onToggleStatus={onToggleStatus}
      onDuplicate={vi.fn()}
      onExportJson={vi.fn()}
      onDelete={vi.fn()}
      onArchive={onArchive}
      onPermanentDelete={onPermanentDelete}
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

  it("offers Archive for an approved workflow", async () => {
    const onArchive = vi.fn();
    const user = userEvent.setup();
    renderTable(true, vi.fn(), onArchive);

    await user.click(
      screen.getByRole("button", { name: "Actions for Refund approval" }),
    );
    await user.click(screen.getByText("Archive"));

    expect(onArchive).toHaveBeenCalledWith("t-1");
  });

  it("offers Permanently Delete only when the caller can delete", async () => {
    const onPermanentDelete = vi.fn();
    const user = userEvent.setup();
    renderTable(true, vi.fn(), vi.fn(), onPermanentDelete);

    await user.click(
      screen.getByRole("button", { name: "Actions for Refund approval" }),
    );
    await user.click(screen.getByText("Permanently Delete"));

    expect(onPermanentDelete).toHaveBeenCalledWith("t-1");
  });

  it("does not offer Permanently Delete to a read-only auditor", () => {
    renderTable(false);

    expect(
      screen.queryByRole("button", { name: "Actions for Refund approval" }),
    ).not.toBeInTheDocument();
  });

  it("offers Permanently Delete in the archived view", async () => {
    const onPermanentDelete = vi.fn();
    const user = userEvent.setup();
    render(
      <WorkflowTable
        workflows={[{ ...row, status: "inactive", archived: true }]}
        canMutate
        onToggleStatus={vi.fn()}
        onDuplicate={vi.fn()}
        onExportJson={vi.fn()}
        onDelete={vi.fn()}
        onArchive={vi.fn()}
        onPermanentDelete={onPermanentDelete}
        onNavigateToWorkflows={vi.fn()}
      />,
    );

    await user.click(
      screen.getByRole("button", { name: "Actions for Refund approval" }),
    );
    await user.click(screen.getByText("Permanently Delete"));

    expect(onPermanentDelete).toHaveBeenCalledWith("t-1");
  });

  it("shows an archived row without the toggle or the lifecycle actions", async () => {
    const user = userEvent.setup();
    render(
      <WorkflowTable
        workflows={[{ ...row, status: "inactive", archived: true }]}
        canMutate
        onToggleStatus={vi.fn()}
        onDuplicate={vi.fn()}
        onExportJson={vi.fn()}
        onDelete={vi.fn()}
        onArchive={vi.fn()}
        onNavigateToWorkflows={vi.fn()}
      />,
    );

    expect(screen.getByText("Archived")).toBeInTheDocument();
    expect(screen.queryByRole("switch")).not.toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Actions for Refund approval" }),
    );
    expect(screen.queryByText("Archive")).not.toBeInTheDocument();
    expect(screen.queryByText("Deactivate")).not.toBeInTheDocument();
  });
});
