import React from "react";
import { FiArrowRight, FiBell } from "react-icons/fi";
import {
  NotificationIcon,
  type NotificationItem,
} from "../../components/Notification";
import { useSectionTour } from "../../components/tour/useTour";
import { NOTIFICATIONS_TOUR, TOUR_SECTIONS } from "../../components/tour/tourSteps";

interface NotificationsViewProps {
  notifications: NotificationItem[];
  onOpen: (notification: NotificationItem) => void;
  onClearAll: () => void;
}

/**
 * All notifications — the full list behind the bell's "View all logs" link.
 * Items are derived from live server state (runs waiting on a decision and
 * templates awaiting review), so each row jumps straight to its screen.
 */
export const NotificationsView: React.FC<NotificationsViewProps> = ({
  notifications,
  onOpen,
  onClearAll,
}) => {
  const unread = notifications.filter((item) => !item.read).length;
  useSectionTour(TOUR_SECTIONS.notifications, NOTIFICATIONS_TOUR);

  return (
    <div className="p-4 sm:p-6 lg:p-8 space-y-5 max-w-5xl mx-auto w-full">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-xl font-bold text-primary tracking-tight">
            Notifications
          </h1>
          <p className="text-xs text-muted mt-1">
            Approvals waiting on you and templates awaiting review. Select one to
            jump straight to it.
          </p>
        </div>
        {notifications.length > 0 && (
          <button
            type="button"
            onClick={onClearAll}
            data-tour="notifications-clear"
            className="inline-flex min-h-11 w-full sm:w-auto items-center justify-center px-3 py-2 rounded-lg border border-strong bg-surface hover:bg-surface-hover text-xs font-medium text-secondary"
          >
            Clear all
          </button>
        )}
      </div>

      <div
        data-tour="notifications-list"
        className="bg-surface border border-subtle rounded-xl overflow-hidden shadow-sm"
      >
        <div className="flex items-center justify-between px-4 py-3 border-b border-subtle bg-surface-sunken/30">
          <span className="text-xs font-medium text-secondary">
            {notifications.length === 0
              ? "No notifications"
              : `${notifications.length} notification${notifications.length === 1 ? "" : "s"}`}
          </span>
          {unread > 0 && (
            <span className="text-[10px] px-2 py-0.5 bg-accent-primary/10 text-accent-primary border border-accent-primary/20 rounded-full font-medium">
              {unread} New
            </span>
          )}
        </div>

        {notifications.length === 0 ? (
          <div className="px-4 py-12 text-center">
            <FiBell className="w-6 h-6 text-faint mx-auto" />
            <p className="mt-2 text-sm font-medium text-secondary">
              You're all caught up
            </p>
            <p className="mt-0.5 text-xs text-muted">
              Runs waiting for a decision and templates awaiting review show up
              here.
            </p>
          </div>
        ) : (
          <ul className="divide-y divide-subtle/60">
            {notifications.map((item) => (
              <li key={item.id}>
                <button
                  type="button"
                  onClick={() => onOpen(item)}
                  className="w-full min-h-11 px-4 py-4 text-left flex items-start gap-3 hover:bg-surface-sunken/40 transition-colors"
                >
                  <NotificationIcon type={item.type} />
                  <div className="flex-1 min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <p className="text-xs font-medium text-secondary">
                        {item.title}
                      </p>
                      {!item.read && (
                        <span className="text-[10px] px-1.5 py-0.5 rounded-full bg-accent-primary/10 text-accent-primary border border-accent-primary/20 font-medium">
                          New
                        </span>
                      )}
                    </div>
                    <p className="text-[11px] text-muted mt-0.5">
                      {item.description}
                    </p>
                    <span className="text-[10px] text-faint mt-1 block">
                      {item.time}
                    </span>
                  </div>
                  <span className="inline-flex items-center gap-1 shrink-0 text-[11px] text-accent-primary mt-0.5">
                    Open
                    <FiArrowRight className="w-3 h-3" />
                  </span>
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
};

export default NotificationsView;
