import React, {
  useState,
  useRef,
  useEffect,
  useLayoutEffect,
  useCallback,
} from "react";
import {
  FiArrowLeft,
  FiSave,
  FiPlus,
  FiZoomIn,
  FiZoomOut,
  FiMaximize2,
  FiMinimize2,
  FiEdit2,
  FiZap,
  FiTrash2,
  FiAlertCircle,
  FiCheckCircle,
  FiHelpCircle,
  FiSidebar,
} from "react-icons/fi";
import { NODE_REGISTRY, type NodeDefinition } from "./constants/NodeRegistry";
import TriggerNode, {
  type CanvasNodeData,
} from "./components/editor/nodes/TriggerNode";
import AINode from "./components/editor/nodes/AINode";
import LogicNode from "./components/editor/nodes/LogicNode";
import ConnectorNode from "./components/editor/nodes/ConnectorNode";
import DocumentNode from "./components/editor/nodes/DocumentNode";
import ManualStepNode from "./components/editor/nodes/ManualStepNode";
import StartNode, {
  START_NODE_ID,
  START_NODE_TYPE,
} from "./components/editor/nodes/StartNode";
import NodeCatalogModal from "./components/editor/NodeCatalog";
import { routesFromWires } from "./components/editor/branchRoutes";
import NodeSettingsModal from "./components/editor/NodeSettingsModal";
import { useCompactViewport } from "../../hooks/useCompactViewport";
import WorkflowDetailsPanel from "./components/editor/WorkflowDetailsPanel";
import { useSectionTour } from "../../components/tour/useTour";
import { TOUR_SECTIONS, WORKFLOW_BUILDER_TOUR } from "../../components/tour/tourSteps";
import {
  ApiError,
  createTemplate,
  createTemplateVersion,
  errorMessage,
  getTemplate,
  startInstance,
  updateInstanceSteps,
  updateTemplate,
} from "../../api/client";
import type {
  FileType,
  InstanceDetail,
  NodeCapabilities,
  StepType,
  Template,
  WorkflowStep,
} from "../../api/types";

export interface CanvasEdge {
  id: string;
  fromNodeId: string;
  toNodeId: string;
  /** Port id on the source node: "output" | "data-source" | "output-<index>" (branch)
   *  | "data" | "gen" (AI-agent bottom edge). */
  fromPort: string;
  /** Port id on the target node: "input" | "data-source" | "tool" | "data" | "gen". */
  toPort: string;
  color: string;
  /** Monotonic creation stamp — orders many-to-one wires for LIFO detachment. */
  timestamp: number;
}

interface WorkflowEditorProps {
  workflowId?: string | null;
  onBack: () => void;
  /** Called once a brand-new workflow is saved, so the URL can carry its id. */
  onTemplateIdChange?: (templateId: string) => void;
  /** Opens the run the Start action creates (or the active run it names). */
  onOpenRun?: (instanceId: string) => void;
  /** `workflow:start`. Visibility only; the server checks the permission. */
  canStart?: boolean;
  /**
   * Edit one run's steps at Gate 1 instead of a template (working-copy mode).
   * Save sends the steps to that run only; the template is never written.
   */
  workingCopy?: WorkingCopy;
  /** Working-copy mode: the run after its edited steps were saved. */
  onWorkingCopySaved?: (detail: InstanceDetail) => void;
}

export interface WorkingCopy {
  instanceId: string;
  name: string;
  steps: WorkflowStep[];
  /** Edits already saved for this run; 0 = the template as instantiated. */
  revision: number;
}

/* -----------------------------------------------------------------------
   FastAPI adapter
   -----------------------------------------------------------------------
   The canvas uses the UI type names its node components were built for.
   FastAPI stores the backend vocabulary below. The mapping is one-to-one so
   a save/reload round trip preserves both node identity and the wire graph. */
const API_TYPE_BY_UI: Record<string, StepType> = {
  "trigger-webhook": "trigger_webhook",
  "trigger-cron": "trigger_cron",
  "trigger-email": "trigger_email",
  "trigger-telegram": "trigger_telegram",
  "agent-llm": "llm_agent",
  "agent-tool-use": "agent_react",
  "logic-condition": "logic_condition",
  "document-generator": "document",
  "connector-http": "http_request",
  "connector-gmail": "gmail",
  "connector-telegram": "telegram",
  intake: "intake",
  notification: "notification",
  db_query: "db_query",
};

const UI_TYPE_BY_API: Partial<Record<StepType, string>> = {
  intake: "intake",
  document: "document-generator",
  notification: "notification",
  trigger_webhook: "trigger-webhook",
  trigger_cron: "trigger-cron",
  trigger_email: "trigger-email",
  trigger_telegram: "trigger-telegram",
  llm_agent: "agent-llm",
  agent_react: "agent-tool-use",
  logic_condition: "logic-condition",
  http_request: "connector-http",
  db_query: "db_query",
  gmail: "connector-gmail",
  telegram: "connector-telegram",
};

/** Every capability is off until the server says otherwise (older servers omit it). */
export const NO_NODE_CAPABILITIES: NodeCapabilities = {
  selectionConditions: false,
  selectionConditionsConfigured: false,
  branchConditions: false,
};

/**
 * Read the optional flags from `GET /api/nodes`.
 *
 * The node catalogue itself is not needed here: the editor still draws
 * `NODE_REGISTRY`. Only the flags matter, and a missing field, an older server
 * or a failed request all mean "everything is off", never "enabled".
 */
export async function loadNodeCapabilities(): Promise<NodeCapabilities> {
  if (typeof fetch !== "function") return NO_NODE_CAPABILITIES;
  try {
    const response = await fetch("/api/nodes", {
      headers: { accept: "application/json" },
      credentials: "include",
    });
    if (!response.ok) return NO_NODE_CAPABILITIES;
    const payload = (await response.json()) as {
      capabilities?: Partial<NodeCapabilities> | null;
    };
    const flags = payload?.capabilities;
    return {
      // `selectionConditions` is enforcement, not configuration. The server
      // keeps it false until the matching layer actually filters messages.
      selectionConditions: flags?.selectionConditions === true,
      selectionConditionsConfigured: flags?.selectionConditionsConfigured === true,
      branchConditions: flags?.branchConditions === true,
    };
  } catch {
    return NO_NODE_CAPABILITIES;
  }
}

/** Cards with one input and one output, rendered by ManualStepNode. */
/** Every format the intake reader can read (schemas.py acceptedFileTypes). */
const INTAKE_FILE_TYPES: readonly FileType[] = [
  "pdf",
  "docx",
  "xlsx",
  "txt",
  "csv",
  "jpg",
  "jpeg",
  "png",
];
const INTAKE_FILE_TYPE_SET = new Set<string>(INTAKE_FILE_TYPES);

const MANUAL_UI_TYPES = new Set([
  "intake",
  "notification",
  "db_query",
]);

/** True for the synthetic canvas entry point, never a stored step. */
export function isStartNode(node: CanvasNodeData): boolean {
  return node.id === START_NODE_ID || node.type === START_NODE_TYPE;
}

/** Real workflow steps only: Start is a canvas element, not a step. */
export function realNodes(nodes: CanvasNodeData[]): CanvasNodeData[] {
  return nodes.filter((node) => !isStartNode(node));
}

/** A starter (Email Received, Telegram Bot) must be the first step (rules.py `trigger-first`). */
function isStarterNode(node: CanvasNodeData): boolean {
  return node.type.startsWith("trigger-");
}

/** A fresh Start card for a new or empty canvas. */
export function newStartNode(): CanvasNodeData {
  return {
    id: START_NODE_ID,
    type: START_NODE_TYPE,
    position: { x: 80, y: 80 },
    config: {},
  };
}

/**
 * The local Start → first step check (design §7.1). A null result means the
 * connection is valid, or the canvas has no real step yet (the save count rule
 * reports that case).
 */
export function startConnectionIssue(
  nodes: CanvasNodeData[],
  edges: CanvasEdge[],
): string | null {
  const start = nodes.find(isStartNode);
  const real = realNodes(nodes);
  if (!start) {
    return real.length > 0
      ? "Add a Start node from the node list and connect it to the first step."
      : null;
  }
  if (real.length === 0) return null;
  const targetId = edges.find((edge) => edge.fromNodeId === start.id)?.toNodeId;
  const target = real.find((node) => node.id === targetId);
  if (!target) return "Connect the Start card to the first step.";
  // Any step may come first, except that a starter, when there is one, must.
  // (The two approval gates already stop every run for a person.)
  if (!isStarterNode(target) && real.some(isStarterNode)) {
    return "Connect Start to the starter (Email Received or Telegram Bot).";
  }
  return null;
}

const STATUS_STYLE: Record<Template["reviewStatus"], string> = {
  APPROVED: "bg-success/10 text-success border-success/20",
  PENDING: "bg-warning/10 text-warning border-warning/20",
  REJECTED: "bg-danger/10 text-danger border-danger/20",
};

function issuesFrom(caught: unknown): string[] {
  if (!(caught instanceof ApiError)) return [errorMessage(caught)];
  const messages: string[] = [];
  for (const issue of caught.details.structural ?? []) {
    messages.push(`${issue.path}: ${issue.message}`);
  }
  for (const issue of caught.details.businessRules ?? []) {
    messages.push(issue.message);
  }
  return messages.length > 0 ? messages : [caught.message];
}

/** New steps without a saved position fall into a readable three-column grid. */
function fallbackPosition(index: number): { x: number; y: number } {
  return {
    x: 80 + (index % 3) * 320,
    y: 80 + Math.floor(index / 3) * 250,
  };
}

// Ports on the top/bottom edges of a card. Wires between them run vertically
// and need a vertical curve rather than a left-to-right one.
const VERTICAL_PORTS = new Set(["data", "gen", "tool"]);

// Canvas types whose top-centre `tool` port pairs with an AI agent's bottom
// `gen` port. Both consume the agent's output, so a wire between them always
// runs in that semantic direction.
const AI_TOOL_NODE_TYPES = new Set([
  "document-generator",
  "connector-http",
]);

// Canvas types whose top-centre `tool` port pairs with an AI agent's bottom
// `data` port. They run before the AI step and feed it.
const AI_DATA_NODE_TYPES = new Set(["intake"]);

interface EdgeEnds {
  fromNodeId: string;
  fromPort: string;
  toNodeId: string;
  toPort: string;
}

/**
 * A bi-directional tool port can be dragged from either end. Store the wire in
 * its semantic direction instead of the drag direction: data tools run before
 * the AI step, generator/API tools run after it. Without this, the same
 * connection means two different execution orders depending on which end the
 * cursor started from.
 */
