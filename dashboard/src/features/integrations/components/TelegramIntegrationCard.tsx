import React, { useState } from "react";
import {
  FiSend,
  FiCheckCircle,
  FiTrash2,
  FiExternalLink,
  FiKey,
  FiAlertTriangle,
  FiLink,
} from "react-icons/fi";
import type {
  TelegramDeepLink,
  TelegramLinkStatus,
  VaultConnectionState,
} from "../../../api/types";
import SecretInputModal from "./SecretInputModal";

interface TelegramIntegrationCardProps {
  /** Server-reported connection state; the token itself never reaches the UI. */
  connected: boolean;
  /** Verified bot label (@username) returned by the live getMe check. */
  label?: string | null;
  /**
   * The cached live check of the saved bot token. A row can stay while the
   * token is revoked, so `connected` alone is not proof it still works.
   */
  state?: VaultConnectionState | null;
  /** Verified private Telegram account linked to this employee profile. */
  linkedAccount?: TelegramLinkStatus | null;
  onSaveToken: (token: string) => Promise<void>;
  onCreateLink?: () => Promise<TelegramDeepLink>;
  onUnlinkAccount?: () => Promise<void>;
  onDisconnect: () => void;
}

// UI-REGION: Telegram integration card — connect/disconnect states for the
// user's personal bot token. The token is verified with Telegram before it is
// encrypted, and GET /api/auth/vault reports the cached live check.
export const TelegramIntegrationCard: React.FC<
  TelegramIntegrationCardProps
