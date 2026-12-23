import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Template } from "../../api/types";
import NodeSettingsModal from "./components/editor/NodeSettingsModal";
import type { CanvasNodeData } from "./components/editor/nodes/TriggerNode";
import {
  NO_NODE_CAPABILITIES,
  WorkflowEditor,
  loadNodeCapabilities,
} from "./WorkflowEditor";

const api = vi.hoisted(() => ({
  createTemplate: vi.fn(),
  createTemplateVersion: vi.fn(),
  getTemplate: vi.fn(),
  updateTemplate: vi.fn(),
  updateInstanceSteps: vi.fn(),
}));

vi.mock("../../api/client", () => {
  class MockApiError extends Error {
    status = 409;
    code = "CONFLICT";
    details: Record<string, unknown> = {};
  }
  return {
    ...api,
    ApiError: MockApiError,
    errorMessage: (error: unknown) =>
      error instanceof Error ? error.message : "Something went wrong.",
  };
});

vi.mock("../../components/tour/useTour", () => ({
  useSectionTour: () => ({ replay: () => undefined }),
}));

// The node cards measure themselves with ResizeObserver, which jsdom lacks.
class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
(globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver =
  ResizeObserverStub;

function template(overrides: Partial<Template> = {}): Template {
  return {
    templateId: "t-1",
    lineageId: "l-1",
    name: "Frozen case",
    version: 1,
    steps: [
      {
        id: "notice-1",
        name: "Notify the case",
        type: "notification",
        description: "",
        config: {},
        position: { x: 80, y: 80 },
      },
    ],
    origin: "MANUAL",
    isActive: true,
    createdBy: "u-operator",
    createdAt: "2026-12-04T10:00:00Z",
    updatedAt: "2026-12-04T10:00:00Z",
    reviewStatus: "APPROVED",
    reviewedBy: "u-approver",
    reviewComments: "Reviewed.",
    reviewedAt: "2026-12-04T11:00:00Z",
    reviews: [],
    ...overrides,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("WorkflowEditor template lifecycle", () => {
  it("creates a new version from an approved template and saves into its id", async () => {
    const onTemplateIdChange = vi.fn();
    const approved = template();
    const created = template({
      templateId: "t-2",
      version: 2,
      basedOnVersion: 1,
      reviewStatus: "PENDING",
      isActive: false,
    });
    // The URL/templateId change makes the editor reload the new row.
    api.getTemplate.mockImplementation(async (id: string) =>
      id === "t-2" ? created : approved,
    );
    api.createTemplateVersion.mockResolvedValue(created);
    api.updateTemplate.mockResolvedValue(created);
    const user = userEvent.setup();

    render(
      <WorkflowEditor
        workflowId="t-1"
        onBack={vi.fn()}
        onTemplateIdChange={onTemplateIdChange}
      />,
    );

    // An approved template is frozen: Save becomes an explicit version action.
    const versionButton = await screen.findByRole("button", {
      name: "Create new version",
    });
    await user.click(versionButton);

    await waitFor(() => expect(api.createTemplateVersion).toHaveBeenCalledWith("t-1"));
    // The canvas is saved into the NEW version's id, never the approved one.
    await waitFor(() =>
      expect(api.updateTemplate).toHaveBeenCalledWith(
        "t-2",
        expect.objectContaining({ name: "Frozen case" }),
      ),
    );
    expect(onTemplateIdChange).toHaveBeenCalledWith("t-2");
    // The editor now shows the pending version and offers a normal Save.
    expect((await screen.findAllByText("PENDING")).length).toBeGreaterThan(0);
    expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
  });

  it("saves a pending template with a plain PUT and creates no version", async () => {
    const pending = template({
      reviewStatus: "PENDING",
      isActive: false,
      reviewComments: "Awaiting operator approval.",
    });
    api.getTemplate.mockResolvedValue(pending);
    api.updateTemplate.mockResolvedValue(pending);
    const user = userEvent.setup();

    render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);

    const saveButton = await screen.findByRole("button", { name: "Save" });
    await user.click(saveButton);

    await waitFor(() =>
      expect(api.updateTemplate).toHaveBeenCalledWith("t-1", expect.any(Object)),
    );
    expect(api.createTemplateVersion).not.toHaveBeenCalled();
  });

  it("shows and saves the template purpose on a pending draft", async () => {
    const pending = template({
      reviewStatus: "PENDING",
      isActive: false,
      reviewComments: "Awaiting operator approval.",
      purpose: "Handle refund requests and send a decision letter.",
    });
    api.getTemplate.mockResolvedValue(pending);
    api.updateTemplate.mockResolvedValue(pending);
    const user = userEvent.setup();

    render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);

    const purpose = await screen.findByLabelText("Purpose");
    expect(purpose).toHaveValue("Handle refund requests and send a decision letter.");

    await user.clear(purpose);
    await user.type(purpose, "Handle supplier invoices and send a receipt.");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(api.updateTemplate).toHaveBeenCalledWith(
        "t-1",
        expect.objectContaining({
          purpose: "Handle supplier invoices and send a receipt.",
        }),
      ),
    );
  });

  it("shows the purpose read-only for an approved template", async () => {
    api.getTemplate.mockResolvedValue(
      template({ purpose: "Handle refund requests and send a decision letter." }),
    );

    render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);

    const purpose = await screen.findByLabelText("Purpose");
    expect(purpose).toHaveValue("Handle refund requests and send a decision letter.");
    expect(purpose).toHaveAttribute("readonly");
  });

  it("does not rename an approved template in place", async () => {
    api.getTemplate.mockResolvedValue(template());
    const user = userEvent.setup();

    render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);

    const title = await screen.findByRole("button", {
      name: /Frozen case/,
    });
    await user.click(title);

    // No rename textbox appears; a notice explains the version rule instead.
    expect(screen.queryByLabelText("Workflow name")).not.toBeInTheDocument();
    expect(
      screen.getByText(/Approved workflows are frozen/),
    ).toBeInTheDocument();
  });
});

