import { useEffect, useState } from "react";

/**
 * True below 768px, where the mobile navigation drawer is used.
 *
 * The workflow builder docks its details sidebar from 768px up. Below that the
 * same content is shown in the slide-over panel. This hook lets the builder
 * pick one surface at a time, and move cleanly when the window is resized.
 *
 * jsdom has no `matchMedia`, so the default is "not compact": a test, or any
 * environment without the API, gets the desktop surface.
 */
const QUERY = "(max-width: 767px)";

function matches(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
    return false;
  }
  return window.matchMedia(QUERY).matches;
}

export function useCompactViewport(): boolean {
  const [compact, setCompact] = useState(matches);

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
      return;
    }
    const media = window.matchMedia(QUERY);
    const onChange = () => setCompact(media.matches);
    onChange();
    media.addEventListener?.("change", onChange);
    return () => media.removeEventListener?.("change", onChange);
  }, []);

  return compact;
}
