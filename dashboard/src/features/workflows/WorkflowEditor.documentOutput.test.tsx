import { fireEvent, render, screen, waitFor } from "@testing-library/react";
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

const reviewStep: WorkflowStep = {
  id: "review-1",
  name: "Check the request",
  type: "review",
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
  id: "review-2",
  name: "File the letter",
  type: "review",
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
    steps: [reviewStep, documentStep],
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
  it("shows a separate sequential output port next to the AI tool port", async () => {
    api.getTemplate.mockResolvedValue(template());
    renderEditor();

    await screen.findByText("Document Generator");
    expect(
      document.querySelector('[data-port-id="doc-1-output"]'),
    ).not.toBeNull();
    expect(
      document.querySelector('[data-port-id="doc-1-tool"]'),
    ).not.toBeNull();
  });

  it("connects the new output to a normal step and saves it in order", async () => {
    api.getTemplate.mockResolvedValue(template());
    api.updateTemplate.mockResolvedValue(template());
    const user = userEvent.setup();
    renderEditor();

    await screen.findByText("Document Generator");
    await user.click(screen.getByRole("button", { name: "Add node" }));
    await user.click(await screen.findByText("Human Review"));

    const output = document.querySelector('[data-port-id="doc-1-output"]');
    expect(output).not.toBeNull();
    const card = screen
      .getByText("Human Review")
      .closest("div[title]") as HTMLElement;
    const input = card.querySelector('[data-port-id$="-input"]');
    expect(input).not.toBeNull();

    fireEvent.mouseDown(output as Element);
    fireEvent.mouseUp(input as Element);

    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());

    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: WorkflowStep[];
    };
    expect(payload.steps.map((step) => step.type)).toEqual([
      "review",
      "document",
      "review",
    ]);
    const savedDoc = payload.steps[1];
    const outgoing = (savedDoc.config as { __outgoing?: { toNodeId: string }[] })
      .__outgoing;
    expect(outgoing).toHaveLength(1);
    expect(outgoing?.[0].toNodeId).toBe(payload.steps[2].id);
    expect(JSON.stringify(payload)).not.toContain(START_NODE_ID);
  });

  it("reloads a stored document-to-next wire in the same order", () => {
    const stored = template({
      steps: [
        reviewStep,
        {
          ...documentStep,
          config: {
            ...documentStep.config,
            __outgoing: [
              {
                fromNodeId: "doc-1",
                toNodeId: "review-2",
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
        (edge) => edge.fromNodeId === "doc-1" && edge.toNodeId === "review-2",
      ),
    ).toBe(true);
    const saved = stepsFromGraph(graph.nodes, graph.edges);
    expect(saved.map((step) => step.id)).toEqual([
      "review-1",
      "doc-1",
      "review-2",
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
      "review",
      "document",
    ]);
    const outgoing = (payload.steps[1].config as { __outgoing?: unknown[] })
      .__outgoing;
    expect(outgoing ?? []).toHaveLength(0);
    expect(JSON.stringify(payload)).not.toContain(START_NODE_ID);
  });
});
