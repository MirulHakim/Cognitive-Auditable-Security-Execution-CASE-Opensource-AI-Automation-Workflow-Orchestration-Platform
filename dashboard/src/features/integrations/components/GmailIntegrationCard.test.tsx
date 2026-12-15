import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { VaultConnectionState } from "../../../api/types";
import { GmailIntegrationCard } from "./GmailIntegrationCard";

function renderCard(state?: VaultConnectionState) {
  render(
    <GmailIntegrationCard
      connected
      label="op***@example.com"
      state={state}
      onSaveCredentials={async () => {}}
      onDisconnect={() => {}}
    />,
  );
}

describe("GmailIntegrationCard", () => {
  it("asks for a reconnect when Gmail rejects the saved password", () => {
    renderCard("REJECTED");

    expect(screen.getByText("Needs reconnect")).toBeInTheDocument();
    expect(screen.getByTestId("gmail-reconnect")).toHaveTextContent(/no longer accepts/);
  });

  it("shows a linked mailbox while the saved password works", () => {
    renderCard("OK");

    expect(screen.getByText("Linked")).toBeInTheDocument();
    expect(screen.queryByTestId("gmail-reconnect")).not.toBeInTheDocument();
    expect(screen.getByText(/Verified with Gmail: op\*\*\*@example\.com/)).toBeInTheDocument();
  });

  it("does not call an outage a bad password", () => {
    renderCard("UNREACHABLE");

    expect(screen.queryByTestId("gmail-reconnect")).not.toBeInTheDocument();
    expect(screen.getByTestId("gmail-unverified")).toHaveTextContent(/could not reach Gmail/);
  });
});
