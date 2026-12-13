import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import NodeSettingsModal from "./NodeSettingsModal";
import type { CanvasNodeData } from "./nodes/TriggerNode";

const api = vi.hoisted(() => ({
  uploadWorkflowAttachment: vi.fn(),
  listDocuments: vi.fn(),
  listWhitelist: vi.fn(),
}));

vi.mock("../../../../api/client", () => ({
  ...api,
  errorMessage: (error: unknown) =>
    error instanceof Error ? error.message : "Something went wrong.",
}));

const SAMPLE = {
  id: "0123456789abcdef0123456789abcdef.pdf",
  name: "sample.pdf",
  mimeType: "application/pdf",
  bytes: 2048,
};

function intakeNode(config: Record<string, unknown> = {}): CanvasNodeData {
  return {
    id: "intake-1",
    type: "intake",
    position: { x: 0, y: 0 },
    config: {
      acceptedFileTypes: ["pdf", "jpg", "jpeg", "png"],
      instruction: "Read the document.",
      ...config,
    },
  } as unknown as CanvasNodeData;
}

function renderModal(node: CanvasNodeData = intakeNode()) {
  const onUpdateConfig = vi.fn();
  render(
    <NodeSettingsModal
      node={node}
      onClose={vi.fn()}
      onUpdateConfig={onUpdateConfig}
    />,
  );
  return { onUpdateConfig };
}

function sampleInput(): HTMLInputElement {
  return screen.getByLabelText("Sample document") as HTMLInputElement;
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("File Intake sample document", () => {
  it("shows the optional prompt and can be skipped", () => {
    const { onUpdateConfig } = renderModal();

    expect(screen.getByText("Sample Document (Optional)")).toBeInTheDocument();
    expect(
      screen.getByText(/You can skip this and upload the actual document/),
    ).toBeInTheDocument();
    expect(screen.getByText(/Uploading is optional/)).toBeInTheDocument();
    expect(
      screen.getByText(/No sample uploaded/),
    ).toBeInTheDocument();
    expect(onUpdateConfig).not.toHaveBeenCalled();
    expect(api.uploadWorkflowAttachment).not.toHaveBeenCalled();
  });

  it("uploads a sample and stores only its metadata on this node", async () => {
    api.uploadWorkflowAttachment.mockResolvedValue(SAMPLE);
    const { onUpdateConfig } = renderModal();
    const user = userEvent.setup();

    await user.upload(
      sampleInput(),
      new File(["%PDF-1.4"], "sample.pdf", { type: "application/pdf" }),
    );

    await waitFor(() =>
      expect(onUpdateConfig).toHaveBeenCalledWith("intake-1", { sample: SAMPLE }),
    );
    expect(api.uploadWorkflowAttachment).toHaveBeenCalledTimes(1);
  });

  it("shows the filename and allows replacement", async () => {
    api.uploadWorkflowAttachment.mockResolvedValue({ ...SAMPLE, name: "new.pdf" });
    const { onUpdateConfig } = renderModal(intakeNode({ sample: SAMPLE }));
    const user = userEvent.setup();

    expect(screen.getByText("sample.pdf")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Replace sample" })).toBeInTheDocument();

    await user.upload(
      sampleInput(),
      new File(["%PDF-1.4"], "new.pdf", { type: "application/pdf" }),
    );

    await waitFor(() =>
      expect(onUpdateConfig).toHaveBeenCalledWith("intake-1", {
        sample: { ...SAMPLE, name: "new.pdf" },
      }),
    );
  });

  it("removes the sample without touching the rest of the config", async () => {
    const { onUpdateConfig } = renderModal(intakeNode({ sample: SAMPLE }));
    const user = userEvent.setup();

    await user.click(screen.getByTitle("Remove sample"));

    expect(onUpdateConfig).toHaveBeenCalledWith("intake-1", { sample: undefined });
  });

  it("rejects a file type the intake reader cannot read", () => {
    renderModal();

    fireEvent.change(sampleInput(), {
      target: {
        files: [
          new File(["x"], "notes.docx", {
            type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
          }),
        ],
      },
    });

    expect(screen.getByRole("alert")).toHaveTextContent("Upload a PDF, JPG or PNG file.");
    expect(api.uploadWorkflowAttachment).not.toHaveBeenCalled();
  });

  it("rejects an oversized sample before uploading", () => {
    renderModal();
    const big = new File(["x"], "big.pdf", { type: "application/pdf" });
    Object.defineProperty(big, "size", { value: 11 * 1024 * 1024 });

    fireEvent.change(sampleInput(), { target: { files: [big] } });

    expect(screen.getByRole("alert")).toHaveTextContent("10 MB or smaller");
    expect(api.uploadWorkflowAttachment).not.toHaveBeenCalled();
  });

  it("shows the server error when the upload is not allowed", async () => {
    api.uploadWorkflowAttachment.mockRejectedValue(
      new Error("You do not have permission to change templates."),
    );
    renderModal();
    const user = userEvent.setup();

    await user.upload(
      sampleInput(),
      new File(["%PDF-1.4"], "sample.pdf", { type: "application/pdf" }),
    );

    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(
        "You do not have permission to change templates.",
      ),
    );
  });

  it("does not show the sample section on another node type", () => {
    renderModal({
      id: "review-1",
      type: "review",
      position: { x: 0, y: 0 },
      config: {},
    } as unknown as CanvasNodeData);

    expect(screen.queryByText("Sample Document (Optional)")).not.toBeInTheDocument();
  });
});
