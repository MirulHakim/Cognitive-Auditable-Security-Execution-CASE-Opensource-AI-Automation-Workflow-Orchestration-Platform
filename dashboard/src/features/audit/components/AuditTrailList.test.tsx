import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AuditEvent, AuditExecution, AuditExecutionDetail } from "../../../api/types";
import { AuditTrailList } from "./AuditTrailList";

const api = vi.hoisted(() => ({
  listAuditEvents: vi.fn(),
  listAuditExecutions: vi.fn(),
  listMembers: vi.fn(),
  verifyAudit: vi.fn(),
  exportAudit: vi.fn(),
  getAuditExecution: vi.fn(),
  verifyLineage: vi.fn(),
}));

vi.mock("../../../api/client", () => ({
  ...api,
  errorMessage: (error: unknown) => (error instanceof Error ? error.message : "Something went wrong."),
}));

const session = vi.hoisted(() => ({ permissions: [] as string[] }));
vi.mock("../../../context/SessionContext", () => ({
  useSession: () => ({ can: (permission: string) => session.permissions.includes(permission) }),
}));
vi.mock("../../../components/tour/useTour", () => ({ useSectionTour: () => ({ replay: () => undefined }) }));

const JOB_ID = "7c1e2a90-4b1d-4f0e-9a52-1c7d3e8b2f61";
const OPEN_JOB_ID = "9e44b812-0000-4000-8000-000000000001";

function event(overrides: Partial<AuditEvent>): AuditEvent {
  return {
    id: "ev-x",
    sequence: 1,
    recordedAt: "2026-12-05T10:00:00Z",
    actorId: "u-op",
    actorRole: "operator",
    action: "GATE1_APPROVED",
    targetType: "instance",
    targetId: JOB_ID,
    outcome: "SUCCESS",
    details: {},
    prevHash: "0".repeat(64),
    hash: "a".repeat(64),
    executionId: JOB_ID,
    source: "TELEGRAM",
    ...overrides,
  };
}

const single = event({
  id: "ev-single",
  sequence: 9,
  recordedAt: "2026-12-05T12:00:00Z",
  action: "AUDIT_INTEGRITY_VERIFIED",
  actorRole: "auditor",
  targetType: "workspace",
  executionId: null,
  source: "WEB_APP",
});
const jobEvents = [
  event({ id: "ev-1", sequence: 1, action: "JOB_RECEIVED" }),
  event({ id: "ev-2", sequence: 2, action: "GATE1_APPROVED" }),
  event({ id: "ev-3", sequence: 3, action: "EXECUTION_CLOSED" }),
];

const sealedJob: AuditExecution = {
  executionId: JOB_ID,
  eventCount: 3,
  firstEventAt: "2026-12-05T10:00:00Z",
  lastEventAt: "2026-12-05T11:00:00Z",
  lastAction: "PROVENANCE_RECORDED",
  provenanceId: "prov-1",
  summary: {
    objective: "Request via TELEGRAM",
    decision: "Operator selected Leave approval v2 (no AI suggestion)",
    approvals: ["GATE1 APPROVED by u-op", "GATE2 APPROVED by u-op"],
    result: "DELIVERED",
  },
  integrity: "NOT_VERIFIED",
  lastLineageCheckAt: null,
};

const openJob: AuditExecution = {
  executionId: OPEN_JOB_ID,
  eventCount: 2,
  firstEventAt: "2026-12-05T09:00:00Z",
  lastEventAt: "2026-12-05T09:30:00Z",
  lastAction: "GATE1_SUBMITTED",
  provenanceId: null,
  summary: null,
  integrity: "NOT_SEALED",
  lastLineageCheckAt: null,
};

const sealedDetail: AuditExecutionDetail = {
  execution: sealedJob,
  events: jobEvents,
  seal: {
    provenanceId: "prov-1",
    lineageHash: "b".repeat(64),
    recordHash: "c".repeat(64),
    sealedAt: "2026-12-05T11:00:00Z",
    eventCount: 3,
  },
};

beforeEach(() => {
  session.permissions = ["audit:read", "audit:verify"];
  api.listAuditEvents.mockResolvedValue({ events: [single, ...jobEvents], total: 4, limit: 500, offset: 0 });
  api.listAuditExecutions.mockResolvedValue({ executions: [sealedJob, openJob], total: 2 });
  api.listMembers.mockResolvedValue([]);
});

