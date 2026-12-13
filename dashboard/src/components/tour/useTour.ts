import { useCallback, useContext, useEffect, useMemo } from "react";
import { useSession } from "../../context/SessionContext";
import { TourContext, type TourValue } from "./tourStore";
import { stepsForRole, type TourStep } from "./tourSteps";

export function useTour(): TourValue {
  const value = useContext(TourContext);
  if (!value) throw new Error("useTour must be used inside TourProvider");
  return value;
}

interface SectionTourOptions {
  /**
   * Hold the walkthrough back until the page is ready (data loaded, a detail
   * screen closed). A tour that opens on skeletons finds no target and would
   * mark itself seen for nothing.
   */
  enabled?: boolean;
}

/**
 * Attach a section's walkthrough to its view.
 *
 * The tour opens by itself ~400ms after the view mounts and its data has
 * painted, and only if this account has not seen it yet. Steps are filtered
 * first: a role or permission the person lacks removes the step, so the card
 * never points at a control the server would refuse.
 *
 * `steps` is expected to be a module-level constant, so its identity is stable
 * across renders and the effects below run once per visit.
 */
export function useSectionTour(
  section: string,
  steps: TourStep[],
  options: SectionTourOptions = {},
): { replay: () => void } {
  const { isDone, start, register, unregister } = useTour();
  const { member, can } = useSession();
  const enabled = options.enabled ?? true;
  const role = member?.role ?? null;
  // The account id (not the member object) gates the timer: a profile refresh
  // must not restart a walkthrough that is already open.
  const owner = member?.id ?? null;
  const done = isDone(section);

  const visible = useMemo(
    () => (role ? stepsForRole(steps, { role, can }) : []),
    [steps, role, can],
  );

  useEffect(() => {
    if (!enabled) return;
    register(section, visible);
    // Leaving the view hides the page-guide button: the steps describe a page
    // that is no longer on screen.
    return () => unregister(section);
  }, [enabled, section, visible, register, unregister]);

  useEffect(() => {
    // Wait for the page and the session: a tour that opens during sign-in would
    // frame nothing and mark itself complete.
    if (!enabled || done || !owner || visible.length === 0) return;
    const timer = window.setTimeout(() => start(section, visible), 400);
    return () => window.clearTimeout(timer);
  }, [enabled, done, owner, section, visible, start]);

  const replay = useCallback(
    () => start(section, visible),
    [section, visible, start],
  );

  return { replay };
}
