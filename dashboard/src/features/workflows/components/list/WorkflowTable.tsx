import React, { useState } from "react";
import {
  FiMoreVertical,
  FiEdit2,
  FiCopy,
  FiDownload,
  FiTrash2,
  FiArrowUp,
  FiArrowDown,
  FiZap,
  FiEye,
  FiArchive,
  FiChevronLeft,
  FiChevronRight,
} from "react-icons/fi";
import ActionMenu from "../../../../components/ActionMenu";
import RenameModal from "../../../../components/RenameModal";
import type { ReviewStatus } from "../../../../api/types";

export interface WorkflowItem {
  id: string;
  name: string;
  description: string;
  status: "active" | "inactive";
  lastRun: string;
  createdAt: string;
  triggerType: string;
  /** Drives the review badge and blocks approving a rejected template. */
  reviewStatus: ReviewStatus;
  /** Highest version of this logical workflow; shown in the row description. */
  version?: number;
  /** How many stored versions share this workflow's lineage. */
  versionCount?: number;
  /** Archived rows appear only in the archived view and cannot be changed. */
  archived?: boolean;
}

interface WorkflowTableProps {
  workflows: WorkflowItem[];
  onToggleStatus: (id: string) => void;
  onDuplicate: (workflow: WorkflowItem) => void;
  onExportJson: (workflow: WorkflowItem) => void;
  onDelete: (id: string) => void;
  /** Archive handler — leaves the workflow out of the normal list, history kept. */
  onArchive?: (id: string) => void;
  /** Permanent Delete handler — removes the whole lineage, history kept. */
  onPermanentDelete?: (id: string) => void;
  /** Rename handler — when provided, a Rename item appears in the three-dots menu. */
  onRename?: (workflowId: string, newName: string) => void;
  onSelectWorkflow?: (workflowId: string) => void;
  onNavigateToWorkflows: () => void;
  /** Opens the review detail + version history for one template. */
  onReview?: (workflowId: string) => void;
  /**
   * Mirrors the server's role matrix: auditors are read-only, so the status
   * toggle and the mutation menu (rename/duplicate/delete) are not rendered.
   */
  canMutate?: boolean;
}

type SortField = "recent" | "name" | "status";

const ITEMS_PER_PAGE = 5;