describe("AuditTrailList · Group by request", () => {
  it("shows jobs with their provenance summary next to single events", async () => {
    render(<AuditTrailList onSelectRecord={vi.fn()} />);

    expect(await screen.findByText("JOB 7c1e2a90")).toBeInTheDocument();
    expect(screen.getByText("TELEGRAM")).toBeInTheDocument();
    expect(screen.getByText("Request via TELEGRAM")).toBeInTheDocument();
    expect(screen.getByText("GATE1 APPROVED by u-op · GATE2 APPROVED by u-op")).toBeInTheDocument();
    expect(screen.getByText("Not checked")).toBeInTheDocument();
    // A job that is still open shows facts from the chain, not a guessed stage.
    expect(screen.getByText("GATE1_SUBMITTED")).toBeInTheDocument();
    expect(screen.getByText("Not sealed")).toBeInTheDocument();
    // An event with no job is its own row.
    expect(screen.getByText("AUDIT_INTEGRITY_VERIFIED")).toBeInTheDocument();
    expect(screen.getByText("2 jobs and 1 single event")).toBeInTheDocument();
  });

  it("shows names for member ids and short template ids, keeping the full text on hover", async () => {
    const operatorId = "05354bee-e137-4ca0-9300-dd2c8254db33";
    const templateId = "0e100cb0-e541-4061-a13c-696fa4133ad5";
    api.listMembers.mockResolvedValue([{ id: operatorId, email: "op@example.com", displayName: "Hana" }]);
    api.listAuditExecutions.mockResolvedValue({
      executions: [
        {
          ...sealedJob,
          summary: {
            ...sealedJob.summary!,
            decision: `Operator selected ${templateId} v1 (no AI suggestion)`,
            approvals: [`GATE1 APPROVED by ${operatorId}`],
          },
        },
      ],
      total: 1,
    });
    render(<AuditTrailList onSelectRecord={vi.fn()} />);

    expect(await screen.findByText("GATE1 APPROVED by Hana")).toBeInTheDocument();
    const decision = screen.getByText("Operator selected 0e100cb0… v1 (no AI suggestion)");
    expect(decision.closest("[title]")).toHaveAttribute(
      "title",
      `Operator selected ${templateId} v1 (no AI suggestion)`,
    );
  });

  it("switches to the flat list of every record", async () => {
    const user = userEvent.setup();
    render(<AuditTrailList onSelectRecord={vi.fn()} />);
    await screen.findByText("JOB 7c1e2a90");

    await user.click(screen.getByRole("button", { name: "Show every record" }));

    expect(screen.getByText("Showing 4 of 4 recorded events")).toBeInTheDocument();
    expect(screen.queryByText("JOB 7c1e2a90")).not.toBeInTheDocument();
  });

  it("expands a sealed job and verifies its lineage", async () => {
    api.getAuditExecution.mockResolvedValue(sealedDetail);
    api.verifyLineage.mockResolvedValue({
      valid: true,
      eventsChecked: 3,
      problems: [],
      verifiedAt: "2026-12-05T12:30:00Z",
    });
    const user = userEvent.setup();
    render(<AuditTrailList onSelectRecord={vi.fn()} />);
    await screen.findByText("JOB 7c1e2a90");

    await user.click(screen.getByRole("button", { name: `Expand job ${JOB_ID}` }));
    expect(api.getAuditExecution).toHaveBeenCalledWith(JOB_ID);
    expect(await screen.findByText("lineage_hash")).toBeInTheDocument();
    expect(screen.getByText("JOB_RECEIVED")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Verify lineage/ }));

    expect(api.verifyLineage).toHaveBeenCalledWith(JOB_ID);
    await waitFor(() => expect(screen.getAllByText("Lineage valid").length).toBeGreaterThanOrEqual(2));
    expect(screen.queryByText("Not checked")).not.toBeInTheDocument();
  });

  it("opens and closes a job by clicking anywhere on its row", async () => {
    api.getAuditExecution.mockResolvedValue(sealedDetail);
    const user = userEvent.setup();
    render(<AuditTrailList onSelectRecord={vi.fn()} />);

    await user.click(await screen.findByText("Request via TELEGRAM"));
    expect(await screen.findByText("lineage_hash")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: `Collapse job ${JOB_ID}` })).toHaveAttribute("aria-expanded", "true");

    await user.click(screen.getByText("JOB 7c1e2a90"));
    expect(screen.queryByText("lineage_hash")).not.toBeInTheDocument();

    // The chevron alone still works, and does not toggle twice.
    await user.click(screen.getByRole("button", { name: `Expand job ${JOB_ID}` }));
    expect(await screen.findByText("lineage_hash")).toBeInTheDocument();
    expect(api.getAuditExecution).toHaveBeenCalledTimes(1); // loaded once, then reused
  });

  it("lists every problem when the lineage check fails", async () => {
    api.getAuditExecution.mockResolvedValue(sealedDetail);
    api.verifyLineage.mockResolvedValue({
      valid: false,
      eventsChecked: 3,
      problems: [
        { reason: "EVENT_MODIFIED", seq: 2, detail: null },
        { reason: "CHAIN_BROKEN", seq: 2, detail: "RECORD_MODIFIED" },
      ],
      verifiedAt: "2026-12-05T12:30:00Z",
    });
    const user = userEvent.setup();
    render(<AuditTrailList onSelectRecord={vi.fn()} />);
    await screen.findByText("JOB 7c1e2a90");

    await user.click(screen.getByRole("button", { name: `Expand job ${JOB_ID}` }));
    await screen.findByText("lineage_hash");
    await user.click(screen.getByRole("button", { name: /Verify lineage/ }));

    expect(await screen.findByText("Lineage invalid · 2 problems")).toBeInTheDocument();
    expect(screen.getByText("EVENT_MODIFIED")).toBeInTheDocument();
    expect(screen.getByText("CHAIN_BROKEN")).toBeInTheDocument();
  });

  it("offers no lineage check for a job that is not sealed", async () => {
    api.getAuditExecution.mockResolvedValue({ execution: openJob, events: [], seal: null });
    const user = userEvent.setup();
    render(<AuditTrailList onSelectRecord={vi.fn()} />);
    await screen.findByText("JOB 9e44b812");

    await user.click(screen.getByRole("button", { name: `Expand job ${OPEN_JOB_ID}` }));

    expect(await screen.findByText(/The provenance record is written when the job closes/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Verify lineage/ })).not.toBeInTheDocument();
  });

  it("hides Verify lineage from a role without audit:verify", async () => {
    session.permissions = ["audit:read"];
    api.getAuditExecution.mockResolvedValue(sealedDetail);
    const user = userEvent.setup();
    render(<AuditTrailList onSelectRecord={vi.fn()} />);
    await screen.findByText("JOB 7c1e2a90");

    await user.click(screen.getByRole("button", { name: `Expand job ${JOB_ID}` }));
    await screen.findByText("lineage_hash");

    expect(screen.queryByRole("button", { name: /Verify lineage/ })).not.toBeInTheDocument();
  });
});

