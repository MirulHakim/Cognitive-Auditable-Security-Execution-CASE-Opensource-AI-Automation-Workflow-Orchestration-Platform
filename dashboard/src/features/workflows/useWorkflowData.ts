import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  activateTemplate,
  archiveTemplate,
  createTemplate,
  deactivateTemplate,
  errorMessage,
  listInstances,
  listMembers,
  listTemplates,
  permanentDeleteTemplate,
  updateTemplate,
} from "../../api/client";
import type { Member, Template, WorkflowInstance } from "../../api/types";
import { timeAgo } from "../../lib/format";
import { useAutoRefresh } from "../../hooks/useAutoRefresh";
import type { WorkflowItem } from "./components/list/WorkflowTable";

/**
 * The JSON export of a stored template. The Start card is canvas-only and is
 * never stored, so the export holds persisted steps and edges only.
 */
export function templateExportJson(template: Template): string {
  return JSON.stringify(template, null, 2);
}

/**
 * One entry per logical workflow.
 *
 * `lineageId` is the stable identity the database now stores. Rows with the
 * same name but different lineages stay separate, and a renamed version stays
 * with its workflow. The name is never used as identity.
 *
 * The row-id fallback only covers an older server response that predates the
 * field; it can never merge two workflows.
 */
export function groupTemplatesByLineage(templates: Template[]): Template[][] {
  const groups = new Map<string, Template[]>();
  for (const template of templates) {
    const key = template.lineageId || template.templateId;
    const group = groups.get(key);
    if (group) group.push(template);
    else groups.set(key, [template]);
  }
  return [...groups.values()];
}

/** The row the list opens: the highest version of the logical workflow. */
export function newestVersionOf(group: Template[]): Template {
  return group.reduce((newest, item) => (item.version > newest.version ? item : newest));
}

/**
 * Real data + mutations for the workflow screens (Dashboard and Workflows).
 * The server enforces permissions; this hook only surfaces its error messages.
 */
