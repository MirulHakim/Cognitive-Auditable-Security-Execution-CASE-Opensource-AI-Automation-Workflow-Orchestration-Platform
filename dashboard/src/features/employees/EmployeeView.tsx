import React, { useCallback, useEffect, useMemo, useState } from "react";
import { FiUserPlus, FiSearch, FiFilter, FiDownloadCloud, FiX } from "react-icons/fi";
import EmployeeList, { type Employee } from "./components/EmployeeList";
import EmployeeStats from "./components/EmployeeStats";
import ConfirmModal from "../../components/ConfirmModal";
import { Select } from "../../components/Select";
import {
  deleteMember,
  errorMessage,
  inviteMember,
  listMembers,
  setMemberRole,
  withdrawInvitation,
} from "../../api/client";
import type { Member } from "../../api/types";
import {
  initials,
  pendingMemberFromInvitation,
  uiRole,
} from "../../lib/format";
import { useSession } from "../../context/SessionContext";
import { usePresence } from "../../hooks/usePresence";
import { useSectionTour } from "../../components/tour/useTour";
import { OPERATORS_TOUR, TOUR_SECTIONS } from "../../components/tour/tourSteps";

/**
 * Team directory backed by the real membership whitelist.
 *
 * Inviting an email creates a gateway invitation and sends a magic link; the
 * person appears as Pending (amber) until they accept, at which point a real
 * operators row exists and the Access column switches to live presence.
 * Deleting an account is a hard delete in the auth gateway: the operators row,
 * Google link and refresh tokens are removed, active JWTs fail on their next
 * request, and the person can only return through a brand-new invitation.
 * Admin accounts are provisioned outside this module, so their role and access
 * cannot be changed here — mirroring the server rules.
 */
