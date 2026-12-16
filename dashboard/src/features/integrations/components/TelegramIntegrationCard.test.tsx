import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { VaultConnectionState } from "../../../api/types";
import { TelegramIntegrationCard } from "./TelegramIntegrationCard";

function renderCard(state?: VaultConnectionState) {
  render(
    <TelegramIntegrationCard
      connected
      label="@CaseAlertsBot"
      state={state}
      onSaveToken={async () => {}}
      onDisconnect={() => {}}
    />,
  );
}

describe("TelegramIntegrationCard", () => {
  it("asks for a reconnect when Telegram rejects the saved token", () => {
    renderCard("REJECTED");

    expect(screen.getByText("Needs reconnect")).toBeInTheDocument();
    expect(screen.getByTestId("telegram-reconnect")).toHaveTextContent(
      /no longer accepts/,
    );
  });

  it("shows a connected bot while the saved token works", () => {
    renderCard("OK");

    expect(screen.getByText("Connected")).toBeInTheDocument();
    expect(screen.queryByTestId("telegram-reconnect")).not.toBeInTheDocument();
    expect(
      screen.getByText(/Verified with Telegram: @CaseAlertsBot/),
    ).toBeInTheDocument();
  });

  it("does not call an outage a rejected token", () => {
    renderCard("UNREACHABLE");

    expect(screen.getByText("Unreachable")).toBeInTheDocument();
    expect(screen.queryByTestId("telegram-reconnect")).not.toBeInTheDocument();
    expect(screen.getByTestId("telegram-unverified")).toHaveTextContent(
      /could not reach Telegram/,
    );
  });

  it("hides the single-use link once the account is linked", async () => {
    const onCreateLink = vi.fn(async () => ({
      botUsername: "@CaseAlertsBot",
      deepLink: "https://t.me/CaseAlertsBot?start=token",
      expiresAt: "2026-12-15T10:10:00Z",
      expiresInSeconds: 600,
    }));
    const props = {
      connected: true,
      label: "@CaseAlertsBot",
      state: "OK" as const,
      onSaveToken: async () => {},
      onDisconnect: () => {},
      onCreateLink,
    };
    const { rerender } = render(<TelegramIntegrationCard {...props} />);

    fireEvent.click(screen.getByRole("button", { name: /Link Telegram Account/i }));
    expect(await screen.findByTestId("telegram-deep-link")).toHaveAttribute(
      "href",
      "https://t.me/CaseAlertsBot?start=token",
    );

    rerender(
      <TelegramIntegrationCard
        {...props}
        linkedAccount={{ linked: true, username: "@samorynn" }}
      />,
    );
    expect(screen.queryByTestId("telegram-deep-link")).not.toBeInTheDocument();
    expect(screen.getByTestId("telegram-linked-account")).toHaveTextContent(
      "@samorynn",
    );
  });
});
