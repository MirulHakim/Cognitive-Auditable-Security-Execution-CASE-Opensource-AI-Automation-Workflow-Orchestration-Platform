import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Template, WorkflowStep } from "../../api/types";
import {
  WorkflowEditor,
  graphFromTemplate,
  stepsFromGraph,
} from "./WorkflowEditor";
import { START_NODE_ID } from "./components/editor/nodes/StartNode";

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

const noticeStep: WorkflowStep = {
  id: "notice-1",
  name: "Notify the case",
  type: "notification",
  description: "",
  config: {},
  position: { x: 80, y: 80 },
};

const documentStep: WorkflowStep = {
  id: "doc-1",
  name: "Write the letter",
  type: "document",
  description: "",
  config: {
    templateId: "CUSTOM_FORMAT",
    title: "Decision letter",
    outputFormat: "DOCX",
    outputScope: "PERSONAL",
  },
  position: { x: 360, y: 80 },
};

const nextStep: WorkflowStep = {
  id: "notice-2",
  name: "Notify the requester",
  type: "notification",
  description: "",
  config: {},
  position: { x: 680, y: 80 },
};

function template(overrides: Partial<Template> = {}): Template {
  return {
    templateId: "t-1",
    lineageId: "l-1",
    name: "Document chain",
    version: 1,
    steps: [noticeStep, documentStep],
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

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Document Generator ports", () => {
  it("has only the top tool port, no side port", async () => {
    api.getTemplate.mockResolvedValue(template());
    renderEditor();

    await screen.findByText("Document Generator");
    expect(document.querySelector('[data-port-id="doc-1-output"]')).toBeNull();
    expect(
      document.querySelector('[data-port-id="doc-1-tool"]'),
    ).not.toBeNull();
  });

  it("makes the document before a Gmail send that sits further left", () => {
    // Notify → AI; the AI's right port holds the Document Generator, and the
    // run carries on from the AI to Gmail. Gmail is drawn left of the document.
    const nodes = [
      { id: "notice-1", type: "notification", position: { x: 0, y: 0 }, config: {} },
      { id: "ai-1", type: "agent-llm", position: { x: 300, y: 0 }, config: { instruction: "Write it." } },
      { id: "gmail-1", type: "connector-gmail", position: { x: 400, y: 0 }, config: {} },
      { id: "doc-1", type: "document-generator", position: { x: 600, y: 200 }, config: {} },
    ];
    const edges = [
      { id: "e1", fromNodeId: "notice-1", fromPort: "output", toNodeId: "ai-1", toPort: "input", color: "", timestamp: 1 },
      { id: "e2", fromNodeId: "ai-1", fromPort: "gen", toNodeId: "doc-1", toPort: "tool", color: "", timestamp: 2 },
      { id: "e3", fromNodeId: "ai-1", fromPort: "output", toNodeId: "gmail-1", toPort: "input", color: "", timestamp: 3 },
    ];
    expect(stepsFromGraph(nodes, edges).map((step) => step.id)).toEqual([
      "notice-1",
      "ai-1",
      "doc-1",
      "gmail-1",
    ]);
  });

  // Workflows saved while the side port existed keep their wire and order.
  it("reloads a stored document-to-next wire in the same order", () => {
    const stored = template({
      steps: [
        noticeStep,
        {
          ...documentStep,
          config: {
            ...documentStep.config,
            __outgoing: [
              {
                fromNodeId: "doc-1",
                toNodeId: "notice-2",
                fromPort: "output",
                toPort: "input",
                color: "var(--success)",
                timestamp: 1,
              },
            ],
          },
        },
        nextStep,
      ],
    });

    const graph = graphFromTemplate(stored);
    expect(
      graph.edges.some(
        (edge) => edge.fromNodeId === "doc-1" && edge.toNodeId === "notice-2",
      ),
    ).toBe(true);
    const saved = stepsFromGraph(graph.nodes, graph.edges);
    expect(saved.map((step) => step.id)).toEqual([
      "notice-1",
      "doc-1",
      "notice-2",
    ]);
  });

  it("lets the document node stay the final step without a wire", async () => {
    api.getTemplate.mockResolvedValue(template());
    api.updateTemplate.mockResolvedValue(template());
    const user = userEvent.setup();
    renderEditor();

    await screen.findByText("Document Generator");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());

    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: WorkflowStep[];
    };
    expect(payload.steps.map((step) => step.type)).toEqual([
      "notification",
      "document",
    ]);
    const outgoing = (payload.steps[1].config as { __outgoing?: unknown[] })
      .__outgoing;
    expect(outgoing ?? []).toHaveLength(0);
    expect(JSON.stringify(payload)).not.toContain(START_NODE_ID);
  });
});
