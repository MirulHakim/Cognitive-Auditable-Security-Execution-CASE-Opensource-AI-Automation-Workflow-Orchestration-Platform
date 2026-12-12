import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { IngressListenerStatusPanel } from "./IngressListenerStatusPanel";
import type { IngressStatus } from "../../../api/types";

function listener(
  overrides: Partial<IngressStatus["listeners"][number]> = {},
): IngressStatus["listeners"][number] {
  return {
    channel: "GMAIL",
    label: "Gmail",
    state: "ACTIVE",
    healthy: true,
    stale: false,
    connected: true,
    pollIntervalSeconds: 30,
    lastPollAt: "2026-12-07T10:00:00Z",
    lastSuccessAt: "2026-12-07T10:00:00Z",
    lastErrorCode: null,
    lastErrorAt: null,
    queue: { claimed: 0, failed: 0, deadLetter: 0 },
    ...overrides,
  };
}

const status: IngressStatus = {
  enabled: true,
  listeners: [
    listener(),
    listener({
      channel: "TELEGRAM",
      label: "Telegram",
      state: "CONFLICT",
      healthy: false,
      lastErrorCode: "TELEGRAM_CONFLICT",
      queue: { claimed: 2, failed: 1, deadLetter: 3 },
    }),
  ],
  reliability: {
    leaseSeconds: 120,
    claimStaleSeconds: 300,
    maxClaimAttempts: 5,
    gmailAuthRequired: true,
  },
  checkedAt: "2026-12-07T10:00:05Z",
};

describe("IngressListenerStatusPanel", () => {
  it("shows a healthy idle listener as healthy and a conflicting one as unhealthy", () => {
    render(<IngressListenerStatusPanel status={status} error={null} />);

    expect(screen.getByText("Listener Health")).toBeInTheDocument();
    expect(screen.getByText("Polling")).toBeInTheDocument();
    // The conflict is reported as a broken listener, not a quiet one.
    expect(screen.getByText(/unhealthy/)).toBeInTheDocument();
    expect(screen.getByText("TELEGRAM_CONFLICT")).toBeInTheDocument();
  });

  it("surfaces dead-lettered messages instead of hiding them", () => {
    render(<IngressListenerStatusPanel status={status} error={null} />);

    expect(screen.getByText(/3 dead-lettered/)).toBeInTheDocument();
    expect(screen.getByText(/3 messages pending/)).toBeInTheDocument();
  });

  it("reports the panel as unavailable without breaking the page", () => {
    render(
      <IngressListenerStatusPanel status={null} error="ACCESS_FORBIDDEN" />,
    );

    expect(screen.getByText(/Listener health is unavailable/)).toBeInTheDocument();
    expect(screen.getByText(/ACCESS_FORBIDDEN/)).toBeInTheDocument();
  });

  it("says so when the account has no listeners", () => {
    render(
      <IngressListenerStatusPanel status={{ ...status, listeners: [] }} error={null} />,
    );

    expect(screen.getByText(/No listeners are configured/)).toBeInTheDocument();
    expect(screen.getByText("Listener Health")).toBeInTheDocument();
  });

  it("shows a listener with no poll yet without crashing", () => {
    render(
      <IngressListenerStatusPanel
        status={{
          ...status,
          listeners: [
            listener({
              state: "IDLE",
              lastPollAt: null,
              lastSuccessAt: null,
              connected: false,
            }),
          ],
        }}
        error={null}
      />,
    );

    expect(screen.getByText("Idle — healthy")).toBeInTheDocument();
    expect(screen.getByText(/Last poll —/)).toBeInTheDocument();
  });

  it("renders nothing before the first load", () => {
    const { container } = render(
      <IngressListenerStatusPanel status={null} error={null} />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});
