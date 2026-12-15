import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import WhitelistView, { suggestLabel } from "./WhitelistView";

const api = vi.hoisted(() => ({
  listWhitelist: vi.fn(),
  createWhitelistEntry: vi.fn(),
  deleteWhitelistEntry: vi.fn(),
  testWhitelistIngress: vi.fn(),
}));

vi.mock("../../api/client", () => ({
  ...api,
  errorMessage: (error: unknown) =>
    error instanceof Error ? error.message : "Something went wrong.",
}));

vi.mock("../../components/tour/useTour", () => ({
  useSectionTour: () => undefined,
}));

beforeEach(() => {
  api.listWhitelist.mockResolvedValue({
    workspaceEntries: [],
    personalEntries: [],
    canManageWorkspace: false,
  });
});

describe("whitelist label suggestion", () => {
  it("derives a label from the Gmail local part", () => {
    expect(suggestLabel("GMAIL", "EXACT", "Amirul@Company.com")).toBe("Amirul");
    expect(suggestLabel("GMAIL", "DOMAIN", "@Company.com")).toBe("Company.com");
  });

  it("derives a Telegram label from the username only", () => {
    expect(suggestLabel("TELEGRAM", "EXACT", "@alice")).toBe("@alice");
    expect(suggestLabel("TELEGRAM", "EXACT", "alice")).toBe("@alice");
    // A numeric chat id has no readable name to suggest.
    expect(suggestLabel("TELEGRAM", "EXACT", "123456789")).toBe("");
    expect(suggestLabel("GMAIL", "EXACT", "  ")).toBe("");
  });

  it("fills the label field and never overwrites a manual edit", async () => {
    const user = userEvent.setup();
    render(<WhitelistView />);

    const identifier = await screen.findByLabelText("Gmail address");
    await user.type(identifier, "amirul@company.com");
    const label = screen.getByLabelText(/^Label/);
    expect(label).toHaveValue("amirul");

    await user.clear(label);
    await user.type(label, "Finance Team");
    await user.type(identifier, ".my");
    expect(label).toHaveValue("Finance Team");
  });
});
