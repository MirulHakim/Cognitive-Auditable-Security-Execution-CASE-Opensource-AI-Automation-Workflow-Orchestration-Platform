import React, { useEffect, useMemo, useState } from "react";
import {
  FiAlertCircle,
  FiCheckCircle,
  FiFilter,
  FiPlus,
  FiRefreshCw,
  FiSend,
  FiShield,
  FiTrash2,
  FiUser,
  FiUsers,
  FiXCircle,
} from "react-icons/fi";
import ConfirmModal from "../../components/ConfirmModal";
import { Select } from "../../components/Select";
import { useSectionTour } from "../../components/tour/useTour";
import { TOUR_SECTIONS, WHITELIST_TOUR } from "../../components/tour/tourSteps";
import {
  createWhitelistEntry,
  deleteWhitelistEntry,
  errorMessage,
  listWhitelist,
  testWhitelistIngress,
} from "../../api/client";
import type {
  IngressTestResult,
  WhitelistChannel,
  WhitelistEntry,
  WhitelistMatchType,
  WhitelistScope,
} from "../../api/types";

type Tab = "personal" | "workspace";

const CHANNEL_LABEL: Record<WhitelistChannel, string> = {
  GMAIL: "Gmail",
  TELEGRAM: "Telegram",
};

function formatDate(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleDateString();
}

function resultLabel(result: IngressTestResult): string {
  if (!result.allowed) return "Blocked — Not Whitelisted";
  return result.matchedScope === "PERSONAL"
    ? "Allowed via Personal Rule"
    : "Allowed via Workspace Rule";
}

