import React, { useMemo, useState } from "react";
import type { IconType } from "react-icons";
import {
  FiAlertCircle,
  FiArrowRight,
  FiBox,
  FiCheck,
  FiChevronLeft,
  FiCpu,
  FiGlobe,
  FiLock,
  FiMail,
  FiServer,
} from "react-icons/fi";
import { completeSetup, errorMessage, testOllama } from "../../api/client";
import type { SetupStatus } from "../../api/types";

type SetupMode = "local" | "docker" | "custom";

const MODE_OPTIONS: Array<{
  id: SetupMode;
  title: string;
  subtitle: string;
  url: string | null;
  icon: IconType;
}> = [
  {
    id: "local",
    title: "Localhost",
    subtitle: "Ollama is running on this computer.",
    url: "http://127.0.0.1:11434",
    icon: FiCpu,
  },
  {
    id: "docker",
    title: "Docker container",
    subtitle: "CASE runs in Docker; Ollama runs on the host.",
    url: "http://host.docker.internal:11434",
    icon: FiBox,
  },
  {
    id: "custom",
    title: "Custom URL",
    subtitle: "Remote server or another container.",
    url: null,
    icon: FiGlobe,
  },
];

const STEPS = ["Workspace identity", "AI engine", "Outbound email"];

function Badge({ children }: { children: React.ReactNode }) {
  return (
    <span className="inline-flex items-center gap-1.5 rounded-full border border-accent-primary/25 bg-accent-primary/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wide text-accent-primary">
      <FiLock className="h-3 w-3" />
      {children}
    </span>
  );
}