> = ({
  connected,
  label,
  state,
  linkedAccount,
  onSaveToken,
  onCreateLink,
  onUnlinkAccount,
  onDisconnect,
}) => {
  const [isModalOpen, setIsModalOpen] = useState(false);
  const [deepLink, setDeepLink] = useState<TelegramDeepLink | null>(null);
  const [linkBusy, setLinkBusy] = useState(false);
  const [linkError, setLinkError] = useState<string | null>(null);

  const handleCreateLink = async () => {
    if (!onCreateLink || linkBusy) return;
    setLinkBusy(true);
    setLinkError(null);
    setDeepLink(null);
    try {
      setDeepLink(await onCreateLink());
    } catch (error) {
      setLinkError(error instanceof Error ? error.message : "Could not create a Telegram link.");
    } finally {
      setLinkBusy(false);
    }
  };

  const handleUnlinkAccount = async () => {
    if (!onUnlinkAccount || linkBusy) return;
    setLinkBusy(true);
    setLinkError(null);
    try {
      await onUnlinkAccount();
      setDeepLink(null);
    } catch (error) {
      setLinkError(error instanceof Error ? error.message : "Could not unlink the Telegram account.");
    } finally {
      setLinkBusy(false);
    }
  };

  const isConnected = connected;
  // Telegram answered and refused the saved token: the row must go.
  const needsReconnect = isConnected && (state === "REJECTED" || state === "MISSING");
  // The check could not run. The token is not known to be bad.
  const unverified = isConnected && state === "UNREACHABLE";

  return (
    <div className="bg-surface border border-subtle rounded-xl p-5 shadow-sm flex flex-col justify-between">
      <div>
        <div className="flex items-start justify-between gap-4">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 rounded-xl bg-info/10 border border-info/20 text-info flex items-center justify-center shrink-0">
              <FiSend className="w-5 h-5" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h3 className="text-sm font-semibold text-primary">
                  Telegram Bot Access
                </h3>
                <span
                  className={`text-[10px] font-mono px-2 py-0.5 rounded border ${
                    needsReconnect
                      ? "bg-danger/10 text-danger border-danger/20"
                      : unverified
                        ? "bg-warning/10 text-warning border-warning/20"
                        : isConnected
                          ? "bg-success/10 text-success border-success/20"
                          : "bg-surface-hover text-muted border-strong"
                  }`}
                >
                  {needsReconnect
                    ? "Needs reconnect"
                    : unverified
                      ? "Unreachable"
                      : isConnected
                        ? "Connected"
                        : "Not Linked"}
                </span>
              </div>
              <p className="text-xs text-muted mt-0.5">
                Execute Telegram workflow commands and pipe private alerts
                directly to your account.
              </p>
            </div>
          </div>
        </div>

        {/* Status block */}
        <div className="mt-4 p-3 bg-background border border-subtle/80 rounded-lg text-xs space-y-1">
          {isConnected ? (
            <>
              <div className="flex items-center justify-between gap-3">
                <span className="text-muted font-mono">
                  Personal Bot Token:
                </span>
                <span
                  className={`font-mono font-medium ${
                    needsReconnect
                      ? "text-danger"
                      : unverified
                        ? "text-warning"
                        : "text-success"
                  }`}
                >
                  {needsReconnect
                    ? "Token no longer works"
                    : unverified
                      ? "Could not check token"
                      : "Encrypted in your vault"}
                </span>
              </div>
              {needsReconnect ? (
                <p
                  data-testid="telegram-reconnect"
                  className="text-[11px] text-danger flex items-center gap-1.5 pt-1 border-t border-subtle"
                >
                  <FiAlertTriangle className="w-3.5 h-3.5 shrink-0" />
                  Telegram no longer accepts the saved bot token. Unlink this bot and
                  connect it again.
                </p>
              ) : unverified ? (
                <p
                  data-testid="telegram-unverified"
                  className="text-[11px] text-warning flex items-center gap-1.5 pt-1 border-t border-subtle"
                >
                  <FiAlertTriangle className="w-3.5 h-3.5 shrink-0" />
                  CASE could not reach Telegram to check the saved bot token. It will be
                  checked again shortly.
                </p>
              ) : (
                <p className="text-[11px] text-success flex items-center gap-1.5 pt-1 border-t border-subtle">
                  <FiCheckCircle className="w-3.5 h-3.5 shrink-0" />
                  {label
                    ? `Verified with Telegram: ${label}`
                    : "Bot token verified with Telegram."}
                </p>
              )}
              <div className="pt-2 border-t border-subtle space-y-2">
                {linkedAccount?.linked && linkedAccount.username ? (
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-success" data-testid="telegram-linked-account">
                      Linked account: {linkedAccount.username}
                    </span>
                    {onUnlinkAccount && (
                      <button
                        type="button"
                        onClick={handleUnlinkAccount}
                        disabled={linkBusy}
                        className="text-[11px] text-danger hover:underline disabled:opacity-50"
                      >
                        Unlink account
                      </button>
                    )}
                  </div>
                ) : (
                  <div className="flex flex-col gap-2">
                    <p className="text-[11px] text-muted">
                      Connect your personal Telegram account to receive approved
                      private deliveries by username. Linking does not add you to
                      the delivery whitelist.
                    </p>
                    {onCreateLink && (
                      <button
                        type="button"
                        onClick={handleCreateLink}
                        disabled={linkBusy || needsReconnect}
                        className="inline-flex w-fit items-center gap-1.5 px-2.5 py-1.5 rounded-lg border border-info/25 bg-info/10 text-info hover:bg-info/20 font-medium disabled:opacity-50"
                      >
                        <FiLink className="w-3.5 h-3.5" />
                        <span>{linkBusy ? "Creating link..." : "Link Telegram Account"}</span>
                      </button>
                    )}
                  </div>
                )}
                {deepLink && !(linkedAccount?.linked && linkedAccount.username) && (
                  <div className="rounded-lg border border-info/20 bg-info/5 p-2 space-y-1">
                    <a
                      href={deepLink.deepLink}
                      target="_blank"
                      rel="noreferrer"
                      data-testid="telegram-deep-link"
                      className="text-info font-medium hover:underline inline-flex items-center gap-1"
                    >
                      Open Telegram and press Start
                      <FiExternalLink className="w-3 h-3" />
                    </a>
                    <p className="text-[10px] text-muted">
                      Single-use link for {deepLink.botUsername}; expires in{" "}
                      {Math.max(1, Math.round(deepLink.expiresInSeconds / 60))} minutes.
                    </p>
                  </div>
                )}
                {linkError && (
                  <p role="alert" className="text-[11px] text-danger">
                    {linkError}
                  </p>
                )}
              </div>
            </>
          ) : (
            <p className="text-faint text-[11px]">
              No Telegram bot token linked to your employee profile yet. Obtain
              one from @BotFather.
            </p>
          )}
        </div>
      </div>

      {/* Action Buttons */}
      <div className="flex items-center justify-between pt-4 mt-4 border-t border-subtle/80 text-xs">
        <a
          href="https://t.me/botfather"
          target="_blank"
          rel="noreferrer"
          className="text-muted hover:text-accent-primary transition-colors inline-flex items-center gap-1 text-[11px]"
        >
          <span>Open BotFather</span>
          <FiExternalLink className="w-3 h-3" />
        </a>

        <div className="flex w-full items-center gap-2 sm:w-auto">
          {isConnected ? (
            <button
              type="button"
              onClick={onDisconnect}
              className="p-1.5 rounded-lg border border-danger/20 bg-danger/10 text-danger hover:bg-danger-fill-hover/20 transition-colors"
              title="Disconnect Telegram Bot"
            >
              <FiTrash2 className="w-4 h-4" />
            </button>
          ) : (
            <button
              type="button"
              onClick={() => setIsModalOpen(true)}
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast font-semibold transition-colors shadow-sm shadow-accent-primary/40"
            >
              <FiKey className="w-3.5 h-3.5 stroke-[2.5]" />
              <span>Connect Token</span>
            </button>
          )}
        </div>
      </div>

      <SecretInputModal
        isOpen={isModalOpen}
        title="Link Personal Telegram Bot"
        description="Paste your Telegram HTTP API bot token generated from @BotFather. CASE calls getMe to verify the bot before encrypting the token, so only a working token is saved."
        inputLabel="Bot API Token"
        placeholder="123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ"
        onClose={() => setIsModalOpen(false)}
        onSubmit={onSaveToken}
      />
    </div>
  );
};

export default TelegramIntegrationCard;
