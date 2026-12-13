import { describe, expect, it } from "vitest";
import type { CanvasEdge } from "../../WorkflowEditor";
import { stepsFromGraph } from "../../WorkflowEditor";
import type { CanvasNodeData } from "./nodes/TriggerNode";
import { branchProblem, routesFromWires } from "./branchRoutes";

let stamp = 0;
function wire(from: string, to: string, fromPort = "output"): CanvasEdge {
  stamp += 1;
  return {
    id: `e-${stamp}`,
    fromNodeId: from,
    toNodeId: to,
    fromPort,
    toPort: "input",
    color: "",
    timestamp: stamp,
  };
}

function step(id: string, type: string, x: number, config: Record<string, unknown> = {}): CanvasNodeData {
  return { id, type, position: { x, y: 0 }, config: { name: id, ...config } };
}

// Condition → Yes: principal letter / No: normal letter → both: send.
const edges = [
  wire("cond", "principal", "output-0"),
  wire("cond", "normal", "output-1"),
  wire("principal", "send"),
  wire("normal", "send"),
];

describe("routesFromWires", () => {
  it("reads Yes, No and the shared step from the wires", () => {
    expect(routesFromWires("cond", edges)).toEqual({
      true: "principal",
      false: "normal",
      join: "send",
    });
    expect(branchProblem(routesFromWires("cond", edges))).toBeNull();
  });

  it("finds the shared step after longer paths", () => {
    const longer = [
      wire("cond", "a1", "output-0"),
      wire("a1", "a2"),
      wire("a2", "send"),
      wire("cond", "b1", "output-1"),
      wire("b1", "send"),
    ];
    expect(routesFromWires("cond", longer)?.join).toBe("send");
  });

  it("returns null when neither port is wired, so stored routes stay", () => {
    expect(routesFromWires("cond", [wire("cond", "x")])).toBeNull();
  });

  it("names what is still missing in plain words", () => {
    expect(branchProblem(routesFromWires("cond", [wire("cond", "a", "output-0")]))).toMatch(/No port/);
    expect(branchProblem(routesFromWires("cond", [wire("cond", "a", "output-1")]))).toMatch(/Yes port/);
    const noJoin = [wire("cond", "a", "output-0"), wire("cond", "b", "output-1")];
    expect(branchProblem(routesFromWires("cond", noJoin))).toMatch(/shared step/);
  });

  it("needs a step of its own on each path before they meet", () => {
    // No goes straight to the shared step: there is no FALSE block.
    const direct = [wire("cond", "a", "output-0"), wire("a", "send"), wire("cond", "send", "output-1")];
    expect(routesFromWires("cond", direct)?.join).toBeUndefined();
  });
});

describe("saving a wired branch", () => {
  it("stores the routes from the wires and the order the backend needs", () => {
    const nodes = [
      step("cond", "logic-condition", 0, { mode: "branch", expression: "amount > 400" }),
      // Drawn No-first on the canvas; the save still puts TRUE before FALSE.
      step("normal", "document-generator", 100),
      step("principal", "document-generator", 200),
      step("send", "connector-gmail", 300),
    ];
    const saved = stepsFromGraph(nodes, edges);
    const condition = saved.find((item) => item.id === "cond");
    expect((condition?.config as Record<string, unknown>).routes).toEqual({
      true: "principal",
      false: "normal",
      join: "send",
    });
    expect(saved.map((item) => item.id)).toEqual(["cond", "principal", "normal", "send"]);
  });
});