describe("IF/ELSE mode settings", () => {
  const logicNode = (config: Record<string, unknown>) =>
    ({
      id: "logic-1",
      type: "logic-condition",
      position: { x: 0, y: 0 },
      config,
    }) as unknown as CanvasNodeData;

  const renderModal = (
    config: Record<string, unknown>,
    capabilities = {
      selectionConditions: false,
      selectionConditionsConfigured: false,
      branchConditions: false,
    },
  ) =>
    render(
      <NodeSettingsModal
        node={logicNode(config)}
        onClose={vi.fn()}
        onUpdateConfig={vi.fn()}
        capabilities={capabilities}
      />,
    );

  it("warns that a selection condition is not enforced while the server flag is off", () => {
    renderModal({ mode: "selection", expression: "source == 'GMAIL'" });
    expect(screen.getByText(/not applied yet/i)).toBeInTheDocument();
  });

  it("hides the warning when the server enforces selection conditions", () => {
    renderModal(
      { mode: "selection", expression: "source == 'GMAIL'" },
      {
        selectionConditions: true,
        selectionConditionsConfigured: true,
        branchConditions: false,
      },
    );
    expect(screen.queryByText(/not applied yet/i)).not.toBeInTheDocument();
  });

  it("offers execution branching with TRUE, FALSE and join targets", () => {
    renderModal({
      mode: "branch",
      expression: "subject != ''",
      routes: { true: "notify-urgent", false: "notify-normal", join: "send" },
    });
    expect(
      screen.getByRole("option", { name: "Choose which steps run next" }),
    ).not.toBeDisabled();
    // No dropdowns to fill in twice: the paths are read from the wires (here
    // the stored routes, since the modal gets no canvas) and shown as a summary.
    const summary = screen.getByTestId("branch-summary");
    expect(summary).toHaveTextContent("Yes →");
    expect(summary).toHaveTextContent("No →");
    expect(summary).toHaveTextContent("Then →");
    expect(screen.queryByLabelText("If yes, go to")).toBeNull();
  });

  it("shows an existing IF/ELSE step as informational", () => {
    renderModal({ mode: "if-else", expression: "subject != ''" });
    expect(screen.getByLabelText("What should it do?")).toHaveValue("");
  });

  it("explains each choice in one short line, with the detail on hover", () => {
    renderModal({ mode: "selection", expression: "source == 'GMAIL'" });
    expect(
      screen.getByText("Only matching requests start this workflow."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("img", { name: /Checked before the workflow starts/ }),
    ).toHaveAttribute("title");
    // The stored expression shows as plain choices, never as code.
    expect(screen.getByLabelText("Field to check")).toHaveValue("source");
    expect(screen.getByLabelText("Rule")).toHaveValue("is");
    expect(screen.getByLabelText("Value")).toHaveValue("GMAIL");
    expect(screen.queryByDisplayValue("source == 'GMAIL'")).toBeNull();
  });

  it("keeps the warning when configuration is on but enforcement is unavailable", () => {
    renderModal(
      { mode: "selection", expression: "source == 'GMAIL'" },
      {
        selectionConditions: false,
        selectionConditionsConfigured: true,
        branchConditions: false,
      },
    );
    expect(screen.getByText(/not applied yet/i)).toBeInTheDocument();
  });

  it("shows an unrecognised mode as unsupported instead of informational", () => {
    renderModal({ mode: "switch", expression: "subject != ''" });
    expect(screen.getByLabelText("What should it do?")).toHaveValue(
      "__unsupported__",
    );
    expect(screen.getByText(/does not understand/i)).toBeInTheDocument();
  });

  it("defaults every capability to off when the server omits them", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, json: async () => ({ nodes: [] }) }),
    );
    await expect(loadNodeCapabilities()).resolves.toEqual(NO_NODE_CAPABILITIES);
  });

  it("reads the capability flags when the server sends them", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          nodes: [],
          capabilities: {
            selectionConditions: false,
            selectionConditionsConfigured: true,
            branchConditions: false,
          },
        }),
      }),
    );
    await expect(loadNodeCapabilities()).resolves.toEqual({
      selectionConditions: false,
      selectionConditionsConfigured: true,
      branchConditions: false,
    });
  });
});

