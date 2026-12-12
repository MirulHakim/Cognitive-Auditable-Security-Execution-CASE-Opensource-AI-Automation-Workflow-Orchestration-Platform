import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import NodeSettingsModal from "./NodeSettingsModal";
import type { CanvasNodeData } from "./nodes/TriggerNode";

function renderModal(node: CanvasNodeData) {
  render(
    <NodeSettingsModal
      node={node}
      onClose={vi.fn()}
      onUpdateConfig={vi.fn()}
    />,
  );
}

describe("Read a Folder settings", () => {
  it("shows no folder controls for a stored document_reader step", () => {
    renderModal({
      id: "reader-1",
      type: "document_reader",
      position: { x: 0, y: 0 },
      config: {
        folderPath: "/Shared/Documents",
        grantedFiles: ["policy.pdf"],
      },
    } as unknown as CanvasNodeData);

    expect(screen.queryByText(/Folder Access/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Grant Access/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Read a folder/i)).not.toBeInTheDocument();
  });

  it("shows no folder controls for a legacy connector-docs node", () => {
    renderModal({
      id: "docs-1",
      type: "connector-docs",
      position: { x: 0, y: 0 },
      config: {
        service: "docs",
        folderPath: "/Shared/Documents",
        grantedFiles: ["policy.pdf"],
      },
    } as unknown as CanvasNodeData);

    expect(screen.queryByText(/Folder Access/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Grant Access/i)).not.toBeInTheDocument();
  });
});
