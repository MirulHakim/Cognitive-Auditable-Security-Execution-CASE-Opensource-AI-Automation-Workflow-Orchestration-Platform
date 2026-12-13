import type { CanvasEdge } from "../../WorkflowEditor";

/**
 * A branching Condition stores `routes: { true, false, join }` (the backend's
 * branching.py reads only that). The user should not have to pick them again
 * after drawing the wires, so they are read from the canvas:
 *
 *  - the wire from the Yes port (`output-0`) names the TRUE step,
 *  - the wire from the No port (`output-1`) names the FALSE step,
 *  - the first step both paths reach is the join.
 */

export const YES_PORT = "output-0";
export const NO_PORT = "output-1";

export interface BranchRoutes {
  true?: string;
  false?: string;
  join?: string;
}

/** Main-flow wires only: AI data/tool wires never carry the run forward. */
function isFlowWire(edge: CanvasEdge): boolean {
  return edge.fromPort === "output" || edge.fromPort.startsWith("output-");
}

/** The steps a path visits, following the first flow wire out of each step. */
function pathFrom(startId: string, edges: CanvasEdge[], stopId: string): string[] {
  const path: string[] = [];
  let current: string | undefined = startId;
  while (current && current !== stopId && !path.includes(current)) {
    path.push(current);
    const from: string = current;
    current = edges.find((edge) => edge.fromNodeId === from && isFlowWire(edge))?.toNodeId;
  }
  return path;
}

/**
 * The routes the wires describe, or null when neither Yes nor No is wired (an
 * older workflow loaded without wires keeps its stored routes).
 */
export function routesFromWires(conditionId: string, edges: CanvasEdge[]): BranchRoutes | null {
  const yes = edges.find((edge) => edge.fromNodeId === conditionId && edge.fromPort === YES_PORT)?.toNodeId;
  const no = edges.find((edge) => edge.fromNodeId === conditionId && edge.fromPort === NO_PORT)?.toNodeId;
  if (!yes && !no) return null;

  const routes: BranchRoutes = {};
  if (yes) routes.true = yes;
  if (no) routes.false = no;
  if (yes && no) {
    const yesPath = pathFrom(yes, edges, conditionId);
    const join = pathFrom(no, edges, conditionId).find((id) => yesPath.includes(id));
    // Each path needs at least one step of its own before they meet.
    if (join && join !== yes && join !== no) routes.join = join;
  }
  return routes;
}

/** What is still missing, in plain words, or null when the branch is complete. */
export function branchProblem(routes: BranchRoutes | null): string | null {
  if (!routes?.true) return "Connect the Yes port to the step that runs when the answer is yes.";
  if (!routes.false) return "Connect the No port to the step that runs when the answer is no.";
  if (!routes.join) return "Connect both paths to one shared step, so the run continues after them.";
  return null;
}