describe("IF/ELSE save and reload", () => {
  const selectionStep = {
    id: "gate-1",
    name: "Selection condition",
    type: "logic_condition" as const,
    description: "",
    config: { mode: "selection", expression: "source == 'GMAIL'" },
    position: { x: 80, y: 200 },
  };

  it("keeps a saved selection condition when the template is saved again", async () => {
    const pending = template({
      reviewStatus: "PENDING",
      isActive: false,
      steps: [
        {
          id: "notice-1",
          name: "Notify the case",
          type: "notification",
          description: "",
          config: {},
          position: { x: 80, y: 80 },
        },
        selectionStep,
      ],
    });
    api.getTemplate.mockResolvedValue(pending);
    api.updateTemplate.mockResolvedValue(pending);
    const user = userEvent.setup();

    render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: "Save" }));

    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());
    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: { type: string; config: Record<string, unknown> }[];
    };
    const saved = payload.steps.find((step) => step.type === "logic_condition");
    expect(saved?.config.mode).toBe("selection");
    expect(saved?.config.expression).toBe("source == 'GMAIL'");
  });

  it("does not turn a legacy informational condition into a selection condition", async () => {
    const legacyStep = {
      id: "gate-legacy",
      name: "Old condition",
      type: "logic_condition" as const,
      description: "",
      config: { mode: "if-else", expression: "amount > 400" },
      position: { x: 80, y: 200 },
    };
    const pending = template({
      reviewStatus: "PENDING",
      isActive: false,
      steps: [
        {
          id: "notice-1",
          name: "Notify the case",
          type: "notification",
          description: "",
          config: {},
          position: { x: 80, y: 80 },
        },
        legacyStep,
      ],
    });
    api.getTemplate.mockResolvedValue(pending);
    api.updateTemplate.mockResolvedValue(pending);
    const user = userEvent.setup();

    render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: "Save" }));

    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());
    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: { type: string; config: Record<string, unknown> }[];
    };
    const saved = payload.steps.find((step) => step.type === "logic_condition");
    expect(saved?.config.mode).toBe("if-else");
  });
});

