import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Template } from "../../../api/types";
import { TemplateReviewPanel } from "./TemplateReviewPanel";

const api = vi.hoisted(() => ({
  getTemplate: vi.fn(),
  listTemplateVersions: vi.fn(),
  approveTemplate: vi.fn(),
  rejectTemplate: vi.fn(),
  createTemplateVersion: vi.fn(),
}));

vi.mock("../../../api/client", () => {
  class MockApiError extends Error {
    status = 409;
    code = "CONFLICT";
    details: Record<string, unknown> = {};
  }
  return {
    ...api,
    ApiError: MockApiError,
    errorMessage: (error: unknown) =>
      error instanceof Error ? error.message : "Something went wrong.",
  };
});

const pending: Template = {
  templateId: "t-1",
  lineageId: "l-1",
  name: "Refund draft",
  purpose: "Handle refund requests and send the decision letter.",
  version: 1,
  steps: [
    {
      id: "notice-1",
      name: "Notify the requester",
      type: "notification",
      description: "",
      config: {},
    },
  ],
  origin: "AI_DRAFTED",
  isActive: false,
  createdBy: "u-operator",
  createdAt: "2026-12-04T10:00:00Z",
  updatedAt: "2026-12-04T10:00:00Z",
  reviewStatus: "PENDING",
  reviewedBy: null,
  reviewComments: null,
  reviewedAt: null,
  reviews: [],
};

function renderPanel(
  canApprove = true,
  onChanged = vi.fn(),
  onEditTemplate = vi.fn(),
  onClose = vi.fn(),
) {
  return render(
    <TemplateReviewPanel
      templateId="t-1"
      canApprove={canApprove}
      canEdit
      onEditTemplate={onEditTemplate}
      onClose={onClose}
      onChanged={onChanged}
    />,
  );
}

beforeEach(() => {
  api.listTemplateVersions.mockResolvedValue([
    { ...pending, templateId: "t-2", version: 2, isActive: true },
    pending,
  ]);
});