// UI-REGION: Whitelist — layered ingress rules (personal + workspace) and a
// dry-run simulator. Both layers render with the shared theme tokens; the
// server is the authority on every rule change.
const WhitelistView: React.FC = () => {
  useSectionTour(TOUR_SECTIONS.whitelist, WHITELIST_TOUR);
  const [entries, setEntries] = useState<WhitelistEntry[]>([]);
  const [canManageWorkspace, setCanManageWorkspace] = useState(false);
  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const [tab, setTab] = useState<Tab>("personal");

  // Simulator
  const [testChannel, setTestChannel] = useState<WhitelistChannel>("GMAIL");
  const [testSender, setTestSender] = useState("");
  const [testResult, setTestResult] = useState<IngressTestResult | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [testing, setTesting] = useState(false);

  // Deletion
  const [entryToDelete, setEntryToDelete] = useState<WhitelistEntry | null>(null);
  const [deleting, setDeleting] = useState(false);

  useEffect(() => {
    let cancelled = false;
    listWhitelist()
      .then((payload) => {
        if (cancelled) return;
        setEntries([...payload.workspaceEntries, ...payload.personalEntries]);
        setCanManageWorkspace(payload.canManageWorkspace);
        setLoadError(null);
      })
      .catch((error) => {
        if (!cancelled) setLoadError(errorMessage(error));
      })
      .finally(() => {
        if (!cancelled) setIsLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [reloadKey]);

  const personalEntries = useMemo(
    () => entries.filter((entry) => entry.scope === "PERSONAL"),
    [entries],
  );
  const workspaceEntries = useMemo(
    () => entries.filter((entry) => entry.scope === "WORKSPACE"),
    [entries],
  );

  const retryLoad = () => {
    setIsLoading(true);
    setReloadKey((key) => key + 1);
  };

  const handleCreated = (entry: WhitelistEntry) => {
    setEntries((previous) => [entry, ...previous]);
    setActionError(null);
  };

  const runTest = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!testSender.trim() || testing) return;
    setTesting(true);
    setTestError(null);
    setTestResult(null);
    try {
      setTestResult(await testWhitelistIngress(testChannel, testSender.trim()));
    } catch (error) {
      setTestError(errorMessage(error));
    } finally {
      setTesting(false);
    }
  };

  const confirmDelete = async () => {
    if (!entryToDelete || deleting) return;
    const target = entryToDelete;
    setDeleting(true);
    setActionError(null);
    try {
      await deleteWhitelistEntry(target.id);
      setEntries((previous) => previous.filter((entry) => entry.id !== target.id));
      setEntryToDelete(null);
    } catch (error) {
      setActionError(errorMessage(error));
      setEntryToDelete(null);
    } finally {
      setDeleting(false);
    }
  };

  const visibleEntries = tab === "personal" ? personalEntries : workspaceEntries;

  return (
    <div className="p-4 sm:p-6 lg:p-8 space-y-6 max-w-6xl mx-auto w-full text-primary">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-lg font-bold tracking-tight sm:text-xl">
              Ingress Whitelist
            </h1>
            <span className="inline-flex items-center gap-1 rounded-full border border-accent-primary/20 bg-accent-primary/10 px-2.5 py-0.5 text-[10px] font-mono font-medium text-accent-primary">
              <FiShield className="h-3 w-3" />
              Layered
            </span>
          </div>
          <p className="mt-1 text-xs text-muted">
            Only listed Gmail senders and Telegram chats can trigger workflows.
            Workspace rules apply to everyone; personal rules apply to you alone.
          </p>
        </div>
      </div>

      {loadError && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-danger/20 bg-danger/10 px-4 py-3 text-xs"
        >
          <span className="flex items-center gap-2 text-danger">
            <FiAlertCircle className="h-4 w-4 shrink-0" />
            {loadError}
          </span>
          <button
            type="button"
            onClick={retryLoad}
            className="inline-flex min-h-11 items-center gap-1.5 rounded-lg border border-danger/20 px-3 text-danger hover:bg-danger/10"
          >
            <FiRefreshCw className="h-3 w-3" />
            Retry
          </button>
        </div>
      )}

      {actionError && (
        <div
          role="alert"
          className="flex items-center gap-2 rounded-xl border border-danger/20 bg-danger/10 px-4 py-3 text-xs text-danger"
        >
          <FiAlertCircle className="h-4 w-4 shrink-0" />
          {actionError}
        </div>
      )}

      {/* Test Sender simulator */}
      <section
        data-tour="whitelist-test"
        className="rounded-xl border border-subtle bg-surface p-4 shadow-sm sm:p-5"
      >
        <div className="flex items-center gap-2.5">
          <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-accent-primary/20 bg-accent-primary/10 text-accent-primary">
            <FiFilter className="h-4 w-4" />
          </div>
          <div className="min-w-0">
            <h2 className="text-sm font-semibold">Test Sender</h2>
            <p className="text-[11px] text-muted">
              Check a sender against the workspace layer and your personal layer.
            </p>
          </div>
        </div>

        <form
          onSubmit={runTest}
          className="mt-4 flex flex-col gap-3 sm:flex-row sm:items-end"
        >
          <div className="flex gap-2">
            {(["GMAIL", "TELEGRAM"] as WhitelistChannel[]).map((channel) => (
              <button
                key={channel}
                type="button"
                aria-pressed={testChannel === channel}
                onClick={() => {
                  setTestChannel(channel);
                  setTestResult(null);
                  setTestError(null);
                }}
                className={`min-h-11 flex-1 rounded-lg border px-3 text-xs font-semibold transition-colors sm:flex-none ${
                  testChannel === channel
                    ? "border-accent-primary/30 bg-accent-primary/10 text-accent-primary"
                    : "border-subtle bg-background text-muted hover:text-secondary"
                }`}
              >
                {CHANNEL_LABEL[channel]}
              </button>
            ))}
          </div>

          <div className="min-w-0 flex-1">
            <label
              htmlFor="test-sender"
              className="mb-1 block text-[11px] font-medium text-muted"
            >
              {testChannel === "GMAIL" ? "Sender email" : "Chat ID or @username"}
            </label>
            <input
              id="test-sender"
              type="text"
              value={testSender}
              onChange={(event) => {
                setTestSender(event.target.value);
                setTestResult(null);
                setTestError(null);
              }}
              placeholder={
                testChannel === "GMAIL"
                  ? "finance@company.com"
                  : "123456789 or @ops_bot"
              }
              autoComplete="off"
              className="min-h-11 w-full rounded-lg border border-subtle bg-background px-3 text-sm text-primary placeholder:text-faint focus:border-accent-primary/40 focus:outline-none focus:ring-1 focus:ring-accent-primary/30"
            />
          </div>

          <button
            type="submit"
            disabled={testing || !testSender.trim()}
            className="inline-flex min-h-11 items-center justify-center gap-2 rounded-lg bg-accent-primary px-4 text-sm font-semibold text-accent-contrast transition-colors hover:bg-accent-primary-hover disabled:cursor-not-allowed disabled:opacity-50"
          >
            <FiSend className="h-4 w-4" />
            {testing ? "Testing…" : "Test Ingress"}
          </button>
        </form>

        <div aria-live="polite" className="mt-3">
          {testError && (
            <p className="text-xs text-danger">{testError}</p>
          )}
          {testResult && (
            <div
              className={`flex flex-wrap items-center gap-2 rounded-lg border px-3 py-2.5 text-xs font-medium ${
                testResult.allowed
                  ? "border-success/20 bg-success/10 text-success"
                  : "border-danger/20 bg-danger/10 text-danger"
              }`}
            >
              {testResult.allowed ? (
                <FiCheckCircle className="h-4 w-4 shrink-0" />
              ) : (
                <FiXCircle className="h-4 w-4 shrink-0" />
              )}
              <span className="min-w-0 break-words">{resultLabel(testResult)}</span>
              <span className="font-mono text-[10px] opacity-70">
                {testResult.reasonCode}
              </span>
            </div>
          )}
        </div>
      </section>

      {/* Tabs */}
      <div
        role="tablist"
        aria-label="Whitelist layer"
        data-tour="whitelist-layers"
        className="grid grid-cols-1 gap-2 sm:grid-cols-2"
      >
        <button
          type="button"
          role="tab"
          aria-selected={tab === "personal"}
          onClick={() => setTab("personal")}
          className={`flex min-h-11 items-center justify-center gap-2 rounded-lg border px-3 text-sm font-medium transition-colors ${
            tab === "personal"
              ? "border-accent-primary/30 bg-surface text-primary"
              : "border-transparent bg-surface/60 text-muted hover:text-secondary"
          }`}
        >
          <FiUser className="h-4 w-4" />
          My Personal Whitelist
          <span className="rounded-full bg-surface-sunken px-2 py-0.5 text-[10px] font-mono">
            {personalEntries.length}
          </span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === "workspace"}
          onClick={() => setTab("workspace")}
          className={`flex min-h-11 items-center justify-center gap-2 rounded-lg border px-3 text-sm font-medium transition-colors ${
            tab === "workspace"
              ? "border-accent-primary/30 bg-surface text-primary"
              : "border-transparent bg-surface/60 text-muted hover:text-secondary"
          }`}
        >
          <FiUsers className="h-4 w-4" />
          General Workspace
          <span className="rounded-full bg-surface-sunken px-2 py-0.5 text-[10px] font-mono">
            {workspaceEntries.length}
          </span>
        </button>
      </div>

      <section className="space-y-4">
        {tab === "workspace" && !canManageWorkspace && (
          <div className="flex items-start gap-2.5 rounded-xl border border-subtle bg-surface px-4 py-3 text-xs">
            <FiShield className="mt-0.5 h-4 w-4 shrink-0 text-accent-primary" />
            <div>
              <p className="font-semibold text-primary">
                Managed by Workspace Administrators
              </p>
              <p className="mt-0.5 text-muted">
                You can inspect these organisation-wide rules. Only an
                administrator can add or remove them.
              </p>
            </div>
          </div>
        )}

        {tab === "personal" && (
          <AddRuleForm scope="PERSONAL" onCreated={handleCreated} />
        )}

        {tab === "workspace" && canManageWorkspace && (
          <AddRuleForm scope="WORKSPACE" onCreated={handleCreated} />
        )}

        {isLoading && entries.length === 0 ? (
          <div className="space-y-3">
            {[0, 1].map((index) => (
              <div
                key={index}
                className="h-20 animate-pulse rounded-xl border border-subtle bg-surface"
              />
            ))}
          </div>
        ) : visibleEntries.length === 0 ? (
          <div
            data-tour="whitelist-empty"
            className="rounded-xl border border-dashed border-subtle bg-surface/60 px-4 py-10 text-center"
          >
            <FiShield className="mx-auto h-6 w-6 text-faint" />
            <p className="mt-2 text-sm font-medium text-primary">
              {tab === "personal"
                ? "No personal rules yet"
                : "No workspace rules yet"}
            </p>
            <p className="mt-1 text-xs text-muted">
              {tab === "personal"
                ? "Add the Gmail addresses or Telegram chats that may trigger your workflows."
                : canManageWorkspace
                  ? "Add organisation-wide senders or domains every operator can rely on."
                  : "No organisation-wide sender or domain is allowed yet."}
            </p>
            {tab === "personal" && (
              <button
                type="button"
                onClick={() => {
                  document
                    .querySelector<HTMLInputElement>("[data-whitelist-identifier]")
                    ?.focus();
                }}
                className="mt-3 inline-flex min-h-11 items-center justify-center rounded-lg bg-accent-primary px-3.5 text-xs font-semibold text-accent-contrast hover:bg-accent-primary-hover"
              >
                Add your first rule
              </button>
            )}
          </div>
        ) : (
          <ul className="space-y-3">
            {visibleEntries.map((entry) => (
              <li
                key={entry.id}
                className="flex flex-col gap-3 rounded-xl border border-subtle bg-surface p-4 shadow-sm sm:flex-row sm:items-center sm:justify-between"
              >
                <div className="min-w-0 space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span
                      className={`rounded-full border px-2 py-0.5 text-[10px] font-mono font-medium ${
                        entry.channel === "GMAIL"
                          ? "border-accent-primary/20 bg-accent-primary/10 text-accent-primary"
                          : "border-subtle bg-surface-sunken text-secondary"
                      }`}
                    >
                      {CHANNEL_LABEL[entry.channel]}
                    </span>
                    <span className="rounded-full bg-surface-sunken px-2 py-0.5 text-[10px] font-mono text-muted">
                      {entry.matchType === "DOMAIN" ? "DOMAIN" : "EXACT"}
                    </span>
                    {entry.label && (
                      <span className="truncate text-[11px] text-muted">
                        {entry.label}
                      </span>
                    )}
                  </div>
                  <p className="min-w-0 break-all font-mono text-sm text-primary">
                    {entry.identifier}
                  </p>
                  <p className="text-[10px] text-faint">
                    Added {formatDate(entry.createdAt)}
                  </p>
                </div>

                <button
                  type="button"
                  onClick={() => setEntryToDelete(entry)}
                  className="inline-flex min-h-11 w-full shrink-0 items-center justify-center gap-1.5 rounded-lg border border-danger/20 px-3 text-xs font-medium text-danger transition-colors hover:bg-danger/10 sm:w-auto"
                >
                  <FiTrash2 className="h-3.5 w-3.5" />
                  Remove
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>

      <ConfirmModal
        isOpen={entryToDelete !== null}
        title="Remove whitelist rule"
        message={
          entryToDelete
            ? `${entryToDelete.identifier} will no longer be able to trigger workflows through this ${
                entryToDelete.scope === "WORKSPACE" ? "workspace" : "personal"
              } rule.`
            : ""
        }
        confirmLabel={deleting ? "Removing…" : "Remove"}
        cancelLabel="Keep Rule"
        variant="danger"
        onConfirm={() => void confirmDelete()}
        onCancel={() => {
          if (!deleting) setEntryToDelete(null);
        }}
      />
    </div>
  );
};

/* ------------------------------------------------------------------ */
/* Add rule form                                                       */
/* ------------------------------------------------------------------ */

interface AddRuleFormProps {
  scope: WhitelistScope;
  onCreated: (entry: WhitelistEntry) => void;
}

/**
 * A starting label, taken only from what the user typed.
 * Telegram: the @username. Gmail: the local part. A numeric chat id has no
 * readable name, so it gets no suggestion.
 */
// Exported for tests.
// eslint-disable-next-line react-refresh/only-export-components
export function suggestLabel(
  channel: WhitelistChannel,
  matchType: WhitelistMatchType,
  identifier: string,
): string {
  const text = identifier.trim();
  if (!text) return "";
  if (channel === "TELEGRAM") {
    if (text.startsWith("@")) return text;
    if (/^\d+$/.test(text)) return "";
    return `@${text}`;
  }
  if (matchType === "DOMAIN") return text.replace(/^@/, "");
  return text.split("@")[0].trim();
}

const AddRuleForm: React.FC<AddRuleFormProps> = ({ scope, onCreated }) => {
  const [channel, setChannel] = useState<WhitelistChannel>("GMAIL");
  const [matchType, setMatchType] = useState<WhitelistMatchType>("EXACT");
  const [identifier, setIdentifier] = useState("");
  const [label, setLabel] = useState("");
  // Once the user types in the label field, suggestions stop for this rule.
  const [labelEdited, setLabelEdited] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const effectiveMatchType: WhitelistMatchType =
    channel === "TELEGRAM" ? "EXACT" : matchType;

  const suggestedLabel = suggestLabel(channel, effectiveMatchType, identifier);

  /** Fill the label from the identifier only while the user has not edited it. */
  const applySuggestion = (
    nextChannel: WhitelistChannel,
    nextMatchType: WhitelistMatchType,
    nextIdentifier: string,
  ) => {
    if (labelEdited) return;
    setLabel(suggestLabel(nextChannel, nextMatchType, nextIdentifier));
  };

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (saving) return;
    if (!identifier.trim()) {
      setError("Enter a sender or domain first.");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const entry = await createWhitelistEntry({
        scope,
        channel,
        matchType: effectiveMatchType,
        identifier: identifier.trim(),
        ...(label.trim() ? { label: label.trim() } : {}),
      });
      onCreated(entry);
      setIdentifier("");
      setLabel("");
      setLabelEdited(false);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setSaving(false);
    }
  };

  return (
    <form
      onSubmit={submit}
      className="space-y-3 rounded-xl border border-subtle bg-surface p-4 shadow-sm sm:p-5"
    >
      <div className="flex items-center gap-2">
        <div className="flex h-7 w-7 items-center justify-center rounded-lg border border-accent-primary/20 bg-accent-primary/10 text-accent-primary">
          <FiPlus className="h-3.5 w-3.5" />
        </div>
        <h2 className="text-sm font-semibold">
          {scope === "PERSONAL" ? "Add to my whitelist" : "Add to workspace whitelist"}
        </h2>
      </div>

      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div>
          <label
            htmlFor={`${scope}-channel`}
            className="mb-1 block text-[11px] font-medium text-muted"
          >
            Channel
          </label>
          <Select
            id={`${scope}-channel`}
            value={channel}
            onChange={(next) => {
              const nextChannel = next as WhitelistChannel;
              const nextMatchType = nextChannel === "TELEGRAM" ? "EXACT" : matchType;
              setChannel(nextChannel);
              setMatchType(nextMatchType);
              applySuggestion(nextChannel, nextMatchType, identifier);
              setError(null);
            }}
            className="w-full"
            options={[
              { value: "GMAIL", label: "Gmail" },
              { value: "TELEGRAM", label: "Telegram" },
            ]}
          />
        </div>

        <div>
          <label
            htmlFor={`${scope}-match`}
            className="mb-1 block text-[11px] font-medium text-muted"
          >
            Match type
          </label>
          <Select
            id={`${scope}-match`}
            value={effectiveMatchType}
            disabled={channel === "TELEGRAM"}
            onChange={(next) => {
              const nextMatchType = next as WhitelistMatchType;
              setMatchType(nextMatchType);
              applySuggestion(channel, nextMatchType, identifier);
              setError(null);
            }}
            ariaLabel="Match type"
            className="w-full"
            options={
              channel === "GMAIL"
                ? [
                    { value: "EXACT", label: "Exact sender" },
                    { value: "DOMAIN", label: "Domain" },
                  ]
                : [{ value: "EXACT", label: "Exact sender" }]
            }
          />
        </div>
      </div>

      <div>
        <label
          htmlFor={`${scope}-identifier`}
          className="mb-1 block text-[11px] font-medium text-muted"
        >
          {channel === "TELEGRAM"
            ? "Chat ID or username"
            : effectiveMatchType === "DOMAIN"
              ? "Gmail domain"
              : "Gmail address"}
        </label>
        <input
          id={`${scope}-identifier`}
          type="text"
          data-whitelist-identifier
          value={identifier}
          onChange={(event) => {
            setIdentifier(event.target.value);
            applySuggestion(channel, effectiveMatchType, event.target.value);
            setError(null);
          }}
          placeholder={
            channel === "TELEGRAM"
              ? "123456789 or @ops_bot"
              : effectiveMatchType === "DOMAIN"
                ? "@company.com"
                : "finance@company.com"
          }
          autoComplete="off"
          className="min-h-11 w-full rounded-lg border border-subtle bg-background px-3 font-mono text-sm text-primary placeholder:font-sans placeholder:text-faint focus:border-accent-primary/40 focus:outline-none focus:ring-1 focus:ring-accent-primary/30"
        />
      </div>

      <div>
        <label
          htmlFor={`${scope}-label`}
          className="mb-1 block text-[11px] font-medium text-muted"
        >
          Label <span className="text-faint">(optional)</span>
        </label>
        <input
          id={`${scope}-label`}
          type="text"
          maxLength={128}
          value={label}
          onChange={(event) => {
            setLabel(event.target.value);
            setLabelEdited(true);
          }}
          placeholder={suggestedLabel || "Finance Team"}
          className="min-h-11 w-full rounded-lg border border-subtle bg-background px-3 text-sm text-primary placeholder:text-faint focus:border-accent-primary/40 focus:outline-none focus:ring-1 focus:ring-accent-primary/30"
        />
        {!labelEdited && label && (
          <p className="mt-1 text-[10px] text-faint">
            Suggested from the sender. You can change it.
          </p>
        )}
      </div>

      {error && (
        <p role="alert" className="text-xs text-danger">
          {error}
        </p>
      )}

      <button
        type="submit"
        disabled={saving || !identifier.trim()}
        className="inline-flex min-h-11 w-full items-center justify-center gap-2 rounded-lg bg-accent-primary px-4 text-sm font-semibold text-accent-contrast transition-colors hover:bg-accent-primary-hover disabled:cursor-not-allowed disabled:opacity-50 sm:w-auto"
      >
        <FiPlus className="h-4 w-4" />
        {saving ? "Adding…" : "Add Rule"}
      </button>
    </form>
  );
};

export default WhitelistView;
