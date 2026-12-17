import React, { useEffect, useRef, useState } from "react";
import { FiShield, FiLock, FiAlertCircle, FiRefreshCw } from "react-icons/fi";
import { useAutoRefresh } from "../../hooks/useAutoRefresh";
import TelegramIntegrationCard from "./components/TelegramIntegrationCard";
import GmailIntegrationCard from "./components/GmailIntegrationCard";
import IngressListenerStatusPanel from "./components/IngressListenerStatusPanel";
import ConfirmModal from "../../components/ConfirmModal";
import OnboardingHint from "../../components/onboarding/OnboardingHint";
import { useSectionTour } from "../../components/tour/useTour";
import { INTEGRATIONS_TOUR, TOUR_SECTIONS } from "../../components/tour/tourSteps";
import {
  connectVaultSecret,
  createTelegramLink,
  disconnectVaultSecret,
  errorMessage,
  getIngressStatus,
  getVaultStatus,
  unlinkTelegramAccount,
} from "../../api/client";
import type { IngressStatus, VaultProvider, VaultStatus } from "../../api/types";

const EMPTY_STATUS: VaultStatus = {
  telegram: { connected: false, label: null, updatedAt: null },
  gmail: { connected: false, label: null, updatedAt: null },
};

/**
 * How often the page re-checks the saved credentials.
 *
 * A credential can be revoked at the provider while this page is open, so no
 * action in this tab can announce it. A poll is the only way the card stops
 * saying "Connected" or "Linked". The interval is longer than the server's
 * one-minute proof cache, and the server may wait on a provider, so a poll
 * never starts while the previous one is still running.
 */
const VAULT_REFRESH_MS = 30_000;

/**
 * Personal integrations are write-only from the browser's point of view:
 *  - GET /api/auth/vault returns connection booleans, never the credential;
 *  - POST seals the pasted value with AES-256-GCM in the gateway;
 *  - DELETE removes the row.
 *
 * The listener panel below the cards reads GET /api/ingress/status. It reports
 * whether each connected channel actually polls, which a connection flag alone
 * cannot say.
 *
 * No secret is written to localStorage or kept in React state after submit.
 */
