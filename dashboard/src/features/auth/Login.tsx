import React, { useEffect, useState } from "react";
import { FiAlertCircle, FiLock } from "react-icons/fi";
import { FcGoogle } from "react-icons/fc";
import { getAuthConfig, startGoogleSignIn } from "../../api/client";
import { useSession } from "../../context/SessionContext";

const AUTH_FAILURE_COPY: Record<string, string> = {
  INVITATION_REQUIRED:
    "Access denied: This Google account has not been invited to this workspace. Please ask an administrator to send you an invitation.",
  ACCESS_REVOKED:
    "Your access to this workspace has been revoked. Contact an administrator if you believe this is a mistake.",
  OPERATOR_NOT_FOUND:
    "Your member record no longer exists in this workspace. Ask an administrator for a new invitation.",
  OAUTH_STATE_INVALID:
    "Your sign-in attempt could not be verified and may have expired. Please try again.",
  OAUTH_STATE_EXPIRED: "Your sign-in attempt expired. Please try again.",
  OAUTH_STATE_MISSING: "Your sign-in attempt could not be verified. Please try again.",
  OAUTH_STATE_MISMATCH:
    "The sign-in response did not match this browser session. Please try again.",
  OAUTH_CODE_MISSING:
    "Google did not return an authorization code. Please try again.",
  GOOGLE_CODE_MISSING:
    "Google did not return an authorization code. Please try again.",
  GOOGLE_SIGN_IN_CANCELLED: "Google sign-in was cancelled. Try again when you are ready.",
  SIGN_IN_CANCELLED: "Google sign-in was cancelled. Try again when you are ready.",
  GOOGLE_DOMAIN_NOT_ALLOWED:
    "Access denied: This Google account is outside the domain allowed for this workspace. Sign in with your organisation account or ask an administrator.",
  GOOGLE_EMAIL_UNVERIFIED:
    "Google has not verified this email address, so it cannot be used to sign in.",
  GOOGLE_NONCE_MISMATCH:
    "The sign-in response could not be verified. Please try again.",
  GOOGLE_EXCHANGE_FAILED:
    "Google sign-in could not be verified. Please try again in a moment.",
  GOOGLE_TOKEN_INVALID:
    "Google returned a sign-in token that could not be verified. Please try again.",
  GOOGLE_NO_ID_TOKEN:
    "Google did not return the identity token CASE needs. Please try again.",
  ACCOUNT_LINK_CONFLICT:
    "This Google account is already linked to a different member. Contact an administrator.",
  IDENTITY_CONFLICT:
    "This Google account is already linked to a different member. Contact an administrator.",
};

const DEFAULT_AUTH_FAILURE = "Sign-in could not be completed. Please try again.";

/**
 * The backend redirects to /login?error=<CODE> (older links used
 * auth=failed&reason=<CODE>). Unknown codes still get a human message.
 */
function readAuthError(): string | null {
  const params = new URLSearchParams(window.location.search);
  const code =
    params.get("error") ??
    (params.get("auth") === "failed" ? params.get("reason") : null);
  if (!code) return null;
  return AUTH_FAILURE_COPY[code] ?? DEFAULT_AUTH_FAILURE;
}

/** Keep the error out of the URL bar and out of a refresh. */
function clearAuthErrorFromUrl(): void {
  const url = new URL(window.location.href);
  if (!url.searchParams.has("error") && !url.searchParams.has("auth")) return;
  url.searchParams.delete("error");
  url.searchParams.delete("auth");
  url.searchParams.delete("reason");
  window.history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
}

/**
 * Google is the only sign-in. The gateway handles OAuth, sets HttpOnly session
 * and refresh cookies, and redirects back here; the dashboard never receives
 * the JWT and never sends an identity header.
 */
export const Login: React.FC = () => {
  const { error: sessionError } = useSession();
  const [error, setError] = useState<string | null>(readAuthError);
  // null while loading; on a failed probe keep the button so the backend can
  // answer with its own clear GOOGLE_NOT_CONFIGURED error.
  const [googleConfigured, setGoogleConfigured] = useState<boolean | null>(null);

  useEffect(() => {
    clearAuthErrorFromUrl();
  }, []);

  useEffect(() => {
    let cancelled = false;
    getAuthConfig()
      .then((config) => {
        if (!cancelled) setGoogleConfigured(config.googleConfigured);
      })
      .catch(() => {
        if (!cancelled) setGoogleConfigured(true);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  return (
    <div className="min-h-dvh w-full bg-background flex items-center justify-center p-4 select-none relative overflow-x-hidden">
      <div className="absolute top-1/4 left-1/2 -translate-x-1/2 w-[min(24rem,90vw)] h-96 bg-accent-primary/10 rounded-full blur-3xl pointer-events-none" />

      <div className="w-full max-w-md bg-surface border border-subtle rounded-2xl shadow-2xl p-6 sm:p-8 relative z-10">
        <div className="text-center mb-7">
          <div className="inline-flex h-12 w-12 rounded-xl bg-accent-primary items-center justify-center font-bold text-accent-contrast shadow-lg shadow-accent-primary/40 mb-3 text-lg">
            C
          </div>
          <h2 className="text-xl font-bold text-primary tracking-tight">Sign in to CASE</h2>
          <p className="text-xs text-muted mt-1">
            Cognitive-auditable workflow orchestration
          </p>
        </div>

        {(error ?? sessionError) && (
          <div
            role="alert"
            className="mb-4 flex items-start gap-2.5 rounded-lg border border-danger/30 bg-danger/10 px-3.5 py-3 text-xs leading-relaxed text-danger"
          >
            <FiAlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
            <span>{error ?? sessionError}</span>
          </div>
        )}

        {googleConfigured === false ? (
          <div
            role="status"
            className="rounded-lg border border-subtle bg-surface-hover px-3.5 py-3 text-xs leading-relaxed text-muted"
          >
            Google sign-in is not configured on this server. Set
            <code className="mx-1 text-primary">GOOGLE_CLIENT_ID</code> and
            <code className="mx-1 text-primary">GOOGLE_CLIENT_SECRET</code> in
            <code className="mx-1 text-primary">backend/.env</code> and restart
            the backend.
          </div>
        ) : (
          <button
            type="button"
            onClick={() => {
              setError(null);
              startGoogleSignIn();
            }}
            className="w-full min-h-11 inline-flex items-center justify-center gap-2.5 py-2.5 rounded-lg bg-surface-hover border border-strong hover:border-accent-primary/60 text-primary font-semibold text-sm transition-colors shadow-sm"
          >
            <FcGoogle className="w-5 h-5" />
            <span>Continue with Google</span>
          </button>
        )}

        <p className="mt-3 text-center text-[11px] text-faint leading-relaxed">
          Invitation-only: sign in with the Google account an administrator invited.
        </p>

        <p className="mt-5 flex items-start gap-1.5 text-[11px] text-faint leading-relaxed">
          <FiLock className="w-3.5 h-3.5 shrink-0 mt-0.5" />
          <span>
            Sessions use short-lived JWTs in HttpOnly cookies. Invitations expire
            after two hours; revoked members keep their audit history.
          </span>
        </p>
      </div>
    </div>
  );
};

export default Login;
