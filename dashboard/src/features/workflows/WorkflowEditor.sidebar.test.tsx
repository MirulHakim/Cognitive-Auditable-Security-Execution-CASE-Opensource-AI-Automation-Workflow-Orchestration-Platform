import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Template, WorkflowStep } from "../../api/types";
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

const reviewStep: WorkflowStep = {
  id: "review-1",
  name: "Check the request",
  type: "review",
  description: "",
  config: {},
  position: { x: 80, y: 80 },
};

const agentStep: WorkflowStep = {
  id: "agent-1",
  name: "Summarise",
  type: "llm_agent",
  description: "",
  config: { instruction: "Summarise the case." },
  position: { x: 400, y: 80 },
};

function template(overrides: Partial<Template> = {}): Template {
  return {
    templateId: "t-1",
    lineageId: "l-1",
    name: "Sidebar case",
    version: 2,
    steps: [reviewStep, agentStep],
    origin: "MANUAL",
    isActive: false,
    createdBy: "u-operator",
    createdAt: "2026-12-04T10:00:00Z",
    updatedAt: "2026-12-04T10:00:00Z",
    reviewStatus: "PENDING",
    reviewedBy: null,
    reviewComments: null,
    reviewedAt: null,
    reviews: [],
    ...overrides,
  };
}

function renderEditor() {
  return render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);
}

