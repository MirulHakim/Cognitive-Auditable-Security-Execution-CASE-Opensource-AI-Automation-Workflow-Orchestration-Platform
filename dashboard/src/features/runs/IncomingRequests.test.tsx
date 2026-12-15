import { act, render, renderHook, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { IngressRequest } from "../../api/types";
import { IncomingRequests } from "./IncomingRequests";
import { needsAttention, useIncomingRequests } from "./useIncomingRequests";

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

function renderList(items: IngressRequest[], onOpen = vi.fn(), error: string | null = null) {
  return render(<IncomingRequests items={items} error={error} onOpenInstance={onOpen} />);
}

beforeEach(() => {
  api.listIngressRequests.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("IncomingRequests", () => {
  it("shows a request that is still being drafted, before any run exists", () => {
    renderList([request({ status: "CLAIMED", stage: "DRAFTING", intentLabel: "leave_request" })]);

    expect(screen.getByText(/No template matched. The AI is drafting a new one/)).toBeInTheDocument();
    expect(screen.getByText(/Telegram · leave request/)).toBeInTheDocument();
  });

  it("says when a request is taking longer than expected", () => {
    renderList([
      request({ status: "CLAIMED", stage: "DRAFTING", stalled: true, retryAt: new Date().toISOString() }),
    ]);

    expect(screen.getByText(/Taking longer than expected/)).toBeInTheDocument();
  });

  it("opens the run a request started", async () => {
    const onOpen = vi.fn();
    const user = userEvent.setup();
    renderList([request({ executionIds: ["run-1"] })], onOpen);

    expect(screen.getByText(/Run started\./)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Open/ }));

    expect(onOpen).toHaveBeenCalledWith("run-1");
  });

  it("does not stay silent when nothing could be started", () => {
    renderList([
      request({ id: "c-1", outcome: "NO_MATCH" }),
      request({ id: "c-2", outcome: "BLOCKED_NOT_WHITELISTED" }),
      request({ id: "c-3", status: "DEAD_LETTER", attempts: 3, error: "HANDLER_FAILED" }),
    ]);

    expect(screen.getByText(/No template matched and the AI could not draft one/)).toBeInTheDocument();
    expect(screen.getByText(/Not processed: the sender is not on the whitelist/)).toBeInTheDocument();
    expect(screen.getByText(/Gave up after 3 attempts \(HANDLER_FAILED\)/)).toBeInTheDocument();
  });

  it("names the matcher's reason when no template matched", () => {
    renderList([
      request({ outcome: "NO_MATCH", reasonCode: "NO_CONFIDENT_MATCH" }),
    ]);

    expect(
      screen.getByText(/No workflow shared enough meaningful keywords with the request/),
    ).toBeInTheDocument();
  });

  it("explains a catalogue with no active templates", () => {
    renderList([
      request({ outcome: "NO_MATCH", reasonCode: "NO_ACTIVE_TEMPLATES" }),
    ]);

    expect(
      screen.getByText(/No approved workflow is active/),
    ).toBeInTheDocument();
  });

  it("uses a safe fallback for an unknown or missing reason", () => {
    renderList([
      request({ id: "c-1", outcome: "NO_MATCH", reasonCode: "SOMETHING_NEW" }),
      request({ id: "c-2", outcome: "NO_MATCH" }),
    ]);

    const fallbacks = screen.getAllByText(/No approved workflow matched this request/);
    expect(fallbacks).toHaveLength(1);
    expect(screen.queryByText(/SOMETHING_NEW/)).not.toBeInTheDocument();
    expect(
      screen.getAllByText(/No template matched and the AI could not draft one/),
    ).toHaveLength(2);
  });

  it("says so when there are no inbound requests", () => {
    renderList([]);

    expect(screen.getByText(/No Telegram or Gmail requests in the last 24 hours/)).toBeInTheDocument();
  });
});

describe("needsAttention", () => {
  it("counts requests being processed or ended without a run", () => {
    expect(needsAttention(request({ status: "CLAIMED", stage: "CLASSIFYING" }))).toBe(true);
    expect(needsAttention(request({ outcome: "NO_MATCH" }))).toBe(true);
    expect(needsAttention(request({ status: "FAILED" }))).toBe(true);
    expect(needsAttention(request({ status: "DEAD_LETTER" }))).toBe(true);
  });

  it("does not count a request that started a run, or a blocked sender", () => {
    expect(needsAttention(request({ executionIds: ["run-1"] }))).toBe(false);
    expect(needsAttention(request({ outcome: "BLOCKED_NOT_WHITELISTED" }))).toBe(false);
  });
});

describe("useIncomingRequests", () => {
  it("refreshes the runs list once a processing request finishes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const onSettled = vi.fn();
    api.listIngressRequests
      .mockResolvedValueOnce([request({ status: "CLAIMED", stage: "CLASSIFYING" })])
      .mockResolvedValue([request({ executionIds: ["run-1"] })]);

    const { result } = renderHook(() => useIncomingRequests(onSettled));
    await waitFor(() => expect(result.current.items[0]?.status).toBe("CLAIMED"));
    expect(onSettled).not.toHaveBeenCalled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });

    await waitFor(() => expect(result.current.items[0]?.executionIds).toEqual(["run-1"]));
    expect(onSettled).toHaveBeenCalledTimes(1);
  });
});
