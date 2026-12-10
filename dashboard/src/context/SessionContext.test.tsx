import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import { SessionProvider, useSession } from "./SessionContext";

const api = vi.hoisted(() => ({
  getMe: vi.fn(),
  getProfile: vi.fn(),
  signOutSession: vi.fn(),
}));

vi.mock("../api/client", () => {
  class MockApiError extends Error {
    status: number;
    code: string;
    details: Record<string, unknown>;

    constructor(
      status: number,
      code: string,
      message: string,
      details: Record<string, unknown> = {},
    ) {
      super(message);
      this.status = status;
      this.code = code;
      this.details = details;
    }
  }
  return {
    getMe: api.getMe,
    getProfile: api.getProfile,
    signOutSession: api.signOutSession,
    ApiError: MockApiError,
    errorMessage: (error: unknown) =>
      error instanceof Error ? error.message : "Something went wrong.",
  };
});

vi.mock("../contexts/ThemeContext", () => ({
  useTheme: () => ({ applyServerTheme: vi.fn() }),
}));

function Probe() {
  const session = useSession();
  return (
    <div>
      <p>loading:{String(session.loading)}</p>
      <p>member:{session.member?.displayName ?? "none"}</p>
      <p>error:{session.error ?? "none"}</p>
      <p>canEdit:{String(session.can("template:edit"))}</p>
      <p>canRead:{String(session.can("template:read"))}</p>
      <button type="button" onClick={session.signOut}>
        Sign out
      </button>
    </div>
  );
}

function renderSession() {
  return render(
    <SessionProvider>
      <Probe />
    </SessionProvider>,
  );
}

beforeEach(() => {
  api.getProfile.mockResolvedValue({ profile: { themePreference: null } });
});

describe("SessionProvider", () => {
  it("loads the member and permissions from the session cookie", async () => {
    api.getMe.mockResolvedValue({
      operator: { id: "u-1", displayName: "Ada" },
      permissions: ["template:read", "template:edit"],
    });

    renderSession();

    await screen.findByText("member:Ada");
    expect(screen.getByText("loading:false")).toBeInTheDocument();
    expect(screen.getByText("canEdit:true")).toBeInTheDocument();
    expect(screen.getByText("canRead:true")).toBeInTheDocument();
    expect(screen.getByText("error:none")).toBeInTheDocument();
  });

  it("treats a 401 as a normal signed-out state, not an outage", async () => {
    api.getMe.mockRejectedValue(new ApiError(401, "SESSION_MISSING", "No session", {}));

    renderSession();

    await screen.findByText("loading:false");
    expect(screen.getByText("member:none")).toBeInTheDocument();
    expect(screen.getByText("error:none")).toBeInTheDocument();
  });

  it("surfaces an API outage without pretending the user signed out", async () => {
    api.getMe.mockRejectedValue(new ApiError(503, "API_DOWN", "The API is unavailable.", {}));

    renderSession();

    await screen.findByText("loading:false");
    expect(screen.getByText("member:none")).toBeInTheDocument();
    expect(screen.getByText("error:The API is unavailable.")).toBeInTheDocument();
  });

  it("keeps auditors read-only", async () => {
    api.getMe.mockResolvedValue({
      operator: { id: "u-auditor", displayName: "Auditor" },
      permissions: ["template:read"],
    });

    renderSession();

    await screen.findByText("member:Auditor");
    expect(screen.getByText("canEdit:false")).toBeInTheDocument();
    expect(screen.getByText("canRead:true")).toBeInTheDocument();
  });

  it("clears the local session and revokes it server-side on sign out", async () => {
    api.getMe.mockResolvedValue({
      operator: { id: "u-1", displayName: "Ada" },
      permissions: ["template:read"],
    });
    const user = userEvent.setup();

    renderSession();
    await screen.findByText("member:Ada");

    await user.click(screen.getByRole("button", { name: "Sign out" }));

    expect(api.signOutSession).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.getByText("member:none")).toBeInTheDocument());
  });
});
