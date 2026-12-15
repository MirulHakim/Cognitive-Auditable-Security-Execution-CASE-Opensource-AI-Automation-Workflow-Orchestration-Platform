import React, { useEffect, useRef, useState } from "react";
import { FiPlay } from "react-icons/fi";
import type { CanvasNodeData } from "./TriggerNode";

export const START_NODE_ID = "__start__";
export const START_NODE_TYPE = "start";

interface StartNodeProps {
  node: CanvasNodeData;
  scale: number;
  onUpdateSize?: (id: string, width: number, height: number) => void;
  onUpdatePosition: (id: string, newPos: { x: number; y: number }) => void;
  onStartConnection: (
    nodeId: string,
    portType: string,
    startPos: { x: number; y: number },
    color: string,
  ) => void;
  toCanvasCoords?: (
    clientX: number,
    clientY: number,
  ) => { x: number; y: number };
  onDragStart?: (nodeId: string) => void;
  onDragMove?: (clientX: number, clientY: number) => void;
  onDragEnd?: (nodeId: string, clientX: number, clientY: number) => void;
}

/**
 * The structural entry point of every canvas (Start Node design revision 4
 * §5). It is drawn only; it is never a stored `WorkflowStep` and it is never
 * started by clicking it. The header Start action stays the only way to create
 * an execution.
 *
 * It has one output port and no input port, so nothing can be placed before it
 * and it cannot be configured as an executable step. It can be moved, but the
 * editor refuses to delete it.
 */
export const StartNode: React.FC<StartNodeProps> = ({
  node,
  scale,
  onUpdateSize,
  onUpdatePosition,
  onStartConnection,
  toCanvasCoords,
  onDragStart,
  onDragMove,
  onDragEnd,
}) => {
  const nodeRef = useRef<HTMLDivElement>(null);
  const [isDraggingNode, setIsDraggingNode] = useState(false);
  const [dragOffset, setDragOffset] = useState({ x: 0, y: 0 });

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
      : { x: node.position.x + 240, y: node.position.y + 44 };
    onStartConnection(node.id, "output", world, "var(--success)");
  };

  return (
    <div
      ref={nodeRef}
      data-testid="start-node"
      onMouseDown={handleMouseDown}
      style={{
        transform: `translate(${node.position.x}px, ${node.position.y}px)`,
        position: "absolute",
      }}
      className={`w-[220px] select-none relative rounded-xl border-2 bg-surface shadow-xl transition-colors duration-200 ${
        isDraggingNode
          ? "cursor-grabbing border-success ring-2 ring-success/40"
          : "cursor-grab border-success/50 hover:border-success/80 hover:shadow-lg"
      }`}
      title="Start — this entry point is fixed and cannot be deleted"
    >
      <div className="flex items-center gap-2.5 pl-4 pr-3 py-3">
        <div className="h-9 w-9 rounded-full border flex items-center justify-center shrink-0 text-success bg-success/10 border-success/20">
          <FiPlay className="w-4 h-4" />
        </div>
        <div className="flex-1 min-w-0">
          <div className="text-xs font-semibold text-primary tracking-wide">
            Start
          </div>
          <div className="text-[10px] text-muted truncate">
            Every run begins here
          </div>
        </div>
        <span className="text-[9px] font-mono text-success bg-success/10 border border-success/20 px-1.5 py-0.5 rounded shrink-0">
          ENTRY
        </span>
      </div>

      <div className="mx-4 mb-3 flex items-center gap-1.5 px-2 py-1.5 rounded-md border border-subtle bg-surface-sunken/60">
        <FiPlay className="w-3 h-3 text-success shrink-0" />
        <span className="text-[10px] text-secondary truncate">
          Connect to the first step
        </span>
      </div>

      <div
        data-port-id={`${node.id}-output`}
        onMouseDown={handleOutputPortDown}
        title="Start output port — drag to the first step"
        className="connection-handle absolute -right-2 top-1/2 -translate-y-1/2 w-4 h-4 rounded-full bg-success border-2 border-background hover:scale-125 transition-transform cursor-crosshair z-30 shadow-md shadow-success/50"
      />
    </div>
  );
};

export default StartNode;
