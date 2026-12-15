import React, { useState, useRef, useEffect, useMemo } from "react";
import { FiCheckSquare, FiZap } from "react-icons/fi";
import { NODE_REGISTRY } from "../../../constants/NodeRegistry";
import type { CanvasNodeData } from "./TriggerNode";

interface ManualStepNodeProps {
  node: CanvasNodeData;
  scale: number;
  onUpdateSize?: (id: string, width: number, height: number) => void;
  onUpdatePosition: (id: string, newPos: { x: number; y: number }) => void;
  onUpdateConfig?: (id: string, patch: Record<string, unknown>) => void;
  onStartConnection: (
    nodeId: string,
    portType: string,
    startPos: { x: number; y: number },
    color: string,
  ) => void;
  onConnectTarget?: (targetNodeId: string, targetPort: string) => void;
  onTargetPortMouseDown?: (
    e: React.MouseEvent,
    targetNodeId: string,
    targetPort: string,
  ) => void;
  toCanvasCoords?: (
    clientX: number,
    clientY: number,
  ) => { x: number; y: number };
  onOpenSettings?: (nodeId: string) => void;
  /** File intake's top port: starts a wire, or detaches the newest one. */
  onBiDiPortMouseDown?: (
    e: React.MouseEvent,
    nodeId: string,
    portId: string,
    color: string,
  ) => void;
  onDragStart?: (nodeId: string) => void;
  onDragMove?: (clientX: number, clientY: number) => void;
  onDragEnd?: (nodeId: string, clientX: number, clientY: number) => void;
}

interface ManualConfig {
  name?: string;
  description?: string;
  channel?: string;
  instruction?: string;
  acceptedFileTypes?: string[];
}

const META: Record<string, { badge: string; hint: string; color: string }> = {
  review: {
    badge: "REVIEW",
    hint: "Paused until someone reviews the case",
    color: "text-warning bg-warning/10 border-warning/20",
  },
  validation: {
    badge: "CHECK",
    hint: "Automatic check before the run continues",
    color: "text-demo bg-demo/10 border-demo/20",
  },
  intake: {
    badge: "UPLOAD",
    hint: "Waits for a file, then the AI reads it",
    color: "text-info bg-info/10 border-info/20",
  },
  notification: {
    badge: "SEND",
    hint: "Simulated email or Telegram message",
    color: "text-success bg-success/10 border-success/20",
  },
  db_query: {
    badge: "SQL",
    hint: "Read-only query against the case database",
    color: "text-demo bg-demo/10 border-demo/20",
  },
};

/**
 * A manual step is one card with one incoming and one outgoing wire. Review,
 * validation, intake, notification and db_query share this shape; their
 * FastAPI catalogue entry supplies the title, description and defaults.
 */