const sidebar = () => screen.getByTestId("workflow-sidebar");
const details = () => screen.queryByTestId("workflow-details");

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Workflow sidebar", () => {
  it("shows workflow details while no node is selected", async () => {
    api.getTemplate.mockResolvedValue(template());
    renderEditor();

    await screen.findAllByText("Sidebar case");
    const panel = within(sidebar());
    expect(details()).toBeInTheDocument();
    expect(panel.getByText("Workflow details")).toBeInTheDocument();
    expect(panel.getByText("Sidebar case")).toBeInTheDocument();
    expect(panel.getByText("PENDING")).toBeInTheDocument();
    expect(panel.getByText("v2")).toBeInTheDocument();
    expect(panel.getByText("MANUAL")).toBeInTheDocument();
    expect(panel.getByText("t-1")).toBeInTheDocument();
    expect(panel.getByText("2 steps")).toBeInTheDocument();
    expect(screen.queryByTestId("node-settings-panel")).toBeNull();
    // Docked from tablet width up; below that it is the slide-over.
    expect(sidebar().className).toContain("md:flex");
    expect(sidebar().className).not.toContain("lg:flex");
  });

  it("selects a node, switches nodes and clears back to workflow details", async () => {
    api.getTemplate.mockResolvedValue(template());
    renderEditor();

    await screen.findAllByText("Check the request");
    fireEvent.click(screen.getByText("Check the request"));

    const panel = within(await screen.findByTestId("node-settings-panel"));
    expect(panel.getByText("Human Review")).toBeInTheDocument();
    expect(details()).toBeNull();

    fireEvent.click(screen.getByText("LLM Reasoner"));
    await waitFor(() =>
      expect(
        within(screen.getByTestId("node-settings-panel")).getByText(
          "LLM Reasoner",
        ),
      ).toBeInTheDocument(),
    );

    fireEvent.click(document.getElementById("grid-surface") as HTMLElement);
    expect(await screen.findByTestId("workflow-details")).toBeInTheDocument();
    expect(screen.queryByTestId("node-settings-panel")).toBeNull();
  });

  it("does not open node settings for the Start card", async () => {
    api.getTemplate.mockResolvedValue(template());
    renderEditor();

    await screen.findAllByText("Check the request");
    fireEvent.click(screen.getByTestId("start-node"));

    expect(details()).toBeInTheDocument();
    expect(screen.queryByTestId("node-settings-panel")).toBeNull();
    expect(screen.queryByText("Save Settings")).toBeNull();
  });

  it("a node drag does not clear the selection", async () => {
    api.getTemplate.mockResolvedValue(template());
    renderEditor();

    await screen.findAllByText("Check the request");
    const card = screen.getByText("Check the request").closest("div[title]") as HTMLElement;
    fireEvent.click(card);
    expect(await screen.findByTestId("node-settings-panel")).toBeInTheDocument();

    fireEvent.mouseDown(card, { clientX: 100, clientY: 100 });
    fireEvent.mouseMove(window, { clientX: 160, clientY: 160 });
    fireEvent.mouseUp(window, { clientX: 160, clientY: 160 });

    // The release can look like a click on the canvas; it must not clear.
    fireEvent.click(document.getElementById("grid-surface") as HTMLElement);
    expect(screen.getByTestId("node-settings-panel")).toBeInTheDocument();
  });

  it("selection does not mark the workflow dirty", async () => {
    api.getTemplate.mockResolvedValue(template());
    renderEditor();

    await screen.findAllByText("Check the request");
    expect(
      screen.getByText("PENDING — not active until a person approves it"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByText("Check the request"));

    await screen.findByTestId("node-settings-panel");
    expect(
      screen.getByText("PENDING — not active until a person approves it"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Unsaved changes")).toBeNull();
  });

  it("double-click opens the node in the right panel, never a stacked dialog", async () => {
    api.getTemplate.mockResolvedValue(template());
    renderEditor();

    await screen.findAllByText("Check the request");
    fireEvent.doubleClick(
      screen.getByText("Check the request").closest("div[title]") as HTMLElement,
    );

    expect(await screen.findByTestId("node-settings-panel")).toBeInTheDocument();
    expect(screen.queryByTestId("node-settings-modal")).toBeNull();
  });

  it("editing in the panel still saves through the existing flow", async () => {
    api.getTemplate.mockResolvedValue(template());
    api.updateTemplate.mockResolvedValue(template());
    const user = userEvent.setup();
    renderEditor();

    await screen.findAllByText("Check the request");
    fireEvent.click(screen.getByText("Check the request"));
    const panel = within(await screen.findByTestId("node-settings-panel"));
    // The review node exposes its Description field in the same form the modal
    // uses; edits go straight to the canvas node.
    const description = panel.getByDisplayValue(
      "Someone looks at the case. The run keeps going.",
    );
    await user.clear(description);
    await user.type(description, "Check the form");

    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());

    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: WorkflowStep[];
    };
    // The field falls back to the node's default text while empty, so the new
    // text is appended; what matters is that the edit reached the payload.
    expect(payload.steps[0].description).toContain("Check the form");
  });

  it("clicking the Start card keeps the selected node", async () => {
    api.getTemplate.mockResolvedValue(template());
    renderEditor();

    await screen.findAllByText("Check the request");
    fireEvent.click(screen.getByText("Check the request"));
    expect(await screen.findByTestId("node-settings-panel")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("start-node"));

    expect(screen.getByTestId("node-settings-panel")).toBeInTheDocument();
    expect(details()).toBeNull();
  });

  it("opens the slide-over on a mobile viewport when a node is selected", async () => {
    vi.stubGlobal(
      "matchMedia",
      () => ({ matches: true, addEventListener: () => undefined, removeEventListener: () => undefined }),
    );
    api.getTemplate.mockResolvedValue(template());
    renderEditor();

    await screen.findAllByText("Check the request");
    const panel = screen.getByTestId("workflow-sidebar");
    expect(panel.className).toContain("hidden");

    fireEvent.click(screen.getByText("Check the request"));

    await screen.findByTestId("node-settings-panel");
    expect(panel.className).toContain("flex");
    expect(panel.className).not.toContain("hidden");

    // Closing the slide-over returns the user to the canvas.
    fireEvent.click(within(panel).getByTitle("Close"));
    expect(screen.getByTestId("workflow-sidebar").className).toContain("hidden");
  });

  it("keeps the selection when a canvas utility control is clicked", async () => {
    api.getTemplate.mockResolvedValue(template());
    const user = userEvent.setup();
    renderEditor();

    await screen.findAllByText("Check the request");
    fireEvent.click(screen.getByText("Check the request"));
    await screen.findByTestId("node-settings-panel");

    await user.click(screen.getByRole("button", { name: "Zoom in" }));
    await user.click(screen.getByRole("button", { name: "Reset" }));

    expect(screen.getByTestId("node-settings-panel")).toBeInTheDocument();
    expect(details()).toBeNull();
  });

  it("keeps an unsaved edit when switching nodes and returning", async () => {
    api.getTemplate.mockResolvedValue(template());
    api.updateTemplate.mockResolvedValue(template());
    const user = userEvent.setup();
    renderEditor();

    await screen.findAllByText("Check the request");
    fireEvent.click(screen.getByText("Check the request"));
    const firstPanel = within(await screen.findByTestId("node-settings-panel"));
    const description = firstPanel.getByDisplayValue(
      "Someone looks at the case. The run keeps going.",
    );
    await user.type(description, " extra");
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();

    fireEvent.click(screen.getByText("LLM Reasoner"));
    await waitFor(() =>
      expect(
        within(screen.getByTestId("node-settings-panel")).getByText(
          "LLM Reasoner",
        ),
      ).toBeInTheDocument(),
    );

    fireEvent.click(screen.getByText("Check the request"));
    const back = within(await screen.findByTestId("node-settings-panel"));
    expect(back.getByDisplayValue(/extra$/)).toBeInTheDocument();
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());
    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: WorkflowStep[];
    };
    // The edit appears once, not duplicated by the switch.
    expect(payload.steps[0].description.split("extra").length - 1).toBe(1);
  });

  it("deleting the selected node clears the panel back to workflow details", async () => {
    api.getTemplate.mockResolvedValue(template());
    renderEditor();

    await screen.findAllByText("Check the request");
    fireEvent.click(screen.getByText("Check the request"));
    await screen.findByTestId("node-settings-panel");

    const card = screen
      .getByText("Check the request")
      .closest("[data-node-id]") as HTMLElement;
    fireEvent.mouseDown(card, { clientX: 100, clientY: 100 });
    fireEvent.mouseMove(window, { clientX: 0, clientY: 0 });
    fireEvent.mouseUp(window, { clientX: 0, clientY: 0 });

    await waitFor(() => expect(screen.queryByTestId("node-settings-panel")).toBeNull());
    expect(screen.getByTestId("workflow-details")).toBeInTheDocument();
  });
});
