import { createContext } from "react";
import type { TourStep } from "./tourSteps";

/**
 * The tour engine's shared state. Kept in its own module (no components, no
 * JSX) so the provider file stays a components-only module and the hooks can
 * be imported anywhere without pulling the provider in.
 */
export interface TourValue {
  /** True once this account finished, skipped or auto-skipped the section. */
  isDone: (section: string) => boolean;
  /** Persist a section immediately (optimistic) and stop showing its tour. */
  markComplete: (section: string) => void;
  /** Open a section's walkthrough now (used by the page-guide button). */
  start: (section: string, steps: TourStep[]) => void;
  /** Declare the mounted section and its steps for the page-guide button. */
  register: (section: string, steps: TourStep[]) => void;
  /** Clear the current section when its view unmounts. */
  unregister: (section: string) => void;
  /** Replay the currently mounted section's walkthrough. */
  replayCurrent: () => void;
  /** Section whose view is mounted, or null before the first view registers. */
  currentSection: string | null;
}

export const TourContext = createContext<TourValue | null>(null);
