import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Template, WorkflowStep } from "../../api/types";
import {
  WorkflowEditor,
  graphFromTemplate,
  startConnectionIssue,
  stepsFromGraph,
} from "./WorkflowEditor";
import { START_NODE_ID } from "./components/editor/nodes/StartNode";
import { templateExportJson } from "./useWorkflowData";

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
  name: "Review the case",
  type: "review",
  description: "",
  config: {},
  position: { x: 80, y: 80 },
};

function template(overrides: Partial<Template> = {}): Template {
  return {
    templateId: "t-1",
    lineageId: "l-1",
    name: "Frozen case",
    version: 1,
    steps: [reviewStep],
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

function pending(overrides: Partial<Template> = {}): Template {
  return template({ reviewStatus: "PENDING", isActive: false, ...overrides });
}

function renderEditor() {
  return render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);
}

/** Drag a canvas card onto the trash with the zero-size jsdom rects. */
function dragToTrash(card: HTMLElement) {
  fireEvent.mouseDown(card, { clientX: 100, clientY: 100 });
  fireEvent.mouseMove(window, { clientX: 0, clientY: 0 });
  fireEvent.mouseUp(window, { clientX: 0, clientY: 0 });
}

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Start canvas card", () => {
  it("renders exactly one Start card with an output port and no input port", async () => {
    api.getTemplate.mockResolvedValue(template());
    renderEditor();

    await screen.findByText("Review the case");
    expect(screen.getAllByTestId("start-node")).toHaveLength(1);
    expect(
      document.querySelector('[data-port-id="__start__-output"]'),
    ).not.toBeNull();
    expect(
      document.querySelector('[data-port-id="__start__-input"]'),
    ).toBeNull();
  });

  it("is not offered again once the canvas has Start", async () => {
    api.getTemplate.mockResolvedValue(template());
    const user = userEvent.setup();
    renderEditor();

    await screen.findByText("Review the case");
    await user.click(screen.getByRole("button", { name: "Add node" }));

    expect(await screen.findByText("Node Library")).toBeInTheDocument();
    // A canvas has one Start, so the catalogue stops offering it.
    expect(
      screen.queryByText("Every run begins here. Add it first."),
    ).toBeNull();
  });

  it("starts a new canvas empty and adds Start from the node list", async () => {
    const user = userEvent.setup();
    render(<WorkflowEditor onBack={vi.fn()} />);

    expect(screen.queryByTestId("start-node")).toBeNull();
    await user.click(screen.getByRole("button", { name: /Add First Node/ }));
    await user.click(
      await screen.findByText("Every run begins here. Add it first."),
    );

    expect(screen.getAllByTestId("start-node")).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: "Add node" }));
    expect(await screen.findByText("Node Library")).toBeInTheDocument();
    expect(
      screen.queryByText("Every run begins here. Add it first."),
    ).toBeNull();
  });

  it("rebuilds Start → steps[0] on load and never stores it", async () => {
    const graph = graphFromTemplate(template());
    const start = graph.nodes[0];
    expect(start.id).toBe(START_NODE_ID);
    const entry = graph.edges.filter((edge) => edge.fromNodeId === START_NODE_ID);
    expect(entry).toHaveLength(1);
    expect(entry[0].toNodeId).toBe("review-1");

    const saved = stepsFromGraph(graph.nodes, graph.edges);
    expect(saved.map((step) => step.id)).toEqual(["review-1"]);
    expect(JSON.stringify(saved)).not.toContain(START_NODE_ID);
  });

  it("saves no Start step and no synthetic Start edge", async () => {
    api.getTemplate.mockResolvedValue(pending());
    api.updateTemplate.mockResolvedValue(pending());
    const user = userEvent.setup();
    renderEditor();

    await user.click(await screen.findByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());

    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: WorkflowStep[];
    };
    expect(payload.steps.map((step) => step.type)).toEqual(["review"]);
    expect(JSON.stringify(payload)).not.toContain(START_NODE_ID);
  });

  it("cannot be deleted through the trash, while a real step can", async () => {
    api.getTemplate.mockResolvedValue(template());
    renderEditor();

    await screen.findByText("Review the case");
    dragToTrash(screen.getByTestId("start-node"));
    expect(screen.getByTestId("start-node")).toBeInTheDocument();

    // Control: the same gesture removes a real card, so the guard is specific.
    const reviewCard = screen.getByText("Review the case").closest("div[title]");
    expect(reviewCard).not.toBeNull();
    dragToTrash(reviewCard as HTMLElement);
    expect(screen.queryByText("Review the case")).not.toBeInTheDocument();
  });

  it("does not open the node settings drawer", async () => {
    api.getTemplate.mockResolvedValue(template());
    renderEditor();

    await screen.findByText("Review the case");
    fireEvent.doubleClick(screen.getByTestId("start-node"));
    expect(screen.queryByText("Save Settings")).not.toBeInTheDocument();
  });

  it("refuses to save a Start-only canvas", async () => {
    api.getTemplate.mockResolvedValue(pending({ steps: [] }));
    const user = userEvent.setup();
    renderEditor();

    // A template with no steps loads empty; the user adds Start by hand.
    await user.click(await screen.findByRole("button", { name: /Add First Node/ }));
    await user.click(
      await screen.findByText("Every run begins here. Add it first."),
    );
    expect(screen.getByTestId("start-node")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(
      await screen.findByText("Add at least one real step before saving."),
    ).toBeInTheDocument();
    expect(api.updateTemplate).not.toHaveBeenCalled();
  });

  it("saves when Start connects straight to an AI step (no review needed)", async () => {
    const aiStep: WorkflowStep = {
      id: "ai-1",
      name: "Summarise",
      type: "llm_agent",
      description: "",
      config: { instruction: "Summarise." },
      position: { x: 80, y: 80 },
    };
    api.getTemplate.mockResolvedValue(pending({ steps: [aiStep] }));
    api.updateTemplate.mockResolvedValue(pending({ steps: [aiStep] }));
    const user = userEvent.setup();
    renderEditor();

    await screen.findByText("LLM Reasoner");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());
    const payload = api.updateTemplate.mock.calls[0][1] as { steps: WorkflowStep[] };
    expect(payload.steps[0].id).toBe("ai-1");
  });

  it("asks for Start → starter when the canvas has a starter", () => {
    const starter: WorkflowStep = {
      id: "mail-in",
      name: "Email Received",
      type: "trigger_email",
      description: "",
      config: {},
      position: { x: 0, y: 0 },
    };
    // Loaded with the review first, so Start points at the review, not the starter.
    const graph = graphFromTemplate(pending({ steps: [reviewStep, starter] }));
    expect(startConnectionIssue(graph.nodes, graph.edges)).toBe(
      "Connect Start to the starter (Email Received or Telegram Bot).",
    );

    const fixed = graph.edges.map((edge) =>
      edge.fromNodeId === START_NODE_ID ? { ...edge, toNodeId: "mail-in" } : edge,
    );
    expect(startConnectionIssue(graph.nodes, fixed)).toBeNull();
  });

  it("lets Start, and only Start, connect into a starter's input port", async () => {
    const starter: WorkflowStep = {
      id: "mail-in",
      name: "Email Received",
      type: "trigger_email",
      description: "",
      config: {},
      position: { x: 400, y: 80 },
    };
    api.getTemplate.mockResolvedValue(pending({ steps: [reviewStep, starter] }));
    renderEditor();
    await screen.findByText("Review the case");

    const input = document.querySelector('[data-port-id="mail-in-input"]');
    expect(input).not.toBeNull();

    // A step's wire is refused...
    fireEvent.mouseDown(document.querySelector('[data-port-id="review-1-output"]') as Element);
    fireEvent.mouseUp(input as Element);
    expect(
      await screen.findByText("Only Start can connect into a starter. A starter is always the first step."),
    ).toBeInTheDocument();

    // ...while Start's wire is accepted and replaces the old entry.
    fireEvent.mouseDown(document.querySelector('[data-port-id="__start__-output"]') as Element);
    fireEvent.mouseUp(input as Element);
    await waitFor(() =>
      expect(
        screen.queryByText("Only Start can connect into a starter. A starter is always the first step."),
      ).toBeNull(),
    );
  });

  it("keeps Start connected when a real step is added", async () => {
    api.getTemplate.mockResolvedValue(pending());
    api.updateTemplate.mockResolvedValue(pending());
    const user = userEvent.setup();
    renderEditor();

    await screen.findByText("Review the case");
    await user.click(screen.getByRole("button", { name: "Add node" }));
    await user.click(await screen.findByText("LLM Reasoner"));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());
    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: WorkflowStep[];
    };
    expect(payload.steps[0].id).toBe("review-1");
    expect(payload.steps.map((step) => step.id)).not.toContain(START_NODE_ID);
  });

  it("keeps Start but blocks the save after the first step is deleted, then accepts a rewired opening step", async () => {
    api.getTemplate.mockResolvedValue(pending());
    api.updateTemplate.mockResolvedValue(pending());
    const user = userEvent.setup();
    renderEditor();

    // Delete the only real step. Start stays, and its entry wire is removed
    // with the step; the editor never borrows another node as the entry.
    const reviewCard = (await screen.findByText("Review the case")).closest(
      "div[title]",
    );
    expect(reviewCard).not.toBeNull();
    dragToTrash(reviewCard as HTMLElement);
    expect(screen.queryByText("Review the case")).not.toBeInTheDocument();
    expect(screen.getByTestId("start-node")).toBeInTheDocument();

    // With no real step left, the existing step-count rule reports it; the
    // Start connection cannot be valid on its own.
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText("Add at least one real step before saving."),
    ).toBeInTheDocument();
    expect(api.updateTemplate).not.toHaveBeenCalled();

    // A new node is never wired to Start on its own, even when it could open a
    // plan. The entry error stays until the user connects it by hand.
    await user.click(screen.getByRole("button", { name: "Add node" }));
    await user.click(await screen.findByText("LLM Reasoner"));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateTemplate).not.toHaveBeenCalled();
    expect(
      await screen.findByText("Connect the Start card to the first step."),
    ).toBeInTheDocument();

    // Correct it the way the canvas allows: drag Start's output to the new
    // step's input port. Any step may open the workflow; now it saves.
    const output = document.querySelector('[data-port-id="__start__-output"]');
    expect(output).not.toBeNull();
    const input = (screen.getByText("LLM Reasoner").closest("div[title]") as HTMLElement)
      .querySelector('[data-port-id$="-input"]');
    expect(input).not.toBeNull();
    fireEvent.mouseDown(output as Element);
    fireEvent.mouseUp(input as Element);

    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());
    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: WorkflowStep[];
    };
    expect(payload.steps[0].type).toBe("llm_agent");
    expect(payload.steps[0].id).not.toBe(START_NODE_ID);
    expect(JSON.stringify(payload)).not.toContain(START_NODE_ID);
  });

  it("orders the Start target first even when another root is further left", () => {
    const left: WorkflowStep = {
      ...reviewStep,
      id: "db-1",
      name: "Look up",
      type: "db_query",
      position: { x: 0, y: 0 },
    };
    const right: WorkflowStep = { ...reviewStep, position: { x: 600, y: 0 } };
    const graph = graphFromTemplate(pending({ steps: [left, right] }));
    // Pretend the stored array opens elsewhere and Start names `right`.
    const edges = graph.edges.map((edge) => ({
      ...edge,
      toNodeId: "review-1",
    }));
    const saved = stepsFromGraph(graph.nodes, edges);
    expect(saved[0].id).toBe("review-1");
  });

  it("finds no start issue for a valid entry and names a missing one", () => {
    const graph = graphFromTemplate(pending());
    expect(startConnectionIssue(graph.nodes, graph.edges)).toBeNull();

    const broken = graph.edges.filter(
      (edge) => edge.fromNodeId !== START_NODE_ID,
    );
    expect(startConnectionIssue(graph.nodes, broken)).toBe(
      "Connect the Start card to the first step.",
    );

    // Steps without any Start card: point the user at the node list.
    const withoutStart = graph.nodes.filter((node) => node.id !== START_NODE_ID);
    expect(startConnectionIssue(withoutStart, broken)).toBe(
      "Add a Start node from the node list and connect it to the first step.",
    );
  });

  it("exports no Start step or synthetic edge", () => {
    const exported = templateExportJson(template());
    expect(exported).not.toContain(START_NODE_ID);
    expect(JSON.parse(exported).steps).toHaveLength(1);
  });
});