export const IntegrationsView: React.FC = () => {
  useSectionTour(TOUR_SECTIONS.integrations, INTEGRATIONS_TOUR);
  const [status, setStatus] = useState<VaultStatus | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [disconnectType, setDisconnectType] = useState<VaultProvider | null>(
    null,
  );
  const [isDisconnecting, setIsDisconnecting] = useState(false);
  const [reloadKey, setReloadKey] = useState(0);
  const [ingressStatus, setIngressStatus] = useState<IngressStatus | null>(null);
  const [ingressError, setIngressError] = useState<string | null>(null);
  const [ingressLoading, setIngressLoading] = useState(true);
  const pollInFlight = useRef(false);
  const isMounted = useRef(true);

  // A background poll must not update state after the page is gone. Set the
  // flag in the effect body too, so a remount (React StrictMode) recovers it.
  useEffect(() => {
    isMounted.current = true;
    return () => {
      isMounted.current = false;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    getVaultStatus()
      .then((next) => {
        if (cancelled) return;
        setStatus(next);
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

  // Listener health is a separate read: the vault can load while the ingress
  // API is unavailable, and vice versa. Refetched by the same reload key, so a
  // retry or a credential change refreshes both.
  useEffect(() => {
    let cancelled = false;
    getIngressStatus()
      .then((next) => {
        if (cancelled) return;
        setIngressStatus(next);
        setIngressError(null);
      })
      .catch((error) => {
        if (!cancelled) setIngressError(errorMessage(error));
      })
      .finally(() => {
        if (!cancelled) setIngressLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [reloadKey]);

  // Refresh the cards while the page stays open, so a credential revoked at the
  // provider shows "Needs reconnect" without a reload. Only a successful read
  // replaces what is shown: a failed background read keeps the last known state
  // and tries again on the next tick, so an outage never blanks a working card.
  useAutoRefresh(
    async () => {
      if (pollInFlight.current) return;
      pollInFlight.current = true;
      try {
        const next = await getVaultStatus();
        if (!isMounted.current) return;
        setStatus(next);
        setLoadError(null);
      } catch {
        // Keep the last good status; the next tick tries again.
      } finally {
        pollInFlight.current = false;
      }
    },
    VAULT_REFRESH_MS,
    !isLoading,
  );

  const retryLoad = () => {
    setIsLoading(true);
    setIngressLoading(true);
    setReloadKey((key) => key + 1);
  };

  const handleConnect = async (
    provider: VaultProvider,
    secret: string,
    email?: string,
  ) => {
    setActionError(null);
    try {
      const result = await connectVaultSecret(provider, secret, email);
      setStatus((previous) => ({
        ...(previous ?? EMPTY_STATUS),
        [provider]: {
          connected: result.connected,
          label: result.label,
          updatedAt: result.updatedAt,
          // The server proved this credential just before it saved it.
          state: "OK",
        },
      }));
      // A new credential can change the listener's state or its mailbox.
      setIngressLoading(true);
      setReloadKey((key) => key + 1);
    } catch (error) {
      // Rethrown so the modal stays open and renders the server's message.
      if (error instanceof Error) throw error;
      throw new Error("Could not save the credential.", { cause: error });
    }
  };

  const handleCreateTelegramLink = async () => {
    setActionError(null);
    try {
      return await createTelegramLink();
    } catch (error) {
      setActionError(errorMessage(error));
      throw error;
    }
  };

  const handleUnlinkTelegramAccount = async () => {
    setActionError(null);
    try {
      await unlinkTelegramAccount();
      setStatus((previous) =>
        previous
          ? {
              ...previous,
              telegram: { ...previous.telegram, link: null },
            }
          : previous,
      );
    } catch (error) {
      setActionError(errorMessage(error));
      throw error;
    }
  };

  const handleConfirmDisconnect = async () => {
    if (!disconnectType || isDisconnecting) return;
    const provider = disconnectType;
    setIsDisconnecting(true);
    setActionError(null);
    try {
      await disconnectVaultSecret(provider);
      setStatus((previous) => ({
        ...(previous ?? EMPTY_STATUS),
        [provider]: { connected: false, label: null, updatedAt: null },
      }));
      setDisconnectType(null);
      // The listener for this channel stops; show its new state now.
      setIngressLoading(true);
      setReloadKey((key) => key + 1);
    } catch (error) {
      setActionError(errorMessage(error));
      setDisconnectType(null);
    } finally {
      setIsDisconnecting(false);
    }
  };

  return (
    <div className="p-4 sm:p-6 lg:p-8 space-y-6 max-w-7xl mx-auto w-full text-primary">
      {/* View Header */}
      <div>
        <div className="flex flex-wrap items-center gap-2">
          <h1 className="text-lg font-bold text-primary tracking-tight sm:text-xl">
            Personal Integrations &amp; Secrets
          </h1>
          <span className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-[10px] font-mono font-medium bg-accent-primary/10 text-accent-primary border border-accent-primary/20">
            <FiLock className="w-3 h-3" />
            User Vault
          </span>
        </div>
        <p className="text-xs text-muted mt-1">
          Connect your individual communication channels. These credentials are
          tied exclusively to your account and never exposed across team
          workflows.
        </p>
      </div>

      {/* Security Privacy Notice */}
      <div className="bg-surface border border-accent-primary/20 rounded-xl p-4 flex items-start gap-3.5 shadow-sm">
        <div className="w-8 h-8 rounded-lg bg-accent-primary/10 border border-accent-primary/20 text-accent-primary flex items-center justify-center shrink-0 mt-0.5">
          <FiShield className="w-4 h-4" />
        </div>
        <div className="text-xs leading-relaxed">
          <h4 className="text-primary font-semibold">Isolated Employee Scope</h4>
          <p className="text-muted mt-0.5">
            Unlike global workflow templates which are shared across all team
            members, Telegram bot tokens and mailbox credentials are strictly
            confidential to your profile. Each value is verified live with the
            provider first, then encrypted with AES-256-GCM before it reaches
            PostgreSQL and is write-only: not even you can read it back from
            this page. Workflows use your private credentials only at execution
            time.
          </p>
        </div>
      </div>

      {loadError && (
        <div
          role="alert"
          className="bg-danger/10 border border-danger/20 rounded-xl px-4 py-3 flex items-center justify-between gap-3 text-xs"
        >
          <span className="text-danger flex items-center gap-2">
            <FiAlertCircle className="w-4 h-4 shrink-0" />
            {loadError}
          </span>
          <button
            type="button"
            onClick={retryLoad}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-danger/20 text-danger hover:bg-danger/10 font-medium"
          >
            <FiRefreshCw className="w-3 h-3" />
            Retry
          </button>
        </div>
      )}

      {actionError && (
        <div
          role="alert"
          className="bg-danger/10 border border-danger/20 rounded-xl px-4 py-3 text-xs text-danger flex items-center gap-2"
        >
          <FiAlertCircle className="w-4 h-4 shrink-0" />
          {actionError}
        </div>
      )}

      {status && !isLoading && !status.telegram.connected && !status.gmail.connected && (
        <OnboardingHint
          dataTour="integrations-start"
          title="Start by connecting one channel"
          body="A workflow cannot receive anything until a message can reach CASE. Connect Telegram or Gmail in one of the cards below. CASE checks the credential before it saves it."
        />
      )}

      {/* Integration Cards Grid */}
      {isLoading && !status ? (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-5">
          {[0, 1].map((index) => (
            <div
              key={index}
              className="bg-surface border border-subtle rounded-xl p-5 shadow-sm min-h-[210px] animate-pulse"
            >
              <div className="flex items-center gap-3">
                <div className="w-10 h-10 rounded-xl bg-surface-hover" />
                <div className="space-y-2">
                  <div className="h-3 w-40 rounded bg-surface-hover" />
                  <div className="h-2.5 w-56 rounded bg-surface-hover" />
                </div>
              </div>
              <div className="mt-5 h-16 rounded-lg bg-background border border-subtle/80" />
            </div>
          ))}
        </div>
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-5" data-tour="integrations-vault">
          <TelegramIntegrationCard
            connected={status?.telegram.connected ?? false}
            label={status?.telegram.label ?? null}
            state={status?.telegram.state ?? null}
            linkedAccount={status?.telegram.link ?? null}
            onSaveToken={(token) => handleConnect("telegram", token)}
            onCreateLink={handleCreateTelegramLink}
            onUnlinkAccount={handleUnlinkTelegramAccount}
            onDisconnect={() => {
              setActionError(null);
              setDisconnectType("telegram");
            }}
          />

          <GmailIntegrationCard
            connected={status?.gmail.connected ?? false}
            label={status?.gmail.label ?? null}
            state={status?.gmail.state ?? null}
            onSaveCredentials={(credential, email) =>
              handleConnect("gmail", credential, email)
            }
            onDisconnect={() => {
              setActionError(null);
              setDisconnectType("gmail");
            }}
          />
        </div>
      )}

      {/* Listener health: shows whether a connected channel actually polls. */}
      {ingressLoading && !ingressStatus ? (
        <div
          className="bg-surface border border-subtle rounded-xl p-5 shadow-sm animate-pulse"
          aria-label="Loading listener health"
        >
          <div className="h-3 w-32 rounded bg-surface-hover" />
          <div className="mt-4 h-10 rounded-lg bg-surface-hover" />
        </div>
      ) : (
        <IngressListenerStatusPanel
          status={ingressStatus}
          error={ingressError}
        />
      )}

      {/* Disconnect Confirmation Modal */}
      <ConfirmModal
        isOpen={Boolean(disconnectType)}
        title={
          disconnectType === "telegram"
            ? "Disconnect Telegram Bot"
            : "Unlink Gmail Account"
        }
        message={
          disconnectType === "telegram"
            ? "Are you sure you want to remove your personal Telegram bot token? Workflows that rely on your bot commands will stop responding."
            : "Are you sure you want to unlink your Gmail account? Automated inbound email triggers will no longer fetch messages from your inbox."
        }
        confirmLabel={isDisconnecting ? "Disconnecting…" : "Disconnect"}
        cancelLabel="Keep Integration"
        variant="danger"
        onConfirm={() => void handleConfirmDisconnect()}
        onCancel={() => {
          if (!isDisconnecting) setDisconnectType(null);
        }}
      />
    </div>
  );
};

export default IntegrationsView;
