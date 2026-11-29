import React, { useEffect, useState } from "react";
import {
  FiAlertCircle,
  FiCheck,
  FiLock,
  FiMail,
  FiSave,
  FiServer,
  FiWifi,
} from "react-icons/fi";
import {
  errorMessage,
  getSetupStatus,
  testOllama,
  updateWorkspaceSettings,
} from "../../api/client";
import type { SetupStatus } from "../../api/types";

/**
 * Admin-only workspace settings. The setup wizard writes this row first; this
 * card is the \"change it later\" surface. Secrets are write-only: the card shows
 * whether one exists, never the value.
 */
export const WorkspaceSettingsCard: React.FC = () => {
  const [status, setStatus] = useState<SetupStatus | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [model, setModel] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [smtpUser, setSmtpUser] = useState("");
  const [smtpPassword, setSmtpPassword] = useState("");
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [testing, setTesting] = useState(false);
  const [testMessage, setTestMessage] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    getSetupStatus()
      .then((loaded) => {
        if (cancelled) return;
        setStatus(loaded);
        setName(loaded.workspaceName);
        setBaseUrl(loaded.ollamaBaseUrl);
        setModel(loaded.ollamaModel);
      })
      .catch((caught) => {
        if (!cancelled) setLoadError(errorMessage(caught));
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const handleTest = async () => {
    if (testing) return;
    setTesting(true);
    setTestMessage(null);
    setError(null);
    try {
      const result = await testOllama(baseUrl.trim(), apiKey.trim() || undefined);
      setTestMessage(
        `Connected — ${result.models.length} model${result.models.length === 1 ? "" : "s"} available.`,
      );
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setTesting(false);
    }
  };

  const handleSave = async (event: React.FormEvent) => {
    event.preventDefault();
    if (saving) return;
    if (!name.trim() || !baseUrl.trim() || !model.trim()) {
      setError("Workspace name, Ollama URL and model are required.");
      return;
    }
    if ((smtpUser.trim() && !smtpPassword.trim()) || (!smtpUser.trim() && smtpPassword.trim())) {
      setError("Enter both the platform email and its app password to change the mailbox.");
      return;
    }
    setSaving(true);
    setError(null);
    setSaved(false);
    try {
      const next = await updateWorkspaceSettings({
        workspaceName: name.trim(),
        ollamaBaseUrl: baseUrl.trim(),
        ollamaModel: model.trim(),
        ...(apiKey.trim() ? { ollamaApiKey: apiKey.trim() } : {}),
        ...(smtpUser.trim() && smtpPassword.trim()
          ? { smtpUser: smtpUser.trim(), smtpAppPassword: smtpPassword.trim() }
          : {}),
      });
      setStatus(next);
      setName(next.workspaceName);
      setBaseUrl(next.ollamaBaseUrl);
      setModel(next.ollamaModel);
      setApiKey("");
      setSmtpUser("");
      setSmtpPassword("");
      setSaved(true);
      window.setTimeout(() => setSaved(false), 2500);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="bg-surface border border-subtle rounded-xl p-5 shadow-sm">
      <div className="flex items-center gap-2.5 pb-4 border-b border-subtle">
        <div className="w-8 h-8 rounded-lg bg-accent-primary/10 border border-accent-primary/20 text-accent-primary flex items-center justify-center">
          <FiServer className="w-4 h-4" />
        </div>
        <div className="min-w-0">
          <h3 className="text-sm font-semibold text-primary">
            Workspace &amp; System Settings
          </h3>
          <p className="text-[11px] text-muted">
            Workspace identity, the Ollama endpoint and the platform invitation mailbox.
          </p>
        </div>
      </div>

      {loadError && (
        <div className="mt-4 flex items-start gap-2 rounded-lg border border-danger/25 bg-danger/10 px-3 py-2.5 text-[11px] text-danger">
          <FiAlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>{loadError}</span>
        </div>
      )}

      {!status && !loadError && (
        <p className="mt-4 text-[11px] text-muted">Loading workspace settings…</p>
      )}

      {status && (
        <form onSubmit={handleSave} className="mt-4 space-y-4 text-xs">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <label className="block">
              <span className="mb-1 block font-medium text-secondary">Workspace name</span>
              <input
                type="text"
                value={name}
                onChange={(event) => setName(event.target.value)}
                maxLength={120}
                className="w-full bg-background border border-subtle rounded-lg px-3 py-2 text-primary focus:outline-none focus:border-accent-primary/50"
              />
            </label>
            <div>
              <span className="mb-1 block font-medium text-secondary">workspace_id (UUID)</span>
              <div className="w-full bg-surface-sunken/60 border border-subtle rounded-lg px-3 py-2 font-mono text-[10px] text-secondary truncate">
                {status.workspaceId}
              </div>
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <label className="block sm:col-span-2">
              <span className="mb-1 block font-medium text-secondary">Ollama base URL</span>
              <input
                type="url"
                value={baseUrl}
                onChange={(event) => setBaseUrl(event.target.value)}
                placeholder="http://127.0.0.1:11434"
                className="w-full bg-background border border-subtle rounded-lg px-3 py-2 font-mono text-[11px] text-primary focus:outline-none focus:border-accent-primary/50"
              />
            </label>
            <label className="block">
              <span className="mb-1 block font-medium text-secondary">Model</span>
              <input
                type="text"
                value={model}
                onChange={(event) => setModel(event.target.value)}
                placeholder="qwen3.5:9b"
                className="w-full bg-background border border-subtle rounded-lg px-3 py-2 font-mono text-[11px] text-primary focus:outline-none focus:border-accent-primary/50"
              />
            </label>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <label className="block">
              <span className="mb-1 flex items-center justify-between gap-2 font-medium text-secondary">
                <span>Ollama API token</span>
                {status.ollamaHasToken && (
                  <span className="inline-flex items-center gap-1 rounded-full border border-accent-primary/25 bg-accent-primary/10 px-2 py-0.5 text-[9px] font-semibold text-accent-primary">
                    <FiLock className="w-2.5 h-2.5" /> ENCRYPTED
                  </span>
                )}
              </span>
              <input
                type="password"
                value={apiKey}
                onChange={(event) => setApiKey(event.target.value)}
                autoComplete="new-password"
                placeholder={status.ollamaHasToken ? "Stored — enter a new token to replace" : "Optional"}
                className="w-full bg-background border border-subtle rounded-lg px-3 py-2 text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary/50"
              />
            </label>
            <div className="flex items-end">
              <button
                type="button"
                onClick={handleTest}
                disabled={testing}
                className="w-full inline-flex items-center justify-center gap-2 px-3.5 py-2 rounded-lg border border-strong bg-surface-hover/60 hover:bg-surface-hover text-secondary disabled:opacity-60 disabled:cursor-wait transition-colors font-medium"
              >
                {testing ? (
                  <>
                    <span className="w-3.5 h-3.5 border-2 border-strong border-t-accent-primary rounded-full animate-spin" />
                    Testing…
                  </>
                ) : (
                  <>
                    <FiWifi className="w-3.5 h-3.5 text-accent-primary" />
                    Test connection
                  </>
                )}
              </button>
            </div>
          </div>

          {testMessage && (
            <div className="flex items-start gap-2 rounded-lg border border-success/25 bg-success/10 px-2.5 py-2 text-[11px] text-success">
              <FiCheck className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span>{testMessage}</span>
            </div>
          )}

          <div className="pt-3 border-t border-subtle/80">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex min-w-0 items-center gap-2">
                <div className="w-7 h-7 rounded-lg bg-info/10 border border-info/20 text-info flex items-center justify-center">
                  <FiMail className="w-3.5 h-3.5" />
                </div>
                <div className="min-w-0">
                  <span className="block text-[11px] font-semibold text-primary">
                    Platform outbound email
                  </span>
                  <span className="block break-words text-[10px] text-muted">
                    {status.smtpConfigured
                      ? `Connected as ${status.smtpUserMasked ?? "a masked mailbox"}`
                      : "Not configured — invitation links are logged in development."}
                  </span>
                </div>
              </div>
              {status.smtpConfigured && (
                <span className="inline-flex items-center gap-1 rounded-full border border-success/25 bg-success/10 px-2 py-0.5 text-[9px] font-semibold text-success">
                  <FiLock className="w-2.5 h-2.5" /> AES-256-GCM
                </span>
              )}
            </div>

            <div className="mt-3 grid grid-cols-1 sm:grid-cols-2 gap-3">
              <label className="block">
                <span className="mb-1 block font-medium text-secondary">Platform email</span>
                <input
                  type="email"
                  value={smtpUser}
                  onChange={(event) => setSmtpUser(event.target.value)}
                  autoComplete="email"
                  placeholder="Leave blank to keep the current mailbox"
                  className="w-full bg-background border border-subtle rounded-lg px-3 py-2 text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary/50"
                />
              </label>
              <label className="block">
                <span className="mb-1 block font-medium text-secondary">
                  New Google App Password
                </span>
                <input
                  type="password"
                  value={smtpPassword}
                  onChange={(event) => setSmtpPassword(event.target.value)}
                  autoComplete="new-password"
                  placeholder="16 characters"
                  className="w-full bg-background border border-subtle rounded-lg px-3 py-2 font-mono text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary/50"
                />
              </label>
            </div>
            <p className="mt-1.5 text-[10px] leading-relaxed text-faint">
              Changing the mailbox requires both fields; CASE verifies the STARTTLS
              sign-in before replacing the stored secret.
            </p>
          </div>

          {error && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-lg border border-danger/25 bg-danger/10 px-2.5 py-2 text-[11px] leading-relaxed text-danger"
            >
              <FiAlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span>{error}</span>
            </div>
          )}

          <div className="flex pt-1 sm:justify-end">
            <button
              type="submit"
              disabled={saving}
              className="inline-flex min-h-11 w-full items-center justify-center gap-1.5 px-3.5 py-2 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast font-semibold transition-colors shadow-sm shadow-accent-primary/40 disabled:opacity-60 disabled:cursor-wait sm:w-auto"
            >
              {saved ? (
                <>
                  <FiCheck className="w-3.5 h-3.5" />
                  <span>Saved!</span>
                </>
              ) : (
                <>
                  <FiSave className="w-3.5 h-3.5" />
                  <span>{saving ? "Saving…" : "Save workspace settings"}</span>
                </>
              )}
            </button>
          </div>
        </form>
      )}
    </div>
  );
};

export default WorkspaceSettingsCard;
