import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type {
  InstanceDetail,
  PendingApproval,
  StepRun,
} from "../../api/types";
import { RunDetail } from "./RunDetail";

const api = vi.hoisted(() => ({
  getInstance: vi.fn(),
  respondInstance: vi.fn(),
  cancelInstance: vi.fn(),
  uploadIntake: vi.fn(),
  openInstanceDocument: vi.fn(),
  downloadInstanceDocument: vi.fn(),
  listWhitelist: vi.fn(),
}));

vi.mock("../../api/client", () => ({
  ...api,
  errorMessage: (error: unknown) =>
    error instanceof Error ? error.message : "Something went wrong.",
}));

// The canvas editor has its own tests; here it only has to receive the run and
// report a save back.
const editor = vi.hoisted(() => ({ props: null as null | Record<string, unknown> }));
vi.mock("../../components/tour/useTour", () => ({
  useSectionTour: () => ({ replay: () => undefined }),
}));

vi.mock("../workflows/WorkflowEditor", () => ({
  WorkflowEditor: (props: Record<string, unknown>) => {
    editor.props = props;
    return <div data-testid="editor-stub">editor</div>;
  },
}));

const base: InstanceDetail = {
  instance: {
    instanceId: "i-1",
    templateId: "t-1",
    templateName: "Refund case",
    templateVersion: 1,
    steps: [
      { id: "review-1", name: "Review the case", type: "review", description: "" },
      {
        id: "send-1",
        name: "Send the outcome",
        type: "gmail",
        description: "",
        config: { emailRecipient: "ops@example.com" },
      },
    ],
    status: "PAUSED",
    currentStep: "gate_1",
    cursorIndex: 0,
    input: { subject: "Refund" },
    createdBy: "u-operator",
    createdAt: "2026-12-04T10:00:00Z",
    updatedAt: "2026-12-04T10:05:00Z",
  },
  stepRuns: [],
  pendingApproval: {
    kind: "approval",
    instanceId: "i-1",
    stepNumber: 2,
    totalSteps: 4,
    step: { id: "gate_1", name: "Gate 1 — approve the plan", type: "review", description: "" },
  },
  provenance: {
    status: "SEALED",
    provenanceId: "prov-1",
    attempts: 1,
  },
};

function withRuns(runs: StepRun[], overrides: Partial<InstanceDetail> = {}): InstanceDetail {
  return { ...base, stepRuns: runs, ...overrides };
}

function renderDetail(detail: InstanceDetail, canRespond = true, onNotice = vi.fn()) {
  api.getInstance.mockResolvedValue(detail);
  return render(
    <RunDetail
      instanceId="i-1"
      canRespond={canRespond}
      canCancel={false}
      onBack={vi.fn()}
      onNotice={onNotice}
    />,
  );
}

beforeEach(() => {
  api.getInstance.mockReset();
  api.listWhitelist.mockResolvedValue({
    workspaceEntries: [],
    personalEntries: [],
    canManageWorkspace: false,
  });
  api.respondInstance.mockResolvedValue({
    ...base,
    instance: { ...base.instance, status: "COMPLETED", currentStep: null },
    pendingApproval: null,
    provenance: { status: "SEALED", provenanceId: "prov-1" },
  });
});

