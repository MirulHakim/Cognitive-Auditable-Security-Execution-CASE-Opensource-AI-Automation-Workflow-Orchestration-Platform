import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { AuditEvent } from "../../api/types";
import { AuditView } from "./AuditView";

const failed: AuditEvent = {
  id: "ev-1",
  sequence: 663,
  recordedAt: "2026-12-14T23:46:48Z",
  actorId: "u-admin",
  actorRole: "admin",
  action: "INGRESS_POLL_FAILED",
  targetType: "ingress",
  targetId: "TELEGRAM",
  outcome: "FAILURE",
  details: {},
  prevHash: "0".repeat(64),
  hash: "a".repeat(64),
  executionId: null,
  source: "TELEGRAM",
};

vi.mock("../../api/client", () => ({
  errorMessage: () => "Something went wrong.",
  listMembers: vi.fn().mockResolvedValue([]),
  verifyAudit: vi.fn(),
}));

const pick = vi.hoisted(() => ({ isLatest: false }));
vi.mock("./components/AuditTrailList", () => ({
  AuditTrailList: ({ onSelectRecord }: { onSelectRecord: (...args: unknown[]) => void }) => (
    <button type="button" onClick={() => onSelectRecord(failed, null, null, pick.isLatest)}>
      open
    </button>
  ),
}));

describe("AuditView record page", () => {
  it("shows the real source and a red Failure", async () => {
    pick.isLatest = false;
    render(<AuditView />);
    await userEvent.setup().click(screen.getByRole("button", { name: "open" }));

    expect(screen.getByText("TELEGRAM")).toBeInTheDocument();
    expect(screen.queryByText("CASE API")).not.toBeInTheDocument();
    for (const label of screen.getAllByText("Failure")) expect(label).toHaveClass("text-danger");
    expect(screen.queryByText(/Latest record/)).not.toBeInTheDocument();
  });

  it("says latest record only for the newest one", async () => {
    pick.isLatest = true;
    render(<AuditView />);
    await userEvent.setup().click(screen.getByRole("button", { name: "open" }));

    expect(screen.getByText(/Latest record/)).toBeInTheDocument();
  });
});