// UI-REGION: Workflow table — sortable, paginated rows with inline status
// toggles and the per-row action menu. Presentational: every mutation is
// delegated to the parent's callbacks (which should call the API).
export const WorkflowTable: React.FC<WorkflowTableProps> = ({
  workflows,
  onToggleStatus,
  onDuplicate,
  onExportJson,
  onDelete,
  onArchive,
  onPermanentDelete,
  onRename,
  onNavigateToWorkflows,
  onReview,
  onSelectWorkflow,
  canMutate = true,
}) => {
  const [sortField, setSortField] = useState<SortField>("recent");
  const [sortAsc, setSortAsc] = useState<boolean>(false);
  const [currentPage, setCurrentPage] = useState<number>(1);

  // Target of the three-dots → Rename dialog.
  const [renameTarget, setRenameTarget] = useState<WorkflowItem | null>(null);

  const [activeMenu, setActiveMenu] = useState<{
    item: WorkflowItem;
    position: { top: number; left: number };
  } | null>(null);

  const handleSort = (field: SortField) => {
    if (sortField === field) {
      setSortAsc(!sortAsc);
    } else {
      setSortField(field);
      setSortAsc(true);
    }
    setCurrentPage(1);
  };

  const sortedWorkflows = [...workflows].sort((a, b) => {
    let comparison = 0;
    if (sortField === "recent") {
      comparison =
        new Date(b.createdAt).getTime() - new Date(a.createdAt).getTime();
    } else if (sortField === "name") {
      comparison = a.name.localeCompare(b.name);
    } else if (sortField === "status") {
      comparison = a.status.localeCompare(b.status);
    }
    return sortAsc ? comparison : -comparison;
  });

  const totalPages = Math.ceil(sortedWorkflows.length / ITEMS_PER_PAGE);
  const startIndex = (currentPage - 1) * ITEMS_PER_PAGE;
  const paginatedWorkflows = sortedWorkflows.slice(
    startIndex,
    startIndex + ITEMS_PER_PAGE,
  );

  return (
    <div className="w-full bg-surface border border-subtle rounded-xl overflow-hidden shadow-sm">
      {/* Top Header Controls: Goes to list view via onNavigateToWorkflows */}
      <div className="p-4 border-b border-subtle flex flex-wrap items-center justify-between gap-3">
        <button
          type="button"
          onClick={onNavigateToWorkflows}
          className="flex items-center gap-2 text-primary hover:text-accent-primary transition-colors group focus:outline-none"
        >
          <FiZap className="text-accent-primary w-4 h-4 group-hover:scale-110 transition-transform" />
          <h3 className="text-sm font-semibold tracking-wide group-hover:underline">
            Active Workflows ({workflows.length})
          </h3>
        </button>

        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="text-muted">Sort by:</span>
          {(["recent", "name", "status"] as SortField[]).map((field) => (
            <button
              key={field}
              onClick={() => handleSort(field)}
              className={`capitalize min-h-9 px-2.5 py-1 rounded-md border transition-colors flex items-center gap-1 ${
                sortField === field
                  ? "bg-accent-primary/10 border-accent-primary/30 text-accent-primary"
                  : "border-subtle text-muted hover:text-secondary"
              }`}
            >
              {field}
              {sortField === field &&
                (sortAsc ? (
                  <FiArrowUp className="w-3 h-3" />
                ) : (
                  <FiArrowDown className="w-3 h-3" />
                ))}
            </button>
          ))}
        </div>
      </div>

      {/* Table */}
      <div className="overflow-x-auto overscroll-x-contain">
        <p className="px-4 pt-2 text-[10px] text-faint md:hidden">
          Swipe sideways to see every column.
        </p>
        <table className="w-full min-w-[680px] text-left border-collapse">
          <thead>
            <tr className="border-b border-subtle text-[11px] uppercase tracking-wider text-muted bg-surface-sunken/30">
              <th className="py-3 px-4 font-medium">Workflow</th>
              <th className="py-3 px-4 font-medium">Trigger</th>
              <th className="py-3 px-4 font-medium">Last Run</th>
              <th className="py-3 px-4 font-medium">Status</th>
              <th className="py-3 px-4 font-medium text-right">Actions</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-subtle/60 text-xs">
            {paginatedWorkflows.length === 0 ? (
              <tr>
                <td colSpan={5} className="py-8 text-center text-faint">
                  No workflows found.
                </td>
              </tr>
            ) : (
              paginatedWorkflows.map((item) => {
                const isActive = item.status === "active";
                return (
                  <tr
                    key={item.id}
                    className="hover:bg-surface-sunken/40 transition-colors group"
                  >
                    <td className="py-3 px-4 max-w-[280px]">
                      {/* With onSelectWorkflow (Workflows page) the name opens
                          the builder; without it (Dashboard) it renders as
                          plain static text — no link hover affordances. */}
                      {onSelectWorkflow ? (
                        <button
                          type="button"
                          onClick={() => onSelectWorkflow(item.id)}
                          className="font-medium text-secondary hover:text-accent-primary hover:underline transition-colors text-left block max-w-full truncate"
                        >
                          {item.name}
                        </button>
                      ) : (
                        <span className="font-medium text-secondary text-left block select-none truncate">
                          {item.name}
                        </span>
                      )}
                      <div className="text-[11px] text-muted truncate max-w-xs">
                        {item.description}
                      </div>
                    </td>

                    <td className="py-3 px-4">
                      <span className="px-2 py-0.5 rounded bg-surface-hover border border-strong text-secondary text-[11px]">
                        {item.triggerType}
                      </span>
                    </td>

                    <td className="py-3 px-4 text-muted">{item.lastRun}</td>

                    <td className="py-3 px-4">
                      <div className="flex items-center gap-2.5">
                        {item.archived && (
                          <span className="px-1.5 py-0.5 rounded-full border border-strong bg-surface-hover text-[10px] font-medium text-muted">
                            Archived
                          </span>
                        )}
                        {canMutate && !item.archived && item.reviewStatus !== "REJECTED" && (
                          <button
                            type="button"
                            role="switch"
                            aria-label={`Toggle status for ${item.name}`}
                            aria-checked={isActive}
                            onClick={() => onToggleStatus(item.id)}
                            className={`relative inline-flex h-5 w-9 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out ${
                              isActive ? "bg-accent-primary" : "bg-strong"
                            }`}
                          >
                            <span
                              className={`pointer-events-none inline-block h-4 w-4 transform rounded-full bg-white shadow-md ring-0 transition duration-200 ease-in-out ${
                                isActive ? "translate-x-4" : "translate-x-0"
                              }`}
                            />
                          </button>
                        )}
                        <span
                          className={`text-xs font-medium capitalize select-none ${
                            !canMutate || item.archived
                              ? "text-muted"
                              : isActive
                                ? "text-success"
                                : "text-danger"
                          }`}
                        >
                          {item.archived ? "archived" : item.status}
                        </span>
                        {item.reviewStatus === "PENDING" && (
                          <span className="px-1.5 py-0.5 rounded-full border border-warning/40 bg-warning/10 text-[10px] font-medium text-warning">
                            Review needed
                          </span>
                        )}
                        {item.reviewStatus === "REJECTED" && (
                          <span
                            title="A rejected template cannot be approved"
                            className="px-1.5 py-0.5 rounded-full border border-danger/40 bg-danger/10 text-[10px] font-medium text-danger"
                          >
                            Rejected
                          </span>
                        )}
                      </div>
                    </td>

                    <td className="py-3 px-4 text-right">
                      <div className="flex items-center justify-end gap-1.5">
                      {onReview && (
                        <button
                          type="button"
                          onClick={() => onReview(item.id)}
                          className="inline-flex items-center gap-1 px-2 py-1 rounded-md border border-subtle text-[11px] text-secondary hover:bg-surface-hover hover:text-primary transition-colors"
                        >
                          <FiEye className="w-3 h-3" />
                          Review
                        </button>
                      )}
                      {canMutate && (
                        <button
                          type="button"
                          aria-label={`Actions for ${item.name}`}
                          onClick={(e) => {
                            e.stopPropagation();

                            if (activeMenu?.item.id === item.id) {
                              setActiveMenu(null);
                              return;
                            }

                            const rect = e.currentTarget.getBoundingClientRect();
                            const menuWidth = 160;
                            const top = rect.bottom + 6;
                            const left = rect.right - menuWidth;

                            setActiveMenu({
                              item,
                              position: { top, left },
                            });
                          }}
                          className="p-1.5 rounded-lg text-muted hover:text-secondary hover:bg-surface-hover transition-colors"
                        >
                          <FiMoreVertical className="w-4 h-4 pointer-events-none" />
                        </button>
                      )}
                      </div>
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>

      {/* Pagination Footer */}
      {workflows.length > ITEMS_PER_PAGE && (
        <div className="px-4 py-3 border-t border-subtle flex flex-col gap-2 text-xs text-muted sm:flex-row sm:items-center sm:justify-between">
          <span>
            Showing <strong className="text-secondary">{startIndex + 1}</strong>{" "}
            to{" "}
            <strong className="text-secondary">
              {Math.min(startIndex + ITEMS_PER_PAGE, workflows.length)}
            </strong>{" "}
            of <strong className="text-secondary">{workflows.length}</strong>
          </span>

          <div className="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              disabled={currentPage === 1}
              onClick={() => setCurrentPage((prev) => Math.max(prev - 1, 1))}
              className="p-1.5 rounded-md border border-subtle text-secondary hover:bg-surface-hover hover:text-primary disabled:opacity-40 disabled:hover:bg-transparent disabled:hover:text-secondary disabled:cursor-not-allowed transition-colors"
              aria-label="Previous Page"
            >
              <FiChevronLeft className="w-4 h-4" />
            </button>

            {Array.from({ length: totalPages }, (_, i) => i + 1).map((page) => (
              <button
                key={page}
                type="button"
                onClick={() => setCurrentPage(page)}
                className={`min-w-7 h-7 px-2 rounded-md text-xs font-medium border transition-colors ${
                  currentPage === page
                    ? "bg-accent-primary/10 border-accent-primary/30 text-accent-primary"
                    : "border-subtle text-muted hover:text-primary hover:bg-surface-hover"
                }`}
              >
                {page}
              </button>
            ))}

            <button
              type="button"
              disabled={currentPage === totalPages}
              onClick={() =>
                setCurrentPage((prev) => Math.min(prev + 1, totalPages))
              }
              className="p-1.5 rounded-md border border-subtle text-secondary hover:bg-surface-hover hover:text-primary disabled:opacity-40 disabled:hover:bg-transparent disabled:hover:text-secondary disabled:cursor-not-allowed transition-colors"
              aria-label="Next Page"
            >
              <FiChevronRight className="w-4 h-4" />
            </button>
          </div>
        </div>
      )}

      {/* Action Menu */}
      {activeMenu && (
        <ActionMenu
          isOpen={Boolean(activeMenu)}
          position={activeMenu.position}
          onClose={() => setActiveMenu(null)}
          options={[
            ...(onReview
              ? [
                  {
                    label: "Review & version history",
                    icon: FiEye,
                    onClick: () => {
                      onReview?.(activeMenu.item.id);
                      setActiveMenu(null);
                    },
                  },
                ]
              : []),
            // An approved template is frozen: renaming it needs a new version.
            ...(onRename && activeMenu.item.reviewStatus !== "APPROVED"
              ? [
                  {
                    label: "Rename",
                    icon: FiEdit2,
                    onClick: () => {
                      setRenameTarget(activeMenu.item);
                      setActiveMenu(null);
                    },
                  },
                ]
              : []),
            {
              label: "Duplicate",
              icon: FiCopy,
              onClick: () => onDuplicate(activeMenu.item),
            },
            {
              label: "Export JSON",
              icon: FiDownload,
              onClick: () => onExportJson(activeMenu.item),
            },
            // Only an approved template can be deactivated or archived; a
            // draft waits for review instead (P3.2 F6). Deactivate keeps the
            // workflow in this list; Archive moves it to the archived view.
            ...(activeMenu.item.reviewStatus === "APPROVED" && !activeMenu.item.archived
              ? [
                  {
                    label: "Deactivate",
                    icon: FiTrash2,
                    onClick: () => onDelete(activeMenu.item.id),
                  },
                ]
              : []),
            ...(onArchive &&
            activeMenu.item.reviewStatus === "APPROVED" &&
            !activeMenu.item.archived
              ? [
                  {
                    label: "Archive",
                    icon: FiArchive,
                    variant: "danger" as const,
                    onClick: () => {
                      onArchive(activeMenu.item.id);
                      setActiveMenu(null);
                    },
                  },
                ]
              : []),
            ...(onPermanentDelete
              ? [
                  {
                    label: "Permanently Delete",
                    icon: FiTrash2,
                    variant: "danger" as const,
                    onClick: () => {
                      onPermanentDelete(activeMenu.item.id);
                      setActiveMenu(null);
                    },
                  },
                ]
              : []),
          ]}
        />
      )}

      {/* Rename Dialog (three-dots menu → Rename) — mounted per-open so the
          draft always seeds from the selected workflow's current name. */}
      {renameTarget && (
        <RenameModal
          isOpen
          initialValue={renameTarget.name}
          onSubmit={(newName) => {
            onRename?.(renameTarget.id, newName);
            setRenameTarget(null);
          }}
          onCancel={() => setRenameTarget(null)}
        />
      )}
    </div>
  );
};

export default WorkflowTable;