describe("TemplateReviewPanel", () => {
  it("shows the draft, its review state and the version lineage", async () => {
    api.getTemplate.mockResolvedValue(pending);

    renderPanel();

    await screen.findByText("Refund draft");
    expect(screen.getAllByText("Pending review").length).toBeGreaterThan(0);
    expect(screen.getByText("AI drafted")).toBeInTheDocument();
    // C4.2: the reviewer sees the AI-drafted purpose before approval.
    expect(screen.getByText("Purpose")).toBeInTheDocument();
    expect(
      screen.getByText("Handle refund requests and send the decision letter."),
    ).toBeInTheDocument();
    expect(screen.getByText("Version history")).toBeInTheDocument();
    expect(screen.getByText("v2")).toBeInTheDocument();
    expect(screen.getByText("v1 (viewing)")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve draft" })).toBeInTheDocument();
  });

  it("approves a pending draft with comments and refreshes the parent", async () => {
    const onChanged = vi.fn();
    api.getTemplate.mockResolvedValue(pending);
    api.approveTemplate.mockResolvedValue({
      ...pending,
      reviewStatus: "APPROVED",
      isActive: true,
    });
    const user = userEvent.setup();

    renderPanel(true, onChanged);
    await screen.findByText("Refund draft");

    await user.type(
      screen.getByPlaceholderText("Approval comments (optional)"),
      "Looks auditable.",
    );
    await user.click(screen.getByRole("button", { name: "Approve draft" }));

    expect(api.approveTemplate).toHaveBeenCalledWith("t-1", "Looks auditable.");
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(onChanged.mock.calls[0][0]).toContain("approved and active");
  });

  it("requires a reason before rejecting and then records it", async () => {
    const onChanged = vi.fn();
    api.getTemplate.mockResolvedValue(pending);
    api.rejectTemplate.mockResolvedValue({
      ...pending,
      reviewStatus: "REJECTED",
      reviewComments: "Missing the approval step.",
    });
    const user = userEvent.setup();

    renderPanel(true, onChanged);
    await screen.findByText("Refund draft");

    await user.click(screen.getByRole("button", { name: "Reject draft" }));
    expect(screen.getByText("A rejection needs a reason.")).toBeInTheDocument();
    expect(api.rejectTemplate).not.toHaveBeenCalled();

    await user.type(
      screen.getByPlaceholderText("Reason for rejecting (required to reject)"),
      "Missing the approval step.",
    );
    await user.click(screen.getByRole("button", { name: "Reject draft" }));

    expect(api.rejectTemplate).toHaveBeenCalledWith("t-1", "Missing the approval step.");
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(onChanged.mock.calls[0][0]).toContain("rejected");
  });

  it("starts a new version from an approved template", async () => {
    const approved = { ...pending, reviewStatus: "APPROVED" as const, isActive: true };
    const onChanged = vi.fn();
    api.getTemplate.mockResolvedValue(approved);
    api.createTemplateVersion.mockResolvedValue({
      ...approved,
      templateId: "t-2",
      version: 2,
      basedOnVersion: 1,
      isActive: false,
    });
    const user = userEvent.setup();

    renderPanel(true, onChanged);
    await screen.findByText("Refund draft");

    await user.click(screen.getByRole("button", { name: "Create new version" }));

    expect(api.createTemplateVersion).toHaveBeenCalledWith("t-1");
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(onChanged.mock.calls[0][0]).toContain("Version 2");
  });

  it("opens the new version in the editor after creating it", async () => {
    const approved = { ...pending, reviewStatus: "APPROVED" as const, isActive: true };
    const onEditTemplate = vi.fn();
    api.getTemplate.mockResolvedValue(approved);
    api.createTemplateVersion.mockResolvedValue({
      ...approved,
      templateId: "t-2",
      version: 2,
      basedOnVersion: 1,
      reviewStatus: "PENDING",
      isActive: false,
    });
    const user = userEvent.setup();

    renderPanel(true, vi.fn(), onEditTemplate);
    await screen.findByText("Refund draft");

    await user.click(screen.getByRole("button", { name: "Create new version" }));

    await waitFor(() => expect(onEditTemplate).toHaveBeenCalledWith("t-2"));
  });

  it("offers Open in editor for a pending version", async () => {
    const onEditTemplate = vi.fn();
    api.getTemplate.mockResolvedValue(pending);
    const user = userEvent.setup();

    renderPanel(true, vi.fn(), onEditTemplate);
    await screen.findByText("Refund draft");

    await user.click(screen.getByRole("button", { name: "Open in editor" }));

    expect(onEditTemplate).toHaveBeenCalledWith("t-1");
  });

  it("closes when the backdrop is clicked, but not on a click inside", async () => {
    const onClose = vi.fn();
    api.getTemplate.mockResolvedValue(pending);
    const user = userEvent.setup();

    renderPanel(true, vi.fn(), vi.fn(), onClose);
    await screen.findByText("Refund draft");

    await user.click(screen.getByText("Steps (1)"));
    expect(onClose).not.toHaveBeenCalled();

    await user.click(screen.getByTestId("review-overlay"));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("shows each step as a simple row and opens the details on demand", async () => {
    const detailed: Template = {
      ...pending,
      steps: [
        {
          id: "doc-1",
          name: "Write the report",
          type: "document",
          description: "Builds the complaint letter.",
          config: {
            templateId: "CUSTOM_FORMAT",
            outputFormat: "DOCX",
            filenamePattern: "Document_{{name}}",
            instructions: "Use the facts from the request.",
            __outgoing: [{ toNodeId: "send-1" }],
          },
        },
      ],
    };
    api.getTemplate.mockResolvedValue(detailed);
    const user = userEvent.setup();

    renderPanel();
    await screen.findByText("Write the report");

    // The simple view greets the reviewer first: plain words, no JSON.
    expect(screen.getByText("Makes a document")).toBeInTheDocument();
    expect(screen.getByText("Builds the complaint letter.")).toBeInTheDocument();
    expect(screen.queryByText(/__outgoing/)).not.toBeInTheDocument();
    expect(screen.queryByText("File name")).not.toBeInTheDocument();
    expect(screen.queryByText("Technical details (JSON)")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Write the report/ }));

    expect(screen.getByText("File name")).toBeInTheDocument();
    // The old default pattern is explained, not shown as a dead token.
    expect(screen.getByText("Named from the request")).toBeInTheDocument();
    expect(screen.getByText("Built from the case data")).toBeInTheDocument();
    // Raw JSON stays one more click away, in its own closed dropdown.
    const technical = screen.getByText("Technical details (JSON)").closest("details");
    expect(technical).not.toBeNull();
    expect(technical?.open).toBe(false);
  });

  it("keeps an auditor read-only", async () => {
    api.getTemplate.mockResolvedValue(pending);

    renderPanel(false);

    await screen.findByText("Refund draft");
    expect(
      screen.getByText(/Only an admin or operator can approve this draft/),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Approve draft" }),
    ).not.toBeInTheDocument();
  });
});