export const SetupWizard: React.FC<{
  status: SetupStatus;
  onCompleted: (status: SetupStatus) => void;
}> = ({ status, onCompleted }) => {
  const [step, setStep] = useState(0);
  const [workspaceName, setWorkspaceName] = useState(
    status.workspaceName || "CASE Workspace",
  );
  const [mode, setMode] = useState<SetupMode>("local");
  const [customUrl, setCustomUrl] = useState("https://");
  const [apiKey, setApiKey] = useState("");
  const [model, setModel] = useState(status.ollamaModel || "qwen3.5:9b");
  const [models, setModels] = useState<string[]>([]);
  const [testing, setTesting] = useState(false);
  const [tested, setTested] = useState(false);
  const [smtpUser, setSmtpUser] = useState("");
  const [smtpPassword, setSmtpPassword] = useState("");
  const [skipSmtp, setSkipSmtp] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const baseUrl = useMemo(() => {
    const preset = MODE_OPTIONS.find((option) => option.id === mode)?.url;
    return (preset ?? customUrl).trim();
  }, [mode, customUrl]);

  const canContinue = workspaceName.trim().length > 0;
  const customUrlValid = mode !== "custom" || /^https?:\/\/.+/i.test(customUrl.trim());

  const chooseMode = (next: SetupMode) => {
    setMode(next);
    setTested(false);
    setModels([]);
    setError(null);
  };

  const handleTest = async () => {
    if (testing) return;
    if (!customUrlValid) {
      setError("Enter a full URL starting with http:// or https://.");
      return;
    }
    setTesting(true);
    setError(null);
    try {
      const result = await testOllama(baseUrl, apiKey.trim() || undefined);
      setModels(result.models);
      setTested(true);
      if (result.models.length > 0 && !result.models.includes(model)) {
        setModel(result.models[0]);
      }
    } catch (caught) {
      setTested(false);
      setModels([]);
      setError(errorMessage(caught));
    } finally {
      setTesting(false);
    }
  };

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (saving) return;
    if (step < 2) {
      if (step === 0 && !canContinue) {
        setError("Enter a name for this workspace.");
        return;
      }
      if (step === 1 && (!customUrlValid || !model.trim())) {
        setError(
          !customUrlValid
            ? "Enter a full URL starting with http:// or https://."
            : "Choose or enter an Ollama model.",
        );
        return;
      }
      setError(null);
      setStep((current) => current + 1);
      return;
    }

    if (!skipSmtp && !(smtpUser.trim() && smtpPassword.trim())) {
      setError("Enter both the platform email and its app password, or choose Skip for now.");
      return;
    }

    setSaving(true);
    setError(null);
    try {
      const next = await completeSetup({
        workspaceName: workspaceName.trim(),
        ollamaBaseUrl: baseUrl,
        ollamaModel: model.trim(),
        ...(apiKey.trim() ? { ollamaApiKey: apiKey.trim() } : {}),
        ...(skipSmtp
          ? { skipSmtp: true }
          : {
              smtpUser: smtpUser.trim(),
              smtpAppPassword: smtpPassword.trim(),
              skipSmtp: false,
            }),
      });
      onCompleted(next);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="min-h-dvh w-full overflow-x-hidden overflow-y-auto bg-background px-4 py-8 sm:py-10 text-primary">
      <div className="mx-auto w-full max-w-3xl">
        <div className="mb-7 text-center">
          <div className="mb-3 inline-flex h-12 w-12 items-center justify-center rounded-xl bg-accent-primary text-lg font-bold text-accent-contrast shadow-lg shadow-accent-primary/30">
            C
          </div>
          <h1 className="text-xl font-bold tracking-tight sm:text-2xl">Set up your workspace</h1>
          <p className="mx-auto mt-1.5 max-w-md text-xs leading-relaxed text-muted">
            You are the root administrator. Three short steps, then the dashboard opens.
            Secrets are verified live and sealed with AES-256-GCM before they are stored.
          </p>
        </div>

        <div className="mb-5">
          {/* Phones get a progress bar; the labelled chips do not fit 375px. */}
          <div className="mx-auto mb-3 h-1.5 w-full max-w-xs overflow-hidden rounded-full bg-surface-sunken sm:hidden">
            <div
              className="h-full rounded-full bg-accent-primary transition-all duration-200"
              style={{ width: `${((step + 1) / STEPS.length) * 100}%` }}
            />
          </div>
          <div className="flex items-center justify-center gap-1.5 sm:gap-2">
            {STEPS.map((label, index) => (
              <React.Fragment key={label}>
                <div
                  className={`flex min-h-11 items-center gap-2 rounded-full border px-2.5 text-[11px] font-medium sm:px-3 ${
                    index === step
                      ? "border-accent-primary/40 bg-accent-primary/10 text-accent-primary"
                      : index < step
                        ? "border-success/30 bg-success/10 text-success"
                        : "border-subtle bg-surface text-faint"
                  }`}
                >
                  <span className="font-mono text-[10px]">
                    {index < step ? <FiCheck className="h-3 w-3" /> : `0${index + 1}`}
                  </span>
                  <span className="hidden sm:inline">{label}</span>
                </div>
                {index < STEPS.length - 1 && <span className="h-px w-3 bg-strong sm:w-6" />}
              </React.Fragment>
            ))}
          </div>
        </div>

        <form
          onSubmit={handleSubmit}
          className="rounded-2xl border border-subtle bg-surface p-5 shadow-xl shadow-black/5 sm:p-8"
        >
          {step === 0 && (
            <div className="space-y-5">
              <div>
                <h2 className="text-sm font-semibold">Workspace identity</h2>
                <p className="mt-1 text-[11px] leading-relaxed text-muted">
                  Give this CASE installation a human name. The identifier underneath is
                  the UUID the audit trail records and never changes.
                </p>
              </div>
              <label className="block text-xs">
                <span className="mb-1.5 block font-medium text-secondary">Workspace name</span>
                <input
                  autoFocus
                  type="text"
                  value={workspaceName}
                  onChange={(event) => setWorkspaceName(event.target.value)}
                  placeholder="CASE Lab"
                  maxLength={120}
                  className="w-full rounded-lg border border-subtle bg-background px-3 py-2.5 text-sm text-primary placeholder:text-faint focus:border-accent-primary/60 focus:outline-none"
                />
                <span className="mt-1.5 block text-[11px] text-faint">
                  Shown in the dashboard, invitations and audit metadata.
                </span>
              </label>
              <div className="rounded-lg border border-subtle bg-surface-sunken/60 px-3 py-2.5">
                <span className="block text-[10px] font-semibold uppercase tracking-wide text-muted">
                  workspace_id · read-only
                </span>
                <code className="mt-1 block break-all font-mono text-[11px] text-secondary">
                  {status.workspaceId}
                </code>
              </div>
            </div>
          )}

          {step === 1 && (
            <div className="space-y-5">
              <div>
                <h2 className="text-sm font-semibold">AI engine (Ollama)</h2>
                <p className="mt-1 text-[11px] leading-relaxed text-muted">
                  Where does CASE reach Ollama? You can test the connection before saving
                  and pick from the installed models.
                </p>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                {MODE_OPTIONS.map((option) => {
                  const Icon = option.icon;
                  const active = mode === option.id;
                  return (
                    <button
                      key={option.id}
                      type="button"
                      onClick={() => chooseMode(option.id)}
                      aria-pressed={active}
                      className={`min-h-[88px] rounded-xl border p-3 text-left transition-colors ${
                        active
                          ? "border-accent-primary/50 bg-accent-primary/10"
                          : "border-subtle bg-background hover:border-strong"
                      }`}
                    >
                      <span
                        className={`mb-2 inline-flex h-7 w-7 items-center justify-center rounded-lg border ${
                          active
                            ? "border-accent-primary/30 bg-accent-primary/15 text-accent-primary"
                            : "border-subtle bg-surface text-muted"
                        }`}
                      >
                        <Icon className="h-3.5 w-3.5" />
                      </span>
                      <span className="block text-xs font-semibold text-primary">
                        {option.title}
                      </span>
                      <span className="mt-0.5 block text-[10px] leading-snug text-muted">
                        {option.subtitle}
                      </span>
                    </button>
                  );
                })}
              </div>

              {mode === "custom" && (
                <label className="block text-xs">
                  <span className="mb-1.5 block font-medium text-secondary">Ollama base URL</span>
                  <input
                    type="url"
                    value={customUrl}
                    onChange={(event) => setCustomUrl(event.target.value)}
                    placeholder="https://ollama.example.com"
                    className="w-full rounded-lg border border-subtle bg-background px-3 py-2.5 font-mono text-xs text-primary placeholder:text-faint focus:border-accent-primary/60 focus:outline-none"
                  />
                </label>
              )}

              <div className="flex flex-col gap-2 rounded-lg border border-subtle bg-surface-sunken/50 px-3 py-2.5 sm:flex-row sm:items-center sm:justify-between">
                <div className="min-w-0">
                  <span className="block text-[10px] font-semibold uppercase tracking-wide text-muted">
                    Endpoint
                  </span>
                  <code className="block truncate font-mono text-[11px] text-secondary">
                    {baseUrl || "—"}
                  </code>
                </div>
                <button
                  type="button"
                  onClick={handleTest}
                  disabled={testing}
                  className="inline-flex shrink-0 items-center justify-center gap-2 rounded-lg border border-strong bg-surface px-3 py-2 text-xs font-medium text-secondary transition-colors hover:text-primary disabled:cursor-wait disabled:opacity-60"
                >
                  {testing ? (
                    <>
                      <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-strong border-t-accent-primary" />
                      Testing…
                    </>
                  ) : (
                    <>
                      <FiServer className="h-3.5 w-3.5 text-accent-primary" />
                      Test connection
                    </>
                  )}
                </button>
              </div>

              {tested && (
                <div className="flex items-start gap-2 rounded-lg border border-success/25 bg-success/10 px-3 py-2.5 text-[11px] leading-relaxed text-success">
                  <FiCheck className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <span>
                    Connected. {models.length} model{models.length === 1 ? "" : "s"} available.
                  </span>
                </div>
              )}

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <label className="block text-xs">
                  <span className="mb-1.5 block font-medium text-secondary">Model</span>
                  <input
                    type="text"
                    list="ollama-models"
                    value={model}
                    onChange={(event) => setModel(event.target.value)}
                    placeholder="qwen3.5:9b"
                    className="w-full rounded-lg border border-subtle bg-background px-3 py-2.5 font-mono text-xs text-primary placeholder:text-faint focus:border-accent-primary/60 focus:outline-none"
                  />
                  <datalist id="ollama-models">
                    {models.map((name) => (
                      <option key={name} value={name} />
                    ))}
                  </datalist>
                  <span className="mt-1.5 block text-[10px] text-faint">
                    {models.length > 0
                      ? "Pick a detected model or type another one."
                      : "Type the model name; test the connection to list installed models."}
                  </span>
                </label>
                <label className="block text-xs">
                  <span className="mb-1.5 flex items-center justify-between gap-2 font-medium text-secondary">
                    <span>API token (optional)</span>
                    {apiKey.trim() !== "" && <Badge>AES-256-GCM</Badge>}
                  </span>
                  <input
                    type="password"
                    value={apiKey}
                    onChange={(event) => setApiKey(event.target.value)}
                    autoComplete="new-password"
                    placeholder="Only for a remote, authenticated host"
                    className="w-full rounded-lg border border-subtle bg-background px-3 py-2.5 text-xs text-primary placeholder:text-faint focus:border-accent-primary/60 focus:outline-none"
                  />
                </label>
              </div>
            </div>
          )}

          {step === 2 && (
            <div className="space-y-5">
              <div>
                <h2 className="text-sm font-semibold">Platform outbound email</h2>
                <p className="mt-1 text-[11px] leading-relaxed text-muted">
                  Invitations are sent from this mailbox. CASE verifies it live with a
                  STARTTLS sign-in, then seals the app password. You can skip this and
                  invite people later.
                </p>
              </div>

              <div className="flex min-h-11 items-start justify-between gap-3 rounded-lg border border-subtle bg-surface-sunken/50 px-3 py-2.5">
                <div className="min-w-0">
                  <span className="text-xs font-medium text-primary">
                    Skip for now (log invite links in terminal)
                  </span>
                  <p className="mt-0.5 text-[10px] leading-relaxed text-muted">
                    Local development only: invites appear in the backend log instead of
                    an inbox.
                  </p>
                </div>
                <input
                  type="checkbox"
                  checked={skipSmtp}
                  onChange={(event) => setSkipSmtp(event.target.checked)}
                  aria-label="Skip SMTP for now"
                  className="mt-0.5 h-4 w-4 shrink-0 rounded border-strong bg-surface-sunken text-accent-primary focus:ring-0"
                />
              </div>

              {!skipSmtp && (
                <>
                  <label className="block text-xs">
                    <span className="mb-1.5 flex items-center justify-between gap-2 font-medium text-secondary">
                      <span>Platform email</span>
                      <span className="flex items-center gap-1 text-[10px] font-normal text-faint">
                        <FiMail className="h-3 w-3" /> gmail.com
                      </span>
                    </span>
                    <input
                      type="email"
                      value={smtpUser}
                      onChange={(event) => setSmtpUser(event.target.value)}
                      autoComplete="email"
                      placeholder="case.notifications@gmail.com"
                      className="w-full rounded-lg border border-subtle bg-background px-3 py-2.5 text-sm text-primary placeholder:text-faint focus:border-accent-primary/60 focus:outline-none"
                    />
                  </label>
                  <label className="block text-xs">
                    <span className="mb-1.5 flex items-center justify-between gap-2 font-medium text-secondary">
                      <span>16-character Google App Password</span>
                      {smtpPassword.trim() !== "" && <Badge>Verified · Encrypted</Badge>}
                    </span>
                    <input
                      type="password"
                      value={smtpPassword}
                      onChange={(event) => setSmtpPassword(event.target.value)}
                      autoComplete="new-password"
                      placeholder="abcd efgh ijkl mnop"
                      className="w-full rounded-lg border border-subtle bg-background px-3 py-2.5 font-mono text-sm text-primary placeholder:text-faint focus:border-accent-primary/60 focus:outline-none"
                    />
                    <span className="mt-1.5 flex items-start gap-1.5 text-[10px] leading-relaxed text-faint">
                      <FiLock className="mt-0.5 h-3 w-3 shrink-0" />
                      Needs 2-Step Verification on the Google account. An account password
                      is rejected; only a Google App Password works.
                    </span>
                  </label>
                </>
              )}
            </div>
          )}

          {error && (
            <div
              role="alert"
              className="mt-5 flex items-start gap-2 rounded-lg border border-danger/30 bg-danger/10 px-3 py-2.5 text-[11px] leading-relaxed text-danger"
            >
              <FiAlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span>{error}</span>
            </div>
          )}

          <div className="mt-6 flex flex-col-reverse gap-2 border-t border-subtle pt-5 sm:flex-row sm:items-center sm:justify-between sm:gap-3">
            <button
              type="button"
              onClick={() => {
                setError(null);
                setStep((current) => Math.max(0, current - 1));
              }}
              disabled={step === 0 || saving}
              className="inline-flex min-h-11 w-full items-center justify-center gap-1.5 rounded-lg px-3 py-2 text-xs font-medium text-secondary transition-colors hover:text-primary disabled:cursor-not-allowed disabled:opacity-40 sm:w-auto"
            >
              <FiChevronLeft className="h-3.5 w-3.5" />
              Back
            </button>

            <button
              type="submit"
              disabled={saving || (step === 0 && !canContinue)}
              className="inline-flex min-h-11 w-full items-center justify-center gap-2 rounded-lg bg-accent-primary px-4 py-2.5 text-xs font-semibold text-accent-contrast shadow-sm shadow-accent-primary/30 transition-colors hover:bg-accent-primary-hover disabled:cursor-wait disabled:opacity-60 sm:w-auto"
            >
              {saving ? (
                <>
                  <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-accent-contrast/40 border-t-accent-contrast" />
                  Verifying &amp; Encrypting Setup…
                </>
              ) : step === 2 ? (
                <>
                  <FiCheck className="h-3.5 w-3.5" />
                  Finish setup
                </>
              ) : (
                <>
                  Continue
                  <FiArrowRight className="h-3.5 w-3.5" />
                </>
              )}
            </button>
          </div>
        </form>

        <p className="mt-5 text-center text-[11px] leading-relaxed text-faint">
          Secrets never leave the server after saving: responses only report whether a
          secret is configured.
        </p>
      </div>
    </div>
  );
};

/** Non-admin view while the root administrator finishes the wizard. */
export const SetupWaiting: React.FC<{ onSignOut: () => void }> = ({ onSignOut }) => (
  <div className="flex min-h-dvh w-full items-center justify-center bg-background p-4 text-primary">
    <div className="w-full max-w-md rounded-2xl border border-subtle bg-surface p-6 sm:p-8 text-center shadow-xl shadow-black/5">
      <div className="mx-auto mb-4 flex h-11 w-11 items-center justify-center rounded-xl border border-warning/25 bg-warning/10 text-warning">
        <FiLock className="h-5 w-5" />
      </div>
      <h1 className="text-lg font-bold tracking-tight">Workspace setup in progress</h1>
      <p className="mt-2 text-xs leading-relaxed text-muted">
        Workspace setup is in progress. Please ask your administrator to finish initial
        configuration.
      </p>
      <button
        type="button"
        onClick={onSignOut}
        className="mt-6 inline-flex min-h-11 items-center justify-center gap-2 rounded-lg border border-strong bg-surface px-4 py-2 text-xs font-medium text-secondary transition-colors hover:text-primary"
      >
        Sign out
      </button>
    </div>
  </div>
);

export default SetupWizard;
