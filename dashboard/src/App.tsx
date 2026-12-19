import { useCallback, useEffect, useRef, useState } from "react";
import "./App.css";
import Login from "./features/auth/Login";
import Header from "./components/Header";
import Sidebar, { type NavItem } from "./components/Sidebar";
import DashboardView from "./features/dashboard/DashboardView";
import WorkflowsView from "./features/workflows/WorkflowsView";
import WorkflowEditor from "./features/workflows/WorkflowEditor";
import DocumentsView from "./features/documents/DocumentsView";
import NotificationsView from "./features/notifications/NotificationsView";
import RunsView from "./features/runs/RunsView";
import EmployeeView from "./features/employees/EmployeeView";
import IntegrationsView from "./features/integrations/IntegrationsView";
import WhitelistView from "./features/whitelist/WhitelistView";
import SettingsView from "./features/settings/SettingsView";
import AuditView from "./features/audit/AuditView";
import SetupWizard, { SetupWaiting } from "./features/setup/SetupWizard";
import type { NotificationItem } from "./components/Notification";
import { useSession } from "./context/SessionContext";
import { useHeartbeat } from "./hooks/usePresence";
import { useAutoRefresh } from "./hooks/useAutoRefresh";
import { useWorkspaceChanged } from "./lib/liveRefresh";
import { getSetupStatus, listInstances, listTemplates } from "./api/client";
import type { SetupStatus } from "./api/types";
import { initials, uiRole } from "./lib/format";
import {
  pathForRun,
  pathForTab,
  pathForWorkflow,
  routeForPath,
  setPath,
} from "./lib/routing";

const TAB_PERMISSION: Partial<Record<NavItem, string>> = {
  employees: "users:manage",
};

