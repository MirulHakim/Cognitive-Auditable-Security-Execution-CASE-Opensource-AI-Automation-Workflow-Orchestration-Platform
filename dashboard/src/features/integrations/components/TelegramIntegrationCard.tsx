import React, { useState } from "react";
import {
  FiSend,
  FiCheckCircle,
  FiTrash2,
  FiExternalLink,
  FiKey,
} from "react-icons/fi";
import SecretInputModal from "./SecretInputModal";

interface TelegramIntegrationCardProps {
  /** Server-reported connection state; the token itself never reaches the UI. */
  connected: boolean;
  /** Verified bot label (@username) returned by the live getMe check. */
  label?: string | null;
  onSaveToken: (token: string) => Promise<void>;
  onDisconnect: () => void;
}

// UI-REGION: Telegram integration card — connect/disconnect states for the
// user's personal bot token. The token is verified with Telegram before it is
// encrypted, so there is no separate "test" step here.
export const TelegramIntegrationCard: React.FC<
  TelegramIntegrationCardProps
> = ({ connected, label, onSaveToken, onDisconnect }) => {
  const [isModalOpen, setIsModalOpen] = useState(false);

  const isConnected = connected;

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
                    isConnected
                      ? "bg-success/10 text-success border-success/20"
                      : "bg-surface-hover text-muted border-strong"
                  }`}
                >
                  {isConnected ? "Connected" : "Not Linked"}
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
                <span className="font-mono text-success font-medium">
                  Encrypted in your vault
                </span>
              </div>
              {label && (
                <p className="text-[11px] text-success flex items-center gap-1.5 pt-1 border-t border-subtle">
                  <FiCheckCircle className="w-3.5 h-3.5 shrink-0" />
                  Verified with Telegram: {label}
                </p>
              )}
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
