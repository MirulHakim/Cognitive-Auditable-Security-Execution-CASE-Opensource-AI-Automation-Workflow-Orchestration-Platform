import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import WorkflowsView from "./WorkflowsView";
import { useWorkflowData } from "./useWorkflowData";
import { generateTemplate } from "../../api/client";

vi.mock("./useWorkflowData", () => ({
  useWorkflowData: vi.fn(),
}));

vi.mock("../../context/SessionContext", () => ({
  useSession: () => ({
    member: { id: "u-1" },
    permissions: ["template:generate", "template:read"],
    profile: null,
    loading: false,
    error: null,
    signOut: vi.fn(),
    refresh: vi.fn(),
    refreshProfile: vi.fn(),
    can: (permission: string) =>
      permission === "template:generate" || permission === "template:read",
  }),
}));

vi.mock("../../components/tour/useTour", () => ({
  useSectionTour: () => ({ replay: vi.fn() }),
}));

vi.mock("../../api/client", () => ({
  generateTemplate: vi.fn(),
  generateErrorMessage: (error: unknown) =>
    error instanceof Error ? error.message : "Generation failed.",
  errorMessage: (error: unknown) =>
    error instanceof Error ? error.message : "Something went wrong.",
}));

function mockData() {
  vi.mocked(useWorkflowData).mockReturnValue({
    templates: [],
    archivedTemplates: [],
    instances: [],
    members: [],
    rows: [],
    archivedRows: [],
    loading: false,
    error: null,
    notice: null,
    setNotice: vi.fn(),
    setError: vi.fn(),
    refresh: vi.fn(),
    toggleActive: vi.fn(),
    rename: vi.fn(),
    duplicate: vi.fn(),
    remove: vi.fn(),
    archive: vi.fn(),
    permanentDelete: vi.fn(),
    exportJson: vi.fn(),
    byId: () => undefined,
  });
}

function openGenerator() {
  render(<WorkflowsView onOpenBuilder={vi.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: /generate with ai/i }));
  return screen.getByPlaceholderText(/A maintenance complaint workflow/i);
}

describe("WorkflowsView Generate with AI guard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockData();
  });

  it("recovers after an empty submit and generates on the next valid submit", async () => {
    const generate = vi.mocked(generateTemplate);
    generate.mockResolvedValue({
      kind: "template",
      template: { templateId: "t-new", name: "Draft" } as never,
    });
    const user = userEvent.setup();
    const textbox = openGenerator();

    // An empty submit must show guidance, not lock the button.
    await user.click(screen.getByRole("button", { name: /^send$/i }));
    expect(generate).not.toHaveBeenCalled();
    expect(screen.getByText(/I need a bit more detail/i)).toBeInTheDocument();

    await user.type(textbox, "Review a refund request and notify the applicant by email.");
    const send = screen.getByRole("button", { name: /^send$/i });
    expect(send).not.toBeDisabled();
    await user.click(send);

    await waitFor(() => expect(generate).toHaveBeenCalledTimes(1));
    expect(generate.mock.calls[0][0]).toContain("Review a refund request");
  });

  it("resets the loading state after a failure and allows a retry", async () => {
    const generate = vi.mocked(generateTemplate);
    generate.mockRejectedValueOnce(new Error("The AI service is not reachable."));
    generate.mockResolvedValueOnce({
      kind: "template",
      template: { templateId: "t-new", name: "Draft" } as never,
    });
    const user = userEvent.setup();
    const textbox = openGenerator();
    await user.type(textbox, "Review a refund request and notify the applicant by email.");

    await user.click(screen.getByRole("button", { name: /^send$/i }));
    await waitFor(() =>
      expect(screen.getByText("The AI service is not reachable.")).toBeInTheDocument(),
    );
    const send = screen.getByRole("button", { name: /^send$/i });
    expect(send).not.toBeDisabled();

    await user.click(send);
    await waitFor(() => expect(generate).toHaveBeenCalledTimes(2));
  });

  it("sends one request when Send is clicked twice in a row", async () => {
    let finish: (value: unknown) => void = () => undefined;
    const generate = vi.mocked(generateTemplate);
    generate.mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }) as never,
    );
    const user = userEvent.setup();
    const textbox = openGenerator();
    await user.type(textbox, "Review a refund request and notify the applicant by email.");

    const send = screen.getByRole("button", { name: /^send$/i });
    fireEvent.click(send);
    fireEvent.click(send);

    expect(generate).toHaveBeenCalledTimes(1);
    finish({ kind: "clarification", question: "Which team approves?" });
    await waitFor(() => expect(send).not.toBeDisabled());
  });
});