describe("hidden palette nodes in an existing template", () => {
  it("blocks an existing template with removed nodes and saves nothing", async () => {
    const legacy = template({
      reviewStatus: "PENDING",
      isActive: false,
      steps: [
        {
          id: "check-1",
          name: "Validate the details",
          type: "validation",
          description: "",
          config: { requiredFields: ["location"] },
          position: { x: 80, y: 80 },
        },
      ] as unknown as Template["steps"],
    });
    api.getTemplate.mockResolvedValue(legacy);
    const user = userEvent.setup();

    render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);

    expect(
      await screen.findByText(/contains a removed workflow step/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/contains a removed workflow step \(Validation Check\)/i)).toBeInTheDocument();
    expect(screen.queryByText("Validate the details")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateTemplate).not.toHaveBeenCalled();
  });

  it("keeps http_request and db_query readable and saves them unchanged", async () => {
    const legacy = template({
      reviewStatus: "PENDING",
      isActive: false,
      steps: [
        {
          id: "notice-1",
          name: "Notify the case",
          type: "notification",
          description: "",
          config: {},
          position: { x: 80, y: 80 },
        },
        {
          id: "http-1",
          name: "Send to records",
          type: "http_request" as const,
          description: "",
          config: {
            method: "POST",
            endpoint: "https://example.test/records",
            mapping: [],
          },
          position: { x: 80, y: 260 },
        },
        {
          id: "db-1",
          name: "Look up records",
          type: "db_query" as const,
          description: "",
          config: {
            table: "workflow_instances",
            filterColumn: "status",
            filterValue: "PAUSED",
            limit: 10,
          },
          position: { x: 80, y: 440 },
        },
      ],
    });
    api.getTemplate.mockResolvedValue(legacy);
    api.updateTemplate.mockResolvedValue(legacy);
    const user = userEvent.setup();

    render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);

    // The old template loads (it is editable) even though both node types are
    // hidden from the palette; saving must preserve them unchanged.
    await user.click(await screen.findByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());

    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: { type: string; config: Record<string, unknown> }[];
    };
    const http = payload.steps.find((step) => step.type === "http_request");
    const query = payload.steps.find((step) => step.type === "db_query");
    expect(http?.config.endpoint).toBe("https://example.test/records");
    expect(query?.config.table).toBe("workflow_instances");
  });

  it("keeps a trigger_webhook template readable and saves it unchanged", async () => {
    const legacy = template({
      reviewStatus: "PENDING",
      isActive: false,
      steps: [
        {
          id: "hook-1",
          name: "Incoming webhook",
          type: "trigger_webhook",
          description: "",
          config: { httpMethod: "POST", endpointPath: "/webhook" },
          position: { x: 80, y: 80 },
        },
        {
          id: "notice-1",
          name: "Notify the case",
          type: "notification",
          description: "",
          config: {},
          position: { x: 80, y: 260 },
        },
      ],
    });
    api.getTemplate.mockResolvedValue(legacy);
    api.updateTemplate.mockResolvedValue(legacy);
    const user = userEvent.setup();

    render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);

    await user.click(await screen.findByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());

    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: { type: string; config: Record<string, unknown> }[];
    };
    const hook = payload.steps.find((step) => step.type === "trigger_webhook");
    expect(hook?.config.endpointPath).toBe("/webhook");
  });

  it("keeps a stored document_reader step when saving an old template", async () => {
    const legacy = template({
      reviewStatus: "PENDING",
      isActive: false,
      steps: [
        {
          id: "notice-1",
          name: "Notify the case",
          type: "notification",
          description: "",
          config: {},
          position: { x: 80, y: 80 },
        },
        {
          id: "reader-1",
          name: "Read the folder",
          type: "document_reader",
          description: "",
          config: {
            folderPath: "/Shared/Documents",
            grantedFiles: ["policy.pdf"],
          },
          position: { x: 80, y: 260 },
        },
      ],
    });
    api.getTemplate.mockResolvedValue(legacy);
    api.updateTemplate.mockResolvedValue(legacy);
    const user = userEvent.setup();

    render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);

    await user.click(await screen.findByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());

    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: { type: string; config: Record<string, unknown> }[];
    };
    const reader = payload.steps.find((step) => step.type === "document_reader");
    expect(reader?.config.folderPath).toBe("/Shared/Documents");
  });

  it("keeps a trigger_cron template readable and saves it unchanged", async () => {
    const legacy = template({
      reviewStatus: "PENDING",
      isActive: false,
      steps: [
        {
          id: "cron-1",
          name: "Every weekday",
          type: "trigger_cron",
          description: "",
          config: { cronExpression: "0 9 * * 1-5", humanTime: "Every weekday @ 9:00 AM" },
          position: { x: 80, y: 80 },
        },
        {
          id: "notice-1",
          name: "Notify the case",
          type: "notification",
          description: "",
          config: {},
          position: { x: 80, y: 260 },
        },
      ],
    });
    api.getTemplate.mockResolvedValue(legacy);
    api.updateTemplate.mockResolvedValue(legacy);
    const user = userEvent.setup();

    render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);

    await user.click(await screen.findByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());

    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: { type: string; config: Record<string, unknown> }[];
    };
    const cron = payload.steps.find((step) => step.type === "trigger_cron");
    expect(cron?.config.cronExpression).toBe("0 9 * * 1-5");
  });
});

