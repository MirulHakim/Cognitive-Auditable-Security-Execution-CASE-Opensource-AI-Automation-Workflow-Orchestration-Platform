import React, {
  useCallback,
  useMemo,
  useRef,
  useState,
} from "react";
import { completeTutorial } from "../../api/client";
import { useSession } from "../../context/SessionContext";
import SectionTour from "./SectionTour";
import { TourContext, type TourValue } from "./tourStore";
import type { TourStep } from "./tourSteps";

const EMPTY: string[] = [];

interface ActiveTour {
  id: number;
  section: string;
  steps: TourStep[];
}

/**
 * Per-account first-timer walkthrough state.
 *
 * Completion lives on the operator row (`completed_tutorials`), not in
 * localStorage, so a brand-new teammate starts with every section unseen while
 * a returning one never sees a tour twice — on any browser and through any
 * restart. Updates are optimistic: the card closes at once and the POST is
 * fire-and-forget, which is safe because the endpoint is idempotent.
 */
export function TourProvider({ children }: { children: React.ReactNode }) {
  const { member } = useSession();
  const owner = member?.id ?? null;

  const serverCompleted = useMemo(
    () => new Set(member?.completedTutorials ?? EMPTY),
    [member],
  );

  // Optimistic keys are scoped to the account that produced them, so signing
  // into another account can never inherit the previous one's progress.
  const [local, setLocal] = useState<{ owner: string | null; keys: string[] }>({
    owner: null,
    keys: [],
  });
  const localKeys = local.owner === owner ? local.keys : EMPTY;

  const [active, setActive] = useState<ActiveTour | null>(null);
  const [currentSection, setCurrentSection] = useState<string | null>(null);

  // Refs are only touched inside callbacks: `activeSection` lets a finish/skip
  // know which section to persist without reading state during render, and the
  // registry holds the steps behind the page-guide button.
  const activeSection = useRef<string | null>(null);
  const registry = useRef(new Map<string, TourStep[]>());
  const sequence = useRef(0);

  const isDone = useCallback(
    (section: string) => serverCompleted.has(section) || localKeys.includes(section),
    [serverCompleted, localKeys],
  );

  const markComplete = useCallback(
    (section: string) => {
      if (!owner) return;
      setLocal((previous) => {
        const keys = previous.owner === owner ? previous.keys : EMPTY;
        if (keys.includes(section)) return previous;
        return { owner, keys: [...keys, section] };
      });
      // The server appends at most once; a retry or a double click is harmless.
      void completeTutorial(section).catch(() => undefined);
    },
    [owner],
  );

  const start = useCallback((section: string, steps: TourStep[]) => {
    sequence.current += 1;
    activeSection.current = section;
    setActive({ id: sequence.current, section, steps });
  }, []);

  const register = useCallback((section: string, steps: TourStep[]) => {
    registry.current.set(section, steps);
    setCurrentSection(section);
    // Leaving a section closes its tour instead of leaving a card behind; it is
    // not marked complete, so it can greet the member on their next visit.
    if (activeSection.current && activeSection.current !== section) {
      activeSection.current = null;
      setActive(null);
    }
  }, []);

  const unregister = useCallback((section: string) => {
    setCurrentSection((current) => (current === section ? null : current));
  }, []);

  const replayCurrent = useCallback(() => {
    if (!currentSection) return;
    const steps = registry.current.get(currentSection);
    if (steps && steps.length > 0) start(currentSection, steps);
  }, [currentSection, start]);

  const finish = useCallback(() => {
    const section = activeSection.current;
    activeSection.current = null;
    setActive(null);
    if (section) markComplete(section);
  }, [markComplete]);

  const value = useMemo<TourValue>(
    () => ({
      isDone,
      markComplete,
      start,
      register,
      unregister,
      replayCurrent,
      currentSection,
    }),
    [
      isDone,
      markComplete,
      start,
      register,
      unregister,
      replayCurrent,
      currentSection,
    ],
  );

  return (
    <TourContext.Provider value={value}>
      {children}
      {active && (
        <SectionTour key={active.id} steps={active.steps} onDone={finish} />
      )}
    </TourContext.Provider>
  );
}

export default TourProvider;
