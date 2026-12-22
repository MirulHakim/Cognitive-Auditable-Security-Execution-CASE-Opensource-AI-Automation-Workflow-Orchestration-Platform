import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { NodeCatalog } from "./NodeCatalog";

function renderCatalog() {
  const onSelectNode = vi.fn();
  render(
    <NodeCatalog isOpen onClose={vi.fn()} onSelectNode={onSelectNode} />,
  );
  return { onSelectNode };
}

describe("NodeCatalog palette", () => {
  it("hides HTTP Request and Database query from the palette", () => {
    renderCatalog();

    expect(screen.queryByText("HTTP Request")).not.toBeInTheDocument();
    expect(screen.queryByText("Database query")).not.toBeInTheDocument();
  });

  it("does not offer Read a folder", () => {
    renderCatalog();

    expect(screen.queryByText("Read a folder")).not.toBeInTheDocument();
    expect(screen.queryByText(/shared folder/i)).not.toBeInTheDocument();
  });

  it("hides Webhook Trigger and Schedule / Cron completely", () => {
    renderCatalog();

    expect(screen.queryByText("Webhook Trigger")).not.toBeInTheDocument();
    expect(screen.queryByText("Schedule / Cron")).not.toBeInTheDocument();
    expect(screen.queryByText("Not available yet")).not.toBeInTheDocument();
    const disabled = screen
      .queryAllByRole("button")
      .filter((button) => (button as HTMLButtonElement).disabled);
    expect(disabled).toHaveLength(0);
  });

  it("keeps the other available nodes visible", () => {
    renderCatalog();

    for (const title of [
      "Email Received",
      "Telegram Bot",
      "AI Thinker",
      "File intake",
      "Gmail",
    ]) {
      expect(screen.getByText(title)).toBeInTheDocument();
    }
  });

  it("offers Start first, and not when the canvas already has one", () => {
    const { unmount } = render(
      <NodeCatalog isOpen onClose={vi.fn()} onSelectNode={vi.fn()} />,
    );
    const cards = screen.getAllByRole("button").filter((button) =>
      button.hasAttribute("draggable"),
    );
    expect(cards[0]).toHaveTextContent("Start");
    unmount();

    render(
      <NodeCatalog isOpen onClose={vi.fn()} onSelectNode={vi.fn()} hasStart />,
    );
    expect(
      screen.queryByText("Every run begins here. Add it first."),
    ).not.toBeInTheDocument();
  });

  it("no longer offers Notification or AI agent, not even greyed out", () => {
    renderCatalog();

    expect(screen.queryByText("Notification")).not.toBeInTheDocument();
    expect(screen.queryByText("AI agent")).not.toBeInTheDocument();
    const disabled = screen
      .queryAllByRole("button")
      .filter((button) => (button as HTMLButtonElement).disabled);
    expect(disabled).toHaveLength(0);
  });

  it("no longer offers Human Review or Validation Check and names AI Thinker", () => {
    renderCatalog();

    // The engine's two approval gates already stop every run for a person.
    expect(screen.queryByText("Check Information")).not.toBeInTheDocument();
    expect(screen.queryByText("Check details")).not.toBeInTheDocument();
    expect(screen.queryByText("Human Review")).not.toBeInTheDocument();
    expect(screen.queryByText("Validation Check")).not.toBeInTheDocument();
    expect(screen.getByText("AI Thinker")).toBeInTheDocument();
    expect(screen.queryByText("LLM Reasoner")).not.toBeInTheDocument();
    expect(screen.queryByText("Validation")).not.toBeInTheDocument();
  });
});
