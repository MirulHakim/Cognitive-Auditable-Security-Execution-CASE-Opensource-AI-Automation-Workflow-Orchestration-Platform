import React, { useState } from "react";
import { FiMail, FiCheckCircle, FiTrash2, FiLock, FiAlertTriangle } from "react-icons/fi";
import type { VaultConnectionState } from "../../../api/types";
import SecretInputModal from "./SecretInputModal";

interface GmailIntegrationCardProps {
  /** Server-reported connection state; the credential itself never reaches the UI. */
  connected: boolean;
  /** Masked mailbox address returned by the live SMTP handshake. */
  label?: string | null;
  /**
   * The cached live check of the saved app password. A row can stay while the
   * password is revoked, so `connected` alone is not proof it still works.
   */
  state?: VaultConnectionState | null;
  onSaveCredentials: (credential: string, email?: string) => Promise<void>;
  onDisconnect: () => void;
}

// UI-REGION: Gmail integration card — link/unlink states for the user's
// personal mailbox. The app password is proven with an SMTP handshake before
// it is encrypted, so there is no separate "check sync" step here.
export const GmailIntegrationCard: React.FC<GmailIntegrationCardProps> = ({
  connected,
  label,
  state,
  onSaveCredentials,
  onDisconnect,
}) => {
  const [isModalOpen, setIsModalOpen] = useState(false);

  const isConnected = connected;
  // Gmail answered and refused the saved password: the row must go.
  const needsReconnect = isConnected && (state === "REJECTED" || state === "MISSING");
  // The check could not run. The password is not known to be bad.
  const unverified = isConnected && state === "UNREACHABLE";

  return (
    <div className="bg-surface border border-subtle rounded-xl p-5 shadow-sm flex flex-col justify-between">
      <div>
        <div className="flex items-start justify-between gap-4">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 rounded-xl bg-danger/10 border border-danger/20 text-danger flex items-center justify-center shrink-0">
              <FiMail className="w-5 h-5" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h3 className="text-sm font-semibold text-primary">
                  Gmail / Google Workspace
                </h3>
                <span
                  className={`text-[10px] font-mono px-2 py-0.5 rounded border ${
                    needsReconnect
                      ? "bg-danger/10 text-danger border-danger/20"
                      : isConnected
                        ? "bg-success/10 text-success border-success/20"
                        : "bg-surface-hover text-muted border-strong"
                  }`}
                >
                  {needsReconnect
                    ? "Needs reconnect"
                    : unverified
                      ? "Not checked"
                      : isConnected
                        ? "Linked"
                        : "Disconnected"}
                </span>
              </div>
              <p className="text-xs text-muted mt-0.5">
                Allows personal email trigger nodes to detect inbound messages
                and parse triage attachments.
              </p>
            </div>
          </div>
        </div>

        {/* Status block */}
        <div className="mt-4 p-3 bg-background border border-subtle/80 rounded-lg text-xs space-y-1">
          {isConnected ? (
            <>
              <div className="flex items-center justify-between gap-3">
                <span className="text-muted font-mono">Linked Inbox:</span>
                <span
                  className={`font-mono font-medium ${
                    needsReconnect ? "text-danger" : "text-success"
                  }`}
                >
                  {needsReconnect ? "Password no longer works" : "Encrypted in your vault"}
                </span>
              </div>
              {needsReconnect ? (
                <p
                  data-testid="gmail-reconnect"
                  className="text-[11px] text-danger flex items-center gap-1.5 pt-1 border-t border-subtle"
                >
                  <FiAlertTriangle className="w-3.5 h-3.5 shrink-0" />
                  Gmail no longer accepts the saved app password. Unlink this mailbox and
                  connect it again.
                </p>
              ) : unverified ? (
                <p
                  data-testid="gmail-unverified"
                  className="text-[11px] text-warning flex items-center gap-1.5 pt-1 border-t border-subtle"
                >
                  <FiAlertTriangle className="w-3.5 h-3.5 shrink-0" />
                  CASE could not reach Gmail to check the saved password. It will be
                  checked again shortly.
                </p>
              ) : (
                <p className="text-[11px] text-success flex items-center gap-1.5 pt-1 border-t border-subtle">
                  <FiCheckCircle className="w-3.5 h-3.5 shrink-0" />
                  {label
                    ? `Verified with Gmail: ${label}`
                    : "Credentials verified with Gmail."}
                </p>
              )}
            </>
          ) : (
            <p className="text-faint text-[11px]">
              No mailbox linked. Connect your work Gmail account with a
              16-character Google App Password to enable email-driven triggers.
            </p>
          )}
        </div>
      </div>

      {/* Action Buttons */}
      <div className="flex items-center justify-between pt-4 mt-4 border-t border-subtle/80 text-xs">
        <span className="text-[11px] text-faint flex items-center gap-1">
          <FiLock className="w-3 h-3 text-muted" />
          Read-only metadata scopes
        </span>

        <div className="flex w-full items-center gap-2 sm:w-auto">
          {isConnected ? (
            <button
              type="button"
              onClick={onDisconnect}
              className="p-1.5 rounded-lg border border-danger/20 bg-danger/10 text-danger hover:bg-danger-fill-hover/20 transition-colors"
              title="Unlink Gmail Account"
            >
              <FiTrash2 className="w-4 h-4" />
            </button>
          ) : (
            <button
              type="button"
              onClick={() => setIsModalOpen(true)}
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast font-semibold transition-colors shadow-sm shadow-accent-primary/40"
            >
              <FiMail className="w-3.5 h-3.5" />
              <span>Connect Inbox</span>
            </button>
          )}
        </div>
      </div>

      <SecretInputModal
        isOpen={isModalOpen}
        title="Connect Personal Gmail"
        description="CASE signs in to smtp.gmail.com with these credentials before encrypting them, so a wrong address or app password is rejected immediately and never stored."
        inputLabel="Google App Password"
        placeholder="abcd efgh ijkl mnop"
        emailField={{ label: "Gmail address", placeholder: "you@gmail.com" }}
        onClose={() => setIsModalOpen(false)}
        onSubmit={onSaveCredentials}
      />
    </div>
  );
};

export default GmailIntegrationCard;