describe("File Intake sample documents", () => {
  const sample = (id: string, name: string) => ({
    id,
    name,
    mimeType: "application/pdf",
    bytes: 2048,
  });

  it("keeps a separate sample on each File Intake node", async () => {
    const user = userEvent.setup();
    const withSamples = template({
      reviewStatus: "PENDING",
      isActive: false,
      steps: [
        {
          id: "notice-1",
          name: "Notify the case",
          type: "notification",
          description: "",
          config: {},
          position: { x: 80, y: 80 },
        },
        {
          id: "intake-1",
          name: "Upload the invoice",
          type: "intake",
          description: "",
          config: {
            acceptedFileTypes: ["pdf"],
            instruction: "Read the invoice.",
            sample: sample("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.pdf", "invoice.pdf"),
          },
          position: { x: 80, y: 260 },
        },
        {
          id: "intake-2",
          name: "Upload the receipt",
          type: "intake",
          description: "",
          config: {
            acceptedFileTypes: ["pdf"],
            instruction: "Read the receipt.",
            sample: sample("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.pdf", "receipt.pdf"),
          },
          position: { x: 80, y: 440 },
        },
      ],
    });
    vi.mocked(api.getTemplate).mockResolvedValue(withSamples);

    render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);

    await user.click(await screen.findByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());

    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: { id: string; config: Record<string, unknown> }[];
    };
    const first = payload.steps.find((step) => step.id === "intake-1");
    const second = payload.steps.find((step) => step.id === "intake-2");
    expect((first?.config.sample as { name: string }).name).toBe("invoice.pdf");
    expect((second?.config.sample as { name: string }).name).toBe("receipt.pdf");
  });

  it("saves a File Intake node that has no sample", async () => {
    const user = userEvent.setup();
    vi.mocked(api.getTemplate).mockResolvedValue(
      template({
        reviewStatus: "PENDING",
        isActive: false,
        steps: [
          {
            id: "notice-1",
            name: "Notify the case",
            type: "notification",
            description: "",
            config: {},
            position: { x: 80, y: 80 },
          },
          {
            id: "intake-1",
            name: "Upload the invoice",
            type: "intake",
            description: "",
            config: { acceptedFileTypes: ["pdf"], instruction: "Read the invoice." },
            position: { x: 80, y: 260 },
          },
        ],
      }),
    );

    render(<WorkflowEditor workflowId="t-1" onBack={vi.fn()} />);

    await user.click(await screen.findByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.updateTemplate).toHaveBeenCalled());

    const payload = api.updateTemplate.mock.calls[0][1] as {
      steps: { id: string; config: Record<string, unknown> }[];
    };
    const intake = payload.steps.find((step) => step.id === "intake-1");
    expect(intake?.config.sample).toBeUndefined();
  });
});