export default function App() {
  const { member, loading, signOut, can } = useSession();

  // Keeps the signed-in member green in everyone's presence view. It runs only
  // while this tab is visible, so closing the app turns them offline within the
  // gateway's 2-minute window without any explicit sign-out.
  useHeartbeat(member !== null);

  // Navigation mirrors the URL: /documents, /workflows/<id>, /runs/<id>, ...
  // The path is parsed before sign-in, but no view renders until SessionContext
  // has a verified member, so a pasted deep link only ever shows Login.
  const [initialRoute] = useState(() => routeForPath(window.location.pathname));
  const [currentTab, setCurrentTab] = useState<NavItem>(initialRoute.tab);
  const [editingWorkflowId, setEditingWorkflowId] = useState<string | null>(
    initialRoute.workflowId,
  );
  const [runToOpen, setRunToOpen] = useState<string | null>(initialRoute.runId);
  const [isSidebarCollapsed, setIsSidebarCollapsed] = useState<boolean>(false);
  const [isMobileNavOpen, setIsMobileNavOpen] = useState<boolean>(false);
  const [notifications, setNotifications] = useState<NotificationItem[]>([]);
  // Workspace onboarding gate: true=wizard for admins, waiting screen for the
  // rest. `setupFailed` keeps an unreachable setup API from trapping the app.
  const memberId = member?.id ?? null;
  const [setupState, setSetupState] = useState<{
    memberId: string | null;
    status: SetupStatus | null;
    failed: boolean;
  }>({ memberId: null, status: null, failed: false });
  const setupStatus = setupState.memberId === memberId ? setupState.status : null;
  const setupFailed = setupState.memberId === memberId ? setupState.failed : false;

  // Every navigation updates both the React view and the path, so a refresh
  // lands on the same screen and browser back/forward keeps working.
  const openTab = (tab: NavItem) => {
    setEditingWorkflowId(null);
    setRunToOpen(null);
    setCurrentTab(tab);
    setIsMobileNavOpen(false);
    setPath(pathForTab(tab));
  };

  const openWorkflow = (workflowId: string) => {
    setRunToOpen(null);
    // Keep the underlying tab on Workflows so closing the canvas lands on the
    // list that the URL names, whichever view opened it.
    setCurrentTab("workflows");
    setEditingWorkflowId(workflowId);
    setIsMobileNavOpen(false);
    setPath(pathForWorkflow(workflowId));
  };

  const openRun = (instanceId: string) => {
    setEditingWorkflowId(null);
    setRunToOpen(instanceId);
    setCurrentTab("runs");
    setIsMobileNavOpen(false);
    setPath(pathForRun(instanceId));
  };

  const closeRun = () => {
    setRunToOpen(null);
    setPath(pathForTab("runs"));
  };

  useEffect(() => {
    if (!memberId) return;
    let cancelled = false;
    getSetupStatus()
      .then((status) => {
        if (!cancelled) setSetupState({ memberId, status, failed: false });
      })
      .catch(() => {
        if (!cancelled) setSetupState({ memberId, status: null, failed: true });
      });
    return () => {
      cancelled = true;
    };
  }, [memberId]);

  // The wizard lives at /setup so a reload returns there before setup is done.
  useEffect(() => {
    if (!member || !setupStatus) return;
    const path = window.location.pathname;
    if (!setupStatus.setupCompleted && member.role === "admin" && path !== "/setup") {
      window.history.replaceState({}, "", "/setup");
    } else if (setupStatus.setupCompleted && path === "/setup") {
      window.history.replaceState({}, "", "/");
    }
  }, [member, setupStatus]);

  // Mobile drawer: Escape closes it, and a view change always dismisses it so
  // the drawer never stays over the page the user just selected.
  useEffect(() => {
    if (!isMobileNavOpen) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setIsMobileNavOpen(false);
    };
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [isMobileNavOpen]);

  // Browser back/forward moves between views exactly as the path says.
  useEffect(() => {
    const handlePopState = () => {
      const route = routeForPath(window.location.pathname);
      setCurrentTab(route.tab);
      setEditingWorkflowId(route.workflowId);
      setRunToOpen(route.runId);
      setIsMobileNavOpen(false);
    };
    window.addEventListener("popstate", handlePopState);
    return () => window.removeEventListener("popstate", handlePopState);
  }, []);

  // Switching to an identity without `users:manage` must not leave the Members
  // screen open behind dead controls.
  const requiredTabPermission = TAB_PERMISSION[currentTab];
  const tabDenied = Boolean(requiredTabPermission && !can(requiredTabPermission));
  const pathTab = routeForPath(window.location.pathname).tab;
  const activeTab =
    tabDenied || currentTab !== pathTab ? "dashboard" : currentTab;
  useEffect(() => {
    if (
      activeTab === "dashboard" &&
      routeForPath(window.location.pathname).tab !== "dashboard"
    ) {
      setPath("/", true);
    }
  }, [activeTab, currentTab]);

  // A notification the operator cleared stays cleared. Without this, the next
  // poll would bring it straight back.
  const dismissed = useRef<Set<string>>(new Set());

  // Notifications are derived from real state: runs waiting for a decision and
  // templates waiting for review. A poll makes them arrive without a click.
  const loadNotifications = useCallback(async () => {
    if (!member) return;
    const [paused, pending] = await Promise.all([
      listInstances({ status: "PAUSED" }).catch(() => []),
      listTemplates({ status: "PENDING" }).catch(() => []),
    ]);
    const items: NotificationItem[] = [
        ...paused.map((instance) => ({
          id: `run-${instance.instanceId}`,
          title: "Approval waiting",
          description: `${instance.templateName} is paused at step ${instance.cursorIndex + 1}.`,
          time: new Date(instance.updatedAt).toLocaleTimeString(),
          type: "warning" as const,
          read: false,
          target: { kind: "run" as const, instanceId: instance.instanceId },
        })),
        ...pending.map((template) => ({
          id: `template-${template.templateId}`,
          title: "Template awaiting review",
          description: `${template.name} must be approved before it can run.`,
          time: new Date(template.updatedAt).toLocaleString(),
          type: "info" as const,
          read: false,
          target: {
            kind: "template" as const,
            templateId: template.templateId,
          },
        })),
    ];
    // Forget a cleared item once the server no longer reports it, so the same
    // run can notify again if it pauses a second time.
    const live = new Set(items.map((item) => item.id));
    dismissed.current.forEach((id) => {
      if (!live.has(id)) dismissed.current.delete(id);
    });
    setNotifications(items.filter((item) => !dismissed.current.has(item.id)));
  }, [member]);

  useEffect(() => {
    void loadNotifications();
  }, [loadNotifications, activeTab]);

  const clearNotifications = () => {
    setNotifications((current) => {
      current.forEach((item) => dismissed.current.add(item.id));
      return [];
    });
  };

  useAutoRefresh(loadNotifications, 8_000, member !== null);
  // A gate answer or a started run changes this list; do not wait for the tick.
  useWorkspaceChanged(() => void loadNotifications());

  if (loading) {
    return (
      <div className="h-screen w-screen bg-background flex items-center justify-center text-sm text-muted">
        Loading workspace…
      </div>
    );
  }

  if (!member) return <Login />;

  if (setupStatus === null && !setupFailed) {
    return (
      <div className="h-screen w-screen bg-background flex items-center justify-center text-sm text-muted">
        Preparing workspace…
      </div>
    );
  }

  if (setupStatus && !setupStatus.setupCompleted) {
    if (member.role === "admin") {
      return (
        <SetupWizard
          status={setupStatus}
          onCompleted={(next) => {
            setPath("/", true);
            setCurrentTab("dashboard");
            setSetupState({ memberId, status: next, failed: false });
          }}
        />
      );
    }
    return (
      <SetupWaiting
        onSignOut={() => {
          signOut();
          setSetupState({ memberId: null, status: null, failed: false });
        }}
      />
    );
  }

  const currentUser = {
    name: member.displayName,
    email: member.email,
    role: uiRole(member.role),
    avatarInitials: initials(member.displayName),
  };

  // A notification row opens the screen it is about: the run detail for a
  // paused approval, or the workflow list for a template awaiting review.
  const openNotification = (item: NotificationItem) => {
    if (item.target?.kind === "run") {
      openRun(item.target.instanceId);
      return;
    }
    openTab("workflows");
  };

  const openAllNotifications = () => openTab("notifications");

  const handleLogout = () => {
    signOut();
    setEditingWorkflowId(null);
    setRunToOpen(null);
    setCurrentTab("dashboard");
    setIsMobileNavOpen(false);
    setSetupState({ memberId: null, status: null, failed: false });
    setPath("/", true);
  };

  // Fullscreen workflow canvas (no duplicate header).
  if (editingWorkflowId !== null) {
    return (
      <div className="w-full h-dvh overflow-hidden bg-background">
        <WorkflowEditor
          workflowId={editingWorkflowId}
          onBack={() => {
            setEditingWorkflowId(null);
            setIsMobileNavOpen(false);
            setPath(pathForTab("workflows"), true);
          }}
          onTemplateIdChange={(templateId) => {
            setEditingWorkflowId(templateId);
            setIsMobileNavOpen(false);
            setPath(pathForWorkflow(templateId), true);
          }}
          onOpenRun={openRun}
          canStart={can("workflow:start")}
        />
      </div>
    );
  }

  const renderCurrentView = () => {
    switch (activeTab) {
      case "dashboard":
        return (
          <DashboardView
            onNavigateToWorkflows={() => openTab("workflows")}
            onNavigateToEmployees={() => openTab("employees")}
            onNavigateToRuns={() => openTab("runs")}
            onOpenWorkflow={openWorkflow}
            onNavigateToIntegrations={() => openTab("integrations")}
            onNavigateToWhitelist={() => openTab("whitelist")}
          />
        );
      case "notifications":
        return (
          <NotificationsView
            notifications={notifications}
            onOpen={openNotification}
            onClearAll={clearNotifications}
          />
        );
      case "workflows":
        return <WorkflowsView onOpenBuilder={(id) => openWorkflow(id || "new")} />;
      case "documents":
        return <DocumentsView />;
      case "runs":
        return (
          <RunsView
            openInstanceId={runToOpen}
            onOpenInstance={(instanceId) =>
              instanceId ? openRun(instanceId) : closeRun()
            }
            canStart={can("workflow:start")}
            canRespond={can("workflow:respond")}
            canCancel={can("workflow:cancel")}
          />
        );
      case "employees":
        // A deep link must not paint Members before the permission redirect
        // below runs; the API would refuse the data anyway.
        return can("users:manage") ? <EmployeeView /> : null;
      case "integrations":
        return <IntegrationsView />;
      case "whitelist":
        return <WhitelistView />;
      case "settings":
        return <SettingsView currentUser={currentUser} onLogout={handleLogout} />;
      case "audit":
        return <AuditView />;
      default:
        return null;
    }
  };

  return (
    <div className="h-dvh w-full bg-background text-primary flex flex-col overflow-hidden">
      <div className="shrink-0">
        <Header
          currentUser={currentUser}
          notifications={notifications}
          onClearNotifications={clearNotifications}
          onOpenNotification={openNotification}
          onViewAllNotifications={openAllNotifications}
          onMenuClick={() => {
            setIsSidebarCollapsed(false);
            setIsMobileNavOpen(true);
          }}
          onNavigateToSettings={() => openTab("settings")}
          onNavigateToIntegrations={() => openTab("integrations")}
          onLogout={handleLogout}
        />
      </div>

      <div className="flex flex-1 overflow-hidden relative">
        {isMobileNavOpen && (
          <div
            className="fixed inset-0 z-30 bg-black/50 backdrop-blur-sm md:hidden"
            onClick={() => setIsMobileNavOpen(false)}
            aria-hidden="true"
          />
        )}

        <Sidebar
          currentTab={activeTab}
          onSelectTab={openTab}
          collapsed={isSidebarCollapsed}
          onToggleCollapse={() => setIsSidebarCollapsed((prev) => !prev)}
          mobileOpen={isMobileNavOpen}
          onCloseMobile={() => setIsMobileNavOpen(false)}
          can={can}
        />

        <main className="flex-1 min-w-0 overflow-y-auto overflow-x-hidden bg-background h-full">
          {renderCurrentView()}
        </main>
      </div>
    </div>
  );
}
