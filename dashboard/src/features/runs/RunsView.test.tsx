import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { IngressRequest, WorkflowInstance } from "../../api/types";
import { RunsView } from "./RunsView";

const api = vi.hoisted(() => ({
  listInstances: vi.fn(),
  listTemplates: vi.fn(),
  startInstance: vi.fn(),
  listIngressRequests: vi.fn(),
}));

vi.mock("../../api/client", () => ({
  ...api,
  errorMessage: (error: unknown) =>
    error instanceof Error ? error.message : "Something went wrong.",
}));

vi.mock("./RunDetail", () => ({ default: () => <div>run detail</div> }));

vi.mock("../../components/tour/useTour", () => ({
  useSectionTour: () => ({ replay: () => undefined }),
}));

function request(overrides: Partial<IngressRequest>): IngressRequest {
  return {
    id: "c-1",
    channel: "TELEGRAM",
    label: "Telegram",
    status: "COMPLETED",
    stage: null,
    stalled: false,
    retryAt: null,
    attempts: 1,
    outcome: "HANDLED",
    error: null,
    executionIds: [],
    intentLabel: null,
    receivedAt: new Date().toISOString(),
    updatedAt: new Date().toISOString(),
    completedAt: null,
    ...overrides,
  };
}

const run = {
  instanceId: "run-1-aaaaaaaa",
  templateName: "Annual Leave",
  templateVersion: 1,
  status: "PAUSED",
  currentStep: "gate_1",
  cursorIndex: 0,
  steps: [],
  createdAt: new Date().toISOString(),
} as unknown as WorkflowInstance;

function renderView() {
  return render(
    <RunsView
      openInstanceId={null}
      onOpenInstance={vi.fn()}
      canStart
      canRespond
      canCancel
    />,
  );
}

beforeEach(() => {
  Object.values(api).forEach((fn) => fn.mockReset());
  api.listInstances.mockResolvedValue([run]);
  api.listTemplates.mockResolvedValue([]);
});

describe("RunsView tabs", () => {
  it("opens on the runs list, not the requests", async () => {
    api.listIngressRequests.mockResolvedValue([request({ outcome: "NO_MATCH" })]);

    renderView();

    expect(await screen.findByText("Annual Leave")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /^Runs/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByTestId("incoming-requests")).not.toBeInTheDocument();
  });

  it("counts only requests that need attention on the badge", async () => {
    api.listIngressRequests.mockResolvedValue([
      request({ id: "c-1", status: "CLAIMED", stage: "DRAFTING" }),
      request({ id: "c-2", outcome: "NO_MATCH" }),
      request({ id: "c-3", executionIds: ["run-1-aaaaaaaa"] }),
      request({ id: "c-4", outcome: "BLOCKED_NOT_WHITELISTED" }),
    ]);

    renderView();

    const badge = await screen.findByTestId("requests-badge");
    expect(badge).toHaveTextContent("2");
    expect(within(screen.getByRole("tab", { name: /Requests/ })).getByTestId("requests-badge")).toBe(badge);
  });

  it("names the approval gate a paused run waits at", async () => {
    api.listIngressRequests.mockResolvedValue([]);
    renderView();

    await screen.findByText("Annual Leave");
    expect(screen.getByText("Approval gate 1")).toBeInTheDocument();
  });

  it("counts gates in the step position of a paused intake", async () => {
    api.listIngressRequests.mockResolvedValue([]);
    api.listInstances.mockResolvedValue([
      {
        ...run,
        currentStep: "intake-1",
        cursorIndex: 1,
        steps: [
          { id: "notice-1", name: "Notify the case", type: "notification", description: "" },
          { id: "intake-1", name: "Upload the letter", type: "intake", description: "" },
          { id: "send-1", name: "Send the outcome", type: "gmail", description: "" },
        ],
      },
    ]);

    renderView();

    await screen.findByText("Annual Leave");
    expect(
      screen.getByText("Step 3 of 5: Upload the letter"),
    ).toBeInTheDocument();
  });

  it("shows no badge when every request started a run", async () => {
    api.listIngressRequests.mockResolvedValue([request({ executionIds: ["run-1-aaaaaaaa"] })]);

    renderView();

    await screen.findByText("Annual Leave");
    expect(screen.queryByTestId("requests-badge")).not.toBeInTheDocument();
  });

  it("switches to the requests list", async () => {
    const user = userEvent.setup();
    api.listIngressRequests.mockResolvedValue([request({ outcome: "NO_MATCH" })]);

    renderView();
    await screen.findByText("Annual Leave");
    await user.click(screen.getByRole("tab", { name: /Requests/ }));

    expect(screen.getByTestId("incoming-requests")).toBeInTheDocument();
    expect(screen.getByText(/No template matched and the AI could not draft one/)).toBeInTheDocument();
    expect(screen.queryByText("Annual Leave")).not.toBeInTheDocument();
  });
});
