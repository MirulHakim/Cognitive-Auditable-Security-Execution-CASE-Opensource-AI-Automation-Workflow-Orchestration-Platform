import React from "react";
import { FiHelpCircle } from "react-icons/fi";
import { useTour } from "./useTour";

/**
 * Optional `?` control: replays the current page's walkthrough on demand.
 *
 * It only appears once a section has registered its steps, and it never starts
 * a tour by itself — auto-opening happens at most once per account and page.
 */
export const PageGuideButton: React.FC = () => {
  const { currentSection, replayCurrent } = useTour();
  if (!currentSection) return null;

  return (
    <button
      type="button"
      onClick={replayCurrent}
      aria-label="Open the page guide"
      title="Page guide"
      className="relative inline-flex min-h-11 min-w-11 items-center justify-center text-muted hover:text-secondary hover:bg-surface-sunken rounded-lg transition-colors"
    >
      <FiHelpCircle className="w-4 h-4" />
    </button>
  );
};

export default PageGuideButton;
