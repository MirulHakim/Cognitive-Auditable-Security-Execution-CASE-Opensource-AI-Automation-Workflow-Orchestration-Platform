import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import RecipientListField, { isValidRecipient } from "./RecipientListField";
import NodeSettingsModal from "./NodeSettingsModal";
import type { CanvasNodeData } from "./nodes/TriggerNode";

const api = vi.hoisted(() => ({ listWhitelist: vi.fn() }));
vi.mock("../../../../api/client", () => ({
  ...api,
  errorMessage: (error: unknown) =>
    error instanceof Error ? error.message : "Something went wrong.",
}));

function Harness({
  channel,
  initial,
  onChange,
}: {
  channel: "GMAIL" | "TELEGRAM";
  initial?: string | string[];
  onChange: (values: string[]) => void;
}) {
  const [value, setValue] = useState<string | string[] | undefined>(initial);
  return (
    <RecipientListField
      channel={channel}
      label={channel === "GMAIL" ? "Recipient Email Addresses" : "Telegram Chats"}
      value={value}
      onChange={(next) => {
        setValue(next);
        onChange(next);
      }}
    />
  );
}

describe("RecipientListField", () => {
  it("adds several email addresses and removes one", () => {
    const onChange = vi.fn();
    render(<Harness channel="GMAIL" initial="" onChange={onChange} />);
    const input = screen.getByLabelText("Recipient Email Addresses");
    fireEvent.change(input, { target: { value: "alice@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    fireEvent.change(input, { target: { value: "bob@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));

    expect(onChange).toHaveBeenLastCalledWith(["alice@example.com", "bob@example.com"]);
    expect(screen.getByText("alice@example.com")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Remove alice@example.com" }));
    expect(onChange).toHaveBeenLastCalledWith(["bob@example.com"]);
  });

  it("shows legacy single-string values as a chip and rejects invalid input", () => {
    const onChange = vi.fn();
    render(<Harness channel="GMAIL" initial="old@example.com" onChange={onChange} />);
    expect(screen.getByText("old@example.com")).toBeInTheDocument();

    const input = screen.getByLabelText("Recipient Email Addresses");
    fireEvent.change(input, { target: { value: "not-an-email" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));

    expect(screen.getByRole("alert")).toHaveTextContent(/not a valid email/);
    expect(onChange).not.toHaveBeenCalled();
  });

  it("accepts Telegram ids, tg: prefixes and handles and flags bad entries", () => {
    expect(isValidRecipient("TELEGRAM", "-100123456")).toBe(true);
    expect(isValidRecipient("TELEGRAM", "tg:1103193915")).toBe(true);
    expect(isValidRecipient("TELEGRAM", "@ops_team")).toBe(true);
    expect(isValidRecipient("TELEGRAM", "bad chat")).toBe(false);

    const onChange = vi.fn();
    render(<Harness channel="TELEGRAM" initial="" onChange={onChange} />);
    const input = screen.getByLabelText("Telegram Chats");
    fireEvent.change(input, { target: { value: "@ops_team" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onChange).toHaveBeenLastCalledWith(["@ops_team"]);
  });

  it("wires the Gmail node settings to multiple recipients without duplicate fields", async () => {
    api.listWhitelist.mockResolvedValue({
      workspaceEntries: [],
      personalEntries: [],
      canManageWorkspace: false,
    });
    const onUpdateConfig = vi.fn();
    render(
      <NodeSettingsModal
        node={
          {
            id: "g-1",
            type: "connector-gmail",
            position: { x: 0, y: 0 },
            config: {
              service: "gmail",
              operation: "Send Email",
              recipientMode: "manual",
              emailRecipient: ["first@example.com"],
            },
          } as unknown as CanvasNodeData
        }
        onClose={vi.fn()}
        onUpdateConfig={onUpdateConfig}
      />,
    );

    expect(screen.getByText("first@example.com")).toBeInTheDocument();
    const input = screen.getByLabelText("Recipient Email Addresses");
    fireEvent.change(input, { target: { value: "second@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    expect(onUpdateConfig).toHaveBeenCalledWith("g-1", {
      emailRecipient: ["first@example.com", "second@example.com"],
    });
  });
});
