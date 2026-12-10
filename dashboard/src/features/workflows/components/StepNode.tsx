import React from "react";
import {
  NODE_META,
  summariseConfig,
  type NodeCategory,
  type StepType,
} from "../../../lib/nodeCatalog";

/**
 * Canvas node skin.
 *
 * Every node type is drawn with the shape its category implies — trigger pills,
 * hexagon AI agents, gradient-striped branch/approval cards, tool cards — while
 * the settings for each node stay in the right-hand panel. Ports are drawn on
 * the node edges the connectors attach to.
 */

export interface NodeSize {
  w: number;
  h: number;
}

/** Fixed per-category geometry so the connectors can be drawn precisely. */
export const NODE_SIZES: Record<NodeCategory, NodeSize> = {
  triggers: { w: 244, h: 64 },
  manual: { w: 240, h: 104 },
  ai: { w: 210, h: 178 },
  logic: { w: 218, h: 120 },
  tools: { w: 238, h: 96 },
  database: { w: 238, h: 80 },
  integrations: { w: 224, h: 76 },
};

export const nodeSize = (category: NodeCategory): NodeSize => NODE_SIZES[category];

interface Theme {
  border: string;
  icon: string;
  iconBg: string;
  accentBg: string;
  stripe: string;
  dot: string;
  glow: string;
}

const THEMES: Record<NodeCategory, Theme> = {
  triggers: {
    border: "border-warning/35",
    icon: "text-warning",
    iconBg: "bg-warning/10",
    accentBg: "bg-warning/15",
    stripe: "from-warning to-warning/30",
    dot: "bg-warning",
    glow: "0 0 22px -12px var(--warning)",
  },
  manual: {
    border: "border-warning/35",
    icon: "text-warning",
    iconBg: "bg-warning/10",
    accentBg: "bg-warning/15",
    stripe: "from-warning to-warning/30",
    dot: "bg-warning",
    glow: "0 0 24px -14px var(--warning)",
  },
  ai: {
    border: "border-accent-primary/50",
    icon: "text-accent-primary",
    iconBg: "bg-accent-primary/10",
    accentBg: "bg-accent-primary/15",
    stripe: "from-accent-primary to-accent-primary/30",
    dot: "bg-accent-primary",
    glow: "0 0 30px -12px var(--accent-primary)",
  },
  logic: {
    border: "border-demo/40",
    icon: "text-demo",
    iconBg: "bg-demo/10",
    accentBg: "bg-demo/15",
    stripe: "from-demo to-demo/30",
    dot: "bg-demo",
    glow: "0 0 24px -14px var(--demo)",
  },
  tools: {
    border: "border-success/40",
    icon: "text-success",
    iconBg: "bg-success/10",
    accentBg: "bg-success/15",
    stripe: "from-success to-success/30",
    dot: "bg-success",
    glow: "0 0 24px -14px var(--success)",
  },
  database: {
    border: "border-info/40",
    icon: "text-info",
    iconBg: "bg-info/10",
    accentBg: "bg-info/15",
    stripe: "from-info to-info/30",
    dot: "bg-info",
    glow: "0 0 24px -14px var(--info)",
  },
  integrations: {
    border: "border-danger/40",
    icon: "text-danger",
    iconBg: "bg-danger/10",
    accentBg: "bg-danger/15",
    stripe: "from-danger to-danger/30",
    dot: "bg-danger",
    glow: "0 0 24px -14px var(--danger)",
  },
};

const TELEGRAM_THEME: Theme = {
  border: "border-info/40",
  icon: "text-info",
  iconBg: "bg-info/10",
  accentBg: "bg-info/15",
  stripe: "from-info to-info/30",
  dot: "bg-info",
  glow: "0 0 24px -14px var(--info)",
};

function themeFor(type: StepType, category: NodeCategory): Theme {
  if (type === "telegram") return TELEGRAM_THEME;
  return THEMES[category];
}

/** Small dot on a node edge, the anchor the connector visually meets. */
const Port: React.FC<{ side: "left" | "right" | "bottom"; className: string }> = ({
  side,
  className,
}) => {
  const position =
    side === "left"
      ? "left-[-5px] top-1/2 -translate-y-1/2"
      : side === "right"
        ? "right-[-5px] top-1/2 -translate-y-1/2"
        : "bottom-[-5px] left-1/2 -translate-x-1/2";
  return (
    <span
      aria-hidden="true"
      className={`absolute h-2.5 w-2.5 rounded-full border-2 border-background ${position} ${className}`}
    />
  );
};

interface StepNodeProps {
  type: StepType;
  category: NodeCategory;
  name: string;
  description: string;
  config?: Record<string, unknown>;
  badge?: string;
}

const hexClip = "polygon(24% 0%, 76% 0%, 100% 50%, 76% 100%, 24% 100%, 0% 50%)";