function normaliseToolEdge(
  typeOf: (nodeId: string) => string,
  edge: EdgeEnds,
): EdgeEnds & { color?: string } {
  const fromType = typeOf(edge.fromNodeId);
  const toType = typeOf(edge.toNodeId);
  const fromIsAi = fromType.startsWith("agent-");
  const toIsAi = toType.startsWith("agent-");
  const fromIsTool = AI_TOOL_NODE_TYPES.has(fromType);
  const toIsTool = AI_TOOL_NODE_TYPES.has(toType);
  const isToolPort = (port: string) => port === "tool";
  const isAiToolPort = (port: string) => port === "data" || port === "gen";

  // A data tool (File intake) hangs under the AI step's left `data` port and
  // feeds it, so the wire always runs data tool → AI, from either end.
  const fromIsData = AI_DATA_NODE_TYPES.has(fromType);
  const toIsData = AI_DATA_NODE_TYPES.has(toType);
  if (fromIsData && toIsAi && isToolPort(edge.fromPort) && isAiToolPort(edge.toPort)) {
    return {
      fromNodeId: edge.fromNodeId,
      fromPort: "tool",
      toNodeId: edge.toNodeId,
      toPort: "data",
      color: "var(--success)",
    };
  }
  if (fromIsAi && toIsData && isAiToolPort(edge.fromPort) && isToolPort(edge.toPort)) {
    return {
      fromNodeId: edge.toNodeId,
      fromPort: "tool",
      toNodeId: edge.fromNodeId,
      toPort: "data",
      color: "var(--success)",
    };
  }

  if (
    fromIsAi &&
    toIsTool &&
    isAiToolPort(edge.fromPort) &&
    isToolPort(edge.toPort)
  ) {
    return {
      fromNodeId: edge.fromNodeId,
      fromPort: "gen",
      toNodeId: edge.toNodeId,
      toPort: "tool",
      color: "var(--info)",
    };
  }

  if (
    fromIsTool &&
    toIsAi &&
    isToolPort(edge.fromPort) &&
    isAiToolPort(edge.toPort)
  ) {
    return {
      fromNodeId: edge.toNodeId,
      fromPort: "gen",
      toNodeId: edge.fromNodeId,
      toPort: "tool",
      color: "var(--info)",
    };
  }

  return { ...edge };
}

function edgeCurvePath(
  start: { x: number; y: number },
  end: { x: number; y: number },
  vertical: boolean,
): string {
  if (vertical && Math.abs(end.y - start.y) >= 24) {
    const direction = end.y >= start.y ? 1 : -1;
    const offset = Math.max(40, Math.abs(end.y - start.y) * 0.5);
    return `M ${start.x} ${start.y} C ${start.x} ${start.y + direction * offset}, ${end.x} ${end.y - direction * offset}, ${end.x} ${end.y}`;
  }

  const direction = end.x >= start.x ? 1 : -1;
  const offset = Math.max(40, Math.abs(end.x - start.x) * 0.5);
  return `M ${start.x} ${start.y} C ${start.x + direction * offset} ${start.y}, ${end.x - direction * offset} ${end.y}, ${end.x} ${end.y}`;
}

/**
 * Execution order follows the wires. Kahn's algorithm (not a DFS preorder) is
 * required because a tool node can be a second parent of the AI step: emitting
 * the AI branch first would place a terminal Gmail step before that tool.
 */
function orderedNodes(
  nodes: CanvasNodeData[],
  edges: CanvasEdge[],
): CanvasNodeData[] {
  // With no wires, keep the order the nodes were loaded or created in. The
  // execution order must not be invented from canvas placement.
  if (edges.length === 0) return [...nodes];

  const byId = new Map(nodes.map((node) => [node.id, node]));
  const outgoing = new Map<string, string[]>();
  const indegree = new Map(nodes.map((node) => [node.id, 0]));
  for (const edge of edges) {
    if (!byId.has(edge.fromNodeId) || !byId.has(edge.toNodeId)) continue;
    if (edge.fromNodeId === edge.toNodeId) continue;
    outgoing.set(edge.fromNodeId, [
      ...(outgoing.get(edge.fromNodeId) ?? []),
      edge.toNodeId,
    ]);
    indegree.set(edge.toNodeId, (indegree.get(edge.toNodeId) ?? 0) + 1);
  }

  // Independent roots (a starter plus a data tool feeding the AI step) have no
  // ordering between them, so emit starters first: the backend requires the
  // opening step to be a starter regardless of where the card sits.
  const isStarter = (node: CanvasNodeData) => node.type.startsWith("trigger-");
  // Gmail/Telegram close the flow (backend `terminal-last`). When a Document
  // Generator and a send are both ready after the AI step, the document must
  // be made first, wherever the two cards sit on the canvas.
  const isTerminal = (node: CanvasNodeData) =>
    Boolean(NODE_REGISTRY.find((item) => item.type === node.type)?.isTerminal);
  const byPosition = (a: CanvasNodeData, b: CanvasNodeData) =>
    Number(isStarter(b)) - Number(isStarter(a)) ||
    Number(isTerminal(a)) - Number(isTerminal(b)) ||
    a.position.x - b.position.x ||
    a.position.y - b.position.y;
  const ready = nodes
    .filter((node) => (indegree.get(node.id) ?? 0) === 0)
    .sort(byPosition);
  const visited = new Set<string>();
  const ordered: CanvasNodeData[] = [];

  while (ready.length > 0) {
    const node = ready.shift()!;
    if (visited.has(node.id)) continue;
    visited.add(node.id);
    ordered.push(node);

    for (const childId of outgoing.get(node.id) ?? []) {
      const remaining = (indegree.get(childId) ?? 0) - 1;
      indegree.set(childId, remaining);
      if (remaining === 0) {
        const child = byId.get(childId);
        if (child && !visited.has(child.id)) ready.push(child);
      }
    }
    ready.sort(byPosition);
  }

  // A cycle has no zero-indegree node left; keep those nodes visible and in a
  // stable order. The business rules still refuse to save a cyclic graph.
  for (const node of [...nodes].sort(byPosition)) {
    if (!visited.has(node.id)) ordered.push(node);
  }
  return ordered;
}

/** Removed workflow steps are never offered, edited or saved again. */
const REMOVED_STEP_LABELS: Record<string, string> = {
  review: "Human Review",
  validation: "Validation Check",
  human_review: "Human Review",
  validation_check: "Validation Check",
  check_details: "Validation Check",
  check_information: "Validation Check",
};

/** A clear error for a stored workflow that still contains a removed step. */
export function removedStepError(template: Pick<Template, "steps">): string | null {
  const labels = new Set<string>();
  for (const step of template.steps ?? []) {
    const raw = String(step.type ?? "").trim().toLowerCase().replace(/[- ]/g, "_");
    if (REMOVED_STEP_LABELS[raw]) labels.add(REMOVED_STEP_LABELS[raw]);
  }
  if (labels.size === 0) return null;
  return (
    `This workflow contains a removed workflow step (${[...labels].join(
      ", ",
    )}). It cannot be edited or run. Remove it or create a new workflow using supported steps. ` +
    "Gate 1 and Gate 2 approvals and system validation remain active."
  );
}

export function graphFromTemplate(template: Pick<Template, "steps">): {
  nodes: CanvasNodeData[];
  edges: CanvasEdge[];
} {
  const stepNodes: CanvasNodeData[] = template.steps.map((step, index) => {
    const uiType = UI_TYPE_BY_API[step.type] ?? step.type;
    const definition = NODE_REGISTRY.find((item) => item.type === uiType);
    const stored = (step.config ?? {}) as Record<string, unknown>;
    const config: Record<string, unknown> = {
      ...(definition?.defaultConfig ?? {}),
      ...stored,
    };
    delete config.__outgoing;
    if (step.name) config.name = step.name;
    if (step.description) config.description = step.description;
    if (step.assignedRole) config.assignedRole = step.assignedRole;
    if (step.channel) config.channel = step.channel;
    if (step.acceptedFileTypes) {
      config.acceptedFileTypes = step.acceptedFileTypes;
    }
    if (step.instruction) config.instruction = step.instruction;
    return {
      id: step.id,
      type: uiType,
      position: step.position ?? fallbackPosition(index),
      config,
    };
  });

  // Design §5: Start is canvas-only. It sits before the first stored step, and
  // its edge is rebuilt on every load as Start → template.steps[0]. A template
  // with no steps loads empty, so the user adds Start from the node list.
  const firstStep = stepNodes[0];
  const nodes: CanvasNodeData[] = firstStep
    ? [
        {
          ...newStartNode(),
          position: { x: firstStep.position.x - 320, y: firstStep.position.y },
        },
        ...stepNodes,
      ]
    : [];

  const nodeIds = new Set(nodes.map((node) => node.id));
  const typeById = new Map(nodes.map((node) => [node.id, node.type]));
  const typeOf = (nodeId: string) => typeById.get(nodeId) ?? "";
  const edges: CanvasEdge[] = [];
  const seen = new Set<string>();
  template.steps.forEach((step, index) => {
    const stored = (step.config ?? {}) as Record<string, unknown>;
    const outgoing = stored.__outgoing;
    if (!Array.isArray(outgoing)) return;
    for (const raw of outgoing) {
      if (!raw || typeof raw !== "object") continue;
      const edge = raw as Partial<CanvasEdge>;
      const fromNodeId = String(edge.fromNodeId ?? step.id);
      const toNodeId = String(edge.toNodeId ?? "");
      if (!nodeIds.has(fromNodeId) || !nodeIds.has(toNodeId)) continue;
      const fromPort = String(edge.fromPort ?? "output");
      const toPort = String(edge.toPort ?? "input");
      // Stored wires may predate direction normalisation; rewrite them on load
      // so a template dragged from either end executes in the same order.
      const normalised = normaliseToolEdge(typeOf, {
        fromNodeId,
        fromPort,
        toNodeId,
        toPort,
      });
      const key = `${normalised.fromNodeId}|${normalised.fromPort}|${normalised.toNodeId}|${normalised.toPort}`;
      if (seen.has(key)) continue;
      seen.add(key);
      edges.push({
        id: `edge-${edges.length}-${index}-${Date.now()}`,
        ...normalised,
        color:
          normalised.color ?? String(edge.color ?? "var(--accent-primary)"),
        timestamp: Number(edge.timestamp ?? edges.length + 1),
      });
    }
  });

  // Upstream: a template with no wire metadata at all (an AI draft, or one
  // saved before wires were stored) still has a real execution order: the
  // stored list. Draw that order only when reading the drawn wires back gives
  // exactly the same order, so drawing them can never change what runs.
  // Anything else (branches, a layout the wires cannot express) loads unwired.
  const hasWireMetadata = template.steps.some((step) =>
    Array.isArray(((step.config ?? {}) as Record<string, unknown>).__outgoing),
  );
  let resolvedEdges: CanvasEdge[] = edges;
  if (edges.length === 0 && !hasWireMetadata && stepNodes.length > 1) {
    const chain = sequenceWires(stepNodes);
    const drawnOrder = branchOrderedNodes(stepNodes, chain).map((node) => node.id);
    const storedOrder = stepNodes.map((node) => node.id);
    if (
      chain.length > 0 &&
      !stepNodes.some((node) => node.type === "logic-condition") &&
      drawnOrder.join("\u0000") === storedOrder.join("\u0000")
    ) {
      resolvedEdges = chain;
    }
  }

  // Local: always rebuild the entry edge. It is never read from or written to
  // the stored step data, and it never replaces a stored wire.
  if (firstStep) {
    resolvedEdges = [
      {
        id: `edge-start-${firstStep.id}`,
        fromNodeId: START_NODE_ID,
        fromPort: "output",
        toNodeId: firstStep.id,
        toPort: "input",
        color: "var(--success)",
        timestamp: 0,
      },
      ...resolvedEdges,
    ];
  }

  return { nodes, edges: resolvedEdges };
}

/**
 * Wires for a stored step list, in list order: each flow step's output to the
 * next flow step's input, and a document/API tool to the AI step before it
 * (agent `gen` -> tool `tool`), the way the canvas itself wires them.
 */
