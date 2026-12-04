import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { DocumentTemplate, DocumentsResponse } from "../../api/types";
import DocumentsView from "./DocumentsView";

const api = vi.hoisted(() => ({
  listDocuments: vi.fn(),
  uploadDocumentTemplate: vi.fn(),
  deleteDocumentTemplate: vi.fn(),
  downloadDocument: vi.fn(),
  testGenerateDocument: vi.fn(),
}));

vi.mock("../../api/client", () => ({
  ...api,
  errorMessage: (error: unknown) =>
    error instanceof Error ? error.message : "Something went wrong.",
}));

vi.mock("../../components/tour/useTour", () => ({
  useSectionTour: () => undefined,
}));

const template: DocumentTemplate = {
  id: "doc-1",
  kind: "template",
  name: "Invoice template",
  description: "Monthly invoices",
  scope: "PERSONAL",
  format: "DOCX",
  sizeBytes: 4096,
  originalFilename: "invoice.docx",
  placeholders: [{ key: "customer_name", label: "Customer", type: "string", hint: "" }],
  loops: [],
  placeholderCount: 1,
  hasLayoutBlueprint: false,
  createdBy: "u-operator",
  createdAt: "2026-12-04T10:00:00Z",
};

const library: DocumentsResponse = {
  workspaceTemplates: [],
  personalTemplates: [template],
  workspaceGenerated: [],
  personalGenerated: [],
  canManageWorkspace: false,
};

beforeEach(() => {
  api.listDocuments.mockResolvedValue(library);
});

describe("DocumentsView", () => {
  it("lists personal templates and opens the download route", async () => {
    const user = userEvent.setup();
    render(<DocumentsView />);

    await screen.findByText("Invoice template");
    expect(screen.getByText("Monthly invoices")).toBeInTheDocument();

    await user.click(screen.getByLabelText("Download Invoice template"));

    expect(api.downloadDocument).toHaveBeenCalledWith(
      "templates",
      "doc-1",
      "invoice.docx",
    );
  });

  it("uploads a template with its file and scope", async () => {
    api.uploadDocumentTemplate.mockResolvedValue({ ...template, id: "doc-2" });
    const user = userEvent.setup();
    const { container } = render(<DocumentsView />);
    await screen.findByText("Invoice template");

    await user.click(screen.getByRole("button", { name: "Upload template" }));
    const input = container.querySelector<HTMLInputElement>('input[type="file"]');
    expect(input).not.toBeNull();
    const file = new File(["PK"], "invoice.docx", {
      type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    });
    fireEvent.change(input as HTMLInputElement, { target: { files: [file] } });

    await user.click(screen.getByRole("button", { name: "Upload & detect fields" }));

    await waitFor(() =>
      expect(api.uploadDocumentTemplate).toHaveBeenCalledWith({
        file,
        scope: "PERSONAL",
        name: "invoice",
        description: undefined,
      }),
    );
    expect(await screen.findByText(/Uploaded Invoice template/)).toBeInTheDocument();
  });

  it("does not offer a workspace upload to a non-admin", async () => {
    const user = userEvent.setup();
    render(<DocumentsView />);
    await screen.findByText("Invoice template");

    await user.click(screen.getByRole("button", { name: "Upload template" }));
    const workspace = await screen.findByRole("button", { name: /Workspace \(admin\)/ });
    expect(workspace).toBeDisabled();
  });
});