export const StepNode: React.FC<StepNodeProps> = ({
  type,
  category,
  name,
  description,
  config,
}) => {
  const meta = NODE_META[type];
  const Icon = meta.icon;
  const theme = themeFor(type, category);
  const chips = summariseConfig(type, config ?? {});

  const title = name || meta.label;

  if (category === "ai") {
    return (
      <div className="relative h-full w-full" style={{ filter: "none" }}>
        <div
          className="absolute inset-0 bg-accent-primary/45"
          style={{ clipPath: hexClip, boxShadow: theme.glow }}
        />
        <div
          className="absolute inset-[1.5px] bg-surface"
          style={{ clipPath: hexClip }}
        />
        <div
          className="absolute inset-[1.5px] border"
          style={{ clipPath: hexClip, borderColor: "transparent" }}
        />
        <div className="absolute inset-0 flex flex-col items-center justify-center gap-1.5 px-7 text-center">
          <span
            className={`grid h-9 w-9 place-items-center rounded-full border ${theme.iconBg} ${theme.border} ${theme.icon}`}
          >
            <Icon className="h-4 w-4" />
          </span>
          <p className="text-[12.5px] font-semibold leading-tight text-primary">{title}</p>
          <p className="line-clamp-3 text-[10px] leading-snug text-muted">{description}</p>
        </div>
        <Port side="left" className={theme.dot} />
        <Port side="right" className={theme.dot} />
        <Port side="bottom" className="bg-success" />
      </div>
    );
  }

  if (category === "triggers") {
    return (
      <div className="relative h-full w-full">
        <div
          className={`flex h-full items-center gap-3 rounded-full border bg-surface/95 pl-3 pr-8 ${theme.border}`}
          style={{ boxShadow: theme.glow }}
        >
          <span
            className={`grid h-9 w-9 shrink-0 place-items-center rounded-full border ${theme.iconBg} ${theme.border} ${theme.icon}`}
          >
            <Icon className="h-4 w-4" />
          </span>
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <p className="truncate text-[12px] font-semibold text-primary">{title}</p>
              {meta.badge && (
                <span
                  className={`shrink-0 rounded border px-1 py-px text-[8.5px] font-bold tracking-wide ${theme.iconBg} ${theme.border} ${theme.icon}`}
                >
                  {meta.badge}
                </span>
              )}
            </div>
            <p className="truncate text-[10px] text-muted">{description}</p>
          </div>
        </div>
        <Port side="right" className={theme.dot} />
      </div>
    );
  }

  if (category === "integrations") {
    return (
      <div className="relative h-full w-full">
        <div
          className={`flex h-full items-center gap-3 rounded-xl border bg-surface/95 px-3 ${theme.border}`}
          style={{ boxShadow: theme.glow }}
        >
          <span
            className={`grid h-8 w-8 shrink-0 place-items-center rounded-full border ${theme.iconBg} ${theme.border} ${theme.icon}`}
          >
            <Icon className="h-3.5 w-3.5" />
          </span>
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <p className="truncate text-[12px] font-semibold text-primary">{title}</p>
              <span
                className={`ml-auto shrink-0 rounded border px-1 py-px text-[8.5px] font-bold tracking-wide ${theme.iconBg} ${theme.border} ${theme.icon}`}
              >
                END
              </span>
            </div>
            <p className="truncate text-[10px] text-muted">{description}</p>
          </div>
        </div>
        <Port side="left" className={theme.dot} />
      </div>
    );
  }

  if (category === "logic") {
    return (
      <div className="relative h-full w-full">
        <div
          className={`relative h-full overflow-hidden rounded-xl border bg-surface/95 ${theme.border}`}
          style={{ boxShadow: theme.glow }}
        >
          <span
            aria-hidden="true"
            className={`absolute inset-y-0 left-0 w-1.5 bg-gradient-to-b ${theme.stripe}`}
          />
          <div className="flex h-full flex-col pl-4 pr-3 py-2.5">
            <div className="flex items-center gap-2">
              <span
                className={`grid h-6 w-6 place-items-center rounded-md border ${theme.iconBg} ${theme.border} ${theme.icon}`}
              >
                <Icon className="h-3.5 w-3.5" />
              </span>
              <p className="truncate text-[12px] font-semibold text-primary">{title}</p>
            </div>
            <p className="mt-1 line-clamp-2 text-[10px] leading-snug text-muted">
              {description}
            </p>
            <div className="mt-auto flex justify-end gap-3 text-[9.5px]">
              <span className="inline-flex items-center gap-1 text-muted">
                True
                <span className="h-2 w-2 rounded-full bg-demo" />
              </span>
              <span className="inline-flex items-center gap-1 text-muted">
                False
                <span className="h-2 w-2 rounded-full bg-danger" />
              </span>
            </div>
          </div>
        </div>
        <Port side="left" className={theme.dot} />
        <Port side="right" className={theme.dot} />
      </div>
    );
  }

  if (type === "document") {
    const documentTitle =
      typeof config?.title === "string" && config.title.trim()
        ? config.title
        : "AI Generated Report";
    const format = String(config?.templateFormat ?? "HTML").toUpperCase();
    return (
      <div className="relative h-full w-full">
        <div
          className={`h-full overflow-hidden rounded-xl border bg-surface/95 ${theme.border}`}
          style={{ boxShadow: theme.glow }}
        >
          <div className="flex items-center gap-2 px-3 pt-2.5">
            <span
              className={`grid h-6 w-6 place-items-center rounded-md border ${theme.iconBg} ${theme.border} ${theme.icon}`}
            >
              <Icon className="h-3.5 w-3.5" />
            </span>
            <p className="truncate text-[12px] font-semibold text-primary">{title}</p>
            <span className="ml-auto shrink-0 rounded border border-accent-primary/40 bg-accent-primary/10 px-1 py-px text-[8.5px] font-bold text-accent-primary">
              DOC
            </span>
          </div>
          <p className="mt-1 line-clamp-1 px-3 text-[10px] text-muted">{description}</p>
          <div className="mx-3 mb-2.5 mt-1.5 flex items-center gap-2 rounded-md border border-subtle bg-background/60 px-2 py-1.5">
            <FiFileGlyph className="h-3 w-3 shrink-0 text-accent-primary" />
            <span className="truncate text-[10px] font-medium text-secondary">
              {documentTitle}
            </span>
            <span className="ml-auto shrink-0 rounded border border-subtle px-1 text-[8.5px] font-bold text-muted">
              {format === "PDF" ? "PDF" : format}
            </span>
            <span className="shrink-0 text-[9px] text-faint">ready</span>
          </div>
        </div>
        <Port side="left" className={theme.dot} />
        <Port side="right" className={theme.dot} />
      </div>
    );
  }

  if (category === "manual" && type === "approval") {
    return (
      <div className="relative h-full w-full">
        <div
          className={`relative h-full overflow-hidden rounded-xl border bg-surface/95 ${theme.border}`}
          style={{ boxShadow: theme.glow }}
        >
          <span
            aria-hidden="true"
            className={`absolute inset-y-0 left-0 w-1.5 bg-gradient-to-b ${theme.stripe}`}
          />
          <div className="flex h-full flex-col pl-4 pr-3 py-2.5">
            <div className="flex items-center gap-2">
              <span
                className={`grid h-6 w-6 place-items-center rounded-md border ${theme.iconBg} ${theme.border} ${theme.icon}`}
              >
                <Icon className="h-3.5 w-3.5" />
              </span>
              <p className="truncate text-[12px] font-semibold text-primary">{title}</p>
            </div>
            <p className="mt-1 line-clamp-2 text-[10px] leading-snug text-muted">
              {description}
            </p>
            <div className="mt-auto flex justify-end gap-3 text-[9.5px]">
              <span className="inline-flex items-center gap-1 text-success">
                Approved
                <span className="h-2 w-2 rounded-full bg-success" />
              </span>
              <span className="inline-flex items-center gap-1 text-danger">
                Rejected
                <span className="h-2 w-2 rounded-full bg-danger" />
              </span>
            </div>
          </div>
        </div>
        <Port side="left" className={theme.dot} />
        <Port side="right" className={theme.dot} />
      </div>
    );
  }

  // People steps, tools and data sources: a compact card with an icon tile.
  return (
    <div className="relative h-full w-full">
      <div
        className={`flex h-full items-center gap-3 rounded-xl border bg-surface/95 px-3 ${theme.border}`}
        style={{ boxShadow: theme.glow }}
      >
        <span
          className={`grid h-8 w-8 shrink-0 place-items-center rounded-full border ${theme.iconBg} ${theme.border} ${theme.icon}`}
        >
          <Icon className="h-3.5 w-3.5" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <p className="truncate text-[12px] font-semibold text-primary">{title}</p>
            {meta.badge && (
              <span
                className={`ml-auto shrink-0 rounded border px-1 py-px text-[8.5px] font-bold tracking-wide ${theme.iconBg} ${theme.border} ${theme.icon}`}
              >
                {meta.badge}
              </span>
            )}
          </div>
          <p className="line-clamp-1 text-[10px] text-muted">{description}</p>
          {chips.length > 0 && (
            <p className="mt-0.5 truncate text-[9px] text-faint">{chips.slice(0, 2).join(" · ")}</p>
          )}
        </div>
      </div>
      <Port side="left" className={theme.dot} />
      <Port side="right" className={theme.dot} />
    </div>
  );
};

/** Inline glyph so the document card has no extra icon dependency. */
const FiFileGlyph: React.FC<{ className?: string }> = ({ className }) => (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" className={className}>
    <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
    <path d="M14 2v6h6" />
  </svg>
);

export default StepNode;
