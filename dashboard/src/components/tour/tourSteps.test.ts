import { describe, expect, it } from "vitest";
import {
  RUNS_TOUR,
  RUN_DETAIL_TOUR,
  TOUR_SECTIONS,
  stepsForRole,
  type TourRole,
} from "./tourSteps";

const viewer = (role: TourRole, allowed: string[] = []) => ({
  role,
  can: (permission: string) => allowed.includes(permission),
});

const ids = (steps: { id: string }[]) => steps.map((step) => step.id);

describe("stepsForRole", () => {
  it("keeps the start step for an operator who may start runs", () => {
    const steps = stepsForRole(RUNS_TOUR, viewer("operator", ["workflow:start"]));
    expect(ids(steps)).toContain("runs-start");
  });

  it("drops the start step for an auditor, who is read-only", () => {
    const steps = stepsForRole(RUNS_TOUR, viewer("auditor"));
    expect(ids(steps)).not.toContain("runs-start");
    expect(ids(steps)).toContain("runs-tabs");
  });

  it("drops cancel for a role without workflow:cancel", () => {
    expect(ids(stepsForRole(RUN_DETAIL_TOUR, viewer("auditor")))).not.toContain(
      "run-cancel",
    );
    expect(
      ids(stepsForRole(RUN_DETAIL_TOUR, viewer("operator", ["workflow:cancel"]))),
    ).toContain("run-cancel");
  });

  it("keeps the gate steps for every role, because every role may read them", () => {
    for (const role of ["admin", "operator", "auditor"] as const) {
      const steps = ids(stepsForRole(RUN_DETAIL_TOUR, viewer(role)));
      expect(steps).toContain("run-gate1");
      expect(steps).toContain("run-gate2");
    }
  });

  it("hides the admin-only settings step from an operator", () => {
    expect(
      ids(stepsForRole([{ id: "settings-workspace", title: "", body: "", roles: ["admin"] }], viewer("operator"))),
    ).toEqual([]);
  });
});

describe("tour sections", () => {
  it("keeps the old completion keys and adds the three new screens", () => {
    expect(TOUR_SECTIONS.workflowBuilder).toBe("workflow-builder");
    expect(TOUR_SECTIONS.runs).toBe("runs");
    expect(TOUR_SECTIONS.runDetail).toBe("run-detail");
    expect(TOUR_SECTIONS.notifications).toBe("notifications");
  });
});
