import React, {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import { FiArrowLeft, FiArrowRight, FiX } from "react-icons/fi";
import type { TourStep } from "./tourSteps";

interface SectionTourProps {
  steps: TourStep[];
  /** Done, Skip and Escape all land here: the section is marked seen. */
  onDone: () => void;
}

const CARD_WIDTH = 320;
const EDGE = 12;
const GAP = 14;

function targetFor(id: string): HTMLElement | null {
  return document.querySelector<HTMLElement>(`[data-tour="${id}"]`);
}

/**
 * A target belongs to this role's screen only if it is actually rendered. A
 * hidden or zero-size node (an admin-only card for an Operator) is treated as
 * absent, so the step is dropped rather than framed as an empty ring.
 */
function isRendered(el: HTMLElement): boolean {
  const rect = el.getBoundingClientRect();
  if (rect.width < 8 || rect.height < 8) return false;
  const style = window.getComputedStyle(el);
  return style.display !== "none" && style.visibility !== "hidden";
}

function resolveSteps(steps: TourStep[]): TourStep[] {
  return steps.filter((step) => {
    const el = targetFor(step.id);
    return el !== null && isRendered(el);
  });
}

/**
 * A gentle, non-blocking page walkthrough.
 *
 * There is no dark full-screen backdrop: the page stays usable and only the
 * explained element gets a soft ring. The card is fixed-positioned, clamped to
 * the viewport, and docked to the bottom edge on phones so it can never run off
 * a 375px screen. Geometry is written straight to the DOM in a layout effect
 * (the same approach as the canvas wires) so the ring tracks a smooth scroll
 * without a React render per frame.
 */
export const SectionTour: React.FC<SectionTourProps> = ({ steps, onDone }) => {
  // Resolved once, when the tour opens. By then the section has rendered (the
  // provider waits for it), so this is the role-correct list.
  const [sequence] = useState<TourStep[]>(() => resolveSteps(steps));
  const [index, setIndex] = useState(0);
  const cardRef = useRef<HTMLDivElement>(null);
  const ringRef = useRef<HTMLDivElement>(null);
  const targetRef = useRef<HTMLElement | null>(null);
  const titleId = useId();
  const bodyId = useId();

  const step = sequence[index] ?? null;
  const isLast = index >= sequence.length - 1;
  const total = sequence.length;

  // Nothing this role can use is on screen. Show nothing and do NOT mark the
  // section seen: a slow paint would otherwise record a walkthrough nobody saw.
  // The next visit tries again.

  const place = useCallback(() => {
    const el = targetRef.current;
    const card = cardRef.current;
    const ring = ringRef.current;
    if (!el || !card || !ring) return;
    if (!el.isConnected) {
      // The view replaced its content (a detail screen opened); drop the ring
      // and let the card finish the walkthrough without a bogus frame.
      ring.style.opacity = "0";
      return;
    }

    const rect = el.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const pad = 6;

    Object.assign(ring.style, {
      left: `${rect.left - pad}px`,
      top: `${rect.top - pad}px`,
      width: `${rect.width + pad * 2}px`,
      height: `${rect.height + pad * 2}px`,
      opacity: "1",
    });

    const mobile = vw < 640;
    const width = mobile ? vw - EDGE * 2 : Math.min(CARD_WIDTH, vw - EDGE * 2);
    card.style.width = `${width}px`;
    const height = card.offsetHeight;

    if (mobile) {
      // Phones: a clean bottom-docked sheet, always inside the viewport.
      Object.assign(card.style, {
        left: `${EDGE}px`,
        top: `${Math.max(EDGE, vh - height - EDGE)}px`,
      });
      return;
    }

    const preferred = step?.placement ?? "bottom";
    const order = [preferred, "bottom", "top", "right", "left"] as const;
    const fits = (placement: (typeof order)[number]) => {
      if (placement === "bottom") return rect.bottom + GAP + height <= vh - EDGE;
      if (placement === "top") return rect.top - GAP - height >= EDGE;
      if (placement === "right") return rect.right + GAP + width <= vw - EDGE;
      return rect.left - GAP - width >= EDGE;
    };
    const placement = order.find(fits) ?? "bottom";

    let left = rect.left + rect.width / 2 - width / 2;
    let top = rect.bottom + GAP;
    if (placement === "top") top = rect.top - GAP - height;
    if (placement === "right") {
      left = rect.right + GAP;
      top = rect.top + rect.height / 2 - height / 2;
    }
    if (placement === "left") {
      left = rect.left - GAP - width;
      top = rect.top + rect.height / 2 - height / 2;
    }

    Object.assign(card.style, {
      left: `${Math.min(Math.max(EDGE, left), Math.max(EDGE, vw - width - EDGE))}px`,
      top: `${Math.min(Math.max(EDGE, top), Math.max(EDGE, vh - height - EDGE))}px`,
    });
  }, [step]);

  // Anchor to the current step: scroll it into view, then frame it.
  useLayoutEffect(() => {
    if (!step) return;
    const el = targetFor(step.id);
    targetRef.current = el;
    if (!el) return;
    el.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "nearest" });
    place();
    // The smooth scroll continues after this frame; the scroll listener below
    // keeps the ring on the element while it moves.
    const settle = window.setTimeout(place, 320);
    return () => window.clearTimeout(settle);
  }, [step, place]);

  useEffect(() => {
    const handler = () => place();
    window.addEventListener("scroll", handler, true);
    window.addEventListener("resize", handler);
    return () => {
      window.removeEventListener("scroll", handler, true);
      window.removeEventListener("resize", handler);
    };
  }, [place]);

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        onDone();
        return;
      }
      if (event.key === "ArrowRight") {
        event.preventDefault();
        if (isLast) onDone();
        else setIndex((current) => Math.min(current + 1, sequence.length - 1));
      }
      if (event.key === "ArrowLeft") {
        event.preventDefault();
        setIndex((current) => Math.max(current - 1, 0));
      }
    };
    window.addEventListener("keydown", handleKeyDown, true);
    return () => window.removeEventListener("keydown", handleKeyDown, true);
  }, [isLast, onDone, sequence.length]);

  if (!step) return null;

  return createPortal(
    <>
      {/* Soft highlight ring — no dimming layer, the page stays interactive. */}
      <div
        ref={ringRef}
        aria-hidden="true"
        className="pointer-events-none fixed z-[95] rounded-xl border-2 border-accent-primary/70 bg-accent-primary/[0.06] opacity-0 shadow-lg transition-[left,top,width,height,opacity] duration-200 ease-out motion-reduce:transition-none"
      />

      <div
        ref={cardRef}
        role="dialog"
        aria-modal="false"
        aria-labelledby={titleId}
        aria-describedby={bodyId}
        className="fixed z-[100] rounded-xl border border-subtle bg-surface p-4 shadow-2xl"
        style={{ left: EDGE, top: EDGE }}
      >
        <div className="flex items-start justify-between gap-3">
          <span className="text-[10px] font-mono font-semibold uppercase tracking-wider text-accent-primary">
            {index + 1} of {total}
          </span>
          <button
            type="button"
            onClick={onDone}
            aria-label="Skip this walkthrough"
            className="-my-1 -mr-1 inline-flex min-h-9 min-w-9 items-center justify-center rounded-lg text-faint transition-colors hover:bg-surface-hover hover:text-primary"
          >
            <FiX className="h-4 w-4" />
          </button>
        </div>

        <h2 id={titleId} className="mt-1.5 text-sm font-semibold text-primary">
          {step.title}
        </h2>
        <p id={bodyId} className="mt-1 text-xs leading-relaxed text-muted">
          {step.body}
        </p>

        <div className="mt-3.5 flex items-center justify-between gap-2">
          <button
            type="button"
            onClick={onDone}
            className="inline-flex min-h-9 items-center rounded-lg px-2 text-[11px] font-medium text-faint transition-colors hover:text-secondary"
          >
            Skip
          </button>

          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => setIndex((current) => Math.max(current - 1, 0))}
              disabled={index === 0}
              className="inline-flex min-h-9 items-center gap-1 rounded-lg border border-subtle px-2.5 text-[11px] font-medium text-secondary transition-colors hover:bg-surface-hover disabled:cursor-not-allowed disabled:opacity-40"
            >
              <FiArrowLeft className="h-3 w-3" />
              Back
            </button>
            <button
              type="button"
              onClick={() => {
                if (isLast) onDone();
                else setIndex((current) => current + 1);
              }}
              className="inline-flex min-h-9 items-center gap-1 rounded-lg bg-accent-primary px-3 text-[11px] font-semibold text-accent-contrast transition-colors hover:bg-accent-primary-hover"
            >
              {isLast ? "Done" : "Next"}
              {!isLast && <FiArrowRight className="h-3 w-3" />}
            </button>
          </div>
        </div>
      </div>
    </>,
    document.body,
  );
};

export default SectionTour;