export const EmployeeView: React.FC = () => {
  useSectionTour(TOUR_SECTIONS.operators, OPERATORS_TOUR);
  const { can, member: caller } = useSession();
  const [members, setMembers] = useState<Member[]>([]);
  const presence = usePresence();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const [roleFilter, setRoleFilter] = useState("all");

  const [inviteOpen, setInviteOpen] = useState(false);
  const [inviteEmail, setInviteEmail] = useState("");
  const [inviteRole, setInviteRole] = useState<"operator" | "auditor">("operator");
  const [busy, setBusy] = useState(false);

  const [roleTarget, setRoleTarget] = useState<Member | null>(null);
  const [roleDraft, setRoleDraft] = useState<"operator" | "auditor">("operator");
  const [revokeTarget, setRevokeTarget] = useState<Member | null>(null);
  const [withdrawTarget, setWithdrawTarget] = useState<Member | null>(null);

  const fetchMembers = useCallback(() => {
    listMembers()
      .then((result) => {
        setMembers(result);
        setError(null);
      })
      .catch((caught) => setError(errorMessage(caught)))
      .finally(() => setLoading(false));
  }, []);

  const refresh = useCallback(() => {
    setLoading(true);
    fetchMembers();
  }, [fetchMembers]);

  useEffect(() => {
    fetchMembers();
  }, [fetchMembers]);

  // A revoked account is already locked out and slated for deletion; it has no
  // place in the roster, and presence never includes it.
  const activeMembers = useMemo(
    () => members.filter((entry) => entry.revokedAt === null),
    [members],
  );

  const employees = useMemo<Employee[]>(
    () =>
      activeMembers.map((entry) => {
        const pending = entry.status === "pending" || entry.isPending === true;
        const live = presence.get(entry.id);
        return {
          id: entry.id,
          name: entry.displayName,
          email: entry.email,
          role: uiRole(entry.role),
          avatarInitials: initials(entry.displayName),
          joinedDate: "—",
          // An invite has no session, so presence must not paint it green.
          online: pending ? false : (live?.online ?? false),
          lastSeenAt: pending ? null : (live?.lastSeenAt ?? null),
          pending,
          pendingExpiresAt: pending ? (entry.expiresAt ?? null) : null,
          invitedAt: pending ? (entry.invitedAt ?? null) : null,
        };
      }),
    [activeMembers, presence],
  );

  const filteredEmployees = employees.filter((emp) => {
    const query = searchQuery.trim().toLowerCase();
    const matchesSearch =
      query.length === 0 ||
      emp.name.toLowerCase().includes(query) ||
      emp.email.toLowerCase().includes(query) ||
      emp.id.toLowerCase().includes(query);
    const matchesRole = roleFilter === "all" || emp.role === roleFilter;
    return matchesSearch && matchesRole;
  });

  const handleInvite = async () => {
    if (busy) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const email = inviteEmail.trim();
      // Gateway contract: exactly { email, role }. The person is not whitelisted
      // here; they become a member only after accepting the emailed link.
      const result = await inviteMember({ email, role: inviteRole });
      const pending = pendingMemberFromInvitation(result.invitation);

      // Show the row as Pending immediately; the refresh reconciles with the
      // gateway's merged directory (and removes it if acceptance raced us).
      setMembers((current) => [
        pending,
        ...current.filter(
          (entry) => entry.email.toLowerCase() !== pending.email.toLowerCase(),
        ),
      ]);
      setNotice(
        result.channel === "DEV_LOG"
          ? `Invitation created for ${email}. SMTP is not configured, so the magic link was written to the gateway log instead of being emailed.`
          : `Invitation email sent to ${email}. The link expires in 2 hours.`,
      );
      setInviteOpen(false);
      setInviteEmail("");
      setInviteRole("operator");
      refresh();
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  const handleSaveRole = async () => {
    if (!roleTarget || busy || roleTarget.status === "pending") return;
    setBusy(true);
    setError(null);
    try {
      const updated = await setMemberRole(roleTarget.id, roleDraft);
      setNotice(`${updated.displayName} is now ${updated.role}. Their next request is checked against it.`);
      setRoleTarget(null);
      refresh();
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async () => {
    // Pending rows are invitations, not accounts: there is nothing to delete.
    if (!revokeTarget || busy || revokeTarget.status === "pending") return;
    setBusy(true);
    setError(null);
    try {
      const name = revokeTarget.displayName;
      const result = await deleteMember(revokeTarget.id);
      setNotice(
        `${name}'s account was deleted — ${result.deleted.refreshTokens} session(s) ended. ` +
          `They must be invited again to return.`,
      );
      setRevokeTarget(null);
      refresh();
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  const handleWithdraw = async () => {
    if (!withdrawTarget || busy) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const email = withdrawTarget.email;
      const invitationId =
        withdrawTarget.invitationId ??
        (withdrawTarget.id.startsWith("invitation:")
          ? withdrawTarget.id.slice("invitation:".length)
          : withdrawTarget.id);
      await withdrawInvitation(invitationId);
      setNotice(
        `Invitation for ${email} withdrawn. The magic link no longer works; invite them again if needed.`,
      );
      setWithdrawTarget(null);
      refresh();
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  const exportCsv = () => {
    const header = "id,name,email,role,presence,last_seen\n";
    const body = employees
      .map(
        (entry) =>
          `${entry.id},"${entry.name}",${entry.email},${entry.role},${
            entry.pending ? "pending" : entry.online ? "active" : "offline"
          },${entry.lastSeenAt ?? ""}`,
      )
      .join("\n");
    const url = URL.createObjectURL(new Blob([header + body], { type: "text/csv" }));
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "case-members.csv";
    anchor.click();
    URL.revokeObjectURL(url);
  };

  const isAdmin = can("users:manage");

  return (
    <div className="w-full min-h-full bg-background text-primary p-4 sm:p-6 lg:p-8 flex flex-col gap-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold text-primary tracking-wide">
            Team Directory &amp; Access Control
          </h1>
          <p className="text-xs text-muted mt-1">
            Invite by email, switch roles, and revoke access. Revoking removes
            the account and all of its sessions — a return needs a new
            invitation.
          </p>
        </div>

        <div className="flex w-full flex-col gap-2 sm:w-auto sm:flex-row sm:items-center sm:gap-2.5">
          <button
            type="button"
            onClick={exportCsv}
            className="inline-flex min-h-11 w-full items-center justify-center gap-1.5 px-3 py-2 rounded-lg border border-subtle bg-surface hover:bg-surface-hover text-xs font-medium text-secondary transition-colors sm:w-auto"
          >
            <FiDownloadCloud className="w-3.5 h-3.5 text-muted" />
            <span>Export CSV</span>
          </button>
          {isAdmin && (
            <button
              type="button"
              onClick={() => setInviteOpen(true)}
              data-tour="operators-invite"
              className="inline-flex min-h-11 w-full items-center justify-center gap-1.5 px-3.5 py-2 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast font-semibold text-xs transition-colors shadow-sm shadow-accent-primary/40 sm:w-auto"
            >
              <FiUserPlus className="w-4 h-4 stroke-[2.5]" />
              <span>Invite Member</span>
            </button>
          )}
        </div>
      </div>

      {error && (
        <div className="rounded-lg border border-danger/30 bg-danger/10 px-4 py-3 text-xs text-danger">
          {error}
        </div>
      )}
      {notice && (
        <div className="rounded-lg border border-success/30 bg-success/10 px-4 py-3 text-xs text-success">
          {notice}
        </div>
      )}
      {!isAdmin && (
        <div className="rounded-lg border border-warning/30 bg-warning/10 px-4 py-3 text-xs text-warning">
          Only an admin can invite, re-role or remove members.
        </div>
      )}

      <div data-tour="operators-directory">
        <EmployeeStats employees={employees} />
      </div>

      <div className="flex flex-col sm:flex-row items-center justify-between gap-3 bg-surface border border-subtle p-3 rounded-xl">
        <div className="relative w-full sm:w-80">
          <FiSearch className="absolute left-3 top-1/2 -translate-y-1/2 text-faint w-4 h-4" />
          <input
            type="text"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="Search by name, email, or ID…"
            className="w-full bg-background border border-subtle rounded-lg pl-9 pr-3 py-1.5 text-xs text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary/50"
          />
        </div>

        <div className="flex w-full items-center gap-2 sm:w-auto">
          <div className="flex items-center gap-1.5 text-xs text-muted">
            <FiFilter className="w-3.5 h-3.5 text-accent-primary" />
            <span>Filter Role:</span>
          </div>
          <Select
            value={roleFilter}
            onChange={setRoleFilter}
            ariaLabel="Filter by role"
            className="min-w-0 flex-1 sm:w-40 sm:flex-none"
            options={[
              { value: "all", label: "All Roles" },
              { value: "admin", label: "Admins" },
              { value: "staff", label: "Staff" },
              { value: "auditor", label: "Auditors" },
            ]}
          />
        </div>
      </div>

      {loading && members.length === 0 ? (
        <p className="text-xs text-muted">Loading members…</p>
      ) : (
        <EmployeeList
          employees={filteredEmployees}
          onEditRole={
            isAdmin
              ? (employee) => {
                  const source = members.find((entry) => entry.id === employee.id);
                  if (!source || source.status === "pending") return;
                  setRoleTarget(source);
                  setRoleDraft(source.role === "auditor" ? "auditor" : "operator");
                }
              : undefined
          }
          onRemoveEmployee={
            isAdmin
              ? (id) => {
                  const source = members.find((entry) => entry.id === id);
                  if (source && source.status !== "pending") setRevokeTarget(source);
                }
              : undefined
          }
          onWithdrawInvite={
            isAdmin
              ? (employee) => {
                  const source = members.find((entry) => entry.id === employee.id);
                  if (source && source.status === "pending") setWithdrawTarget(source);
                }
              : undefined
          }
        />
      )}

      {inviteOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm p-4">
          <div className="bg-surface border border-subtle rounded-2xl w-[calc(100vw-2rem)] max-w-md max-h-[90dvh] flex flex-col shadow-2xl overflow-hidden">
            <div className="p-4 border-b border-subtle flex items-center justify-between gap-2 shrink-0">
              <h3 className="text-sm font-semibold text-primary">Invite a member</h3>
              <button
                type="button"
                onClick={() => setInviteOpen(false)}
                className="inline-flex min-h-11 min-w-11 items-center justify-center rounded-lg text-muted hover:text-primary hover:bg-surface-hover"
                aria-label="Close invite"
              >
                <FiX className="w-4 h-4" />
              </button>
            </div>
            <div className="p-4 space-y-3 overflow-y-auto">
              <label className="block">
                <span className="text-[10px] font-bold uppercase tracking-wider text-muted">
                  Work email
                </span>
                <input
                  value={inviteEmail}
                  onChange={(event) => setInviteEmail(event.target.value)}
                  placeholder="farid.hakim@agency.gov.my"
                  className="mt-1 w-full bg-background border border-subtle rounded-lg px-3 py-2 text-xs text-primary focus:outline-none focus:border-accent-primary/50"
                />
              </label>
              <label className="block">
                <span className="text-[10px] font-bold uppercase tracking-wider text-muted">
                  Role
                </span>
                <Select
                  value={inviteRole}
                  onChange={(next) =>
                    setInviteRole(next as "operator" | "auditor")
                  }
                  ariaLabel="Role"
                  className="mt-1 w-full"
                  options={[
                    { value: "operator", label: "Operator — create, approve, run" },
                    { value: "auditor", label: "Auditor — read only" },
                  ]}
                />
              </label>
              <p className="text-[11px] text-faint leading-relaxed">
                We email a single-use magic link from the CASE system account. It
                expires in 2 hours. The person stays <strong>Pending</strong> until
                they accept; only then does presence tracking start.
              </p>
              <div className="flex flex-col-reverse gap-2 pt-1 sm:flex-row sm:justify-end">
                <button
                  type="button"
                  onClick={() => setInviteOpen(false)}
                  className="inline-flex min-h-11 w-full sm:w-auto items-center justify-center px-3 py-2 rounded-lg border border-strong text-xs text-secondary hover:bg-surface-hover"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={() => void handleInvite()}
                  disabled={busy || !inviteEmail.includes("@")}
                  className="inline-flex min-h-11 w-full sm:w-auto items-center justify-center px-3.5 py-2 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast text-xs font-semibold disabled:opacity-50"
                >
                  {busy ? "Sending…" : "Send invitation"}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {roleTarget && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm p-4">
          <div className="bg-surface border border-subtle rounded-2xl w-[calc(100vw-2rem)] max-w-sm max-h-[90dvh] overflow-y-auto shadow-2xl p-5 space-y-3">
            <h3 className="text-sm font-semibold text-primary">
              Change role — {roleTarget.displayName}
            </h3>
            <p className="text-[11px] text-muted">
              The very next request from this member is checked against the new
              role on the server.
            </p>
            <div className="space-y-2">
              {(["operator", "auditor"] as const).map((role) => (
                <button
                  key={role}
                  type="button"
                  onClick={() => setRoleDraft(role)}
                  className={`w-full text-left px-3 py-2 rounded-lg border text-xs ${
                    roleDraft === role
                      ? "border-accent-primary/50 bg-accent-primary/10 text-primary"
                      : "border-subtle text-secondary hover:bg-surface-hover"
                  }`}
                >
                  <span className="font-semibold capitalize">{role}</span>
                  <span className="block text-[10px] text-muted mt-0.5">
                    {role === "operator"
                      ? "Create, edit, approve templates and run workflows."
                      : "Read-only over templates, runs and documents."}
                  </span>
                </button>
              ))}
            </div>
            {caller?.role === "admin" && roleTarget.role === "admin" && (
              <p className="text-[11px] text-warning">
                Admin roles are provisioned outside this module.
              </p>
            )}
            <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
              <button
                type="button"
                onClick={() => setRoleTarget(null)}
                className="inline-flex min-h-11 w-full sm:w-auto items-center justify-center px-3 py-2 rounded-lg border border-strong text-xs text-secondary hover:bg-surface-hover"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={() => void handleSaveRole()}
                disabled={busy}
                className="inline-flex min-h-11 w-full sm:w-auto items-center justify-center px-3.5 py-2 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast text-xs font-semibold disabled:opacity-50"
              >
                Save role
              </button>
            </div>
          </div>
        </div>
      )}

      <ConfirmModal
        isOpen={withdrawTarget !== null}
        title="Withdraw invitation"
        message={`Withdraw the pending invitation for ${withdrawTarget?.email ?? "this address"}? The magic link stops working immediately. You can invite them again later.`}
        confirmLabel="Withdraw invite"
        cancelLabel="Keep invitation"
        variant="warning"
        onConfirm={() => void handleWithdraw()}
        onCancel={() => setWithdrawTarget(null)}
      />

      <ConfirmModal
        isOpen={revokeTarget !== null}
        title="Revoke access"
        message={`Revoke ${revokeTarget?.displayName ?? "this member"}'s access permanently? Their login, Google link and sessions are destroyed and they drop to 401 on the next request. They can only come back through a brand-new invitation.`}
        confirmLabel="Revoke access"
        cancelLabel="Cancel"
        variant="danger"
        onConfirm={() => void handleDelete()}
        onCancel={() => setRevokeTarget(null)}
      />
    </div>
  );
};

export default EmployeeView;
