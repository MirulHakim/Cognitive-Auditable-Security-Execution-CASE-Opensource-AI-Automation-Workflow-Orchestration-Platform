import React from "react";
import { FiCheckCircle, FiAlertTriangle, FiInfo, FiX, FiChevronRight } from "react-icons/fi";

/** Where a notification takes the operator when it is opened. */
export type NotificationTarget =
  | { kind: "run"; instanceId: string }
  | { kind: "template"; templateId: string };

export interface NotificationItem {
  id: string;
  title: string;
  description: string;
  time: string;
  type: "success" | "warning" | "info";
  read: boolean;
  /** The screen this notification belongs to; absent items are read-only. */
  target?: NotificationTarget;
}

interface NotificationDropdownProps {
  notifications: NotificationItem[];
  onClose: () => void;
  onClearAll: () => void;
  /** Opens the notification's target and dismisses the dropdown. */
  onOpen: (notification: NotificationItem) => void;
  /** Goes to the full notifications view. */
  onViewAll: () => void;
}

export const NotificationIcon: React.FC<{ type: NotificationItem["type"] }> = ({
  type,
}) => {
  switch (type) {
    case "success":
      return (
        <FiCheckCircle className="w-4 h-4 text-success mt-0.5 shrink-0" />
      );
    case "warning":
      return (
        <FiAlertTriangle className="w-4 h-4 text-warning mt-0.5 shrink-0" />
      );
    case "info":
    default:
      return (
        <FiInfo className="w-4 h-4 text-accent-primary mt-0.5 shrink-0" />
      );
  }
};

// UI-REGION: Notification dropdown — read/unread list rendered from the
// items passed in by Header. Presentational: opening an item and the
// "View all logs" jump are lifted to App via onOpen/onViewAll.
export const Notification: React.FC<NotificationDropdownProps> = ({
  notifications,
  onClose,
  onClearAll,
  onOpen,
  onViewAll,
}) => {
  return (
    <div className="fixed left-3 right-3 top-20 w-auto bg-surface border border-subtle rounded-xl shadow-2xl z-50 overflow-hidden sm:absolute sm:left-auto sm:right-0 sm:top-12 sm:w-96">
      {/* Header */}
      <div className="flex items-center justify-between px-4 py-3 border-b border-subtle bg-surface-sunken/40">
        <div className="flex items-center gap-2">
          <span className="text-sm font-semibold text-primary">
            Notifications
          </span>
          <span className="text-[10px] px-2 py-0.5 bg-accent-primary/10 text-accent-primary border border-accent-primary/20 rounded-full font-medium">
            {notifications.length} New
          </span>
        </div>
        <div className="flex items-center gap-2">
          {notifications.length > 0 && (
            <button
              onClick={onClearAll}
              className="text-xs text-muted hover:text-secondary transition-colors"
            >
              Clear all
            </button>
          )}
          <button
            onClick={onClose}
            aria-label="Close notifications"
            className="text-muted hover:text-secondary transition-colors p-1"
          >
            <FiX className="w-4 h-4" />
          </button>
        </div>
      </div>

      {/* List */}
      <div className="max-h-80 overflow-y-auto divide-y divide-subtle/60">
        {notifications.length === 0 ? (
          <div className="py-8 text-center text-xs text-faint">
            No notifications to display
          </div>
        ) : (
          notifications.map((n) => (
            <button
              key={n.id}
              type="button"
              onClick={() => onOpen(n)}
              className="w-full min-h-11 p-3.5 hover:bg-surface-sunken/50 transition-colors flex gap-3 text-left cursor-pointer"
            >
              <NotificationIcon type={n.type} />
              <div className="flex-1">
                <p className="text-xs font-medium text-secondary leading-snug">
                  {n.title}
                </p>
                <p className="text-[11px] text-muted mt-0.5 line-clamp-2">
                  {n.description}
                </p>
                <span className="text-[10px] text-faint mt-1 block">
                  {n.time}
                </span>
              </div>
              <FiChevronRight className="w-3.5 h-3.5 text-faint mt-0.5 shrink-0" />
            </button>
          ))
        )}
      </div>

      {/* Footer */}
      <div className="p-2 border-t border-subtle bg-surface-sunken/20 text-center">
        <button
          onClick={onViewAll}
          className="inline-flex min-h-11 w-full items-center justify-center text-xs text-accent-primary hover:text-accent-primary font-medium py-1"
        >
          View all logs
        </button>
      </div>
    </div>
  );
};

export default Notification;
