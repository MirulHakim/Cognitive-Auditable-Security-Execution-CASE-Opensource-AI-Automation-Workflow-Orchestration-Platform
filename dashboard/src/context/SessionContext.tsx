import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import {
  ApiError,
  errorMessage,
  getMe,
  getProfile,
  signOutSession,
} from "../api/client";
import type { Member, Profile } from "../api/types";
import { useTheme, type ThemePreference } from "../contexts/ThemeContext";

interface SessionValue {
  member: Member | null;
  permissions: string[];
  /** Editable name, contact number and account theme. Null while loading. */
  profile: Profile | null;
  loading: boolean;
  error: string | null;
  signOut: () => void;
  refresh: () => Promise<void>;
  refreshProfile: () => Promise<void>;
  /** Display-only permission check; the server re-checks every action. */
  can: (permission: string) => boolean;
}

const SessionContext = createContext<SessionValue | null>(null);

/**
 * One source of truth for "who is signed in and what may they do".
 *
 * The only sign-in mechanism is the gateway's Google OAuth: it sets HttpOnly
 * session and refresh cookies, and GET /me resolves them. Nothing is stored in
 * JavaScript and no request carries an identity header, so /me is the single
 * source of truth for the member, role and permissions.
 */
export function SessionProvider({ children }: { children: React.ReactNode }) {
  const [member, setMember] = useState<Member | null>(null);
  const [permissions, setPermissions] = useState<string[]>([]);
  const [profile, setProfile] = useState<Profile | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;

    // Always ask /me once: the HttpOnly session cookie is the only identity
    // source, so this is how a Google sign-in is discovered after the redirect.
    getMe()
      .then((me) => {
        if (cancelled) return;
        setMember(me.operator);
        setPermissions(me.permissions);
        setError(null);
        // Profile is supplementary: a transient failure must not sign anyone
        // out or hide the shell. The theme sync simply waits for the next load.
        void getProfile()
          .then((loaded) => {
            if (!cancelled) setProfile(loaded.profile);
          })
          .catch(() => undefined);
      })
      .catch((caught: unknown) => {
        if (cancelled) return;
        // Only the server rejecting the session ends it. A 5xx or an
        // unreachable API is an outage, not a sign-out: a retry (or signing in
        // again) works as soon as the API is back.
        const status = caught instanceof ApiError ? caught.status : 0;
        const rejected = status === 401 || status === 403;
        setMember(null);
        setPermissions([]);
        setProfile(null);
        // A missing session (401) is the sign-in screen, not an outage banner.
        setError(rejected && status === 401 ? null : errorMessage(caught));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, []);

  const signOut = useCallback(() => {
    // Clear the server session (refresh token + JWT cookies). Fire-and-forget
    // so the UI changes immediately.
    void signOutSession();
    setMember(null);
    setPermissions([]);
    setProfile(null);
    setError(null);
  }, []);

  const refresh = useCallback(async () => {
    const me = await getMe();
    setMember(me.operator);
    setPermissions(me.permissions);
  }, []);

  const refreshProfile = useCallback(async () => {
    const loaded = await getProfile();
    setProfile(loaded.profile);
  }, []);

  const can = useCallback(
    (permission: string) => permissions.includes(permission),
    [permissions],
  );

  const value = useMemo<SessionValue>(
    () => ({
      member,
      permissions,
      profile,
      loading,
      error,
      signOut,
      refresh,
      refreshProfile,
      can,
    }),
    [
      member,
      permissions,
      profile,
      loading,
      error,
      signOut,
      refresh,
      refreshProfile,
      can,
    ],
  );

  return (
    <SessionContext.Provider value={value}>
      <ThemePreferenceSync preference={profile?.themePreference ?? null} />
      {children}
    </SessionContext.Provider>
  );
}

/**
 * Applies the account's saved theme once the profile arrives. It never writes
 * back to the account (that is the user's `setTheme`), so a login cannot cause
 * a save loop.
 */
function ThemePreferenceSync({
  preference,
}: {
  preference: ThemePreference | null;
}) {
  const { applyServerTheme } = useTheme();
  useEffect(() => {
    if (preference) applyServerTheme(preference);
  }, [preference, applyServerTheme]);
  return null;
}

// Hook is exported beside its provider.
// eslint-disable-next-line react-refresh/only-export-components
export function useSession(): SessionValue {
  const value = useContext(SessionContext);
  if (!value) throw new Error("useSession must be used inside SessionProvider");
  return value;
}
