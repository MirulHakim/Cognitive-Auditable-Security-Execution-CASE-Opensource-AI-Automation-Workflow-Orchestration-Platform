import React, { useState, useRef } from "react";
import type { IconType } from "react-icons";
import {
  FiUser,
  FiSave,
  FiCheck,
  FiLogOut,
  FiSun,
  FiMoon,
  FiMonitor,
  FiAperture,
  FiCamera,
} from "react-icons/fi";
import ConfirmModal from "../../components/ConfirmModal";
import { useTheme, type ThemePreference } from "../../contexts/ThemeContext";
import { useSession } from "../../context/SessionContext";
import { errorMessage, updateProfile } from "../../api/client";
import { initials } from "../../lib/format";
import WorkspaceSettingsCard from "./WorkspaceSettingsCard";
import { useSectionTour } from "../../components/tour/useTour";
import { SETTINGS_TOUR, TOUR_SECTIONS } from "../../components/tour/tourSteps";

interface SettingsViewProps {
  currentUser?: {
    name: string;
    email: string;
    role: "admin" | "staff" | "auditor";
  };
  onLogout: () => void;
}

export const SettingsView: React.FC<SettingsViewProps> = ({
  currentUser = {
    name: "Amirul Rosazlan",
    email: "amirul@axiomflow.internal",
    role: "admin",
  },
  onLogout,
}) => {
  useSectionTour(TOUR_SECTIONS.settings, SETTINGS_TOUR);
  const { profile, refresh, refreshProfile } = useSession();

  // Profile drafts: null until edited, so a profile that arrives after mount
  // fills the form without an effect that could overwrite typing.
  const [nameDraft, setNameDraft] = useState<string | null>(null);
  const [contactDraft, setContactDraft] = useState<string | null>(null);
  const name = nameDraft ?? profile?.displayName ?? currentUser.name;
  const contactNumber = contactDraft ?? profile?.contactNumber ?? "";
  const avatarInitials = initials(name);
  const [avatarUrl, setAvatarUrl] = useState<string | null>(null);
  const [isUploadingAvatar, setIsUploadingAvatar] = useState(false);
  const avatarFileRef = useRef<HTMLInputElement>(null);

  // Feedback State
  const [profileSaved, setProfileSaved] = useState(false);
  const [profileError, setProfileError] = useState<string | null>(null);
  const [savingProfile, setSavingProfile] = useState(false);
  const [showLogoutConfirm, setShowLogoutConfirm] = useState(false);

  // Theme State (persisted via ThemeContext)
  const { theme, resolvedTheme, setTheme } = useTheme();

  const themeOptions: Array<{
    value: ThemePreference;
    label: string;
    icon: IconType;
  }> = [
    { value: "light", label: "Light", icon: FiSun },
    { value: "dark", label: "Dark", icon: FiMoon },
    { value: "system", label: "System", icon: FiMonitor },
  ];

  // Persisted by the gateway (PATCH /api/users/me). The email stays
  // Google-managed; the avatar upload remains a local preview.
  const handleSaveProfile = async (e: React.FormEvent) => {
    e.preventDefault();
    if (savingProfile) return;

    const trimmedName = name.trim();
    if (trimmedName.length < 2) {
      setProfileError("Display name must be at least 2 characters.");
      return;
    }

    setSavingProfile(true);
    setProfileError(null);
    try {
      await updateProfile({
        displayName: trimmedName,
        contactNumber: contactNumber.trim() || null,
      });
      await Promise.all([refreshProfile(), refresh()]);
      setNameDraft(null);
      setContactDraft(null);
      setProfileSaved(true);
      setTimeout(() => setProfileSaved(false), 2500);
    } catch (caught) {
      setProfileError(errorMessage(caught));
    } finally {
      setSavingProfile(false);
    }
  };

  // Simulated profile-picture upload: pick a local file, show a brief
  // uploading state, then swap the initials avatar for the real preview.
  const handleAvatarFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;

    setIsUploadingAvatar(true);
    const previewUrl = URL.createObjectURL(file);
    window.setTimeout(() => {
      setAvatarUrl(previewUrl);
      setIsUploadingAvatar(false);
    }, 900);
    e.target.value = "";
  };

  return (
    <div className="p-4 sm:p-6 lg:p-8 space-y-6 max-w-7xl mx-auto w-full text-primary">
      {/* Page Header */}
      <div>
        <h1 className="text-xl font-bold text-primary tracking-tight">
          System & Account Settings
        </h1>
        <p className="text-xs text-muted mt-1">
          Manage your profile, workspace preferences, and session controls.
        </p>
      </div>

      <div className="rounded-xl border border-info/30 bg-info/10 px-4 py-3 text-xs text-info leading-relaxed">
        <span className="font-semibold">Sign-in is managed by Google.</span>{" "}
        Your email and role come from the member record an admin invited. Display
        name and contact number are saved to that record, and your theme follows
        the account across devices. The avatar upload remains a device preview;
        administrators manage the workspace, Ollama and invitation mailbox below.
      </div>

      <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-6">
        {/* Left Column: Account, preferences & AI engine */}
        <div className="md:col-span-2 xl:col-span-2 space-y-6">
          {/* // UI-REGION: Profile Details — display name, contact number,
              read-only SSO email, and the avatar upload overlay. */}
          <div className="bg-surface border border-subtle rounded-xl p-5 shadow-sm">
            <div className="flex items-center gap-2.5 pb-4 border-b border-subtle">
              <div className="w-8 h-8 rounded-lg bg-accent-primary/10 border border-accent-primary/20 text-accent-primary flex items-center justify-center">
                <FiUser className="w-4 h-4" />
              </div>
              <div>
                <h3 className="text-sm font-semibold text-primary">
                  Profile Details
                </h3>
                <p className="text-[11px] text-muted">
                  Update your identity shown across workflow logs and comments.
                </p>
              </div>
            </div>

            <form
              onSubmit={handleSaveProfile}
              className="mt-4 space-y-4 text-xs"
            >
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                <div>
                  <label className="block text-secondary font-medium mb-1">
                    Display Name
                  </label>
                  <input
                    type="text"
                    required
                    value={name}
                    onChange={(e) => setNameDraft(e.target.value)}
                    className="w-full bg-background border border-subtle rounded-lg px-3 py-2 text-primary focus:outline-none focus:border-accent-primary/50"
                  />
                </div>

                <div>
                  <label className="block text-secondary font-medium mb-1">
                    Contact Number
                  </label>
                  <input
                    type="tel"
                    value={contactNumber}
                    onChange={(e) => setContactDraft(e.target.value)}
                    placeholder="+60 12-345 6789"
                    className="w-full bg-background border border-subtle rounded-lg px-3 py-2 text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary/50"
                  />
                </div>
              </div>

              {/* Corporate email is managed by Google SSO — read-only */}
              <div>
                <label className="block text-secondary font-medium mb-1">
                  Email Address
                </label>
                <div className="w-full bg-surface-sunken/60 border border-subtle rounded-lg px-3 py-2 flex items-center justify-between gap-2 text-primary">
                  <span className="truncate">{currentUser.email}</span>
                  <span className="shrink-0 text-[10px] font-mono px-1.5 py-0.5 rounded border bg-accent-primary/10 text-accent-primary/90 border-accent-primary/20 whitespace-nowrap">
                    SSO · READ-ONLY
                  </span>
                </div>
              </div>

              {profileError && (
                <p className="text-[11px] text-danger leading-relaxed">
                  {profileError}
                </p>
              )}

              <div className="flex flex-col-reverse gap-3 pt-3 border-t border-subtle/80 sm:flex-row sm:items-center sm:justify-between">
                <div className="flex items-center gap-2.5">
                  {/* Profile picture + upload overlay button */}
                  <div className="relative group w-9 h-9 shrink-0">
                    <div className="w-full h-full rounded-full bg-surface-hover border border-strong flex items-center justify-center overflow-hidden text-[10px] font-bold text-accent-primary">
                      {avatarUrl ? (
                        <img
                          src={avatarUrl}
                          alt="Profile preview"
                          className="w-full h-full object-cover"
                        />
                      ) : (
                        avatarInitials
                      )}
                    </div>
                    <button
                      type="button"
                      title="Upload profile picture"
                      aria-label="Upload profile picture"
                      onClick={() => avatarFileRef.current?.click()}
                      className="absolute -bottom-1 -right-1 w-5 h-5 rounded-full bg-surface border border-strong shadow-md flex items-center justify-center text-muted hover:text-accent-primary hover:border-accent-primary/50 transition-colors"
                    >
                      {isUploadingAvatar ? (
                        <span className="w-2.5 h-2.5 border border-strong border-t-accent-primary rounded-full animate-spin" />
                      ) : (
                        <FiCamera className="w-2.5 h-2.5" />
                      )}
                    </button>
                    <input
                      ref={avatarFileRef}
                      type="file"
                      accept="image/*"
                      className="hidden"
                      onChange={handleAvatarFileChange}
                    />
                  </div>
                  <span className="text-[11px] text-muted">
                    Role:{" "}
                    <span className="text-secondary capitalize font-medium">
                      {currentUser.role}
                    </span>
                  </span>
                </div>

                <button
                  type="submit"
                  disabled={savingProfile}
                  className="inline-flex min-h-11 w-full items-center justify-center gap-1.5 px-3.5 py-2 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast font-semibold transition-colors shadow-sm shadow-accent-primary/40 disabled:opacity-60 disabled:cursor-wait sm:w-auto"
                >
                  {profileSaved ? (
                    <>
                      <FiCheck className="w-3.5 h-3.5" />
                      <span>Saved!</span>
                    </>
                  ) : (
                    <>
                      <FiSave className="w-3.5 h-3.5" />
                      <span>{savingProfile ? "Saving…" : "Save Changes"}</span>
                    </>
                  )}
                </button>
              </div>
            </form>
          </div>

          {/* Workspace & System Settings — admin only, backed by /api/setup.
              The wrapper stays mounted so the walkthrough can tell an empty
              (non-admin) target from a rendered one and skip its step. */}
          <div data-tour="settings-workspace">
            {currentUser.role === "admin" && <WorkspaceSettingsCard />}
          </div>

        </div>

        {/* Right Column: session & appearance */}
        <div className="md:col-span-2 xl:col-span-1 space-y-6">
          {/* No password card: credentials are Google-managed, so a password
              form here would be dead UI. */}

          {/* // UI-REGION: Active Session — logout danger zone. */}
          <div className="bg-surface border border-danger/20 rounded-xl p-5 shadow-sm">
            <div className="flex items-center gap-2.5 pb-3 border-b border-subtle">
              <div className="w-8 h-8 rounded-lg bg-danger/10 border border-danger/20 text-danger flex items-center justify-center">
                <FiLogOut className="w-4 h-4" />
              </div>
              <div>
                <h3 className="text-sm font-semibold text-primary">
                  Active Session
                </h3>
                <p className="text-[11px] text-muted">
                  Exit and invalidate your access token.
                </p>
              </div>
            </div>

            <div className="mt-3 text-xs space-y-3">
              <p className="text-[11px] text-muted leading-relaxed">
                Signing out will flush your local canvas draft caches and
                require re-authentication.
              </p>

              <button
                type="button"
                onClick={() => setShowLogoutConfirm(true)}
                className="w-full inline-flex items-center justify-center gap-2 px-3.5 py-2 rounded-lg bg-danger-fill/20 hover:bg-danger-fill/30 text-danger border border-danger/30 font-semibold text-xs transition-colors"
              >
                <FiLogOut className="w-3.5 h-3.5" />
                <span>Log Out of CASE</span>
              </button>
            </div>
          </div>

          {/* // UI-REGION: Appearance — light/dark/system theme switcher. */}
          <div
            data-tour="settings-appearance"
            className="bg-surface border border-subtle rounded-xl p-5 shadow-sm"
          >
            <div className="flex items-center gap-2.5 pb-4 border-b border-subtle">
              <div className="w-8 h-8 rounded-lg bg-accent-primary/10 border border-accent-primary/20 text-accent-primary flex items-center justify-center">
                <FiAperture className="w-4 h-4" />
              </div>
              <div>
                <h3 className="text-sm font-semibold text-primary">
                  Appearance
                </h3>
                <p className="text-[11px] text-muted">
                  Pick how CASE looks. Your choice is saved to your account and
                  applied on every device after sign-in.
                </p>
              </div>
            </div>

            <div className="mt-4 space-y-3 text-xs">
              <div className="grid grid-cols-3 gap-2">
                {themeOptions.map((option) => {
                  const Icon = option.icon;
                  const isActive = theme === option.value;

                  return (
                    <button
                      key={option.value}
                      type="button"
                      onClick={() => setTheme(option.value)}
                      aria-pressed={isActive}
                      className={`flex min-h-11 items-center justify-center gap-2 px-2 py-2 rounded-lg border font-medium transition-colors sm:px-3 ${
                        isActive
                          ? "bg-accent-primary/10 border-accent-primary/50 text-accent-primary"
                          : "border-subtle bg-background text-secondary hover:text-primary hover:border-strong"
                      }`}
                    >
                      <Icon className="w-3.5 h-3.5" />
                      <span>{option.label}</span>
                    </button>
                  );
                })}
              </div>

              <p className="text-[11px] text-muted">
                {theme === "system"
                  ? `System mode is active — CASE currently follows your OS and is using the ${resolvedTheme} theme.`
                  : `The ${theme} theme is active across this workspace.`}
              </p>
            </div>
          </div>
        </div>
      </div>

      {/* Logout Confirmation Modal */}
      <ConfirmModal
        isOpen={showLogoutConfirm}
        title="Sign Out of Session"
        message="Are you sure you want to log out? Any unsaved edits on active workflow canvases may be lost."
        confirmLabel="Yes, Log Out"
        cancelLabel="Stay Signed In"
        variant="danger"
        onConfirm={() => {
          setShowLogoutConfirm(false);
          onLogout();
        }}
        onCancel={() => setShowLogoutConfirm(false)}
      />
    </div>
  );
};

export default SettingsView;
