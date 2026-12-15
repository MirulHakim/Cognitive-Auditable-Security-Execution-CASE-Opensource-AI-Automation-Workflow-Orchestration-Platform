import React from "react";

interface OnboardingHintProps {
  title: string;
  body: string;
  /** Primary action, usually the one control that unblocks this screen. */
  actionLabel?: string;
  onAction?: () => void;
  /** Optional second action, for a screen with two valid starts. */
  secondaryLabel?: string;
  onSecondary?: () => void;
  /** Marks the block as a walkthrough target. */
  dataTour?: string;
}

/**
 * One plain "what to do next" panel for an empty screen.
 *
 * Empty lists say what is missing; this says what to do about it. It only
 * renders real buttons: a caller without the permission to act passes no
 * action, and the hint stays text.
 */
export const OnboardingHint: React.FC<OnboardingHintProps> = ({
  title,
  body,
  actionLabel,
  onAction,
  secondaryLabel,
  onSecondary,
  dataTour,
}) => (
  <div
    data-tour={dataTour}
    className="rounded-xl border border-dashed border-accent-primary/30 bg-accent-primary/[0.04] px-4 py-5"
  >
    <p className="text-sm font-semibold text-primary">{title}</p>
    <p className="mt-1 max-w-2xl text-xs leading-relaxed text-muted">{body}</p>
    {(actionLabel || secondaryLabel) && (
      <div className="mt-3 flex flex-col gap-2 sm:flex-row">
        {actionLabel && onAction && (
          <button
            type="button"
            onClick={onAction}
            className="inline-flex min-h-11 w-full items-center justify-center rounded-lg bg-accent-primary px-3.5 text-xs font-semibold text-accent-contrast hover:bg-accent-primary-hover sm:w-auto"
          >
            {actionLabel}
          </button>
        )}
        {secondaryLabel && onSecondary && (
          <button
            type="button"
            onClick={onSecondary}
            className="inline-flex min-h-11 w-full items-center justify-center rounded-lg border border-strong bg-surface px-3.5 text-xs font-medium text-secondary hover:bg-surface-hover sm:w-auto"
          >
            {secondaryLabel}
          </button>
        )}
      </div>
    )}
  </div>
);

export default OnboardingHint;
