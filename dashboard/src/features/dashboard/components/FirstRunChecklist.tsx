import React, { useEffect, useMemo, useState } from "react";
import { FiArrowRight, FiCheckCircle, FiCircle } from "react-icons/fi";
import { getVaultStatus, listWhitelist } from "../../../api/client";
import type { Template, WorkflowInstance } from "../../../api/types";
import { CORE_LOOP } from "../../../components/tour/tourSteps";
import { useAutoRefresh } from "../../../hooks/useAutoRefresh";

export type FirstRunTarget = "integrations" | "whitelist" | "workflows" | "runs";

interface FirstRunChecklistProps {
  memberId: string;
  templates: Template[];
  instances: WorkflowInstance[];
  onNavigate: (target: FirstRunTarget) => void;
}

/** One key per account, so a second person on the same browser still sees it. */
// Exported for tests.
// eslint-disable-next-line react-refresh/only-export-components
export const checklistStorageKey = (memberId: string) =>
  `case.firstRunChecklist.dismissed.${memberId}`;

function wasDismissed(memberId: string): boolean {
  try {
    return window.localStorage.getItem(checklistStorageKey(memberId)) === "1";
  } catch {
    return false;
  }
}

interface Item {
  id: string;
  title: string;
  body: string;
  done: boolean;
  action: string;
  target: FirstRunTarget;
}

/**
 * The first-run checklist on the dashboard.
 *
 * Every tick comes from real workspace state: the vault connection, the
 * whitelist, an approved template, and at least one run. It reloads on the same
 * slow interval as the rest of the dashboard, so acting in another tab or a
 * second browser updates it on return. The dismiss choice is stored per
 * account, which is the only thing that persists locally.
 */
export const FirstRunChecklist: React.FC<FirstRunChecklistProps> = ({
  memberId,
  templates,
  instances,
  onNavigate,
}) => {
  const [dismissedState, setDismissedState] = useState(() => ({
    memberId,
    dismissed: wasDismissed(memberId),
  }));
  const dismissed =
    dismissedState.memberId === memberId
      ? dismissedState.dismissed
      : wasDismissed(memberId);
  const [channelConnected, setChannelConnected] = useState(false);
  const [whitelistCount, setWhitelistCount] = useState(0);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const [vault, whitelist] = await Promise.all([
          getVaultStatus(),
          listWhitelist(),
        ]);
        if (cancelled) return;
        setChannelConnected(vault.telegram.connected || vault.gmail.connected);
        setWhitelistCount(
          whitelist.workspaceEntries.length + whitelist.personalEntries.length,
        );
      } catch {
        // A setup helper must never show an error over a working dashboard.
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [memberId]);

  useAutoRefresh(async () => {
    try {
      const [vault, whitelist] = await Promise.all([
        getVaultStatus(),
        listWhitelist(),
      ]);
      setChannelConnected(vault.telegram.connected || vault.gmail.connected);
      setWhitelistCount(
        whitelist.workspaceEntries.length + whitelist.personalEntries.length,
      );
    } catch {
      // Keep the last known ticks.
    }
  }, 20_000, !dismissed);

  const items = useMemo<Item[]>(
    () => [
      {
        id: "channel",
        title: "Connect a channel",
        body: "Link Telegram or Gmail so a message can start a run.",
        done: channelConnected,
        action: "Connect",
        target: "integrations",
      },
      {
        id: "whitelist",
        title: "Allow a sender",
        body: "Add the Gmail address, @domain or Telegram id that may trigger your work.",
        done: whitelistCount > 0,
        action: "Add rule",
        target: "whitelist",
      },
      {
        id: "workflow",
        title: "Approve a workflow",
        body: "Create one on the canvas or let the AI draft it, then approve it. Only an approved, active workflow can run.",
        done: templates.some((template) => template.reviewStatus === "APPROVED"),
        action: "Workflows",
        target: "workflows",
      },
      {
        id: "run",
        title: "Start a run",
        body: "Start a run and answer Gate 1, then Gate 2. The audit trail records both decisions.",
        done: instances.length > 0,
        action: "Open runs",
        target: "runs",
      },
    ],
    [channelConnected, whitelistCount, templates, instances],
  );

  if (dismissed) return null;

  const doneCount = items.filter((item) => item.done).length;
  const allDone = doneCount === items.length;

  const hide = () => {
    try {
      window.localStorage.setItem(checklistStorageKey(memberId), "1");
    } catch {
      // Private mode: hide for this visit only.
    }
    setDismissedState({ memberId, dismissed: true });
  };

  return (
    <section
      data-tour="dashboard-checklist"
      aria-labelledby="first-run-title"
      className="rounded-xl border border-accent-primary/25 bg-surface p-4 shadow-sm sm:p-5"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h2 id="first-run-title" className="text-sm font-semibold text-primary">
            {allDone ? "You are set up" : "Get started"}
          </h2>
          <p className="mt-0.5 text-[11px] text-muted">
            {allDone
              ? "Every step is done. Hide this card when you are ready."
              : `${doneCount} of ${items.length} done. This card reads live workspace state.`}
          </p>
        </div>
        <button
          type="button"
          onClick={hide}
          className="inline-flex min-h-9 items-center rounded-lg px-2 text-[11px] font-medium text-faint hover:bg-surface-hover hover:text-secondary"
        >
          Hide
        </button>
      </div>

      <p className="mt-2 rounded-lg border border-subtle bg-surface-sunken/40 px-3 py-2 text-[11px] leading-relaxed text-secondary">
        {CORE_LOOP}
      </p>

      <ul className="mt-3 grid gap-2 sm:grid-cols-2">
        {items.map((item) => (
          <li
            key={item.id}
            className={`flex items-start gap-2.5 rounded-lg border p-3 ${
              item.done ? "border-success/25 bg-success/5" : "border-subtle"
            }`}
          >
            {item.done ? (
              <FiCheckCircle className="mt-0.5 h-4 w-4 shrink-0 text-success" />
            ) : (
              <FiCircle className="mt-0.5 h-4 w-4 shrink-0 text-faint" />
            )}
            <div className="min-w-0 flex-1">
              <p className="text-xs font-medium text-primary">{item.title}</p>
              <p className="mt-0.5 text-[11px] leading-relaxed text-muted">
                {item.body}
              </p>
              {!item.done && (
                <button
                  type="button"
                  onClick={() => onNavigate(item.target)}
                  className="mt-1.5 inline-flex min-h-9 items-center gap-1 text-[11px] font-medium text-accent-primary hover:underline"
                >
                  {item.action}
                  <FiArrowRight className="h-3 w-3" />
                </button>
              )}
            </div>
          </li>
        ))}
      </ul>
    </section>
  );
};

export default FirstRunChecklist;
