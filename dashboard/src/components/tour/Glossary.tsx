import React, { useEffect, useId, useState } from "react";
import { createPortal } from "react-dom";
import { FiBookOpen, FiX } from "react-icons/fi";
import { GLOSSARY } from "./tourSteps";

/**
 * A small word list for the terms the dashboard uses.
 *
 * Sits next to the page-guide `?` in the header. The panel is a bottom sheet on
 * phones and a right-side drawer from 640px up, so it never covers the mobile
 * nav drawer for long and never traps the page.
 */
export const GlossaryPanel: React.FC<{ onClose: () => void }> = ({ onClose }) => {
  const titleId = useId();

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return createPortal(
    <>
      <div
        className="fixed inset-0 z-[110] bg-black/40 sm:bg-black/20"
        onClick={onClose}
        aria-hidden="true"
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className="fixed z-[111] inset-x-0 bottom-0 max-h-[75dvh] overflow-y-auto rounded-t-2xl border border-subtle bg-surface p-5 shadow-2xl sm:inset-y-0 sm:right-0 sm:left-auto sm:bottom-auto sm:max-h-none sm:w-96 sm:rounded-none sm:rounded-l-2xl"
      >
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2 id={titleId} className="text-sm font-semibold text-primary">
              Words used in CASE
            </h2>
            <p className="mt-0.5 text-[11px] text-muted">
              Short meanings. Close this to go back to the page.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close the glossary"
            className="-my-1 -mr-1 inline-flex min-h-9 min-w-9 items-center justify-center rounded-lg text-faint hover:bg-surface-hover hover:text-primary"
          >
            <FiX className="h-4 w-4" />
          </button>
        </div>

        <dl className="mt-4 space-y-3">
          {GLOSSARY.map((entry) => (
            <div key={entry.term}>
              <dt className="text-xs font-semibold text-secondary">{entry.term}</dt>
              <dd className="mt-0.5 text-[11px] leading-relaxed text-muted">
                {entry.definition}
              </dd>
            </div>
          ))}
        </dl>
      </div>
    </>,
    document.body,
  );
};

/** Header control: opens the glossary. */
export const GlossaryButton: React.FC = () => {
  const [open, setOpen] = useState(false);

  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        aria-label="Open the glossary"
        title="Glossary"
        className="relative inline-flex min-h-11 min-w-11 items-center justify-center text-muted hover:text-secondary hover:bg-surface-sunken rounded-lg transition-colors"
      >
        <FiBookOpen className="w-4 h-4" />
      </button>
      {open && <GlossaryPanel onClose={() => setOpen(false)} />}
    </>
  );
};

export default GlossaryButton;
