import { describe, expect, it } from "vitest";
import { pathForRun, routeForPath } from "./routing";

describe("run routes", () => {
  it("parses a run detail path and encodes it back", () => {
    expect(routeForPath("/runs/1cec23d7-f8fe-51b7-a9f0-4b4f45e97310")).toEqual({
      tab: "runs",
      workflowId: null,
      runId: "1cec23d7-f8fe-51b7-a9f0-4b4f45e97310",
    });
    expect(pathForRun("run/a b")).toBe("/runs/run%2Fa%20b");
  });

  it("keeps the runs list when no run id is present", () => {
    expect(routeForPath("/runs")).toEqual({
      tab: "runs",
      workflowId: null,
      runId: null,
    });
    expect(routeForPath("/runs/")).toEqual({
      tab: "runs",
      workflowId: null,
      runId: null,
    });
  });

  it("never opens a run for extra-segment or malformed paths", () => {
    expect(routeForPath("/runs/run-1/extra")).toEqual({
      tab: "runs",
      workflowId: null,
      runId: null,
    });
    expect(routeForPath("/runs/%E0%A4%A")).toEqual({
      tab: "dashboard",
      workflowId: null,
      runId: null,
    });
  });
});