function sequenceWires(nodes: CanvasNodeData[]): CanvasEdge[] {
  const wires: CanvasEdge[] = [];
  let previous: CanvasNodeData | null = null;
  let lastAgent: CanvasNodeData | null = null;
  const add = (
    from: CanvasNodeData,
    fromPort: string,
    to: CanvasNodeData,
    toPort: string,
    color: string,
  ) =>
    wires.push({
      id: `edge-seq-${wires.length}`,
      fromNodeId: from.id,
      fromPort,
      toNodeId: to.id,
      toPort,
      color,
      timestamp: wires.length + 1,
    });

  for (const node of nodes) {
    if (AI_TOOL_NODE_TYPES.has(node.type)) {
      if (lastAgent) add(lastAgent, "gen", node, "tool", "var(--info)");
      continue;
    }
    if (previous) add(previous, "output", node, "input", "var(--accent-primary)");
    previous = node;
    if (node.type.startsWith("agent-")) lastAgent = node;
  }
  return wires;
}

/**
 * A branch is stored as condition, TRUE block, FALSE block, join, in that
 * order. The canvas may draw the two paths in any position, so follow each
 * path's wires from its named first step and rebuild that order. A branch whose
 * routes are not all set is left alone: the backend validation reports it.
 */
function branchOrderedNodes(
  nodes: CanvasNodeData[],
  edges: CanvasEdge[],
): CanvasNodeData[] {
  const ordered = orderedNodes(nodes, edges);
  const byId = new Map(ordered.map((node) => [node.id, node]));
  const outgoing = new Map<string, string[]>();
  for (const edge of edges) {
    outgoing.set(edge.fromNodeId, [
      ...(outgoing.get(edge.fromNodeId) ?? []),
      edge.toNodeId,
    ]);
  }

  const walk = (startId: string, joinId: string, stop: Set<string>): string[] => {
    const ids: string[] = [];
    let current: string | undefined = startId;
    while (
      current &&
      current !== joinId &&
      byId.has(current) &&
      !stop.has(current) &&
      !ids.includes(current)
    ) {
      ids.push(current);
      current = (outgoing.get(current) ?? [])[0];
    }
    return ids;
  };

  let result = ordered;
  const placed = new Set<string>();
  for (const node of ordered) {
    const config = (node.config ?? {}) as Record<string, unknown>;
    if (config.mode !== "branch" || placed.has(node.id)) continue;
    const routes = (config.routes ?? {}) as Record<string, string>;
    const { true: trueId, false: falseId, join: joinId } = routes;
    if (
      !trueId ||
      !falseId ||
      !joinId ||
      !byId.has(trueId) ||
      !byId.has(falseId) ||
      !byId.has(joinId)
    ) {
      continue;
    }
    const trueChain = walk(trueId, joinId, new Set([node.id]));
    const falseChain = walk(
      falseId,
      joinId,
      new Set([node.id, ...trueChain]),
    );
    if (trueChain.length === 0 || falseChain.length === 0) continue;
    const joinNode = byId.get(joinId);
    if (!joinNode) continue;

    const block = new Set([...trueChain, ...falseChain]);
    const rest = result.filter(
      (item) => item.id !== joinId && !block.has(item.id),
    );
    const conditionAt = rest.findIndex((item) => item.id === node.id);
    if (conditionAt < 0) continue;
    result = [
      ...rest.slice(0, conditionAt + 1),
      ...trueChain.map((id) => byId.get(id)!),
      ...falseChain.map((id) => byId.get(id)!),
      joinNode,
      ...rest.slice(conditionAt + 1),
    ];
    for (const id of [...block, joinId]) placed.add(id);
  }
  return result;
}

export function stepsFromGraph(
  nodes: CanvasNodeData[],
  edges: CanvasEdge[],
): WorkflowStep[] {
  const start = nodes.find(isStartNode);
  // Start and its entry edge stay on the canvas; neither is ever serialized.
  // A branching Condition takes its Yes/No/join routes from the wires, so the
  // user never picks them twice. With no Yes/No wire the stored routes stay.
  const real = nodes
    .filter((node) => !isStartNode(node))
    .map((node) => {
      const config = (node.config ?? {}) as Record<string, unknown>;
      if (config.mode !== "branch") return node;
      const wired = routesFromWires(node.id, edges);
      return wired ? { ...node, config: { ...config, routes: wired } } : node;
    });
  const realEdges = edges.filter(
    (edge) =>
      edge.fromNodeId !== start?.id && edge.toNodeId !== start?.id,
  );
  const ordered = branchOrderedNodes(real, realEdges);

  // Design §6 rule 5: the node Start connects to is the first executed step.
  // Move it to index 0, so the saved order matches the canvas intent, even
  // when another independent root has a smaller x value.
  const firstId = start
    ? edges.find((edge) => edge.fromNodeId === start.id)?.toNodeId
    : undefined;
  if (firstId) {
    const at = ordered.findIndex((node) => node.id === firstId);
    if (at > 0) ordered.unshift(...ordered.splice(at, 1));
  }

  return ordered.map((node) => {
    const type = API_TYPE_BY_UI[node.type] ?? (node.type as StepType);
    const definition = NODE_REGISTRY.find((item) => item.type === node.type);
    const config: Record<string, unknown> = { ...(node.config ?? {}) };
    config.__outgoing = realEdges
      .filter((edge) => edge.fromNodeId === node.id)
      .map((edge) => ({
        fromNodeId: edge.fromNodeId,
        toNodeId: edge.toNodeId,
        fromPort: edge.fromPort,
        toPort: edge.toPort,
        color: edge.color,
        timestamp: edge.timestamp,
      }));

    const step: WorkflowStep = {
      id: node.id,
      name: String(config.name ?? definition?.title ?? node.type).slice(0, 120),
      type,
      description: String(
        config.description ?? definition?.description ?? "",
      ).slice(0, 2000),
      config,
      position: {
        x: Math.round(node.position.x),
        y: Math.round(node.position.y),
      },
    };

    if (typeof config.assignedRole === "string" && config.assignedRole) {
      step.assignedRole = config.assignedRole;
    }
    if (typeof config.channel === "string" && config.channel) {
      step.channel = config.channel;
    }
    if (typeof config.instruction === "string" && config.instruction) {
      step.instruction = config.instruction;
    }
    // File intake has no format choice: it accepts every format the reader
    // can read. The backend still requires the list, so it is always full.
    if (node.type === "intake") config.acceptedFileTypes = [...INTAKE_FILE_TYPES];
    if (Array.isArray(config.acceptedFileTypes)) {
      const fileTypes = config.acceptedFileTypes.filter((value): value is FileType =>
        INTAKE_FILE_TYPE_SET.has(value),
      );
      if (fileTypes.length > 0) step.acceptedFileTypes = fileTypes;
    }
    return step;
  });
}