describe("RunDetail", () => {
  it("shows loading while the request is delayed, then renders the run", async () => {
    let finish!: (detail: InstanceDetail) => void;
    api.getInstance.mockReturnValue(
      new Promise<InstanceDetail>((resolve) => {
        finish = resolve;
      }),
    );
    render(
      <RunDetail
        instanceId="i-1"
        canRespond
        canCancel={false}
        onBack={vi.fn()}
      />,
    );

    expect(screen.getByText("Loading run…")).toBeInTheDocument();
    await act(async () => finish(withRuns([])));
    expect(await screen.findByText("Refund case")).toBeInTheDocument();
    expect(screen.queryByText("Loading run…")).not.toBeInTheDocument();
  });

  it("renders nested input payloads safely without exposing internal fields", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: null,
        instance: {
          ...base.instance,
          input: {
            subject: "Budget workbook",
            sender: "tg:555",
            sender_name: "Tester",
            sender_username: "@tester",
            telegram_chat_id: "601055712",
            message: "Private Telegram request",
            body_text: "Private email body",
            recipient: "ops@example.com",
            "intake.intake-1": "Extracted document contents",
            _xlsx_payload: {
              title: "Budget",
              sheets: [{ name: "Sheet1", rows: [["Item", "Cost"]] }],
            },
            _document_payload: { title: "Secret report", sheets: [] },
            _document_format: "XLSX",
            metadata: { nested: "not a case field" },
          },
        },
      }),
    );

    expect(await screen.findByText("Refund case")).toBeInTheDocument();
    expect(screen.getByText("Budget workbook")).toBeInTheDocument();
    expect(screen.getAllByText("Hidden for privacy").length).toBeGreaterThan(0);
    expect(screen.queryByTestId("sender-friendly")).not.toBeInTheDocument();
    expect(screen.queryByText("tg:555")).not.toBeInTheDocument();
    expect(
      screen.queryByText(/@tester|Tester|601055712|Private Telegram request|Private email body|ops@example\.com/),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/Extracted document contents|intake\.intake-1/),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/_xlsx_payload|_document_payload|_document_format/),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/Secret report|not a case field|Item/)).not.toBeInTheDocument();
  });

  it("shows a not-found error and retries when asked", async () => {
    const user = userEvent.setup();
    api.getInstance
      .mockRejectedValueOnce(new Error("Workflow instance missing-id not found."))
      .mockResolvedValueOnce(withRuns([]));
    render(
      <RunDetail
        instanceId="missing-id"
        canRespond
        canCancel={false}
        onBack={vi.fn()}
      />,
    );

    expect(
      await screen.findByText("Workflow instance missing-id not found."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Back to runs" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Refund case")).toBeInTheDocument();
  });

  it("shows an authorisation error without crashing the view", async () => {
    api.getInstance.mockRejectedValueOnce(
      new Error("You do not have permission to read this run."),
    );
    render(
      <RunDetail
        instanceId="forbidden-id"
        canRespond={false}
        canCancel={false}
        onBack={vi.fn()}
      />,
    );

    expect(
      await screen.findByText("You do not have permission to read this run."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  it("shows the run detail and its audit provenance", async () => {
    renderDetail(withRuns([]));

    await screen.findByText("Refund case");
    expect(screen.getByText("Sealed in the audit trail")).toBeInTheDocument();
    expect(screen.getByText("prov-1")).toBeInTheDocument();
    expect(screen.getByText(/Approval gate — step 2 of 4/)).toBeInTheDocument();
  });

  it("hides sender and recipient details in the Case input", async () => {
    renderDetail(
      withRuns([], {
        instance: {
          ...base.instance,
          input: {
            sender: "tg:555",
            sender_name: "Tester",
            sender_username: "@tester",
            telegram_chat_id: "601055712",
            recipient: "ops@example.com",
            message: "Private request body",
            body_text: "Private email body",
            source: "TELEGRAM",
          },
        },
        pendingApproval: null,
      }),
    );

    await screen.findByText("Refund case");
    expect(screen.getByText("TELEGRAM")).toBeInTheDocument();
    expect(screen.getAllByText("Hidden for privacy").length).toBeGreaterThan(0);
    expect(screen.queryByTestId("sender-friendly")).not.toBeInTheDocument();
    expect(
      screen.queryByText(/tg:555|@tester|Tester|601055712|ops@example\.com|Private request body|Private email body/),
    ).not.toBeInTheDocument();
  });

  it("shows a whitelist label beside the Gate 2 recipient", async () => {
    api.listWhitelist.mockResolvedValue({
      workspaceEntries: [
        {
          id: "w-1",
          scope: "WORKSPACE" as const,
          channel: "GMAIL" as const,
          matchType: "EXACT" as const,
          identifier: "ops@example.com",
          label: "Ops Team",
          createdBy: "u-admin",
          createdAt: "2026-12-04T10:00:00Z",
        },
      ],
      personalEntries: [],
      canManageWorkspace: false,
    });
    const gate2: PendingApproval = {
      kind: "approval",
      instanceId: "i-1",
      stepNumber: 4,
      totalSteps: 4,
      step: { id: "gate_2", name: "Gate 2 — approve delivery", type: "review", description: "" },
      deliveries: [
        {
          channel: "GMAIL",
          mode: "manual",
          resolved: true,
          recipient: "ops@example.com",
          subject: "Refund approved",
          bodyPreview: "Your refund was approved.",
        },
      ],
    };
    renderDetail(withRuns([], { pendingApproval: gate2 }));

    await screen.findByText("Refund case");
    expect(await screen.findByText("Ops Team")).toBeInTheDocument();
    expect(screen.getByText("ops@example.com")).toBeInTheDocument();
  });

  it("opens the document in the timeline and downloads it from the top", async () => {
    const user = userEvent.setup();
    const detail = withRuns(
      [
        {
          runId: "run-doc",
          instanceId: "i-1",
          stepId: "doc-1",
          stepType: "document",
          status: "COMPLETED",
          performedBy: null,
          result: { file: "/tmp/invoice.docx", fileName: "Invoice_Acme.docx" },
          startedAt: "2026-12-04T10:00:00Z",
          finishedAt: "2026-12-04T10:01:00Z",
        },
      ],
      {
        instance: {
          ...base.instance,
          steps: [
            ...base.instance.steps,
            { id: "doc-1", name: "Invoice", type: "document", description: "" },
          ],
        },
        pendingApproval: null,
      },
    );
    renderDetail(detail);

    await screen.findByText("Refund case");
    await user.click(screen.getByRole("button", { name: /Open document/ }));
    expect(api.openInstanceDocument).toHaveBeenCalledWith("i-1", "doc-1");

    await user.click(screen.getByRole("button", { name: /Download document/ }));
    expect(api.downloadInstanceDocument).toHaveBeenCalledWith(
      "i-1",
      "doc-1",
      "Invoice_Acme.docx",
    );
  });

  it("answers Gate 1 through the shared run endpoint", async () => {
    const onNotice = vi.fn();
    const user = userEvent.setup();
    renderDetail(withRuns([]), true, onNotice);
    await screen.findByText("Refund case");

    await user.click(screen.getByRole("button", { name: /Approve & continue/ }));

    expect(api.respondInstance).toHaveBeenCalledWith("i-1", {
      approved: true,
      comments: undefined,
    });
    await waitFor(() => expect(onNotice).toHaveBeenCalled());
  });

  it("previews the Gate 2 delivery and requires a rejection reason", async () => {
    const gate2: PendingApproval = {
      kind: "approval",
      instanceId: "i-1",
      stepNumber: 4,
      totalSteps: 4,
      step: { id: "gate_2", name: "Gate 2 — approve delivery", type: "review", description: "" },
      deliveries: [
        {
          channel: "GMAIL",
          mode: "manual",
          resolved: true,
          recipient: "ops@example.com",
          subject: "Refund approved",
          bodyPreview: "Your refund was approved.",
        },
      ],
    };
    const user = userEvent.setup();
    renderDetail(withRuns([], { pendingApproval: gate2 }));

    await screen.findByText("Refund case");
    expect(screen.getByText("Will be sent")).toBeInTheDocument();
    expect(screen.getByText("ops@example.com")).toBeInTheDocument();
    expect(screen.getByText("GMAIL · chosen by you")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Reject run/ }));
    expect(screen.getByText("A rejection needs a reason.")).toBeInTheDocument();
    expect(api.respondInstance).not.toHaveBeenCalled();

    await user.type(
      screen.getByPlaceholderText("Comments (required to reject)"),
      "Recipient is wrong.",
    );
    await user.click(screen.getByRole("button", { name: /Reject run/ }));

    expect(api.respondInstance).toHaveBeenCalledWith("i-1", {
      approved: false,
      comments: "Recipient is wrong.",
    });
  });

  it("reports a simulated terminal delivery without claiming a send", async () => {
    const simulated: StepRun = {
      runId: "r-send",
      instanceId: "i-1",
      stepId: "send-1",
      stepType: "gmail",
      status: "SIMULATED",
      performedBy: null,
      result: { delivered: false, mode: "simulated" },
      startedAt: "2026-12-04T10:06:00Z",
      finishedAt: "2026-12-04T10:06:01Z",
    };
    renderDetail(
      withRuns([simulated], {
        instance: {
          ...base.instance,
          status: "COMPLETED",
          currentStep: null,
          cursorIndex: 2,
        },
        pendingApproval: null,
        provenance: { status: "UNKNOWN", detail: "No seal result in this process." },
      }),
    );

    await screen.findByText("Refund case");
    expect(screen.getByText("Simulated — nothing sent")).toBeInTheDocument();
    expect(screen.getByText("Not sealed by this process")).toBeInTheDocument();
    expect(screen.queryByText(/Approval gate/)).not.toBeInTheDocument();
  });

  it("counts the timeline steps once, without the gate runs", async () => {
    const gate: StepRun = {
      runId: "r-gate",
      instanceId: "i-1",
      stepId: "gate_1",
      stepType: "approval",
      status: "APPROVED",
      performedBy: "u-operator",
      result: {},
      startedAt: "2026-12-04T10:05:00Z",
      finishedAt: "2026-12-04T10:05:01Z",
    };
    const review: StepRun = {
      runId: "r-review",
      instanceId: "i-1",
      stepId: "review-1",
      stepType: "review",
      status: "COMPLETED",
      performedBy: null,
      result: {},
      startedAt: "2026-12-04T10:05:02Z",
      finishedAt: "2026-12-04T10:05:03Z",
    };
    renderDetail(withRuns([gate, review]));

    await screen.findByText("Refund case");
    // Two template steps; the gate run is shown in the gate card, not the timeline.
    expect(
      screen.getByText("Execution timeline (1 of 2 steps run)"),
    ).toBeInTheDocument();
  });

  it("keeps an auditor read-only at the gates", async () => {
    renderDetail(withRuns([]), false);

    await screen.findByText("Refund case");
    expect(
      screen.getByText(/Only an operator or admin can answer this gate/),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Approve & continue/ })).not.toBeInTheDocument();
  });
});

