import { useCallback, useContext, useEffect } from "react";
import { useSession } from "../../context/SessionContext";
import { TourContext, type TourValue } from "./tourStore";
import type { TourStep } from "./tourSteps";

export function useTour(): TourValue {
  const value = useContext(TourContext);
  if (!value) throw new Error("useTour must be used inside TourProvider");
  return value;
}

/**
 * Attach a section's walkthrough to its view.
 *
 * The tour opens by itself ~400ms after the view mounts, once its own data has
 * had a chance to paint, and only if this account has not seen it yet. The
 * returned `replay` re-opens it on demand.
 *
 * `steps` is expected to be a module-level constant, so its identity is stable
 * across renders and the effects below run once per visit.
 */
export function useSectionTour(
  section: string,
  steps: TourStep[],
): { replay: () => void } {
  const { isDone, start, register, unregister } = useTour();
  // `steps` is a constant, so this is the same value every render. The account
  // id (not the member object) gates the timer: a profile refresh must not
  // restart a walkthrough that is already open.
  const { member } = useSession();
  const owner = member?.id ?? null;
  const done = isDone(section);

  useEffect(() => {
    register(section, steps);
    // Leaving the view hides the page-guide button: the steps describe a page
    // that is no longer on screen.
    return () => unregister(section);
  }, [section, steps, register, unregister]);

  useEffect(() => {
    // Wait for the page to settle and for the session to be known: a tour that
    // opens during sign-in would frame nothing and mark itself complete.
    if (done || !owner) return;
    const timer = window.setTimeout(() => start(section, steps), 400);
    return () => window.clearTimeout(timer);
  }, [done, owner, section, steps, start]);

  const replay = useCallback(
    () => start(section, steps),
    [section, steps, start],
  );

  return { replay };
}