export const WorkflowEditor: React.FC<WorkflowEditorProps> = ({
  workflowId,
  onBack,
  onTemplateIdChange,
  onOpenRun,
  canStart = false,
  workingCopy,
  onWorkingCopySaved,
}) => {
  const editingRun = Boolean(workingCopy);
  const containerRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLDivElement>(null);
  const trashRef = useRef<HTMLDivElement>(null);
  const nodeSeq = useRef(0);
  const { replay: replayGuide } = useSectionTour(
    TOUR_SECTIONS.workflowBuilder,
    WORKFLOW_BUILDER_TOUR,
  );

  const [isCatalogOpen, setIsCatalogOpen] = useState(false);
  const initialRemovedError = workingCopy ? removedStepError(workingCopy) : null;
  // Working-copy mode starts from the run's own steps; template mode loads
  // them from the template API below. A new canvas starts empty: the user adds
  // Start from the node list as the first node.
  const [initialGraph] = useState(() =>
    workingCopy && !initialRemovedError
      ? graphFromTemplate(workingCopy)
      : { nodes: [] as CanvasNodeData[], edges: [] as CanvasEdge[] },
  );
  const [nodes, setNodes] = useState<CanvasNodeData[]>(initialGraph.nodes);
  const [edges, setEdges] = useState<CanvasEdge[]>(initialGraph.edges);
  // The right sidebar: nothing selected shows workflow details, a selected node
  // shows its config. Selection is view state only, so it never marks the
  // workflow dirty. Below 768px the same panel is a slide-over, opened by a tap.
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [isPanelOpen, setIsPanelOpen] = useState(false);
  const isCompact = useCompactViewport();
  // Node drags and canvas pans must not be read as a click on empty space.
  const suppressCanvasClick = useRef(false);
  const pointerDownAt = useRef<{ x: number; y: number } | null>(null);
  const [capabilities, setCapabilities] =
    useState<NodeCapabilities>(NO_NODE_CAPABILITIES);

  useEffect(() => {
    let cancelled = false;
    loadNodeCapabilities().then((flags) => {
      if (!cancelled) setCapabilities(flags);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  const isNew = !editingRun && (!workflowId || workflowId === "new");
  const [templateId, setTemplateId] = useState<string | null>(
    isNew || editingRun ? null : (workflowId ?? null),
  );
  const [template, setTemplate] = useState<Template | null>(null);
  const [removedError, setRemovedError] = useState<string | null>(initialRemovedError);
  const [loading, setLoading] = useState(!isNew && !editingRun);
  const [busy, setBusy] = useState(false);
  const [issues, setIssues] = useState<string[]>(
    initialRemovedError ? [initialRemovedError] : [],
  );
  const [notice, setNotice] = useState<string | null>(null);
  const [dirty, setDirty] = useState(false);
  // Start Node: one manual run at a time. `starting` keeps a double click to
  // one request; the server guard stays the authority on duplicates.
  const [starting, setStarting] = useState(false);
  const startRequestInFlight = useRef(false);
  const [startError, setStartError] = useState<string | null>(null);
  const [activeRunId, setActiveRunId] = useState<string | null>(null);

  // Editable workflow title (top-left of the subheader). Click the title to
  // rename inline — Enter/blur commits, Escape reverts.
  const [workflowName, setWorkflowName] = useState<string>(
    workingCopy ? workingCopy.name : isNew ? "Untitled workflow" : "Loading…",
  );
  const [isRenaming, setIsRenaming] = useState(false);
  const [renameDraft, setRenameDraft] = useState<string>(workflowName);
  // C4.2: what the workflow is for. Sent with every save so the matcher can
  // use it as evidence. Empty means no purpose, which stays valid.
  const [purpose, setPurpose] = useState<string>("");

  const handleCommitRename = () => {
    const trimmed = renameDraft.trim();
    if (trimmed && trimmed !== workflowName) {
      setWorkflowName(trimmed);
      setDirty(true);
    }
    setRenameDraft(trimmed || workflowName);
    setIsRenaming(false);
  };

  useEffect(() => {
    if (!templateId) return;
    let cancelled = false;
    setLoading(true);
    setIssues([]);
    getTemplate(templateId)
      .then((loaded) => {
        if (cancelled) return;
        const blocked = removedStepError(loaded);
        setTemplate(loaded);
        setWorkflowName(loaded.name);
        setRenameDraft(loaded.name);
        setPurpose(loaded.purpose ?? "");
        setRemovedError(blocked);
        if (blocked) {
          setIssues([blocked]);
          setNodes([]);
          setEdges([]);
        } else {
          const graph = graphFromTemplate(loaded);
          setNodes(graph.nodes);
          setEdges(graph.edges);
        }
        setDirty(false);
      })
      .catch((caught) => {
        if (!cancelled) setIssues(issuesFrom(caught));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [templateId]);

  // Any canvas mutation goes through these helpers so the header can show an
  // honest unsaved-changes state instead of a fake auto-save timestamp.
  const markDirty = () => {
    setDirty(true);
    setNotice(null);
  };

  // Archive is a state, not a delete: the editor shows it read-only. Declared
  // before the save callbacks so their dependency lists can name it.
  const isArchived = Boolean(template?.archivedAt);

  /**
   * Working-copy mode: send the edited steps to this run only. The run's
   * template is never written; the server records the edit as a new revision
   * and Gate 1 then approves exactly these steps.
   */
  const saveWorkingCopy = useCallback(async (): Promise<void> => {
    if (!workingCopy) return;
    if (removedError) {
      setIssues([removedError]);
      return;
    }
    if (nodes.length === 0) {
      setIssues(["Keep at least one step in this run."]);
      return;
    }
    setBusy(true);
    setIssues([]);
    setNotice(null);
    try {
      const detail = await updateInstanceSteps(
        workingCopy.instanceId,
        stepsFromGraph(nodes, edges),
      );
      setDirty(false);
      onWorkingCopySaved?.(detail);
    } catch (caught) {
      setIssues(issuesFrom(caught));
    } finally {
      setBusy(false);
    }
  }, [workingCopy, nodes, edges, removedError, onWorkingCopySaved]);

  const save = useCallback(async (): Promise<Template | null> => {
    if (removedError) {
      setIssues([removedError]);
      return null;
    }
    if (isArchived) {
      setNotice("This workflow is archived. It cannot be saved or edited.");
      return null;
    }
    const name = workflowName.trim();
    if (!name) {
      setIssues(["Give the workflow a name before saving."]);
      return null;
    }
    if (realNodes(nodes).length === 0) {
      setIssues(["Add at least one real step before saving."]);
      return null;
    }
    const entryIssue = startConnectionIssue(nodes, edges);
    if (entryIssue) {
      setIssues([entryIssue]);
      return null;
    }
    setBusy(true);
    setIssues([]);
    setNotice(null);
    try {
      const payload = {
        name,
        purpose: purpose.trim() || null,
        steps: stepsFromGraph(nodes, edges),
      };
      const created = !templateId;
      const result = templateId
        ? await updateTemplate(templateId, payload)
        : await createTemplate(payload);
      setTemplate(result);
      setTemplateId(result.templateId);
      if (created) onTemplateIdChange?.(result.templateId);
      setWorkflowName(result.name);
      setRenameDraft(result.name);
      setPurpose(result.purpose ?? "");
      setDirty(false);
      setNotice(
        templateId
          ? "Saved. The template was revalidated."
          : "Template created as PENDING — a person must approve it before it can run.",
      );
      return result;
    } catch (caught) {
      setIssues(issuesFrom(caught));
      return null;
    } finally {
      setBusy(false);
    }
  }, [workflowName, purpose, nodes, edges, templateId, isArchived, removedError, onTemplateIdChange]);

  /**
   * D6: an approved template is frozen. The only way to change its content is
   * a new version, which starts PENDING and inactive. The canvas edits that are
   * already made are carried into the new version with one PUT, so the user
   * never has to retype them, and the approved row is never written.
   */
  const createVersionFromCanvas = useCallback(async (): Promise<Template | null> => {
    if (!templateId) return null;
    if (removedError) {
      setIssues([removedError]);
      return null;
    }
    if (isArchived) {
      setNotice("This workflow is archived. It cannot be versioned.");
      return null;
    }
    const name = workflowName.trim();
    if (!name) {
      setIssues(["Give the workflow a name before saving."]);
      return null;
    }
    if (realNodes(nodes).length === 0) {
      setIssues(["Add at least one real step before saving."]);
      return null;
    }
    const entryIssue = startConnectionIssue(nodes, edges);
    if (entryIssue) {
      setIssues([entryIssue]);
      return null;
    }
    setBusy(true);
    setIssues([]);
    setNotice(null);
    try {
      const created = await createTemplateVersion(templateId);
      const saved = await updateTemplate(created.templateId, {
        name,
        purpose: purpose.trim() || null,
        steps: stepsFromGraph(nodes, edges),
      });
      setTemplate(saved);
      setTemplateId(saved.templateId);
      onTemplateIdChange?.(saved.templateId);
      setWorkflowName(saved.name);
      setRenameDraft(saved.name);
      setPurpose(saved.purpose ?? "");
      setDirty(false);
      setNotice(
        `Version ${saved.version} created and saved as PENDING. A person must approve it before it can run.`,
      );
      return saved;
    } catch (caught) {
      setIssues(issuesFrom(caught));
      return null;
    } finally {
      setBusy(false);
    }
  }, [templateId, workflowName, purpose, nodes, edges, isArchived, removedError, onTemplateIdChange]);

  const status = template?.reviewStatus;
  const isApproved = status === "APPROVED";
  const saveLabel = busy
    ? "Working…"
    : isArchived
      ? "Archived"
      : editingRun
        ? "Save changes to this run"
        : isApproved
          ? "Create new version"
          : "Save";

  /**
   * Start Node: visible only for an approved, active, saved template and a user
   * with `workflow:start`. The button is a convenience; the backend guard and
   * `require_permission` are the real controls.
   */
  const startBlockedReason = removedError
    ? removedError
    : isArchived
    ? "This workflow is archived. It cannot be started."
    : !template
    ? "Load an approved workflow first."
    : template.reviewStatus !== "APPROVED"
      ? "Only an approved workflow can start."
      : !template.isActive
        ? "This workflow is inactive. Activate it before starting."
        : dirty
          ? "Save or discard your changes before starting."
          : null;
  const showStartAction =
    canStart &&
    template !== null &&
    template.reviewStatus === "APPROVED" &&
    template.isActive &&
    !removedError;

  const startWorkflow = useCallback(async () => {
    // The ref stops a second request from the same click burst, before React
    // has re-rendered the disabled button.
    if (
      !template ||
      starting ||
      startRequestInFlight.current ||
      startBlockedReason !== null
    )
      return;
    startRequestInFlight.current = true;
    setStarting(true);
    setStartError(null);
    setActiveRunId(null);
    setNotice(null);
    try {
      const detail = await startInstance({ templateId: template.templateId });
      setNotice(`Started ${detail.instance.templateName}.`);
      onOpenRun?.(detail.instance.instanceId);
    } catch (caught) {
      // A 409 names this operator's active run, so the user can open it.
      const details = (caught as { details?: { activeInstanceId?: unknown } })?.details;
      const activeId =
        typeof details?.activeInstanceId === "string" ? details.activeInstanceId : null;
      setStartError(errorMessage(caught));
      setActiveRunId(activeId);
    } finally {
      startRequestInFlight.current = false;
      setStarting(false);
    }
  }, [template, starting, startBlockedReason, onOpenRun]);

  // Monotonic creation stamps for wires: Date.now() can collide within a
  // single millisecond, so force strictly increasing values to keep
  // many-to-one (LIFO) ordering unambiguous.
  const lastEdgeStamp = useRef(0);
  const nextEdgeTimestamp = () => {
    const now = Date.now();
    lastEdgeStamp.current =
      now > lastEdgeStamp.current ? now : lastEdgeStamp.current + 1;
    return lastEdgeStamp.current;
  };

  // Canvas Transform State
  const [scale, setScale] = useState<number>(1);
  const [position, setPosition] = useState<{ x: number; y: number }>({
    x: 0,
    y: 0,
  });
  const [isPanning, setIsPanning] = useState<boolean>(false);
  const [startPan, setStartPan] = useState<{ x: number; y: number }>({
    x: 0,
    y: 0,
  });
  const [isFullscreen, setIsFullscreen] = useState<boolean>(false);

  // Active Connection Wire
  const [activeWire, setActiveWire] = useState<{
    sourceNodeId: string;
    /** Port id the wire is anchored to ("output", "output-<index>", "data-source", ...). */
    portType: string;
    startX: number;
    startY: number;
    currentX: number;
    currentY: number;
    color: string;
  } | null>(null);

  // Dragging to Trash States
  const [draggingNodeId, setDraggingNodeId] = useState<string | null>(null);
  const [isOverTrash, setIsOverTrash] = useState<boolean>(false);
  const [nodeSizes, setNodeSizes] = useState<
    Record<string, { width: number; height: number }>
  >({});
  const edgeSvgRef = useRef<SVGSVGElement>(null);

  const handleUpdateNodeSize = useCallback(
    (id: string, width: number, height: number) => {
      setNodeSizes((prev) => {
        if (prev[id]?.width === width && prev[id]?.height === height)
          return prev;
        return { ...prev, [id]: { width, height } };
      });
    },
    [],
  );

  const checkHoveringTrash = (clientX: number, clientY: number) => {
    if (!trashRef.current) return false;
    const rect = trashRef.current.getBoundingClientRect();
    return (
      clientX >= rect.left &&
      clientX <= rect.right &&
      clientY >= rect.top &&
      clientY <= rect.bottom
    );
  };

  const handleNodeDragStart = (nodeId: string) => setDraggingNodeId(nodeId);
  const handleNodeDragMove = (clientX: number, clientY: number) => {
    // Only a real move suppresses the click; a plain click still selects.
    suppressCanvasClick.current = true;
    setIsOverTrash(checkHoveringTrash(clientX, clientY));
  };

  const handleNodeDragEnd = (
    nodeId: string,
    clientX: number,
    clientY: number,
  ) => {
    if (nodeId === START_NODE_ID) {
      // Start is mandatory: a drop on the trash changes nothing.
      setDraggingNodeId(null);
      setIsOverTrash(false);
      return;
    }
    if (checkHoveringTrash(clientX, clientY)) {
      setNodes((prev) => prev.filter((n) => n.id !== nodeId));
      setEdges((prev) =>
        prev.filter((e) => e.fromNodeId !== nodeId && e.toNodeId !== nodeId),
      );
      setSelectedNodeId((prev) => (prev === nodeId ? null : prev));
      markDirty();
    }
    setDraggingNodeId(null);
    setIsOverTrash(false);
  };

  const screenToCanvasCoords = (clientX: number, clientY: number) => {
    if (!canvasRef.current) return { x: 0, y: 0 };
    const rect = canvasRef.current.getBoundingClientRect();
    return {
      x: (clientX - rect.left - position.x) / scale,
      y: (clientY - rect.top - position.y) / scale,
    };
  };

  const handleStartConnection = (
    sourceNodeId: string,
    portType: string,
    startPos: { x: number; y: number },
    color: string,
  ) => {
    setActiveWire({
      sourceNodeId,
      portType,
      startX: startPos.x,
      startY: startPos.y,
      currentX: startPos.x,
      currentY: startPos.y,
      color,
    });
  };

  // LIFO wire detachment from a port: find every wire attached to this exact
  // port — as its TARGET (input-style) or as its SOURCE (bi-directional
  // tool/hub ports) — pick the most recently added one (Last-In), unplug it
  // from the established set, and carry its free end on the cursor.
  // Older wires on the same port stay connected untouched.
  const handleTargetPortMouseDown = (
    e: React.MouseEvent,
    targetNodeId: string,
    targetPort: string,
  ) => {
    e.stopPropagation();

    const attached = edges.filter(
      (edge) =>
        (edge.toNodeId === targetNodeId && edge.toPort === targetPort) ||
        (edge.fromNodeId === targetNodeId && edge.fromPort === targetPort),
    );
    if (attached.length === 0) return;

    // Timestamps are monotonic; `>=` keeps array insertion order as the
    // tiebreaker, so the newest wire always wins.
    const latest = attached.reduce((newest, edge) =>
      edge.timestamp >= newest.timestamp ? edge : newest,
    );

    // The entry wire is structural. Rewire it from the Start card instead of
    // detaching it here, so a loaded workflow cannot quietly lose its entry.
    if (latest.fromNodeId === START_NODE_ID) return;

    // Unplug only that wire from the established set...
    setEdges((prev) => prev.filter((edge) => edge.id !== latest.id));
    markDirty();

    // ...anchor whichever end was NOT grabbed. If the user grabbed the wire
    // at its target end (classic input-port detach), the source end anchors
    // and the free target end follows the cursor — identical to the old
    // behavior. If they grabbed a bi-directional tool port (wire's source
    // end), the target end anchors instead. Drop in empty space = wire stays
    // deleted; drop on a valid port = handleConnectTarget re-establishes it.
    const grabbedAsTarget =
      latest.toNodeId === targetNodeId && latest.toPort === targetPort;
    const anchorNodeId = grabbedAsTarget
      ? latest.fromNodeId
      : latest.toNodeId;
    const anchorPort = grabbedAsTarget ? latest.fromPort : latest.toPort;
    const start = getNodePortCoord(anchorNodeId, anchorPort);
    const coords = screenToCanvasCoords(e.clientX, e.clientY);
    setActiveWire({
      sourceNodeId: anchorNodeId,
      portType: anchorPort,
      startX: start.x,
      startY: start.y,
      currentX: coords.x,
      currentY: coords.y,
      color: latest.color,
    });
  };

  // Bi-directional port (Tool top-center ↔ AI-agent bottom `data`/`gen`):
  // - No wires attached → start a fresh wire from this port.
  // - Wires attached → LIFO-detach the newest one (either direction).
  const handleBiDiPortMouseDown = (
    e: React.MouseEvent,
    nodeId: string,
    portId: string,
    color: string,
  ) => {
    e.stopPropagation();

    const attached = edges.some(
      (edge) =>
        (edge.toNodeId === nodeId && edge.toPort === portId) ||
        (edge.fromNodeId === nodeId && edge.fromPort === portId),
    );

    if (attached) {
      handleTargetPortMouseDown(e, nodeId, portId);
      return;
    }

    const start = getNodePortCoord(nodeId, portId);
    handleStartConnection(nodeId, portId, start, color);
  };

  const typeOfNode = (nodeId: string) =>
    nodes.find((node) => node.id === nodeId)?.type ?? "";

  const handleConnectTarget = (
    targetNodeId: string,
    targetPort: string,
  ) => {
    if (!activeWire || activeWire.sourceNodeId === targetNodeId) return;
    // Nothing may be placed before Start: it has no input port, and a wire into
    // it is refused here even if a stale DOM node is dragged onto it.
    if (targetNodeId === START_NODE_ID) return;

    const fromNodeId = activeWire.sourceNodeId;
    const fromPort = activeWire.portType;
    const color = activeWire.color;

    // A starter's input port takes only the Start wire: a starter is always
    // the first step, so nothing else may run before it.
    const targetNode = nodes.find((node) => node.id === targetNodeId);
    if (targetNode && isStarterNode(targetNode) && fromNodeId !== START_NODE_ID) {
      setIssues(["Only Start can connect into a starter. A starter is always the first step."]);
      setActiveWire(null);
      return;
    }

    if (fromNodeId === START_NODE_ID) {
      if (!targetNode) {
        setActiveWire(null);
        return;
      }
      // Exactly one entry edge: a new connection replaces the old one.
      const timestamp = nextEdgeTimestamp();
      setEdges((prev) => [
        ...prev.filter((edge) => edge.fromNodeId !== START_NODE_ID),
        {
          id: `edge-${timestamp}`,
          fromNodeId,
          toNodeId: targetNodeId,
          fromPort,
          toPort: targetPort,
          color: "var(--success)",
          timestamp,
        },
      ]);
      setIssues([]);
      markDirty();
      setActiveWire(null);
      return;
    }

    // Tool ports are bi-directional, so the drag direction says nothing about
    // execution order. Normalise every tool wire to its semantic direction
    // (data tools feed the AI step, generator/API tools follow it).
    const edge = normaliseToolEdge(typeOfNode, {
      fromNodeId,
      fromPort,
      toNodeId: targetNodeId,
      toPort: targetPort,
    });

    // Many-to-one: a target port may hold an ARRAY of incoming wires sharing
    // the same targetNodeId + targetPortId. Only an exact duplicate (same
    // source node AND port → same target port) is rejected.
    setEdges((prev) => {
      const duplicate = prev.some(
        (e) =>
          e.fromNodeId === edge.fromNodeId &&
          e.fromPort === edge.fromPort &&
          e.toNodeId === edge.toNodeId &&
          e.toPort === edge.toPort,
      );
      if (duplicate) return prev;

      const timestamp = nextEdgeTimestamp();
      return [
        ...prev,
        {
          id: `edge-${timestamp}`,
          fromNodeId: edge.fromNodeId,
          toNodeId: edge.toNodeId,
          fromPort: edge.fromPort,
          toPort: edge.toPort,
          color: edge.color ?? color,
          timestamp,
        },
      ];
    });
    markDirty();
    setActiveWire(null);
  };

  const handleMouseMoveWithWire = (e: React.MouseEvent) => {
    if (isPanning) {
      setPosition({ x: e.clientX - startPan.x, y: e.clientY - startPan.y });
      return;
    }
    if (activeWire) {
      const coords = screenToCanvasCoords(e.clientX, e.clientY);
      setActiveWire((prev) =>
        prev ? { ...prev, currentX: coords.x, currentY: coords.y } : null,
      );
    }
  };

  const handleMouseUpWithWire = () => {
    setIsPanning(false);
    if (activeWire) setActiveWire(null);
  };

  const centerCanvas = useCallback(() => {
    if (!canvasRef.current) return;
    const { clientWidth, clientHeight } = canvasRef.current;
    setPosition({ x: clientWidth / 2, y: clientHeight / 2 });
    setScale(1);
  }, []);

  useEffect(() => {
    centerCanvas();
  }, [centerCanvas]);

  // First paint with a loaded graph: frame the nodes instead of centering on
  // empty space, which on a phone would leave every card off the right edge.
  // Runs once, so it never fights the user's own panning afterwards.
  const hasInitialFit = useRef(false);
  useEffect(() => {
    if (hasInitialFit.current || nodes.length === 0) return;
    const el = canvasRef.current;
    if (!el) return;
    hasInitialFit.current = true;

    const cardWidth = 280;
    const cardHeight = 160;
    const minX = Math.min(...nodes.map((n) => n.position.x));
    const minY = Math.min(...nodes.map((n) => n.position.y));
    const maxX = Math.max(...nodes.map((n) => n.position.x + cardWidth));
    const maxY = Math.max(...nodes.map((n) => n.position.y + cardHeight));
    const pad = 24;
    const fitScale = Math.min(
      1,
      Math.max(
        0.6,
        Math.min(
          (el.clientWidth - pad * 2) / Math.max(maxX - minX, 1),
          (el.clientHeight - pad * 2) / Math.max(maxY - minY, 1),
        ),
      ),
    );
    const spanX = (maxX - minX) * fitScale;
    const spanY = (maxY - minY) * fitScale;
    setScale(fitScale);
    setPosition({
      x: Math.max(pad, (el.clientWidth - spanX) / 2) - minX * fitScale,
      y: Math.max(pad, (el.clientHeight - spanY) / 2) - minY * fitScale,
    });
  }, [nodes]);

  useEffect(() => {
    const handleFullscreenChange = () => {
      setIsFullscreen(Boolean(document.fullscreenElement));
    };

    document.addEventListener("fullscreenchange", handleFullscreenChange);
    return () => {
      document.removeEventListener("fullscreenchange", handleFullscreenChange);
    };
  }, []);

  useEffect(() => {
    const canvasEl = canvasRef.current;
    if (!canvasEl) return;
    const handleWheelNative = (e: WheelEvent) => {
      e.preventDefault();
      const zoomFactor = 0.05;
      const delta = e.deltaY < 0 ? zoomFactor : -zoomFactor;
      setScale((prev) => Math.min(Math.max(0.4, prev + delta), 2.0));
    };
    canvasEl.addEventListener("wheel", handleWheelNative, { passive: false });
    return () => canvasEl.removeEventListener("wheel", handleWheelNative);
  }, []);

  // ---- Touch support (mobile / tablet) ----------------------------------
  // Touches map onto the editor's mouse logic: a touch on empty canvas pans
  // the viewport; a touch on a node body drives that node's existing window
  // mouse listeners via synthetic events. Ports keep native tap behavior.
  const touchState = useRef<{
    mode: "pan" | "node";
    target: Element | null;
  } | null>(null);
  const lastNodeTap = useRef<{ el: Element | null; time: number }>({
    el: null,
    time: 0,
  });

  const dispatchMouse = (
    type: string,
    clientX: number,
    clientY: number,
    target: Element,
  ) => {
    target.dispatchEvent(
      new MouseEvent(type, {
        bubbles: true,
        cancelable: true,
        view: window,
        clientX,
        clientY,
      }),
    );
  };

  const handleTouchStart = (e: React.TouchEvent) => {
    if (e.touches.length !== 1) {
      // Multi-touch: cancel panning (no pinch-zoom; zoom buttons exist).
      touchState.current = null;
      setIsPanning(false);
      return;
    }

    const touch = e.touches[0];
    const el = e.target as Element;
    const onCanvasSurface =
      el === canvasRef.current || el.id === "grid-surface";
    const onPort = Boolean(el.closest(".connection-handle"));

    if (onCanvasSurface) {
      touchState.current = { mode: "pan", target: null };
      setIsPanning(true);
      setStartPan({
        x: touch.clientX - position.x,
        y: touch.clientY - position.y,
      });
      return;
    }

    // A touch on a node body starts a node drag by feeding the node's
    // mouse-down handler; ports/buttons keep their native tap behavior.
    const nodeRoot = el.closest(
      '[title="Double-click to open settings"]',
    );
    if (!onPort && nodeRoot) {
      touchState.current = { mode: "node", target: nodeRoot };
      dispatchMouse("mousedown", touch.clientX, touch.clientY, el);
    }
  };

  const handleTouchMove = (e: React.TouchEvent) => {
    const state = touchState.current;
    if (!state || e.touches.length !== 1) return;
    const touch = e.touches[0];

    if (state.mode === "pan") {
      setPosition({
        x: touch.clientX - startPan.x,
        y: touch.clientY - startPan.y,
      });
      return;
    }

    // One synthetic mousemove feeds both listeners: the node's window
    // drag listener and the canvas React move handler (wire/pan bookkeeping).
    dispatchMouse(
      "mousemove",
      touch.clientX,
      touch.clientY,
      canvasRef.current ?? (e.target as Element),
    );
  };

  const handleTouchEnd = (e: React.TouchEvent) => {
    const state = touchState.current;
    touchState.current = null;
    if (!state) return;

    const touch = e.changedTouches[0];

    if (state.mode === "node" && touch && state.target) {
      // Release over whatever is under the finger: a port reconnects the
      // carried wire, the trash zone deletes the node, empty space drops it.
      const dropTarget =
        document.elementFromPoint(touch.clientX, touch.clientY) ??
        canvasRef.current;
      if (dropTarget) {
        dispatchMouse("mouseup", touch.clientX, touch.clientY, dropTarget);
      }

      // Double-tap opens node settings (mirrors the desktop double-click).
      const now = Date.now();
      if (
        lastNodeTap.current.el === state.target &&
        now - lastNodeTap.current.time < 320
      ) {
        dispatchMouse("dblclick", touch.clientX, touch.clientY, state.target);
        lastNodeTap.current = { el: null, time: 0 };
      } else {
        lastNodeTap.current = { el: state.target, time: now };
      }
    }

    // Mirror handleMouseUpWithWire: end panning and drop any carried wire.
    handleMouseUpWithWire();
  };

  const handleMouseDown = (e: React.MouseEvent) => {
    if (
      e.target === canvasRef.current ||
      (e.target as HTMLElement).id === "grid-surface"
    ) {
      pointerDownAt.current = { x: e.clientX, y: e.clientY };
      setIsPanning(true);
      setStartPan({ x: e.clientX - position.x, y: e.clientY - position.y });
    }
  };

  /**
   * Show one node in the sidebar. On a phone the panel is a slide-over, so a
   * selection must open it; on desktop it is already docked.
   */
  const showNodeInPanel = (id: string) => {
    setSelectedNodeId(id);
    // From 768px the panel is docked, so it needs no opening. Below that it is
    // a slide-over and must be brought in.
    if (
      typeof window !== "undefined" &&
      window.matchMedia?.("(max-width: 767px)").matches
    ) {
      setIsPanelOpen(true);
    }
  };

  /**
   * Single click selects a card; a click on empty space clears the selection.
   * A drag (node or canvas pan) is never treated as a click, and clicks on the
   * Start card or on the canvas utility controls change nothing.
   */
  const handleCanvasClick = (e: React.MouseEvent) => {
    const down = pointerDownAt.current;
    pointerDownAt.current = null;
    if (suppressCanvasClick.current) {
      suppressCanvasClick.current = false;
      return;
    }
    if (down && Math.hypot(e.clientX - down.x, e.clientY - down.y) > 4) return;
    const target = e.target as HTMLElement;
    // Start is structural: it has no settings panel and must not clear the
    // node the user was editing.
    if (target.closest?.('[data-testid="start-node"]')) return;
    const card = target.closest?.("[data-node-id]");
    const id = card?.getAttribute("data-node-id") ?? null;
    if (!id) {
      setSelectedNodeId(null);
      return;
    }
    if (id === START_NODE_ID) return;
    showNodeInPanel(id);
  };

  const createNode = (type: string, pos: { x: number; y: number }) => {
    // Start comes from the catalogue like any node, but a canvas has only one.
    if (type === START_NODE_TYPE) {
      if (nodes.some(isStartNode)) return;
      setNodes((prev) => [...prev, { ...newStartNode(), position: pos }]);
      setIsCatalogOpen(false);
      markDirty();
      return;
    }
    const registryEntry = NODE_REGISTRY.find((item) => item.type === type);
    let nextId = "";
    do {
      nodeSeq.current += 1;
      nextId = `node-canvas-${nodeSeq.current}`;
    } while (nodes.some((item) => item.id === nextId));
    const newNode: CanvasNodeData = {
      id: nextId,
      type,
      position: pos,
      config: registryEntry?.defaultConfig
        ? { ...registryEntry.defaultConfig }
        : {},
    };
    setNodes((prev) => [...prev, newNode]);
    setIsCatalogOpen(false);
    markDirty();
  };

  const handleSelectNode = (nodeDef: NodeDefinition) => {
    if (!canvasRef.current) return;
    const { clientWidth, clientHeight } = canvasRef.current;
    const worldCenter = {
      x: (clientWidth / 2 - position.x) / scale - 100,
      y: (clientHeight / 2 - position.y) / scale - 50,
    };
    createNode(nodeDef.type, worldCenter);
  };

  const handleDragOver = (e: React.DragEvent) => {
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
  };

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault();
    const rawData = e.dataTransfer.getData("application/json");
    if (!rawData) return;
    try {
      const nodeDef: NodeDefinition = JSON.parse(rawData);
      const dropCoords = screenToCanvasCoords(e.clientX, e.clientY);
      createNode(nodeDef.type, { x: dropCoords.x - 30, y: dropCoords.y - 30 });
    } catch (err) {
      console.error("Failed to parse dropped node:", err);
    }
  };

  const handleUpdateNodePosition = (
    id: string,
    newPos: { x: number; y: number },
  ) => {
    setNodes((prev) =>
      prev.map((n) => (n.id === id ? { ...n, position: newPos } : n)),
    );
    markDirty();
  };

  const handleOpenSettings = (nodeId: string) => {
    // Start is a structural element, not a configurable step.
    if (nodeId === START_NODE_ID) return;
    // One details surface per viewport: the docked sidebar from 768px, the
    // slide-over below it. A double-click never opens a second, stacked dialog.
    showNodeInPanel(nodeId);
  };

  // A viewport that grows past the mobile breakpoint must not leave the
  // slide-over open over the docked panel.
  useEffect(() => {
    if (!isCompact) setIsPanelOpen(false);
  }, [isCompact]);

  const selectedNode = selectedNodeId
    ? nodes.find((n) => n.id === selectedNodeId) ?? null
    : null;

  // A deleted node can no longer be shown in the panel.
  useEffect(() => {
    if (selectedNodeId && !nodes.some((n) => n.id === selectedNodeId)) {
      setSelectedNodeId(null);
    }
  }, [nodes, selectedNodeId]);

  const handleUpdateNodeConfig = (
    id: string,
    patch: Record<string, unknown>,
  ) => {
    setNodes((prev) =>
      prev.map((n) =>
        n.id === id ? { ...n, config: { ...n.config, ...patch } } : n,
      ),
    );
    markDirty();
  };

  const getNodePortCoord = useCallback(
    (nodeId: string, portId: string): { x: number; y: number } => {
    const n = nodes.find((item) => item.id === nodeId);
    if (!n) return { x: 0, y: 0 };

    // Pixel-perfect: read the live port element for ANY node family,
    // including dynamic branch ports like `output-2`.
    const portEl = canvasRef.current?.querySelector(
      `[data-port-id="${nodeId}-${portId}"]`,
    );
    if (portEl && canvasRef.current) {
      const portRect = portEl.getBoundingClientRect();
      const canvasRect = canvasRef.current.getBoundingClientRect();
      return {
        x:
          (portRect.left +
            portRect.width /2 -
            canvasRect.left -
            position.x) /
          scale,
        y:
          (portRect.top + portRect.height / 2 - canvasRect.top - position.y) /
          scale,
      };
    }

    // Layout fallbacks used before the first paint (element not mounted yet).
    const measuredWidth = nodeSizes[nodeId]?.width || 240;
    const measuredHeight = nodeSizes[nodeId]?.height || 60;
    if (n.type.startsWith("trigger-"))
      return {
        x: portId === "input" ? n.position.x : n.position.x + measuredWidth,
        y: n.position.y + 32,
      };
    if (n.type.startsWith("agent-")) {
      // Compact card: input/output at vertical center; bottom edge hosts two
      // bi-directional ports — `data` at 30% (emerald) and `gen` at 70% (sky).
      if (portId === "data")
        return {
          x: n.position.x + measuredWidth * 0.3,
          y: n.position.y + measuredHeight,
        };
      if (portId === "gen")
        return {
          x: n.position.x + measuredWidth * 0.7,
          y: n.position.y + measuredHeight,
        };
      // Legacy center fallback (pre-paint only; the rendered port no longer exists).
      if (portId === "tool")
        return {
          x: n.position.x + measuredWidth / 2,
          y: n.position.y + measuredHeight,
        };
      return {
        x: portId === "input" ? n.position.x : n.position.x + measuredWidth,
        y: n.position.y + measuredHeight / 2,
      };
    }
    if (n.type.startsWith("logic-")) {
      // Header ≈54px, then tinted branch rows: h-7 + gap-3 + 4px top pad
      // → row centers at +72 and +112. Input port centered at +30.
      if (portId === "input") return { x: n.position.x, y: n.position.y + 30 };
      const branchIndex = Number(portId.split("-")[1] ?? 0);
      return {
        x: n.position.x + measuredWidth,
        y: n.position.y + 72 + branchIndex * 40,
      };
    }
    if (isStartNode(n)) {
      return {
        x: n.position.x + measuredWidth,
        y: n.position.y + measuredHeight / 2,
      };
    }
    if (MANUAL_UI_TYPES.has(n.type)) {
      // File intake's only port is top-centre, like the Document Generator.
      if (portId === "tool")
        return { x: n.position.x + measuredWidth / 2, y: n.position.y };
      return {
        x: portId === "output" ? n.position.x + measuredWidth : n.position.x,
        y: n.position.y + measuredHeight / 2,
      };
    }
    if (n.type === "document-generator") {
      // The top-center port is the AI tool pairing port. The right-edge port
      // is the optional sequential output to the next step.
      if (portId === "output") {
        return {
          x: n.position.x + measuredWidth,
          y: n.position.y + measuredHeight / 2,
        };
      }
      return { x: n.position.x + measuredWidth / 2, y: n.position.y };
    }
    if (n.type.startsWith("connector-")) {
      if (portId === "tool")
        // Tool connectors (REST/Database): top-center bi-directional port.
        return { x: n.position.x + measuredWidth / 2, y: n.position.y };
      // Terminal connectors (Gmail/Telegram): input at vertical center.
      return { x: n.position.x, y: n.position.y + 30 };
    }
    return { x: n.position.x, y: n.position.y };
    },
    [nodes, nodeSizes, position, scale],
  );

  // Update SVG paths only after React has committed current node positions.
  // Measuring ports during render reads the previous DOM layout; the stale
  // wires then appear to snap into place on the next pan/zoom render. A layout
  // effect synchronises the SVG before paint without an extra React render.
  useLayoutEffect(() => {
    const svg = edgeSvgRef.current;
    if (!svg) return;

    const edgesById = new Map(edges.map((edge) => [edge.id, edge]));
    for (const group of svg.querySelectorAll<SVGGElement>("g[data-edge-id]")) {
      const edge = edgesById.get(group.dataset.edgeId ?? "");
      if (!edge) continue;

      // Top/bottom ports on both ends (AI card ↔ tool card) need a curve that
      // leaves and enters vertically; a left-to-right curve loops back on
      // itself when both cards sit at the same height.
      const vertical =
        VERTICAL_PORTS.has(edge.fromPort) && VERTICAL_PORTS.has(edge.toPort);
      const path = edgeCurvePath(
        getNodePortCoord(edge.fromNodeId, edge.fromPort),
        getNodePortCoord(edge.toNodeId, edge.toPort),
        vertical,
      );
      group.querySelector('[data-edge-role="hit"]')?.setAttribute("d", path);
      group.querySelector('[data-edge-role="visible"]')?.setAttribute("d", path);
    }
  }, [edges, getNodePortCoord]);

  const handleToggleFullscreen = async () => {
    if (!containerRef.current) return;

    try {
      if (!document.fullscreenElement) {
        await containerRef.current.requestFullscreen();
      } else {
        await document.exitFullscreen();
      }
    } catch (err) {
      console.error("Fullscreen toggle failed:", err);
    }
  };

  return (
    <div
      ref={containerRef}
      className="h-full w-full flex flex-col bg-background select-none overflow-hidden relative"
    >
      {/* Subheader */}
      <div className="min-h-14 bg-surface border-b border-subtle px-2.5 py-2 sm:px-4 flex flex-wrap items-center justify-between gap-2 z-20 shrink-0">
        <div className="flex min-w-0 flex-1 items-center gap-2 sm:gap-3">
          <button
            type="button"
            onClick={onBack}
            aria-label={editingRun ? "Back to the run" : "Back to workflows"}
            className="inline-flex min-h-11 min-w-11 shrink-0 items-center justify-center rounded-lg text-muted hover:text-primary hover:bg-surface-hover transition-colors"
          >
            <FiArrowLeft className="w-4 h-4" />
          </button>
          <div className="h-4 w-px bg-surface-hover" />
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              {/* Inline rename: click the title to edit, Enter/blur commits,
                  Escape reverts. A run's working copy keeps its template's
                  name, so it is not renamed here. */}
              {editingRun ? (
                <span className="text-xs font-semibold text-primary truncate">
                  {workflowName}
                </span>
              ) : isRenaming ? (
                <input
                  type="text"
                  autoFocus
                  aria-label="Workflow name"
                  value={renameDraft}
                  onChange={(e) => setRenameDraft(e.target.value)}
                  onBlur={handleCommitRename}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") handleCommitRename();
                    if (e.key === "Escape") {
                      setRenameDraft(workflowName);
                      setIsRenaming(false);
                    }
                  }}
                  className="text-sm sm:text-xs font-semibold text-primary bg-surface-hover border border-accent-primary/50 rounded px-1.5 py-1 focus:outline-none w-[200px] max-w-[45vw]"
                />
              ) : (
                <button
                  type="button"
                  onClick={() => {
                    if (isArchived) {
                      setNotice("This workflow is archived. It cannot be renamed.");
                      return;
                    }
                    if (isApproved) {
                      setNotice(
                        "Approved workflows are frozen. Use Create new version to change this content or its name.",
                      );
                      return;
                    }
                    setRenameDraft(workflowName);
                    setIsRenaming(true);
                  }}
                  title={
                    isArchived
                      ? "Archived — the workflow cannot be changed"
                      : isApproved
                        ? "Approved — create a new version to rename it"
                        : "Click to rename this workflow"
                  }
                  className="group flex items-center gap-1.5 min-w-0 rounded border border-transparent px-1.5 py-0.5 -ml-1.5 hover:border-subtle hover:bg-surface-hover/60 transition-colors"
                >
                  <span className="text-xs font-semibold text-primary truncate group-hover:text-accent-primary transition-colors">
                    {workflowName}
                  </span>
                  <FiEdit2 className="w-3 h-3 text-faint group-hover:text-accent-primary shrink-0" />
                </button>
              )}
              {editingRun ? (
                <span className="hidden sm:block px-1.5 py-0.5 rounded text-[10px] font-mono border bg-warning/10 text-warning border-warning/20">
                  GATE 1 · THIS RUN
                </span>
              ) : (
                <span
                  className={`hidden sm:block px-1.5 py-0.5 rounded text-[10px] font-mono border ${
                    isArchived
                      ? "bg-surface-hover text-muted border-strong"
                      : status
                        ? STATUS_STYLE[status]
                        : "bg-accent-primary/10 text-accent-primary border-accent-primary/20"
                  }`}
                >
                  {isArchived ? "ARCHIVED" : status ?? "DRAFT"}
                </span>
              )}
              {template && (
                <span className="hidden sm:block px-1.5 py-0.5 rounded text-[10px] font-mono border border-subtle bg-surface-hover text-muted">
                  v{template.version}
                </span>
              )}
            </div>
            <p className="text-[10px] text-faint hidden sm:block">
              {editingRun
                ? dirty
                  ? "Unsaved changes. Editing this run only; the template is not changed."
                  : "Editing this run only; the template is not changed."
                : loading
                ? "Loading from the template API…"
                : isArchived
                  ? "Archived — read-only; its runs and history are kept"
                  : isApproved
                  ? "Approved and frozen — create a new version to change it"
                  : dirty
                    ? "Unsaved changes"
                    : template
                      ? template.reviewStatus === "PENDING"
                        ? "PENDING — not active until a person approves it"
                        : "Saved to the template API"
                      : "New workflow"}
            </p>
          </div>
        </div>

        <div className="flex shrink-0 items-center gap-2">
          <button
            type="button"
            onClick={() => setIsPanelOpen((open) => !open)}
            aria-label="Toggle workflow panel"
            aria-expanded={isPanelOpen}
            className="md:hidden inline-flex min-h-11 min-w-11 items-center justify-center rounded-lg border border-strong bg-surface-hover/60 text-secondary hover:bg-surface-hover"
            title="Workflow panel"
          >
            <FiSidebar className="w-4 h-4" />
          </button>
          {showStartAction && (
            <button
              type="button"
              onClick={() => void startWorkflow()}
              disabled={startBlockedReason !== null || busy || loading || starting}
              aria-label="Start workflow"
              title={startBlockedReason ?? "Start one manual run of this workflow"}
              className="inline-flex min-h-11 min-w-11 items-center justify-center gap-1.5 px-2.5 sm:px-3 py-2 rounded-lg border border-strong bg-surface-hover/60 hover:bg-surface-hover disabled:opacity-60 disabled:cursor-not-allowed text-xs font-medium text-secondary transition-colors"
            >
              <FiZap className="w-3.5 h-3.5 text-accent-primary" />
              <span className="hidden sm:inline">{starting ? "Starting…" : "Start"}</span>
            </button>
          )}
          <button
            type="button"
            onClick={replayGuide}
            aria-label="Open the page guide"
            title="Page guide"
            className="hidden sm:inline-flex min-h-11 min-w-11 items-center justify-center rounded-lg text-muted hover:text-secondary hover:bg-surface-hover transition-colors"
          >
            <FiHelpCircle className="w-4 h-4" />
          </button>
          <button
            type="button"
            onClick={() => setIsCatalogOpen(true)}
            aria-label="Add node"
            data-tour="builder-add-node"
            className="inline-flex min-h-11 min-w-11 items-center justify-center gap-1.5 px-2.5 sm:px-3 py-2 rounded-lg border border-strong bg-surface-hover/60 hover:bg-surface-hover text-xs font-medium text-secondary transition-colors"
          >
            <FiPlus className="w-3.5 h-3.5 text-accent-primary" />
            <span className="hidden sm:inline">Add Node</span>
          </button>
          <button
            type="button"
            onClick={() =>
              void (editingRun
                ? saveWorkingCopy()
                : isApproved
                  ? createVersionFromCanvas()
                  : save())
            }
            disabled={busy || loading || isArchived}
            aria-label={saveLabel}
            className="inline-flex min-h-11 min-w-11 items-center justify-center gap-1.5 px-2.5 sm:px-3 py-2 rounded-lg bg-accent-primary hover:bg-accent-primary-hover disabled:opacity-60 disabled:cursor-not-allowed text-accent-contrast font-semibold text-xs transition-colors shadow-sm shadow-accent-primary/40"
          >
            {busy ? (
              <FiCheckCircle className="w-3.5 h-3.5" />
            ) : (
              <FiSave className="w-3.5 h-3.5 stroke-[2.5]" />
            )}
            <span className="hidden sm:inline">{saveLabel}</span>
          </button>
        </div>
      </div>

      {startError && (
        <div className="px-4 py-2 border-b border-subtle bg-danger/10 z-20 shrink-0">
          <div className="flex flex-wrap items-center gap-2 text-danger">
            <FiAlertCircle className="w-4 h-4 shrink-0" />
            <p className="text-[11px]">{startError}</p>
            {activeRunId && onOpenRun && (
              <button
                type="button"
                onClick={() => onOpenRun(activeRunId)}
                className="text-[11px] font-semibold underline underline-offset-2"
              >
                Open the active run
              </button>
            )}
          </div>
        </div>
      )}

      {(issues.length > 0 || notice) && (
        <div className="px-4 py-2 border-b border-subtle bg-surface z-20 shrink-0">
          {issues.length > 0 ? (
            <div className="flex items-start gap-2 text-danger">
              <FiAlertCircle className="w-4 h-4 mt-0.5 shrink-0" />
              <div className="space-y-0.5">
                {issues.map((issue, index) => (
                  <p key={`${issue}-${index}`} className="text-[11px]">
                    {issue}
                  </p>
                ))}
              </div>
            </div>
          ) : (
            <div className="flex items-center gap-2 text-success">
              <FiCheckCircle className="w-4 h-4 shrink-0" />
              <p className="text-[11px]">{notice}</p>
            </div>
          )}
        </div>
      )}

      {/* // UI-REGION: Canvas — custom node drawing surface (pan/zoom
          transform layer, SVG wire layer, placed nodes, trash zone, zoom
          controls). */}
      <div className="flex min-h-0 flex-1 relative">
      {/* Canvas */}
      <div
        ref={canvasRef}
        id="grid-surface"
        onMouseDown={handleMouseDown}
        onClick={handleCanvasClick}
        onMouseMove={handleMouseMoveWithWire}
        onMouseUp={handleMouseUpWithWire}
        onMouseLeave={handleMouseUpWithWire}
        onTouchStart={handleTouchStart}
        onTouchMove={handleTouchMove}
        onTouchEnd={handleTouchEnd}
        onTouchCancel={handleTouchEnd}
        onDragOver={handleDragOver}
        onDrop={handleDrop}
        style={{
          backgroundPosition: `${position.x}px ${position.y}px`,
          backgroundSize: `${24 * scale}px ${24 * scale}px`,
          backgroundImage: `radial-gradient(circle, var(--border-strong) 1px, transparent 1px)`,
        }}
        className={`flex-1 relative overflow-hidden bg-background touch-none ${
          isPanning
            ? "cursor-grabbing"
            : activeWire
              ? "cursor-crosshair"
              : "cursor-grab"
        }`}
      >
        <div
          style={{
            transform: `translate(${position.x}px, ${position.y}px) scale(${scale})`,
            transformOrigin: "0 0",
          }}
          className="absolute top-0 left-0 pointer-events-none"
        >
          {/* SVG Connector Layer - Locked at z-0 so lines pass BEHIND all cards */}
          <svg
            ref={edgeSvgRef}
            className="absolute top-0 left-0 overflow-visible w-1 h-1 pointer-events-none z-0"
          >
            {/* 1. Established Connections */}
            {edges.map((edge) => (
              <g
                key={edge.id}
                data-edge-id={edge.id}
                className="group/wire pointer-events-auto"
              >
                {/* Invisible wider hit-area */}
                <path
                  data-edge-role="hit"
                  d=""
                  fill="none"
                  stroke="transparent"
                  strokeWidth="16"
                  className="cursor-pointer"
                />

                {/* Visible Cable */}
                <path
                  data-edge-role="visible"
                  d=""
                  fill="none"
                  style={{ stroke: edge.color }}
                  strokeWidth="2.5"
                  className="opacity-90 group-hover/wire:opacity-100 group-hover/wire:brightness-125"
                />
              </g>
            ))}

            {/* 2. Live Dragged Connection Line */}
            {activeWire && (
              <path
                d={edgeCurvePath(
                  { x: activeWire.startX, y: activeWire.startY },
                  { x: activeWire.currentX, y: activeWire.currentY },
                  activeWire.portType === "data-source" ||
                    VERTICAL_PORTS.has(activeWire.portType),
                )}
                fill="none"
                style={{ stroke: activeWire.color }}
                strokeWidth="2.5"
                strokeDasharray="4 4"
              />
            )}
          </svg>

          {/* Placed Nodes Layer */}
          <div className="relative z-20 pointer-events-auto">
            {nodes.map((node) => {
              if (node.type === START_NODE_TYPE) {
                return (
                  <StartNode
                    key={node.id}
                    node={node}
                    scale={scale}
                    onUpdateSize={handleUpdateNodeSize}
                    onUpdatePosition={handleUpdateNodePosition}
                    onStartConnection={handleStartConnection}
                    toCanvasCoords={screenToCanvasCoords}
                    onDragStart={handleNodeDragStart}
                    onDragMove={handleNodeDragMove}
                    onDragEnd={handleNodeDragEnd}
                  />
                );
              }
              if (node.type.startsWith("trigger-")) {
                return (
                <TriggerNode
                  key={node.id}
                  node={node}
                  scale={scale}
                  onUpdatePosition={handleUpdateNodePosition}
                  onStartConnection={handleStartConnection}
                  onConnectTarget={handleConnectTarget}
                  onUpdateSize={handleUpdateNodeSize}
                  onUpdateConfig={handleUpdateNodeConfig}
                  onOpenSettings={handleOpenSettings}
                  onDragStart={handleNodeDragStart}
                  onDragMove={handleNodeDragMove}
                  onDragEnd={handleNodeDragEnd}
                />
                );
              }
              if (node.type.startsWith("agent-")) {
                return (                  <AINode
                    key={node.id}
                    node={node}
                    scale={scale}
                    onUpdateSize={handleUpdateNodeSize}
                    onUpdatePosition={handleUpdateNodePosition}
                    onStartConnection={handleStartConnection}
                    onConnectTarget={handleConnectTarget}
                    onTargetPortMouseDown={handleTargetPortMouseDown}
                    onBiDiPortMouseDown={handleBiDiPortMouseDown}
                    toCanvasCoords={screenToCanvasCoords}
                    onOpenSettings={handleOpenSettings}
                    onDragStart={handleNodeDragStart}
                    onDragMove={handleNodeDragMove}
                    onDragEnd={handleNodeDragEnd}
                  />
                );
              }
              if (node.type.startsWith("logic-")) {
                return (
                <LogicNode
                  key={node.id}
                  node={node}
                  scale={scale}
                  onUpdateSize={handleUpdateNodeSize}
                  onUpdatePosition={handleUpdateNodePosition}
                  onUpdateConfig={handleUpdateNodeConfig}
                  onStartConnection={handleStartConnection}
                  onConnectTarget={handleConnectTarget}
                  onTargetPortMouseDown={handleTargetPortMouseDown}
                  toCanvasCoords={screenToCanvasCoords}
                  onOpenSettings={handleOpenSettings}
                  onDragStart={handleNodeDragStart}
                  onDragMove={handleNodeDragMove}
                  onDragEnd={handleNodeDragEnd}
                />
                );
              }
              if (node.type.startsWith("connector-")) {
                return (
                  <ConnectorNode
                    key={node.id}
                    node={node}
                    scale={scale}
                    onUpdateSize={handleUpdateNodeSize}
                    onUpdatePosition={handleUpdateNodePosition}
                    onUpdateConfig={handleUpdateNodeConfig}
                    onStartConnection={handleStartConnection}
                    onConnectTarget={handleConnectTarget}
                    onTargetPortMouseDown={handleTargetPortMouseDown}
                    onBiDiPortMouseDown={handleBiDiPortMouseDown}
                    toCanvasCoords={screenToCanvasCoords}
                    onOpenSettings={handleOpenSettings}
                    onDragStart={handleNodeDragStart}
                    onDragMove={handleNodeDragMove}
                    onDragEnd={handleNodeDragEnd}
                  />
                );
              }
              if (node.type === "document-generator") {
                return (
                  <DocumentNode
                    key={node.id}
                    node={node}
                    scale={scale}
                    onUpdateSize={handleUpdateNodeSize}
                    onUpdatePosition={handleUpdateNodePosition}
                    onUpdateConfig={handleUpdateNodeConfig}
                    onStartConnection={handleStartConnection}
                    onConnectTarget={handleConnectTarget}
                    onBiDiPortMouseDown={handleBiDiPortMouseDown}
                    toCanvasCoords={screenToCanvasCoords}
                    onOpenSettings={handleOpenSettings}
                    onDragStart={handleNodeDragStart}
                    onDragMove={handleNodeDragMove}
                    onDragEnd={handleNodeDragEnd}
                  />
                );
              }
              if (MANUAL_UI_TYPES.has(node.type)) {
                return (
                  <ManualStepNode
                    key={node.id}
                    node={node}
                    scale={scale}
                    onUpdateSize={handleUpdateNodeSize}
                    onUpdatePosition={handleUpdateNodePosition}
                    onUpdateConfig={handleUpdateNodeConfig}
                    onStartConnection={handleStartConnection}
                    onConnectTarget={handleConnectTarget}
                    onTargetPortMouseDown={handleTargetPortMouseDown}
                    onBiDiPortMouseDown={handleBiDiPortMouseDown}
                    toCanvasCoords={screenToCanvasCoords}
                    onOpenSettings={handleOpenSettings}
                    onDragStart={handleNodeDragStart}
                    onDragMove={handleNodeDragMove}
                    onDragEnd={handleNodeDragEnd}
                  />
                );
              }
              return null;
            })}
          </div>

          {/* Wire-endpoint detachment now lives on the target ports themselves
              (LIFO grab) — see handleTargetPortMouseDown. */}
        </div>

        {/* Empty State — nothing on the canvas yet; Start is the first node.
            Outside the pan/zoom layer, so it stays centred in the visible
            canvas whatever the pan, zoom or screen size. */}
        {nodes.length === 0 && (
          <div className="absolute inset-0 z-10 flex items-center justify-center p-4 pointer-events-none">
            <div className="pointer-events-auto border border-dashed border-subtle rounded-2xl p-6 sm:p-8 bg-surface/80 backdrop-blur-sm text-center w-[min(20rem,100%)] shadow-2xl">
              <div className="h-10 w-10 rounded-xl bg-accent-primary/10 border border-accent-primary/20 text-accent-primary flex items-center justify-center mx-auto mb-3">
                <FiZap className="w-5 h-5" />
              </div>
              <h3 className="text-sm font-semibold text-primary">
                Empty Pipeline Canvas
              </h3>
              <p className="text-xs text-muted mt-1 mb-4 leading-relaxed">
                Add the Start node first. Every run begins there.
              </p>
              <button
                type="button"
                onClick={() => setIsCatalogOpen(true)}
                className="inline-flex items-center gap-2 px-3.5 py-1.5 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast font-semibold text-xs transition-colors shadow-md shadow-accent-primary/40"
              >
                <FiPlus className="w-4 h-4 stroke-[2.5]" />
                <span>Add First Node</span>
              </button>
            </div>
          </div>
        )}

        {/* Floating Drop-To-Delete Trash Zone */}
        <div
          ref={trashRef}
          onClick={(e) => e.stopPropagation()}
          className={`absolute bottom-6 left-1/2 -translate-x-1/2 z-50 transition-all duration-300 pointer-events-none ${
            draggingNodeId
              ? "opacity-100 translate-y-0 scale-100"
              : "opacity-0 translate-y-8 scale-95"
          }`}
        >
          <div
            className={`flex items-center gap-2.5 px-5 py-2.5 rounded-full border shadow-2xl transition-all duration-200 ${
              isOverTrash
                ? "bg-danger/10 border-danger text-danger scale-105 ring-2 ring-danger/40"
                : "bg-surface border-strong text-secondary"
            }`}
          >
            <FiTrash2
              className={`w-4 h-4 shrink-0 transition-transform duration-200 ${
                isOverTrash
                  ? "scale-110 text-danger animate-bounce"
                  : "text-muted"
              }`}
            />
            <span className="text-xs font-semibold whitespace-nowrap">
              {isOverTrash ? "Release to Delete" : "Drag here to remove"}
            </span>
          </div>
        </div>

        {/* Viewport Zoom Controls */}
        <div
          onClick={(e) => e.stopPropagation()}
          className="absolute bottom-3 right-2 sm:bottom-5 sm:right-5 flex max-w-[calc(100vw-1rem)] items-center gap-0.5 sm:gap-1 bg-surface/90 backdrop-blur border border-subtle rounded-lg p-1 shadow-lg z-20"
        >
          <button
            type="button"
            onClick={() => setScale((s) => Math.min(s + 0.1, 2.0))}
            aria-label="Zoom in"
            className="inline-flex min-h-10 min-w-10 items-center justify-center rounded text-muted hover:text-primary hover:bg-surface-hover transition-colors"
          >
            <FiZoomIn className="w-4 h-4" />
          </button>
          <button
            type="button"
            onClick={() => setScale((s) => Math.max(s - 0.1, 0.4))}
            aria-label="Zoom out"
            className="inline-flex min-h-10 min-w-10 items-center justify-center rounded text-muted hover:text-primary hover:bg-surface-hover transition-colors"
          >
            <FiZoomOut className="w-4 h-4" />
          </button>
          <span className="text-[11px] font-mono text-muted px-1.5 min-w-[42px] text-center select-none">
            {Math.round(scale * 100)}%
          </span>
          <div className="h-3 w-px bg-surface-hover" />
          <button
            type="button"
            onClick={centerCanvas}
            className="min-h-10 px-2 sm:px-2.5 py-1.5 text-[11px] text-muted hover:text-primary hover:bg-surface-hover rounded transition-colors"
          >
            Reset
          </button>
          <div className="h-3 w-px bg-surface-hover" />
          <button
            type="button"
            onClick={handleToggleFullscreen}
            className="inline-flex min-h-10 min-w-10 items-center justify-center text-muted hover:text-primary hover:bg-surface-hover rounded transition-colors"
            title={isFullscreen ? "Exit Fullscreen" : "Fullscreen Canvas"}
          >
            {isFullscreen ? (
              <FiMinimize2 className="w-3.5 h-3.5 text-accent-primary" />
            ) : (
              <FiMaximize2 className="w-3.5 h-3.5" />
            )}
          </button>
        </div>
      </div>

      {/* // UI-REGION: Contextual sidebar — workflow details by default, the
          selected node's config when one is chosen. Docked on wide screens,
          a slide-over on small screens. */}
      <aside
        data-testid="workflow-sidebar"
        className={`${
          isPanelOpen ? "flex" : "hidden"
        } absolute inset-y-0 right-0 z-40 w-[min(20rem,100vw)] flex-col border-l border-subtle bg-surface shadow-2xl md:static md:z-auto md:flex md:w-72 md:shadow-none lg:w-80`}
      >
        {selectedNode ? (
          <NodeSettingsModal
            node={selectedNode}
            onClose={() => {
              setSelectedNodeId(null);
              setIsPanelOpen(false);
            }}
            onUpdateConfig={handleUpdateNodeConfig}
            capabilities={capabilities}
            nodes={nodes}
            edges={edges}
            variant="panel"
          />
        ) : (
          <WorkflowDetailsPanel
            name={workflowName}
            template={template}
            stepCount={realNodes(nodes).length}
            dirty={dirty}
            purpose={purpose}
            readOnly={isArchived || isApproved || Boolean(editingRun)}
            onPurposeChange={(value) => {
              setPurpose(value);
              markDirty();
            }}
            onHidePanel={() => setIsPanelOpen(false)}
          />
        )}
      </aside>
      </div>

      {/* // UI-REGION: Sidebar — Node Library (draggable node palette modal) */}
      <NodeCatalogModal
        isOpen={isCatalogOpen}
        onClose={() => setIsCatalogOpen(false)}
        onSelectNode={handleSelectNode}
        hasStart={nodes.some(isStartNode)}
      />

    </div>
  );
};

export default WorkflowEditor;
