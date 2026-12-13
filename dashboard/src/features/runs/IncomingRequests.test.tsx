import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { IngressRequest } from "../../api/types";
import { IncomingRequests } from "./IncomingRequests";

const api = vi.hoisted(() => ({ listIngressRequests: vi.fn() }));

vi.mock("../../api/client", () => ({
  ...api,
  errorMessage: (error: unknown) =>
    error instanceof Error ? error.message : "Something went wrong.",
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

beforeEach(() => {
  api.listIngressRequests.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("IncomingRequests", () => {
  it("shows a request that is still being drafted, before any run exists", async () => {
    api.listIngressRequests.mockResolvedValue([
      request({ status: "CLAIMED", stage: "DRAFTING", intentLabel: "leave_request" }),
    ]);

    render(<IncomingRequests onOpenInstance={vi.fn()} />);

    expect(
      await screen.findByText(/No template matched. The AI is drafting a new one/),
    ).toBeInTheDocument();
    expect(screen.getByText(/Telegram · leave request/)).toBeInTheDocument();
  });

  it("says when a request is taking longer than expected", async () => {
    api.listIngressRequests.mockResolvedValue([
      request({ status: "CLAIMED", stage: "DRAFTING", stalled: true, retryAt: new Date().toISOString() }),
    ]);

    render(<IncomingRequests onOpenInstance={vi.fn()} />);

    expect(await screen.findByText(/Taking longer than expected/)).toBeInTheDocument();
  });

  it("opens the run a request started", async () => {
    const onOpen = vi.fn();
    const user = userEvent.setup();
    api.listIngressRequests.mockResolvedValue([
      request({ executionIds: ["run-1"] }),
    ]);

    render(<IncomingRequests onOpenInstance={onOpen} />);
    await screen.findByText(/Run started, waiting at Gate 1/);
    await user.click(screen.getByRole("button", { name: /Open/ }));

    expect(onOpen).toHaveBeenCalledWith("run-1");
  });

  it("does not stay silent when nothing could be started", async () => {
    api.listIngressRequests.mockResolvedValue([
      request({ id: "c-1", outcome: "NO_MATCH" }),
      request({ id: "c-2", outcome: "BLOCKED_NOT_WHITELISTED" }),
      request({ id: "c-3", status: "DEAD_LETTER", attempts: 3, error: "HANDLER_FAILED" }),
    ]);

    render(<IncomingRequests onOpenInstance={vi.fn()} />);

    expect(
      await screen.findByText(/No template matched and the AI could not draft one/),
    ).toBeInTheDocument();
    expect(screen.getByText(/Not processed: the sender is not on the whitelist/)).toBeInTheDocument();
    expect(screen.getByText(/Gave up after 3 attempts \(HANDLER_FAILED\)/)).toBeInTheDocument();
  });

  it("shows nothing when there are no inbound requests", async () => {
    api.listIngressRequests.mockResolvedValue([]);

    render(<IncomingRequests onOpenInstance={vi.fn()} />);

    await act(async () => {});
    expect(screen.queryByTestId("incoming-requests")).not.toBeInTheDocument();
  });

  it("refreshes the runs list once a processing request finishes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const onSettled = vi.fn();
    api.listIngressRequests
      .mockResolvedValueOnce([request({ status: "CLAIMED", stage: "CLASSIFYING" })])
      .mockResolvedValue([request({ executionIds: ["run-1"] })]);

    render(<IncomingRequests onOpenInstance={vi.fn()} onSettled={onSettled} />);
    await screen.findByText(/The AI is reading the request/);
    expect(onSettled).not.toHaveBeenCalled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });

    expect(await screen.findByText(/Run started, waiting at Gate 1/)).toBeInTheDocument();
    expect(onSettled).toHaveBeenCalledTimes(1);
  });
});