describe("WorkflowEditor working copy (Gate 1)", () => {
  type SavedStep = { id: string; config: { __outgoing?: Array<Record<string, string>> } };

  // Annotated so `renderRun` accepts any step type; without it the parameter
  // type is inferred from these three steps and a document step is rejected.
  const aiDraft: Template["steps"] = [
    { id: "step-1", name: "Review", type: "notification" as const, description: "", config: {} },
    {
      id: "step-2",
      name: "Summarise",
      type: "llm_agent" as const,
      description: "",
      config: { instruction: "Summarise the case." },
    },
    {
      id: "step-3",
      name: "Send",
      type: "gmail" as const,
      description: "",
      config: { recipientMode: "ai" },
    },
  ];

  function renderRun(steps: Template["steps"] = aiDraft, onSaved = vi.fn()) {
    render(
      <WorkflowEditor
        onBack={vi.fn()}
        workingCopy={{ instanceId: "i-1", name: "Leave request", steps, revision: 0 }}
        onWorkingCopySaved={onSaved}
      />,
    );
    return onSaved;
  }

  async function saveRun(): Promise<SavedStep[]> {
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Save changes to this run" }));
    await waitFor(() => expect(api.updateInstanceSteps).toHaveBeenCalled());
    return api.updateInstanceSteps.mock.calls[0][1] as SavedStep[];
  }

  it("saves the edited steps to the run, never to the template", async () => {
    api.updateInstanceSteps.mockResolvedValue({ instance: { workingCopyRevision: 1 } });
    const onSaved = renderRun();

    expect(screen.getByText("GATE 1 · THIS RUN")).toBeInTheDocument();
    const saved = await saveRun();

    expect(api.updateInstanceSteps.mock.calls[0][0]).toBe("i-1");
    expect(saved.map((step) => step.id)).toEqual(["step-1", "step-2", "step-3"]);
    expect(api.getTemplate).not.toHaveBeenCalled();
    expect(api.updateTemplate).not.toHaveBeenCalled();
    expect(api.createTemplate).not.toHaveBeenCalled();
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
  });

  it("draws an AI draft's steps as wires in their stored order", async () => {
    api.updateInstanceSteps.mockResolvedValue({ instance: {} });
    renderRun();

    const saved = await saveRun();

    const wire = (step: SavedStep) =>
      (step.config.__outgoing ?? []).map((edge) => `${edge.fromPort}->${edge.toNodeId}:${edge.toPort}`);
    expect(wire(saved[0])).toEqual(["output->step-2:input"]);
    expect(wire(saved[1])).toEqual(["output->step-3:input"]);
    expect(wire(saved[2])).toEqual([]);
  });

  it("leaves the steps unwired when wires would change what runs", async () => {
    api.updateInstanceSteps.mockResolvedValue({ instance: {} });
    // A document after the Gmail step: read back through wires, the document
    // (a tool of the AI step) would run before Gmail, so no wire is drawn.
    renderRun([
      aiDraft[0],
      aiDraft[1],
      aiDraft[2],
      { id: "step-4", name: "Report", type: "document", description: "", config: { title: "Report" } },
    ]);

    const saved = await saveRun();

    expect(saved.map((step) => step.id)).toEqual(["step-1", "step-2", "step-3", "step-4"]);
    expect(saved.every((step) => (step.config.__outgoing ?? []).length === 0)).toBe(true);
  });

  it("blocks a run working copy that still contains a removed node", async () => {
    const legacySteps = [
      {
        id: "check-1",
        name: "Old validate step",
        type: "validation",
        description: "",
        config: { requiredFields: ["location"] },
      },
    ] as unknown as Template["steps"];
    render(
      <WorkflowEditor
        onBack={vi.fn()}
        workingCopy={{
          instanceId: "i-legacy",
          name: "Legacy run",
          steps: legacySteps,
          revision: 0,
        }}
      />,
    );
    const user = userEvent.setup();

    expect(
      await screen.findByText(/contains a removed workflow step \(Validation Check\)/i),
    ).toBeInTheDocument();
    expect(screen.queryByText("Old validate step")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save changes to this run" }));
    expect(api.updateInstanceSteps).not.toHaveBeenCalled();
  });
});