export function useWorkflowData() {
  const [templates, setTemplates] = useState<Template[]>([]);
  const [archivedTemplates, setArchivedTemplates] = useState<Template[]>([]);
  const [instances, setInstances] = useState<WorkflowInstance[]>([]);
  const [members, setMembers] = useState<Member[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);

  // A background reload keeps the lists current without the loading state, so
  // the dashboard does not flash every few seconds.
  const silentReload = useRef(false);

  const refresh = useCallback((silent = false) => {
    silentReload.current = silent;
    setReloadKey((key) => key + 1);
  }, []);

  // Templates and runs change while the operator watches: poll, quietly.
  useAutoRefresh(() => refresh(true), 15_000);

  useEffect(() => {
    let cancelled = false;
    const silent = silentReload.current;
    silentReload.current = false;
    if (!silent) setLoading(true);
    Promise.all([
      listTemplates(),
      listTemplates({ archived: "true" }).catch(() => [] as Template[]),
      listInstances().catch(() => []),
      listMembers().catch(() => []),
    ])
      .then(([nextTemplates, nextArchived, nextInstances, nextMembers]) => {
        if (cancelled) return;
        setTemplates(nextTemplates);
        setArchivedTemplates(nextArchived);
        setInstances(nextInstances);
        setMembers(nextMembers);
        setError(null);
      })
      .catch((caught) => {
        // A failed background poll keeps the data that is already on screen.
        if (!cancelled && !silent) setError(errorMessage(caught));
      })
      .finally(() => {
        if (!cancelled && !silent) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [reloadKey]);

  /** Latest run per template row, used for the "Last run" column. */
  const lastRunByTemplate = useMemo(() => {
    const map = new Map<string, WorkflowInstance>();
    for (const instance of instances) {
      // A deleted template is absent from the list anyway; use the preserved
      // historical id so a run is never keyed by the string "null".
      const key = instance.historicalTemplateId ?? instance.templateId;
      if (!key) continue;
      const current = map.get(key);
      if (!current || new Date(instance.updatedAt) > new Date(current.updatedAt)) {
        map.set(key, instance);
      }
    }
    return map;
  }, [instances]);

  const buildRows = useCallback(
    (list: Template[], archived: boolean): WorkflowItem[] =>
      groupTemplatesByLineage(list).map((group) => {
        const newest = newestVersionOf(group);
        const active = group.some((template) => template.isActive);
        let lastRun: WorkflowInstance | undefined;
        for (const template of group) {
          const run = lastRunByTemplate.get(template.templateId);
          if (run && (!lastRun || new Date(run.updatedAt) > new Date(lastRun.updatedAt))) {
            lastRun = run;
          }
        }
        const versionLabel =
          group.length > 1 ? `v${newest.version} of ${group.length}` : `v${newest.version}`;
        return {
          id: newest.templateId,
          name: newest.name,
          description: `${versionLabel} · ${newest.steps.length} step${
            newest.steps.length === 1 ? "" : "s"
          } · ${newest.origin === "AI_DRAFTED" ? "AI-drafted" : "Manual"} · ${
            newest.reviewStatus
          }`,
          status: active ? "active" : "inactive",
          lastRun: lastRun ? timeAgo(lastRun.updatedAt) : "Never",
          createdAt: newest.createdAt,
          triggerType: newest.origin === "AI_DRAFTED" ? "AI draft" : "Manual",
          reviewStatus: newest.reviewStatus,
          version: newest.version,
          versionCount: group.length,
          archived,
        };
      }),
    [lastRunByTemplate],
  );

  const rows = useMemo(() => buildRows(templates, false), [buildRows, templates]);
  const archivedRows = useMemo(
    () => buildRows(archivedTemplates, true),
    [buildRows, archivedTemplates],
  );

  const run = useCallback(
    async (task: () => Promise<unknown>, message: string) => {
      setError(null);
      setNotice(null);
      try {
        await task();
        setNotice(message);
        refresh();
      } catch (caught) {
        setError(errorMessage(caught));
      }
    },
    [refresh],
  );

  const toggleActive = useCallback(
    (template: Template) => {
      // A PENDING template is never approved through the status switch: only
      // the explicit approval action in the review panel may approve it. This
      // keeps the human review in the path and preserves the server's checks.
      if (!template.isActive && template.reviewStatus === "PENDING") {
        setNotice(null);
        setError(
          `${template.name} is waiting for review. Open Review to approve or reject it.`,
        );
        return;
      }
      // A rejected template can never be approved: the server answers 409. Send
      // the reviewer to the review panel instead of firing a doomed request.
      if (!template.isActive && template.reviewStatus === "REJECTED") {
        setNotice(null);
        setError(
          `${template.name} was rejected and cannot be approved. Open Review to read the reason; edit the draft so it returns to the queue, or create a new version from an approved template.`,
        );
        return;
      }
      return run(
        () =>
          template.isActive
            ? deactivateTemplate(template.templateId)
            : activateTemplate(template.templateId),
        template.isActive
          ? `${template.name} deactivated — its history is kept.`
          : `${template.name} is active.`,
      );
    },
    [run],
  );

  const rename = useCallback(
    (template: Template, name: string) =>
      run(
        () => updateTemplate(template.templateId, { name }),
        `Renamed to “${name}”.`,
      ),
    [run],
  );

  const duplicate = useCallback(
    (template: Template) =>
      run(
        () =>
          createTemplate({
            name: `${template.name} (Copy)`,
            purpose: template.purpose ?? null,
            steps: template.steps.map((step) => ({ ...step })),
          }),
        `Copied ${template.name} — the copy is pending review and inactive.`,
      ),
    [run],
  );

  /** Deactivate: stop new runs, keep the workflow visible in the normal list. */
  const remove = useCallback(
    (template: Template) =>
      run(
        () => deactivateTemplate(template.templateId),
        `${template.name} deactivated. Nothing was deleted.`,
      ),
    [run],
  );

  /** Archive: stop new runs and move the workflow out of the normal list. */
  const archive = useCallback(
    (template: Template) =>
      run(
        () => archiveTemplate(template.templateId),
        `${template.name} archived — its versions, runs and history are kept.`,
      ),
    [run],
  );

  /** Permanent Delete: remove every version row; runs and Audit stay. */
  const permanentDelete = useCallback(
    (template: Template) =>
      run(
        () => permanentDeleteTemplate(template.templateId),
        `${template.name} permanently deleted — historical runs and Audit records are kept.`,
      ),
    [run],
  );

  const exportJson = useCallback((template: Template) => {
    const data =
      "data:application/json;charset=utf-8," +
      encodeURIComponent(templateExportJson(template));
    const anchor = document.createElement("a");
    anchor.href = data;
    anchor.download = `${template.name.toLowerCase().replace(/[^a-z0-9]+/g, "_")}.json`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  }, []);

  const byId = useCallback(
    (id: string) =>
      templates.find((template) => template.templateId === id) ??
      archivedTemplates.find((template) => template.templateId === id),
    [templates, archivedTemplates],
  );

  return {
    templates,
    archivedTemplates,
    instances,
    members,
    rows,
    archivedRows,
    loading,
    error,
    notice,
    setNotice,
    setError,
    refresh,
    toggleActive,
    rename,
    duplicate,
    remove,
    archive,
    permanentDelete,
    exportJson,
    byId,
  };
}
