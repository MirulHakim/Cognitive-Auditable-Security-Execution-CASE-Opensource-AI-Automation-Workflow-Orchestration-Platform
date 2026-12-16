import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { VaultConnectionState, VaultStatus } from "../../api/types";
import { IntegrationsView } from "./IntegrationsView";

const api = vi.hoisted(() => ({
  getVaultStatus: vi.fn(),
  getIngressStatus: vi.fn(),
  connectVaultSecret: vi.fn(),
  disconnectVaultSecret: vi.fn(),
  createTelegramLink: vi.fn(),
  unlinkTelegramAccount: vi.fn(),
}));

vi.mock("../../api/client", () => ({
  ...api,
  errorMessage: (error: unknown) =>
    error instanceof Error ? error.message : "Something went wrong.",
}));

vi.mock("../../components/tour/useTour", () => ({
  useSectionTour: () => ({ replay: () => undefined }),
}));

function status(
  state: VaultConnectionState,
  telegramState?: VaultConnectionState,
): VaultStatus {
  return {
    telegram: telegramState
      ? {
          connected: true,
          label: "@CaseAlertsBot",
          updatedAt: "2026-12-14T09:00:00Z",
          state: telegramState,
        }
      : { connected: false, label: null, updatedAt: null },
    gmail: {
      connected: true,
      label: "op***@example.com",
      updatedAt: "2026-12-14T09:00:00Z",
      state,
    },
  };
}

/** Let the initial load and any queued timer callback finish. */
async function flush(ms = 0) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  Object.values(api).forEach((fn) => fn.mockReset());
  api.getIngressStatus.mockResolvedValue(null);
});

afterEach(() => {
  vi.useRealTimers();
});

describe("IntegrationsView vault refresh", () => {
  it("shows a reconnect after a background check finds the password revoked", async () => {
    api.getVaultStatus.mockResolvedValueOnce(status("OK"));
    render(<IntegrationsView />);
    await flush();

    expect(screen.getByText("Linked")).toBeInTheDocument();

    // The provider revokes the password; nothing in this tab can announce it.
    api.getVaultStatus.mockResolvedValue(status("REJECTED"));
    await flush(30_000);

    expect(screen.getByText("Needs reconnect")).toBeInTheDocument();
    expect(screen.getByTestId("gmail-reconnect")).toHaveTextContent(
      /no longer accepts/,
    );
  });

  it("keeps the last known state when a background check fails", async () => {
    api.getVaultStatus.mockResolvedValueOnce(status("OK"));
    render(<IntegrationsView />);
    await flush();

    api.getVaultStatus.mockRejectedValue(new Error("gateway down"));
    await flush(30_000);

    // A failed read is not evidence of a bad password.
    expect(screen.getByText("Linked")).toBeInTheDocument();
    expect(screen.queryByText("Needs reconnect")).not.toBeInTheDocument();
  });

  it("shows the live Telegram token check and distinguishes an outage", async () => {
    api.getVaultStatus.mockResolvedValueOnce(status("OK", "REJECTED"));
    render(<IntegrationsView />);
    await flush();

    expect(screen.getByText("Needs reconnect")).toBeInTheDocument();
    expect(screen.getByTestId("telegram-reconnect")).toHaveTextContent(
      /no longer accepts/,
    );

    api.getVaultStatus.mockResolvedValue(status("OK", "UNREACHABLE"));
    await flush(30_000);

    expect(screen.getByText("Unreachable")).toBeInTheDocument();
    expect(screen.getByTestId("telegram-unverified")).toHaveTextContent(
      /could not reach Telegram/,
    );
  });

  it("does not start a second read while one is still running", async () => {
    let release: (value: VaultStatus) => void = () => undefined;
    api.getVaultStatus
      .mockResolvedValueOnce(status("OK"))
      .mockImplementationOnce(
        () =>
          new Promise<VaultStatus>((resolve) => {
            release = resolve;
          }),
      );
    render(<IntegrationsView />);
    await flush();

    // First poll hangs; the next tick must not stack another request.
    await flush(30_000);
    await flush(30_000);
    expect(api.getVaultStatus).toHaveBeenCalledTimes(2);

    release(status("REJECTED"));
    await flush();
    expect(screen.getByText("Needs reconnect")).toBeInTheDocument();
  });
});