export const ManualStepNode: React.FC<ManualStepNodeProps> = ({
  node,
  scale,
  onUpdateSize,
  onUpdatePosition,
  onStartConnection,
  onConnectTarget,
  onTargetPortMouseDown,
  toCanvasCoords,
  onOpenSettings,
  onBiDiPortMouseDown,
  onDragStart,
  onDragMove,
  onDragEnd,
}) => {
  const nodeRef = useRef<HTMLDivElement>(null);
  const [isDraggingNode, setIsDraggingNode] = useState(false);
  const [dragOffset, setDragOffset] = useState({ x: 0, y: 0 });

  const definition = useMemo(() => {
    return (
      NODE_REGISTRY.find((item) => item.type === node.type) || {
        title: "Step",
        description: "",
        icon: FiCheckSquare,
        color: "text-warning bg-warning/10 border-warning/20",
        badge: "STEP",
      }
    );
  }, [node.type]);

  const meta = META[node.type] ?? {
    badge: definition.badge || "STEP",
    hint: "Manual step",
    color: definition.color,
  };
  const config = (node.config ?? {}) as ManualConfig;
  const title = config.name || definition.title;
  const description = config.description || definition.description;
  const IconComponent = definition.icon ?? FiCheckSquare;
  const isDataTool = node.type === "intake";

  const handleMouseDown = (e: React.MouseEvent) => {
    if (
      (e.target as HTMLElement).closest(
        "button, input, select, .connection-handle",
      )
    ) {
      return;
    }
    e.stopPropagation();

    setIsDraggingNode(true);
    setDragOffset({
      x: e.clientX / scale - node.position.x,
      y: e.clientY / scale - node.position.y,
    });
    onDragStart?.(node.id);
  };

  const handleDoubleClick = (e: React.MouseEvent) => {
    e.stopPropagation();
    onOpenSettings?.(node.id);
  };

  useEffect(() => {
    if (!isDraggingNode) return;

    const handleMouseMove = (e: MouseEvent) => {
      onUpdatePosition(node.id, {
        x: e.clientX / scale - dragOffset.x,
        y: e.clientY / scale - dragOffset.y,
      });
      onDragMove?.(e.clientX, e.clientY);
    };

    const handleMouseUp = (e: MouseEvent) => {
      setIsDraggingNode(false);
      onDragEnd?.(node.id, e.clientX, e.clientY);
    };

    window.addEventListener("mousemove", handleMouseMove);
    window.addEventListener("mouseup", handleMouseUp);
    return () => {
      window.removeEventListener("mousemove", handleMouseMove);
      window.removeEventListener("mouseup", handleMouseUp);
    };
  }, [
    isDraggingNode,
    dragOffset,
    scale,
    node.id,
    onUpdatePosition,
    onDragMove,
    onDragEnd,
  ]);

  useEffect(() => {
    const el = nodeRef.current;
    if (!el || !onUpdateSize) return;

    onUpdateSize(node.id, el.offsetWidth, el.offsetHeight);

    const observer = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const { width, height } = entry.contentRect;
        onUpdateSize(node.id, Math.round(width), Math.round(height));
      }
    });

    observer.observe(el);
    return () => observer.disconnect();
  }, [node.id, onUpdateSize]);

  const handleOutputPortDown = (e: React.MouseEvent<HTMLDivElement>) => {
    e.stopPropagation();
    const rect = e.currentTarget.getBoundingClientRect();
    const world = toCanvasCoords
      ? toCanvasCoords(
          rect.left + rect.width / 2,
          rect.top + rect.height / 2,
        )
      : { x: node.position.x + 240, y: node.position.y + 50 };
    onStartConnection(node.id, "output", world, "var(--success)");
  };

  return (
    <div
      ref={nodeRef}
      data-node-id={node.id}
      onMouseDown={handleMouseDown}
      onDoubleClick={handleDoubleClick}
      style={{
        transform: `translate(${node.position.x}px, ${node.position.y}px)`,
        position: "absolute",
      }}
      className={`w-[240px] select-none relative rounded-xl border-2 bg-surface shadow-xl transition-colors duration-200 ${
        isDraggingNode
          ? "cursor-grabbing border-warning ring-2 ring-warning/40 shadow-warning/20"
          : "cursor-grab border-warning/40 hover:border-warning/70 hover:shadow-lg"
      }`}
      title="Double-click to open settings"
    >
      <div className="flex items-center gap-2.5 pl-4 pr-3 py-3">
        <div
          className={`h-9 w-9 rounded-lg border flex items-center justify-center shrink-0 ${meta.color}`}
        >
          <IconComponent className="w-4 h-4" />
        </div>
        <div className="flex-1 min-w-0">
          <div className="text-xs font-semibold text-primary tracking-wide truncate">
            {title}
          </div>
          <div className="text-[10px] text-muted truncate">{description}</div>
        </div>
        <span className="text-[9px] font-mono text-warning bg-warning/10 border border-warning/20 px-1.5 py-0.5 rounded shrink-0">
          {meta.badge}
        </span>
      </div>

      <div className="mx-4 mb-3 flex items-center gap-1.5 px-2 py-1.5 rounded-md border border-subtle bg-surface-sunken/60">
        <FiZap className="w-3 h-3 text-warning shrink-0" />
        <span className="text-[10px] text-secondary truncate">{meta.hint}</span>
      </div>

      {isDataTool ? (
        // File intake hangs under an AI step's left (before) port and feeds
        // it the uploaded document. Its only port is top-centre.
        <div
          data-port-id={`${node.id}-tool`}
          onMouseDown={(e) => {
            e.stopPropagation();
            onBiDiPortMouseDown?.(e, node.id, "tool", "var(--success)");
          }}
          onMouseUp={(e) => {
            e.stopPropagation();
            onConnectTarget?.(node.id, "tool");
          }}
          title="Connect to the left port under an AI step (LLM Reasoner)"
          className="connection-handle absolute -top-2 left-1/2 -translate-x-1/2 w-4 h-4 rounded-full bg-surface-sunken border-2 border-success hover:scale-125 transition-transform cursor-pointer z-30 shadow-md shadow-success/50"
        />
      ) : (
        <>
          <div
            data-port-id={`${node.id}-input`}
            onMouseDown={(e) => {
              e.stopPropagation();
              onTargetPortMouseDown?.(e, node.id, "input");
            }}
            onMouseUp={(e) => {
              e.stopPropagation();
              onConnectTarget?.(node.id, "input");
            }}
            title="Input port — drag out to detach the newest wire (LIFO)"
            className="connection-handle absolute -left-2 top-1/2 -translate-y-1/2 w-4 h-4 rounded-full bg-surface-sunken border-2 border-warning hover:scale-125 transition-transform cursor-pointer z-30 shadow-md shadow-warning/50"
          />

          <div
            data-port-id={`${node.id}-output`}
            onMouseDown={handleOutputPortDown}
            title="Output port — drag to the next step"
            className="connection-handle absolute -right-2 top-1/2 -translate-y-1/2 w-4 h-4 rounded-full bg-success border-2 border-background hover:scale-125 transition-transform cursor-crosshair z-30 shadow-md shadow-success/50"
          />
        </>
      )}
    </div>
  );
};

export default ManualStepNode;
