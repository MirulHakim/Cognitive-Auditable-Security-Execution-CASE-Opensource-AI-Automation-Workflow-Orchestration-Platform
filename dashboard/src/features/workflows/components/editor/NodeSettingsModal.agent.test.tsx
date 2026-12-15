import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import NodeSettingsModal from "./NodeSettingsModal";
import type { CanvasNodeData } from "./nodes/TriggerNode";

function renderAgent(type: string, config: Record<string, unknown>) {
  const onUpdateConfig = vi.fn();
  render(
    <NodeSettingsModal
      node={{ id: "ai-1", type, position: { x: 0, y: 0 }, config } as unknown as CanvasNodeData}
      onClose={vi.fn()}
      onUpdateConfig={onUpdateConfig}
    />,
  );
  return onUpdateConfig;
}

describe("AI step settings", () => {
  it.each(["agent-llm", "agent-tool-use"])("lets %s edit its instruction", (type) => {
    const onUpdateConfig = renderAgent(type, { instruction: "Summarise the case." });

    const field = screen.getByLabelText("Instruction");
    expect(field).toHaveValue("Summarise the case.");

    fireEvent.change(field, { target: { value: "Ringkaskan aduan ini." } });
    expect(onUpdateConfig).toHaveBeenCalledWith("ai-1", { instruction: "Ringkaskan aduan ini." });
  });

  it("warns when the instruction is empty", () => {
    renderAgent("agent-llm", { instruction: "" });
    expect(screen.getByText("This AI step needs an instruction.")).toBeInTheDocument();
  });

  it("offers no model or data-source field the server would ignore", () => {
    renderAgent("agent-llm", { instruction: "x", model: "gpt-4o", dataSource: "case_input" });
    // The old field labels, matched exactly: the node description and the
    // Workspace Settings hint also mention "AI model".
    expect(screen.queryByText("AI Model")).not.toBeInTheDocument();
    expect(screen.queryByText("Data Source Reference")).not.toBeInTheDocument();
  });

  it("keeps creativity between 0 and 1", () => {
    const onUpdateConfig = renderAgent("agent-llm", { instruction: "x", temperature: 0.2 });
    const field = screen.getByLabelText("Creativity");
    expect(field).toHaveValue(0.2);

    fireEvent.change(field, { target: { value: "5" } });
    expect(onUpdateConfig).toHaveBeenCalledWith("ai-1", { temperature: 1 });
  });
});