describe("AuditTrailList · neighbours in the chain", () => {
  const before = event({ id: "ev-8", sequence: 8, action: "GATE2_APPROVED" });
  const after = event({ id: "ev-10", sequence: 10, action: "AUTH_FAILED", outcome: "FAILURE", executionId: null });

  beforeEach(() => {
    api.listAuditEvents.mockResolvedValue({ events: [after, single, before], total: 3, limit: 500, offset: 0 });
  });

  it("passes the previous and next record for a single event in the grouped view", async () => {
    const onSelect = vi.fn();
    const user = userEvent.setup();
    render(<AuditTrailList onSelectRecord={onSelect} />);

    await user.click(await screen.findByText("AUDIT_INTEGRITY_VERIFIED"));
    expect(onSelect).toHaveBeenLastCalledWith(single, before, after, false);

    await user.click(screen.getByText("AUTH_FAILED"));
    expect(onSelect).toHaveBeenLastCalledWith(after, single, null, true);
  });

  it("ignores the search when it looks up the neighbours", async () => {
    const onSelect = vi.fn();
    const user = userEvent.setup();
    render(<AuditTrailList onSelectRecord={onSelect} />);
    await screen.findByText("AUDIT_INTEGRITY_VERIFIED");

    await user.click(screen.getByRole("button", { name: "Show every record" }));
    await user.type(screen.getByPlaceholderText("Search action, actor or target"), "INTEGRITY");
    await user.click(screen.getAllByRole("row")[1]);

    expect(onSelect).toHaveBeenLastCalledWith(single, before, after, false);
  });
});

describe("AuditTrailList · export", () => {
  it("shows no export to a role without audit:export", async () => {
    render(<AuditTrailList onSelectRecord={vi.fn()} />);
    await screen.findByText("JOB 7c1e2a90");

    expect(screen.queryByRole("button", { name: /Export report/ })).not.toBeInTheDocument();
  });

  it("lets an auditor download the server-side PDF export", async () => {
    session.permissions = ["audit:read", "audit:verify", "audit:export"];
    api.exportAudit.mockResolvedValue({ blob: new Blob(["%PDF"]), fileName: "case-audit-1.pdf" });
    const createUrl = vi.fn(() => "blob:case");
    Object.assign(URL, { createObjectURL: createUrl, revokeObjectURL: vi.fn() });
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    const user = userEvent.setup();
    render(<AuditTrailList onSelectRecord={vi.fn()} />);
    await screen.findByText("JOB 7c1e2a90");

    expect(screen.getByRole("button", { name: "Export report (JSON)" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Export report (PDF)" }));

    expect(api.exportAudit).toHaveBeenCalledWith("PDF");
    await waitFor(() => expect(click).toHaveBeenCalled());
  });
});
