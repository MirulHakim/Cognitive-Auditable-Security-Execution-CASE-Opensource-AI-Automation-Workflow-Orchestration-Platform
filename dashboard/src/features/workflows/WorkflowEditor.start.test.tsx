import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Template } from "../../api/types";
import { WorkflowEditor } from "./WorkflowEditor";

const api = vi.hoisted(() => ({
  createTemplate: vi.fn(),
  createTemplateVersion: vi.fn(),
  getTemplate: vi.fn(),
  startInstance: vi.fn(),
  updateTemplate: vi.fn(),
}));

vi.mock("../../api/client", () => ({
  ...api,
  ApiError: class MockApiError extends Error {},
  errorMessage: (error: unknown) =>
    error instanceof Error ? error.message : "Something went wrong.",
}));

vi.mock("../../components/tour/useTour", () => ({
  useSectionTour: () => ({ replay: () => undefined }),
}));

class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
(globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver =
  ResizeObserverStub;

function template(overrides: Partial<Template> = {}): Template {
  return {
    templateId: "t-1",
    lineageId: "l-1",
    name: "Frozen case",
    version: 1,
    steps: [
      {
        id: "notice-1",
        name: "Notify the case",
        type: "notification",
        description: "",
        config: {},
        position: { x: 80, y: 80 },
      },
    ],
    origin: "MANUAL",
    isActive: true,
    createdBy: "u-operator",
    createdAt: "2026-12-04T10:00:00Z",
    updatedAt: "2026-12-04T10:00:00Z",
    reviewStatus: "APPROVED",
    reviewedBy: "u-approver",
    reviewComments: "Reviewed.",
    reviewedAt: "2026-12-04T11:00:00Z",
    reviews: [],
    ...overrides,
  };
}

function renderEditor(props: { canStart?: boolean; onOpenRun?: (id: string) => void } = {}) {
  return render(
    <WorkflowEditor
      workflowId="t-1"
      onBack={vi.fn()}
      canStart={props.canStart ?? true}
      onOpenRun={props.onOpenRun}
    />,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("WorkflowEditor Start action", () => {
  it("starts an approved, active, saved workflow and opens the new run", async () => {
    api.getTemplate.mockResolvedValue(template());
    api.startInstance.mockResolvedValue({
      instance: { instanceId: "run-1", templateName: "Frozen case", status: "PAUSED" },
    });
    const onOpenRun = vi.fn();
    const user = userEvent.setup();

    renderEditor({ onOpenRun });

    const start = await screen.findByRole("button", { name: "Start workflow" });
    expect(start).toBeEnabled();
    await user.click(start);

    await waitFor(() => expect(api.startInstance).toHaveBeenCalledWith({ templateId: "t-1" }));
    await waitFor(() => expect(onOpenRun).toHaveBeenCalledWith("run-1"));
  });

  it("hides the action without workflow:start", async () => {
    api.getTemplate.mockResolvedValue(template());
    renderEditor({ canStart: false });

    // The sidebar also names the workflow, so wait for all matches.
    await screen.findAllByText("Frozen case");
    expect(screen.queryByRole("button", { name: "Start workflow" })).toBeNull();
  });

  it("hides the action for an unapproved workflow", async () => {
    // Active but not approved: this isolates the review-status condition.
    api.getTemplate.mockResolvedValue(
      template({ reviewStatus: "PENDING", isActive: true }),
    );
    renderEditor();

    // The sidebar also names the workflow, so wait for all matches.
    await screen.findAllByText("Frozen case");
    expect(screen.queryByRole("button", { name: "Start workflow" })).toBeNull();
  });

  it("hides the action for an inactive workflow", async () => {
    api.getTemplate.mockResolvedValue(template({ isActive: false }));
    renderEditor();

    // The sidebar also names the workflow, so wait for all matches.
    await screen.findAllByText("Frozen case");
    expect(screen.queryByRole("button", { name: "Start workflow" })).toBeNull();
  });

  it("disables the action while the editor has unsaved changes", async () => {
    api.getTemplate.mockResolvedValue(template());
    const user = userEvent.setup();

    renderEditor();

    const start = await screen.findByRole("button", { name: "Start workflow" });
    expect(start).toBeEnabled();

    // Adding a node marks the canvas dirty without touching the frozen template.
    await user.click(screen.getByRole("button", { name: "Add node" }));
    await user.click(await screen.findByText("AI Thinker"));

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Start workflow" })).toBeDisabled(),
    );
  });

  it("sends one request when Start is clicked twice quickly", async () => {
    api.getTemplate.mockResolvedValue(template());
    let resolveStart: (value: unknown) => void = () => undefined;
    api.startInstance.mockImplementation(
      () => new Promise((resolve) => {
        resolveStart = resolve;
      }),
    );
    const user = userEvent.setup();

    renderEditor();
    const start = await screen.findByRole("button", { name: "Start workflow" });

    await user.click(start);
    await user.click(start);
    expect(api.startInstance).toHaveBeenCalledTimes(1);

    resolveStart({
      instance: { instanceId: "run-1", templateName: "Frozen case", status: "PAUSED" },
    });
    await waitFor(() => expect(screen.getByText("Started Frozen case.")).toBeTruthy());
  });

  it("shows the busy label while the start request is in flight", async () => {
    api.getTemplate.mockResolvedValue(template());
    let resolveStart: (value: unknown) => void = () => undefined;
    api.startInstance.mockImplementation(
      () => new Promise((resolve) => {
        resolveStart = resolve;
      }),
    );
    const user = userEvent.setup();

    renderEditor();
    await user.click(await screen.findByRole("button", { name: "Start workflow" }));

    const busy = await screen.findByRole("button", { name: "Start workflow" });
    expect(busy).toBeDisabled();
    expect(busy.textContent).toContain("Starting");

    resolveStart({
      instance: { instanceId: "run-1", templateName: "Frozen case", status: "PAUSED" },
    });
    await waitFor(() => expect(busy).toBeEnabled());
  });

  it("shows the active run when the server refuses a duplicate start", async () => {
    api.getTemplate.mockResolvedValue(template());
    api.startInstance.mockRejectedValue(
      Object.assign(new Error("This operator already has an active run of this workflow."), {
        details: { activeInstanceId: "run-9", activeCount: 1, instanceStatus: "PAUSED" },
      }),
    );
    const onOpenRun = vi.fn();
    const user = userEvent.setup();

    renderEditor({ onOpenRun });

    await user.click(await screen.findByRole("button", { name: "Start workflow" }));

    expect(
      await screen.findByText("This operator already has an active run of this workflow."),
    ).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Open the active run" }));
    expect(onOpenRun).toHaveBeenCalledWith("run-9");
  });
});