describe("RunDetail Gate 2 recipient choice", () => {
  function gate2With(
    deliveries: PendingApproval["deliveries"],
    account?: PendingApproval["account"],
    telegramAccount?: PendingApproval["telegramAccount"],
  ): InstanceDetail {
    const gate2: PendingApproval = {
      kind: "approval",
      instanceId: "i-1",
      stepNumber: 4,
      totalSteps: 4,
      step: { id: "gate_2", name: "Gate 2 — approve delivery", type: "review", description: "" },
      deliveries,
      ...(account ? { account } : {}),
      ...(telegramAccount ? { telegramAccount } : {}),
    };
    return withRuns([], {
      instance: { ...base.instance, currentStep: "gate_2" },
      pendingApproval: gate2,
    });
  }

  beforeEach(() => {
    api.listWhitelist.mockResolvedValue({
      workspaceEntries: [
        {
          id: "w-1",
          scope: "WORKSPACE",
          channel: "GMAIL",
          matchType: "EXACT",
          identifier: "ai.pick@example.com",
          label: null,
          createdBy: "u-admin",
          createdAt: "2026-12-01T00:00:00Z",
        },
        {
          id: "w-2",
          scope: "WORKSPACE",
          channel: "GMAIL",
          matchType: "EXACT",
          identifier: "finance@example.com",
          label: null,
          createdBy: "u-admin",
          createdAt: "2026-12-01T00:00:00Z",
        },
        {
          id: "w-3",
          scope: "WORKSPACE",
          channel: "GMAIL",
          matchType: "DOMAIN",
          identifier: "@example.com",
          label: null,
          createdBy: "u-admin",
          createdAt: "2026-12-01T00:00:00Z",
        },
        {
          id: "w-4",
          scope: "WORKSPACE",
          channel: "TELEGRAM",
          matchType: "EXACT",
          identifier: "-100123",
          label: null,
          createdBy: "u-admin",
          createdAt: "2026-12-01T00:00:00Z",
        },
      ],
      personalEntries: [],
      canManageWorkspace: true,
    });
  });

  it("shows the AI suggestion first and sends a whitelisted override", async () => {
    const user = userEvent.setup();
    renderDetail(
      gate2With([
        {
          stepId: "send-1",
          channel: "GMAIL",
          mode: "ai",
          resolved: true,
          recipient: "ai.pick@example.com",
          suggestedRecipient: "ai.pick@example.com",
        },
      ]),
    );

    expect(await screen.findByText(/AI suggested recipient/)).toBeInTheDocument();
    const select = screen.getByRole("combobox");
    // The whitelist arrives after the detail: wait for its options before reading
    // them, so a loaded test machine cannot race the dropdown.
    await waitFor(() =>
      expect(
        within(select)
          .getAllByRole("option")
          .map((option) => option.textContent),
      ).toContain("finance@example.com"),
    );
    const options = within(select)
      .getAllByRole("option")
      .map((option) => option.textContent);
    // The AI suggestion is first; a domain rule is not a destination.
    expect(options[0]).toBe("Recommended — ai.pick@example.com");
    expect(options).toContain("finance@example.com");
    expect(options).not.toContain("@example.com");

    // The dropdown starts on the AI suggestion; the reviewer switches to a
    // manual pick first, then chooses another whitelisted address.
    await user.click(screen.getByRole("button", { name: /Choose recipient/ }));
    await user.selectOptions(select, "finance@example.com");
    await user.click(screen.getByRole("button", { name: /Approve & continue/ }));

    expect(api.respondInstance).toHaveBeenCalledWith("i-1", {
      approved: true,
      comments: undefined,
      deliveries: { "send-1": "finance@example.com" },
    });
  });

  it("shows a blocked destination before the reviewer approves", async () => {
    renderDetail(
      gate2With([
        {
          stepId: "send-1",
          channel: "GMAIL",
          mode: "manual",
          resolved: true,
          recipient: "outsider@example.org",
          suggestedRecipient: "outsider@example.org",
          allowed: false,
          reasonCode: "BLOCKED_NOT_WHITELISTED",
        },
      ]),
    );

    await screen.findByText(/Recipient set in the workflow/);
    expect(screen.getByTestId("blocked-send-1")).toHaveTextContent(
      /not on the workspace or personal whitelist/,
    );
    expect(screen.getByTestId("blocked-send-1")).toHaveTextContent(
      /approval will be refused/,
    );
  });

  it("hides the block once the reviewer picks a listed destination", async () => {
    const user = userEvent.setup();
    renderDetail(
      gate2With([
        {
          stepId: "send-1",
          channel: "GMAIL",
          mode: "manual",
          resolved: true,
          recipient: "outsider@example.org",
          suggestedRecipient: "outsider@example.org",
          allowed: false,
          reasonCode: "BLOCKED_NOT_WHITELISTED",
        },
      ]),
    );

    await screen.findByText(/Recipient set in the workflow/);
    expect(screen.getByTestId("blocked-send-1")).toBeInTheDocument();

    const select = screen.getByRole("combobox");
    await waitFor(() =>
      expect(
        within(select)
          .getAllByRole("option")
          .map((option) => option.textContent),
      ).toContain("finance@example.com"),
    );
    await user.click(screen.getByRole("button", { name: /Choose recipient/ }));
    await user.selectOptions(select, "finance@example.com");

    // The server checks the reviewer's pick, not the old destination, so the
    // block about the old one no longer applies.
    expect(screen.queryByTestId("blocked-send-1")).not.toBeInTheDocument();
  });

  it("does not block a destination the server allows", async () => {
    renderDetail(
      gate2With([
        {
          stepId: "send-1",
          channel: "GMAIL",
          mode: "manual",
          resolved: true,
          recipient: "finance@example.com",
          suggestedRecipient: "finance@example.com",
          allowed: true,
          reasonCode: null,
        },
      ]),
    );

    await screen.findByText(/Recipient set in the workflow/);
    expect(screen.queryByTestId("blocked-send-1")).not.toBeInTheDocument();
  });

  it("shows a rejected Gmail password before the reviewer approves", async () => {
    renderDetail(
      gate2With(
        [
          {
            stepId: "send-1",
            channel: "GMAIL",
            mode: "manual",
            resolved: true,
            recipient: "finance@example.com",
            suggestedRecipient: "finance@example.com",
            allowed: true,
            reasonCode: null,
          },
        ],
        { channel: "GMAIL", state: "REJECTED" },
      ),
    );

    await screen.findByText(/Recipient set in the workflow/);
    expect(screen.getByTestId("gmail-account")).toHaveTextContent(
      /Reconnect Gmail in Integrations/,
    );
  });

  it("shows no Gmail account warning while the account works", async () => {
    renderDetail(
      gate2With(
        [
          {
            stepId: "send-1",
            channel: "GMAIL",
            mode: "manual",
            resolved: true,
            recipient: "finance@example.com",
            suggestedRecipient: "finance@example.com",
            allowed: true,
            reasonCode: null,
          },
        ],
        { channel: "GMAIL", state: "OK" },
      ),
    );

    await screen.findByText(/Recipient set in the workflow/);
    expect(screen.queryByTestId("gmail-account")).not.toBeInTheDocument();
  });

  it("shows a rejected Telegram bot token before the reviewer approves", async () => {
    renderDetail(
      gate2With(
        [
          {
            stepId: "send-2",
            channel: "TELEGRAM",
            mode: "manual",
            resolved: true,
            recipient: "-100123",
            suggestedRecipient: "-100123",
            allowed: true,
            reasonCode: null,
          },
        ],
        undefined,
        { channel: "TELEGRAM", state: "REJECTED" },
      ),
    );

    await screen.findByText(/Recipient set in the workflow/);
    const warning = screen.getByTestId("telegram-account");
    expect(warning).toHaveTextContent(/Telegram rejected the stored bot token/);
    expect(warning).toHaveTextContent(/Reconnect Telegram in Integrations/);
    expect(warning).toHaveClass("text-danger");
    expect(screen.queryByTestId("gmail-account")).not.toBeInTheDocument();
  });

  it("shows a missing Telegram bot before the reviewer approves", async () => {
    renderDetail(
      gate2With(
        [
          {
            stepId: "send-2",
            channel: "TELEGRAM",
            mode: "manual",
            resolved: true,
            recipient: "-100123",
            suggestedRecipient: "-100123",
            allowed: true,
            reasonCode: null,
          },
        ],
        undefined,
        { channel: "TELEGRAM", state: "MISSING" },
      ),
    );

    await screen.findByText(/Recipient set in the workflow/);
    const warning = screen.getByTestId("telegram-account");
    expect(warning).toHaveTextContent(/no connected Telegram bot/);
    expect(warning).toHaveTextContent(/Connect Telegram in Integrations/);
    expect(warning).toHaveClass("text-danger");
  });

  it("shows a Telegram outage as a retry, not a reconnect", async () => {
    renderDetail(
      gate2With(
        [
          {
            stepId: "send-2",
            channel: "TELEGRAM",
            mode: "manual",
            resolved: true,
            recipient: "-100123",
            suggestedRecipient: "-100123",
            allowed: true,
            reasonCode: null,
          },
        ],
        undefined,
        { channel: "TELEGRAM", state: "UNREACHABLE" },
      ),
    );

    await screen.findByText(/Recipient set in the workflow/);
    const warning = screen.getByTestId("telegram-account");
    expect(warning).toHaveTextContent(/CASE could not reach Telegram/);
    expect(warning).toHaveTextContent(/Try again/);
    expect(warning).not.toHaveTextContent(/Reconnect/);
    expect(warning).toHaveClass("text-warning");
  });

  it("shows no Telegram account warning while the bot connection works", async () => {
    renderDetail(
      gate2With(
        [
          {
            stepId: "send-2",
            channel: "TELEGRAM",
            mode: "manual",
            resolved: true,
            recipient: "-100123",
            suggestedRecipient: "-100123",
            allowed: true,
            reasonCode: null,
          },
        ],
        undefined,
        { channel: "TELEGRAM", state: "OK" },
      ),
    );

    await screen.findByText(/Recipient set in the workflow/);
    expect(screen.queryByTestId("telegram-account")).not.toBeInTheDocument();
  });

  it("keeps the AI choice when the reviewer leaves it on auto", async () => {
    const user = userEvent.setup();
    renderDetail(
      gate2With([
        {
          stepId: "send-1",
          channel: "GMAIL",
          mode: "ai",
          resolved: true,
          recipient: "ai.pick@example.com",
          suggestedRecipient: "ai.pick@example.com",
        },
      ]),
    );

    await screen.findByText(/AI suggested recipient/);
    await user.click(screen.getByRole("button", { name: /Approve & continue/ }));

    expect(api.respondInstance).toHaveBeenCalledWith("i-1", {
      approved: true,
      comments: undefined,
    });
  });

  it("lets the reviewer pick a whitelisted Telegram chat when resolution is unresolved", async () => {
    const user = userEvent.setup();
    api.listWhitelist.mockResolvedValue({
      workspaceEntries: [
        {
          id: "tg-1",
          scope: "WORKSPACE",
          channel: "TELEGRAM",
          matchType: "EXACT",
          identifier: "-100111",
          label: null,
          createdBy: "u-admin",
          createdAt: "2026-12-01T00:00:00Z",
        },
        {
          id: "tg-2",
          scope: "WORKSPACE",
          channel: "TELEGRAM",
          matchType: "EXACT",
          identifier: "-100222",
          label: null,
          createdBy: "u-admin",
          createdAt: "2026-12-01T00:00:00Z",
        },
      ],
      personalEntries: [],
      canManageWorkspace: true,
    });
    renderDetail(
      gate2With([
        {
          stepId: "send-2",
          channel: "TELEGRAM",
          mode: "ai",
          resolved: false,
          error: "No authorised Telegram recipient could be resolved.",
        },
      ]),
    );

    await screen.findByText(/No authorised Telegram recipient/);
    const select = await screen.findByRole("combobox");
    await waitFor(() =>
      expect(
        within(select)
          .getAllByRole("option")
          .map((option) => option.textContent),
      ).toContain("Recommended — -100111"),
    );
    expect(
      within(select)
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toContain("Select a whitelisted destination");
    expect((select as HTMLSelectElement).value).toBe("");
    await user.selectOptions(select, "-100222");
    await user.click(screen.getByRole("button", { name: /Approve & continue/ }));

    expect(api.respondInstance).toHaveBeenCalledWith("i-1", {
      approved: true,
      comments: undefined,
      deliveries: { "send-2": "-100222" },
    });
  });

  it("offers a Telegram chat ID and shows its destination type", async () => {
    renderDetail(
      gate2With([
        {
          stepId: "send-2",
          channel: "TELEGRAM",
          mode: "ai",
          resolved: true,
          recipient: "-100123",
          suggestedRecipient: "-100123",
          destinationType: "NUMERIC",
        },
      ]),
    );

    const select = await screen.findByRole("combobox");
    const options = within(select)
      .getAllByRole("option")
      .map((option) => option.textContent);
    expect(options).toEqual(["Recommended — -100123"]);
    expect(
      screen.getByText(/Send to a whitelisted Telegram chat ID or @username/),
    ).toBeInTheDocument();
    expect(screen.getByTestId("destination-type-send-2")).toHaveTextContent(
      "Numeric chat ID",
    );
  });

  it("offers a whitelisted Telegram username with its resolved chat", async () => {
    api.listWhitelist.mockResolvedValue({
      workspaceEntries: [
        {
          id: "tg-1",
          scope: "WORKSPACE",
          channel: "TELEGRAM",
          matchType: "EXACT",
          identifier: "public_channel",
          label: "Public channel",
          createdBy: "u-admin",
          createdAt: "2026-12-01T00:00:00Z",
        },
        {
          id: "tg-2",
          scope: "WORKSPACE",
          channel: "TELEGRAM",
          matchType: "EXACT",
          identifier: "-100111",
          label: null,
          createdBy: "u-admin",
          createdAt: "2026-12-01T00:00:00Z",
        },
      ],
      personalEntries: [],
      canManageWorkspace: true,
    });
    const user = userEvent.setup();
    renderDetail(
      gate2With([
        {
          stepId: "send-2",
          channel: "TELEGRAM",
          mode: "manual",
          resolved: true,
          recipient: "@public_channel",
          suggestedRecipient: "@public_channel",
          destinationType: "USERNAME",
          resolvedDestination: {
            id: "-100987654321",
            type: "channel",
            username: "@public_channel",
          },
        },
      ]),
    );

    const select = await screen.findByRole("combobox");
    await waitFor(() =>
      expect(
        within(select)
          .getAllByRole("option")
          .map((option) => option.textContent),
      ).toContain("-100111"),
    );
    const options = within(select)
      .getAllByRole("option")
      .map((option) => option.textContent);
    expect(options).toEqual(["Recommended — @public_channel", "-100111"]);
    expect(screen.getByTestId("destination-type-send-2")).toHaveTextContent(
      "Telegram username",
    );
    expect(screen.getByTestId("resolved-chat-send-2")).toHaveTextContent(
      "channel · -100987654321",
    );
    expect(screen.getByText("Public channel")).toBeInTheDocument();
    await user.selectOptions(select, "-100111");
    await user.click(screen.getByRole("button", { name: /Approve & continue/ }));
    expect(api.respondInstance).toHaveBeenCalledWith("i-1", {
      approved: true,
      comments: undefined,
      deliveries: { "send-2": "-100111" },
    });
  });

  it("drops the tg: prefix from a Telegram suggestion", async () => {
    renderDetail(
      gate2With([
        {
          stepId: "send-2",
          channel: "TELEGRAM",
          mode: "ai",
          resolved: true,
          recipient: "tg:1103193915",
          suggestedRecipient: "tg:1103193915",
        },
      ]),
    );

    const select = await screen.findByRole("combobox");
    const options = within(select)
      .getAllByRole("option")
      .map((option) => option.textContent);
    expect(options[0]).toBe("Recommended — 1103193915");
    expect(options).not.toContain("Recommended — tg:1103193915");
  });
});

describe("RunDetail Gate 1 working copy", () => {
  const gate1 = base.pendingApproval as PendingApproval;
  const atGate1 = withRuns([], {
    pendingApproval: { ...gate1, step: { ...gate1.step, id: "gate_1" } },
  });

  it("lets an operator edit this run's steps at Gate 1", async () => {
    const onNotice = vi.fn();
    const user = userEvent.setup();
    renderDetail(atGate1, true, onNotice);

    await user.click(await screen.findByRole("button", { name: /Edit steps/ }));

    expect(screen.getByTestId("editor-stub")).toBeInTheDocument();
    expect(editor.props?.workingCopy).toMatchObject({
      instanceId: "i-1",
      name: "Refund case",
      revision: 0,
    });

    // The editor saved revision 1: back to the run, with the new detail.
    const saved: InstanceDetail = {
      ...atGate1,
      instance: { ...atGate1.instance, workingCopyRevision: 1 },
    };
    await waitFor(() =>
      (editor.props?.onWorkingCopySaved as (detail: InstanceDetail) => void)(saved),
    );

    expect(await screen.findByTestId("working-copy")).toHaveTextContent(
      "edited at Gate 1 (revision 1)",
    );
    expect(onNotice).toHaveBeenCalledWith(
      "Steps saved for this run (revision 1). Review them, then approve Gate 1.",
    );
  });

  it("offers no edit to a read-only user, but still shows an edit was made", async () => {
    renderDetail(
      { ...atGate1, instance: { ...atGate1.instance, workingCopyRevision: 2 } },
      false,
    );

    expect(await screen.findByTestId("working-copy")).toHaveTextContent("revision 2");
    expect(screen.queryByRole("button", { name: /Edit steps/ })).not.toBeInTheDocument();
  });

  it("offers no edit at Gate 2", async () => {
    renderDetail(
      withRuns([], {
        instance: { ...base.instance, currentStep: "gate_2" },
        pendingApproval: { ...gate1, step: { ...gate1.step, id: "gate_2" } },
      }),
    );

    await screen.findByText(/Approval gate/);
    expect(screen.queryByRole("button", { name: /Edit steps/ })).not.toBeInTheDocument();
  });
});

describe("RunDetail Gate 1 AI decision", () => {
  const gate1 = base.pendingApproval as PendingApproval;

  it("shows how sure the AI was and why it chose the template", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.87",
            explanation: "The request asks for a refund, which this template handles.",
            intentLabel: "refund request",
            method: "LLM",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent("Refund case");
    expect(card).toHaveTextContent("AI self-rated confidence: 0.87");
    expect(card).toHaveTextContent("not a probability");
    expect(card).not.toHaveTextContent("87% match");
    expect(card).toHaveTextContent("Chosen by the AI");
    expect(card).toHaveTextContent("Request type: refund request");
    expect(card).toHaveTextContent(
      "Why: The request asks for a refund, which this template handles.",
    );
  });

  it("says when the keyword fallback chose instead of the AI", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.25",
            explanation: "Chosen by keyword overlap.",
            intentLabel: null,
            method: "TOKENS",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent("Chosen by keyword match");
    expect(card).toHaveTextContent("Keyword similarity: 0.25");
    expect(card).toHaveTextContent("not a probability");
    // No fallback reason was recorded, so no outage note is shown.
    expect(screen.queryByTestId("ai-fallback-note")).not.toBeInTheDocument();
  });

  it("says when keyword matching chose because the AI model was unreachable", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.25",
            explanation: "Chosen by keyword overlap.",
            intentLabel: null,
            method: "TOKENS",
            fallbackReason: "OLLAMA_UNAVAILABLE",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent("Chosen by keyword match");
    expect(card).toHaveTextContent(
      "The AI model was not reachable, so keyword matching chose this workflow instead.",
    );
    expect(card).not.toHaveTextContent("OLLAMA_UNAVAILABLE");
  });

  it("explains a model timeout with plain words, not the raw code", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.25",
            explanation: "Chosen by keyword overlap.",
            intentLabel: null,
            method: "TOKENS",
            fallbackReason: "OLLAMA_TIMEOUT",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(screen.getByTestId("ai-fallback-note")).toHaveTextContent(
      "The AI model took too long to answer, so keyword matching chose this workflow instead.",
    );
    expect(card).not.toHaveTextContent("OLLAMA_TIMEOUT");
  });

  it("uses a safe sentence for a fallback code it does not know", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.25",
            explanation: "Chosen by keyword overlap.",
            intentLabel: null,
            method: "TOKENS",
            fallbackReason: "OLLAMA_SOMETHING_NEW",
          },
        },
      }),
    );

    const note = await screen.findByTestId("ai-fallback-note");
    expect(note).toHaveTextContent(
      "The AI model did not give a usable answer, so keyword matching chose this workflow instead.",
    );
    expect(note).not.toHaveTextContent("OLLAMA_SOMETHING_NEW");
  });

  it("separates the model estimate from the word overlap, and shows the evidence", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.95",
            confidenceBasis: "MODEL_ESTIMATE",
            modelConfidence: "0.95",
            lexicalSimilarity: "0.34",
            matchedTerms: 5,
            explanation: "The steps review the refund request.",
            intentLabel: "refund request",
            method: "LLM",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent("AI self-rated confidence: 0.95");
    expect(card).toHaveTextContent("Word overlap with this workflow: 0.34");
    expect(card).toHaveTextContent("5 request terms also occur in this workflow's steps");
    expect(card).toHaveTextContent("Match accepted");
  });

  it("shows the evidence score beside the model estimate, fit and lead", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.63",
            confidenceBasis: "MATCHING_EVIDENCE",
            modelConfidence: "0.95",
            lexicalSimilarity: "0.90",
            matchedTerms: 3,
            scoreMargin: "0.00",
            explanation: "The steps review the invoice.",
            intentLabel: "invoice request",
            method: "LLM",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent("Matching evidence score: 0.63");
    expect(card).toHaveTextContent("AI self-rated confidence: 0.95");
    expect(card).toHaveTextContent("Template fit: 0.90");
    expect(card).toHaveTextContent("Lead over the next best workflow: 0.00");
    expect(card).toHaveTextContent("3 request terms also occur");
    // A zero lead suggests a review. An older record without competitor detail
    // gets a neutral sentence because it cannot tell a tie from lower overlap.
    expect(card).toHaveTextContent("Review suggested");
    expect(card).not.toHaveTextContent("Match accepted");
    const warning = screen.getByTestId("ai-margin-warning");
    expect(warning).toHaveTextContent("Check another workflow.");
    expect(warning).toHaveTextContent(
      "Another active workflow may have the same or a higher word-overlap score. Compare active workflows before you approve.",
    );
    expect(warning).not.toHaveTextContent("Tie with another workflow.");
  });

  it("warns at Gate 1 when another workflow ties on word overlap", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.63",
            confidenceBasis: "MATCHING_EVIDENCE",
            modelConfidence: "0.95",
            lexicalSimilarity: "0.90",
            matchedTerms: 3,
            scoreMargin: "0.00",
            marginCompetitorId: "t-2",
            marginCompetitorName: "Invoice payment approval request",
            marginCompetitorScore: "0.90",
            marginTiedOthers: 2,
            explanation: "The steps review the invoice.",
            intentLabel: "invoice request",
            method: "LLM",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent("Review suggested");
    expect(card).not.toHaveTextContent("Match accepted");
    const warning = screen.getByTestId("ai-margin-warning");
    expect(warning).toHaveTextContent("Tie with another workflow.");
    expect(warning).toHaveTextContent(
      '"Invoice payment approval request" has the same word-overlap score as "Refund case". The AI chose "Refund case" from the workflow content. Compare both before you approve.',
    );
    expect(warning).toHaveTextContent(
      "Word overlap: 0.90 for this workflow, 0.90 for the other workflow.",
    );
    expect(warning).toHaveTextContent("Other workflow ID: t-2");
    expect(warning).toHaveTextContent(
      "2 more workflows have the same score as this workflow.",
    );
    expect(card).toHaveTextContent("Lead over the next best workflow: 0.00.");
    expect(warning).not.toHaveTextContent("Another workflow has more word overlap.");
  });

  it("warns when the chosen workflow has less word overlap than another workflow", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.33",
            confidenceBasis: "MATCHING_EVIDENCE",
            modelConfidence: "0.95",
            lexicalSimilarity: "0.22",
            matchedTerms: 5,
            scoreMargin: "-0.05",
            marginCompetitorId: "t-2",
            marginCompetitorName: "Live Verification Gmail 20261215-153700",
            marginCompetitorScore: "0.27",
            marginTiedOthers: 0,
            explanation: "The steps summarise the email and send it to Telegram.",
            intentLabel: "Email Summary to Telegram",
            method: "LLM",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent("Review suggested");
    expect(card).not.toHaveTextContent("Match accepted");
    expect(card).toHaveTextContent("Lead over the next best workflow: -0.05.");
    expect(card).not.toHaveTextContent("Lead over the next best workflow: 0.00.");
    const warning = screen.getByTestId("ai-margin-warning");
    expect(warning).toHaveTextContent("Another workflow has more word overlap.");
    expect(warning).toHaveTextContent(
      '"Live Verification Gmail 20261215-153700" has a higher word-overlap score than "Refund case" (0.27 vs 0.22). The AI chose "Refund case" from the workflow content. Compare both before you approve.',
    );
    expect(warning).toHaveTextContent(
      "Word overlap: 0.22 for this workflow, 0.27 for the other workflow.",
    );
    expect(warning).toHaveTextContent("Other workflow ID: t-2");
    expect(warning).not.toHaveTextContent("same word-overlap score");
    expect(warning).not.toHaveTextContent("Tie with another workflow.");
  });

  it("treats a legacy zero margin with a higher competitor score as lower overlap", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.33",
            confidenceBasis: "MATCHING_EVIDENCE",
            modelConfidence: "0.95",
            lexicalSimilarity: "0.22",
            matchedTerms: 5,
            scoreMargin: "0.00",
            marginCompetitorId: "t-2",
            marginCompetitorName: "Live Verification Gmail 20261215-153700",
            marginCompetitorScore: "0.27",
            marginTiedOthers: 0,
            explanation: "The steps summarise the email and send it to Telegram.",
            intentLabel: "Email Summary to Telegram",
            method: "LLM",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent("Lead over the next best workflow: -0.05.");
    expect(card).not.toHaveTextContent("Lead over the next best workflow: 0.00.");
    const warning = screen.getByTestId("ai-margin-warning");
    expect(warning).toHaveTextContent("Another workflow has more word overlap.");
    expect(warning).toHaveTextContent(
      '"Live Verification Gmail 20261215-153700" has a higher word-overlap score than "Refund case" (0.27 vs 0.22).',
    );
    expect(warning).not.toHaveTextContent("same word-overlap score");
    expect(warning).not.toHaveTextContent("Tie with another workflow.");
  });

  it("warns at Gate 1 when the lead over the next workflow is small", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.64",
            confidenceBasis: "MATCHING_EVIDENCE",
            modelConfidence: "0.95",
            lexicalSimilarity: "0.90",
            matchedTerms: 3,
            scoreMargin: "0.01",
            marginCompetitorId: "t-2",
            marginCompetitorName: "Refund case copy",
            marginCompetitorScore: "0.89",
            marginTiedOthers: 1,
            explanation: "The steps review the refund.",
            intentLabel: "refund request",
            method: "LLM",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent("Review suggested");
    const warning = screen.getByTestId("ai-margin-warning");
    expect(warning).toHaveTextContent("Close match.");
    expect(warning).toHaveTextContent(
      '"Refund case copy" is close to "Refund case" on word overlap (lead 0.01). The AI chose "Refund case". Compare both before you approve.',
    );
    expect(warning).toHaveTextContent(
      "1 more workflow has the same score as this workflow.",
    );
  });

  it("shows no margin warning when the lead is above the threshold", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.70",
            confidenceBasis: "MATCHING_EVIDENCE",
            modelConfidence: "0.95",
            lexicalSimilarity: "0.90",
            matchedTerms: 3,
            scoreMargin: "0.05",
            marginCompetitorId: "t-2",
            marginCompetitorName: "Refund case copy",
            marginCompetitorScore: "0.85",
            explanation: "The steps review the refund.",
            intentLabel: "refund request",
            method: "LLM",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent("Match accepted");
    expect(card).not.toHaveTextContent("Review suggested");
    expect(screen.queryByTestId("ai-margin-warning")).not.toBeInTheDocument();
  });

  it("shows no margin warning when an older record has no score margin", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.63",
            confidenceBasis: "MATCHING_EVIDENCE",
            modelConfidence: "0.95",
            lexicalSimilarity: "0.90",
            matchedTerms: 3,
            explanation: "The steps review the refund.",
            intentLabel: "refund request",
            method: "LLM",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent("Match accepted");
    expect(screen.queryByTestId("ai-margin-warning")).not.toBeInTheDocument();
  });

  it("shows the keyword score only when the model gave no estimate", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.31",
            confidenceBasis: "LEXICAL_SIMILARITY",
            modelConfidence: null,
            lexicalSimilarity: "0.31",
            matchedTerms: 3,
            explanation: "Chosen by keyword overlap.",
            intentLabel: null,
            method: "TOKENS",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent("Keyword similarity: 0.31");
    expect(card).not.toHaveTextContent("self-rated");
    expect(card).toHaveTextContent("Match accepted");
    expect(screen.queryByTestId("ai-margin-warning")).not.toBeInTheDocument();
  });

  it("explains a template the AI drafted because nothing matched", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.12",
            explanation: "The steps review the permit request.",
            intentLabel: "permit application",
            method: "LLM",
            drafted: true,
            noMatchExplanation: "None of the templates handle permits.",
            draftName: "Beekeeping permit",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent("New template drafted by the AI");
    expect(card).toHaveTextContent("Draft · needs approval");
    // On a no-match the model's confidence is not a match score.
    expect(card).not.toHaveTextContent("12%");
    expect(card).toHaveTextContent("Beekeeping permit");
    expect(card).toHaveTextContent(
      "Why no existing template: None of the templates handle permits.",
    );
    expect(card).toHaveTextContent("Why this draft: The steps review the permit request.");
    expect(card).toHaveTextContent("This draft runs once, for this request only.");
    expect(card).not.toHaveTextContent("Chosen by the AI");
    expect(screen.queryByTestId("ai-missing-details")).not.toBeInTheDocument();
    expect(screen.queryByTestId("ai-margin-warning")).not.toBeInTheDocument();
  });

  it("names the reason matching refused when the AI drafted instead", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.95",
            explanation: "The steps review the permit request.",
            intentLabel: "permit application",
            method: "LLM",
            drafted: true,
            noMatchExplanation: "None of the templates handle permits.",
            draftName: "Beekeeping permit",
            reasonCode: "NO_TOKEN_GROUNDING",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent(
      "Why no automatic match: The AI's choice was not supported by the request text.",
    );
  });

  it("hides an unknown reason code instead of printing it", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.95",
            explanation: "The steps review the permit request.",
            intentLabel: "permit application",
            method: "LLM",
            drafted: true,
            draftName: "Beekeeping permit",
            reasonCode: "SOMETHING_NEW",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).not.toHaveTextContent("SOMETHING_NEW");
    expect(card).not.toHaveTextContent("Why no automatic match");
  });

  it("renders a record with no reason code, as an older run has none", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.95",
            explanation: "The steps review the permit request.",
            intentLabel: "permit application",
            method: "LLM",
            drafted: true,
            draftName: "Beekeeping permit",
          },
        },
      }),
    );

    const card = await screen.findByTestId("ai-decision");
    expect(card).toHaveTextContent("Beekeeping permit");
    expect(card).not.toHaveTextContent("Why no automatic match");
  });

  it("warns the approver about details the AI thinks are missing", async () => {
    renderDetail(
      withRuns([], {
        pendingApproval: {
          ...gate1,
          aiDecision: {
            confidence: "0.10",
            explanation: "The steps review the leave application.",
            intentLabel: "leave application",
            method: "LLM",
            drafted: true,
            noMatchExplanation: "No template handles leave.",
            draftName: "Annual leave",
            missingDetails: ["employee ID", "department"],
            clarificationQuestion: "What is your employee ID?",
          },
        },
      }),
    );

    const missing = await screen.findByTestId("ai-missing-details");
    expect(missing).toHaveTextContent(
      "The AI thinks these details are missing: employee ID, department",
    );
    expect(missing).toHaveTextContent("Question for the sender: What is your employee ID?");
  });

  it("shows no AI card for a run started by hand", async () => {
    renderDetail(withRuns([]));

    await screen.findByText(/Approval gate — step 2 of 4/);
    expect(screen.queryByTestId("ai-decision")).not.toBeInTheDocument();
  });

  it("shows how an OCR upload was read, with confidence and truncation", async () => {
    const chars = 12_000;
    const totalChars = 18_000;
    renderDetail(
      withRuns(
        [
          {
            runId: "r-1",
            instanceId: "i-1",
            stepId: "intake-1",
            stepType: "intake",
            status: "COMPLETED",
            performedBy: "u-operator",
            result: {
              fileName: "aduan.png",
              method: "ocr",
              text: "Aduan kerosakan penghawa dingin",
              language: "msa",
              languagesRequested: "eng+msa",
              languageFallback: true,
              confidence: 91.5,
              lowConfidence: false,
              truncated: true,
              chars,
              totalChars,
              pages: 1,
            },
            startedAt: "2026-12-04T10:00:00Z",
            finishedAt: "2026-12-04T10:01:00Z",
          },
        ],
        {
          instance: {
            ...base.instance,
            steps: [
              ...base.instance.steps,
              { id: "intake-1", name: "Upload the scan", type: "intake", description: "" },
            ],
          },
        },
      ),
    );

    await screen.findByText("Upload the scan");
    expect(screen.getByText("Language: msa")).toBeInTheDocument();
    // A requested language that was not installed is shown, not hidden.
    expect(
      screen.getByText("Requested eng+msa; read with msa"),
    ).toBeInTheDocument();
    expect(screen.getByText("Confidence: 91.5%")).toBeInTheDocument();
    expect(
      screen.getByText(
        `Truncated: first ${chars.toLocaleString()} of ${totalChars.toLocaleString()} characters`,
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId("reading-hidden")).toHaveTextContent(
      "Extracted text is hidden from this view for privacy.",
    );
    expect(
      screen.queryByText("Aduan kerosakan penghawa dingin"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText(/OCR can contain errors/),
    ).toBeInTheDocument();
  });

  it("shows the paused File Intake step with its own formats and instruction", async () => {
    const intake = {
      kind: "intake" as const,
      instanceId: "i-1",
      stepNumber: 2,
      totalSteps: 4,
      step: {
        id: "intake-1",
        name: "Upload the signed form",
        type: "intake" as const,
        description: "Attach the form for this case.",
      },
      acceptedFileTypes: ["pdf", "docx"],
      instruction: "Read the signed form.",
    };
    renderDetail(
      withRuns([], {
        pendingApproval: intake,
        instance: {
          ...base.instance,
          currentStep: "intake-1",
          steps: [
            ...base.instance.steps,
            {
              id: "intake-1",
              name: "Upload the signed form",
              type: "intake",
              description: "Attach the form for this case.",
            },
          ],
        },
      }),
    );

    const card = await screen.findByTestId("intake-step");
    expect(card).toHaveTextContent("Upload the signed form");
    expect(card).toHaveTextContent("Attach the form for this case.");
    expect(card).toHaveTextContent("Choose one document to continue.");
    expect(card).toHaveTextContent("Accepts pdf / docx");
    expect(card).toHaveTextContent("AI will read: Read the signed form.");
    // The upload interface belongs to this step, not to a gate.
    expect(screen.queryByText(/Approval gate/)).not.toBeInTheDocument();
  });

  it("uploads the chosen document for this run and intake step", async () => {
    const intake = {
      kind: "intake" as const,
      instanceId: "i-1",
      stepNumber: 2,
      totalSteps: 4,
      step: {
        id: "intake-1",
        name: "Upload the signed form",
        type: "intake" as const,
        description: "",
      },
      acceptedFileTypes: ["pdf"],
      instruction: null,
    };
    const detail = withRuns([], {
      pendingApproval: intake,
      instance: {
        ...base.instance,
        currentStep: "intake-1",
        steps: [
          ...base.instance.steps,
          { id: "intake-1", name: "Upload the signed form", type: "intake", description: "" },
        ],
      },
    });
    api.uploadIntake.mockResolvedValue({
      ...detail,
      instance: { ...detail.instance, status: "COMPLETED", currentStep: null },
      pendingApproval: null,
    });
    renderDetail(detail);
    const user = userEvent.setup();
    await screen.findByTestId("intake-step");

    const file = new File(["%PDF-1.4"], "letter.pdf", { type: "application/pdf" });
    await user.upload(screen.getByLabelText("Execution document"), file);
    expect(screen.getByText(/letter.pdf \(/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Upload & read/ }));

    expect(api.uploadIntake).toHaveBeenCalledWith("i-1", file);
  });

  it("replaces the chosen file and lets it be removed", async () => {
    const intake = {
      kind: "intake" as const,
      instanceId: "i-1",
      stepNumber: 2,
      totalSteps: 4,
      step: {
        id: "intake-1",
        name: "Upload the documents",
        type: "intake" as const,
        description: "",
      },
      acceptedFileTypes: ["pdf", "txt"],
      instruction: null,
    };
    const detail = withRuns([], {
      pendingApproval: intake,
      instance: {
        ...base.instance,
        currentStep: "intake-1",
        steps: [
          ...base.instance.steps,
          {
            id: "intake-1",
            name: "Upload the documents",
            type: "intake",
            description: "",
          },
        ],
      },
    });
    api.uploadIntake.mockResolvedValue({
      ...detail,
      instance: { ...detail.instance, status: "COMPLETED", currentStep: null },
      pendingApproval: null,
    });
    renderDetail(detail);
    const user = userEvent.setup();
    await screen.findByTestId("intake-step");

    const letter = new File(["%PDF-1.4"], "letter.pdf", { type: "application/pdf" });
    const notes = new File(["notes"], "notes.txt", { type: "text/plain" });
    const input = screen.getByLabelText("Execution document");

    // One pick shows one name; a second pick replaces the first.
    await user.upload(input, [letter, notes]);
    expect(screen.getByTestId("intake-file")).toHaveTextContent("letter.pdf");
    expect(screen.getByTestId("intake-file")).not.toHaveTextContent("notes.txt");

    await user.upload(input, notes);
    expect(screen.getByTestId("intake-file")).toHaveTextContent("notes.txt");
    expect(screen.getByTestId("intake-file")).not.toHaveTextContent("letter.pdf");

    await user.click(screen.getByRole("button", { name: "Remove notes.txt" }));
    expect(screen.queryByTestId("intake-file")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Upload & read file" }),
    ).toBeDisabled();
  });

  it("shows the 422 message, resets the button and lets the operator retry", async () => {
    const intake = {
      kind: "intake" as const,
      instanceId: "i-1",
      stepNumber: 2,
      totalSteps: 4,
      step: {
        id: "intake-1",
        name: "Upload the document",
        type: "intake" as const,
        description: "",
      },
      acceptedFileTypes: ["pdf"],
      instruction: null,
    };
    const detail = withRuns([], {
      pendingApproval: intake,
      instance: {
        ...base.instance,
        currentStep: "intake-1",
        steps: [
          ...base.instance.steps,
          { id: "intake-1", name: "Upload the document", type: "intake", description: "" },
        ],
      },
    });
    api.uploadIntake
      .mockRejectedValueOnce(new Error("The file must be 15 MB or smaller."))
      .mockResolvedValueOnce({
        ...detail,
        instance: { ...detail.instance, status: "COMPLETED", currentStep: null },
        pendingApproval: null,
      });
    renderDetail(detail);
    const user = userEvent.setup();
    await screen.findByTestId("intake-step");

    const file = new File(["%PDF-1.4"], "letter.pdf", { type: "application/pdf" });
    await user.upload(screen.getByLabelText("Execution document"), file);
    await user.click(screen.getByRole("button", { name: "Upload & read file" }));

    expect(await screen.findByText("The file must be 15 MB or smaller.")).toBeInTheDocument();
    // The chosen file and the button are ready for a second try.
    expect(screen.getByTestId("intake-file")).toHaveTextContent("letter.pdf");
    const retry = screen.getByRole("button", { name: "Upload & read file" });
    expect(retry).toBeEnabled();

    await user.click(retry);
    await waitFor(() =>
      expect(api.uploadIntake).toHaveBeenCalledTimes(2),
    );
  });

  it("prevents a second submission while the first upload runs", async () => {
    const intake = {
      kind: "intake" as const,
      instanceId: "i-1",
      stepNumber: 2,
      totalSteps: 4,
      step: {
        id: "intake-1",
        name: "Upload the document",
        type: "intake" as const,
        description: "",
      },
      acceptedFileTypes: ["pdf"],
      instruction: null,
    };
    const detail = withRuns([], {
      pendingApproval: intake,
      instance: {
        ...base.instance,
        currentStep: "intake-1",
        steps: [
          ...base.instance.steps,
          { id: "intake-1", name: "Upload the document", type: "intake", description: "" },
        ],
      },
    });
    let finish: ((value: InstanceDetail) => void) | undefined;
    api.uploadIntake.mockReturnValue(
      new Promise<InstanceDetail>((resolve) => {
        finish = resolve;
      }),
    );
    renderDetail(detail);
    const user = userEvent.setup();
    await screen.findByTestId("intake-step");

    const file = new File(["%PDF-1.4"], "letter.pdf", { type: "application/pdf" });
    await user.upload(screen.getByLabelText("Execution document"), file);
    const button = screen.getByRole("button", { name: "Upload & read file" });
    await user.click(button);
    await user.click(button);

    expect(api.uploadIntake).toHaveBeenCalledTimes(1);
    finish?.({
      ...detail,
      instance: { ...detail.instance, status: "COMPLETED", currentStep: null },
      pendingApproval: null,
    });
    await waitFor(() =>
      expect(screen.queryByTestId("intake-step")).toBeNull(),
    );
  });


  it("marks a low-confidence OCR reading as something to check", async () => {
    renderDetail(
      withRuns(
        [
          {
            runId: "r-2",
            instanceId: "i-1",
            stepId: "intake-1",
            stepType: "intake",
            status: "COMPLETED",
            performedBy: "u-operator",
            result: {
              fileName: "blur.jpg",
              method: "ocr",
              text: "blurry text",
              confidence: 24.5,
              lowConfidence: true,
              truncated: false,
              chars: 11,
              totalChars: 11,
            },
            startedAt: "2026-12-04T10:00:00Z",
            finishedAt: "2026-12-04T10:01:00Z",
          },
        ],
        {
          instance: {
            ...base.instance,
            steps: [
              ...base.instance.steps,
              { id: "intake-1", name: "Upload the scan", type: "intake", description: "" },
            ],
          },
        },
      ),
    );

    await screen.findByText("Upload the scan");
    expect(screen.getByText(/Confidence: 24.5% \(low — check the reading\)/)).toBeInTheDocument();
    expect(screen.queryByText("blurry text")).not.toBeInTheDocument();
  });

  it("hides the extracted reading but keeps its size metadata", async () => {
    renderDetail(
      withRuns(
        [
          {
            runId: "r-3",
            instanceId: "i-1",
            stepId: "intake-1",
            stepType: "intake",
            status: "COMPLETED",
            performedBy: "u-operator",
            result: {
              fileName: "long-letter.txt",
              method: "text",
              text: "x".repeat(4_000),
              chars: 12_000,
              totalChars: 12_000,
              truncated: false,
            },
            startedAt: "2026-12-04T10:00:00Z",
            finishedAt: "2026-12-04T10:01:00Z",
          },
        ],
        {
          instance: {
            ...base.instance,
            steps: [
              ...base.instance.steps,
              { id: "intake-1", name: "Upload the scan", type: "intake", description: "" },
            ],
          },
        },
      ),
    );

    await screen.findByText("Upload the scan");
    expect(screen.getByTestId("reading-hidden")).toBeInTheDocument();
    expect(screen.queryByText(/x{50}/)).not.toBeInTheDocument();
    expect(screen.getByText("12,000 characters")).toBeInTheDocument();
  });

  it("does not show AI step output as a document reading", async () => {
    renderDetail(
      withRuns(
        [
          {
            runId: "r-ai",
            instanceId: "i-1",
            stepId: "ai-1",
            stepType: "llm_agent",
            status: "COMPLETED",
            performedBy: null,
            result: {
              text: "Private model answer",
              model: "stub-model",
              usedAi: true,
            },
            startedAt: "2026-12-04T10:00:00Z",
            finishedAt: "2026-12-04T10:01:00Z",
          },
        ],
        {
          pendingApproval: null,
          instance: {
            ...base.instance,
            steps: [
              ...base.instance.steps,
              {
                id: "ai-1",
                name: "Summarise the request",
                type: "llm_agent",
                description: "",
              },
            ],
          },
        },
      ),
    );

    await screen.findByText("Summarise the request");
    expect(screen.queryByText("Private model answer")).not.toBeInTheDocument();
    expect(screen.queryByText(/Read from/)).not.toBeInTheDocument();
    expect(screen.queryByTestId("reading-hidden")).not.toBeInTheDocument();
  });
});
