import { render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Template, WorkflowStep } from "../../api/types";
import { graphFromTemplate, stepsFromGraph } from "./WorkflowEditor";
import { ManualStepNode } from "./components/editor/nodes/ManualStepNode";

class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
(globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver =
  ResizeObserverStub;

function step(id: string, type: WorkflowStep["type"], x: number, config: Record<string, unknown> = {}): WorkflowStep {
  return { id, name: id, type, description: "", config, position: { x, y: 0 } };
}

function template(steps: WorkflowStep[]): Pick<Template, "steps"> {
  return { steps };
}

describe("File intake under an AI step", () => {
  it("has only a top port, no side ports", () => {
    render(
      <ManualStepNode
        node={{ id: "in-1", type: "intake", position: { x: 0, y: 0 }, config: {} }}
        scale={1}
        onUpdatePosition={vi.fn()}
        onStartConnection={vi.fn()}
      />,
    );
    expect(document.querySelector('[data-port-id="in-1-tool"]')).not.toBeNull();
    expect(document.querySelector('[data-port-id="in-1-input"]')).toBeNull();
    expect(document.querySelector('[data-port-id="in-1-output"]')).toBeNull();
  });

  it("keeps side ports on other manual steps", () => {
    render(
      <ManualStepNode
        node={{ id: "rv-1", type: "notification", position: { x: 0, y: 0 }, config: {} }}
        scale={1}
        onUpdatePosition={vi.fn()}
        onStartConnection={vi.fn()}
      />,
    );
    expect(document.querySelector('[data-port-id="rv-1-input"]')).not.toBeNull();
    expect(document.querySelector('[data-port-id="rv-1-tool"]')).toBeNull();
  });

  it("stores the wire as intake → AI from either end, and runs the intake first", () => {
    // Drawn from the AI's left port down to the intake: the reverse direction.
    const ai = step("ai-1", "llm_agent", 300, {
      instruction: "Read it.",
      __outgoing: [
        { fromNodeId: "ai-1", fromPort: "data", toNodeId: "in-1", toPort: "tool" },
        { fromNodeId: "ai-1", fromPort: "output", toNodeId: "mail-1", toPort: "input" },
      ],
    });
    const notice = step("rv-1", "notification", 0, {
      __outgoing: [{ fromNodeId: "rv-1", fromPort: "output", toNodeId: "ai-1", toPort: "input" }],
    });
    const intake = step("in-1", "intake", 600, { acceptedFileTypes: ["pdf"] });
    const mail = step("mail-1", "gmail", 900);

    const graph = graphFromTemplate(template([notice, ai, intake, mail]));
    const wire = graph.edges.find((edge) => edge.toNodeId === "ai-1" && edge.toPort === "data");
    expect(wire).toMatchObject({ fromNodeId: "in-1", fromPort: "tool" });

    const saved = stepsFromGraph(graph.nodes, graph.edges);
    expect(saved.map((item) => item.id)).toEqual(["rv-1", "in-1", "ai-1", "mail-1"]);
  });

  it("saves every readable format, whatever the step held before", () => {
    const graph = graphFromTemplate(
      template([step("in-1", "intake", 0, { acceptedFileTypes: ["pdf"] })]),
    );
    const [saved] = stepsFromGraph(graph.nodes, graph.edges);
    expect(saved.acceptedFileTypes).toEqual([
      "pdf",
      "docx",
      "xlsx",
      "txt",
      "csv",
      "jpg",
      "jpeg",
      "png",
    ]);
  });
});
