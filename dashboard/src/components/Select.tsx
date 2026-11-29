import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import { FiCheck, FiChevronDown } from "react-icons/fi";

export interface SelectOption {
  value: string;
  label: string;
}

interface SelectProps {
  value: string;
  options: SelectOption[];
  onChange: (value: string) => void;
  id?: string;
  disabled?: boolean;
  /** Layout overrides for the trigger (width, margin). Visual styles are fixed. */
  className?: string;
  ariaLabel?: string;
  /** Optional decorative icon shown before the current value. */
  icon?: React.ReactNode;
}

type MenuPosition =
  | { left: number; minWidth: number; top: number }
  | { left: number; minWidth: number; bottom: number };

// UI-REGION: Themed select — a native <select> popup is painted by the OS, so
// it ignores the app palette (blue highlight in both themes). This renders the
// trigger and the list from the same design tokens instead: surface fill,
// subtle border, accent-tinted selected row, muted hover. The list is portalled
// to <body> with fixed positioning so modals and scroll containers never clip
// it, and it stays keyboard operable (arrows, Home/End, Enter, Escape).
const TRIGGER_CLASSES =
  "inline-flex min-h-11 items-center justify-between gap-2 rounded-lg border border-subtle bg-surface px-3 py-2 text-left text-xs text-primary transition-colors hover:border-strong focus:outline-none focus-visible:border-accent-primary/60 focus-visible:ring-1 focus-visible:ring-accent-primary/30 disabled:cursor-not-allowed disabled:opacity-60";

export const Select: React.FC<SelectProps> = ({
  value,
  options,
  onChange,
  id,
  disabled = false,
  className = "",
  ariaLabel,
  icon,
}) => {
  const [open, setOpen] = useState(false);
  const [activeIndex, setActiveIndex] = useState(0);
  const [position, setPosition] = useState<MenuPosition | null>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  const selectedIndex = options.findIndex((option) => option.value === value);
  const selected = selectedIndex >= 0 ? options[selectedIndex] : undefined;

  const place = useCallback(() => {
    const trigger = triggerRef.current;
    if (!trigger) return;
    const rect = trigger.getBoundingClientRect();
    const left = Math.max(8, rect.left);
    const spaceBelow = window.innerHeight - rect.bottom;
    if (spaceBelow < 240 && rect.top > spaceBelow) {
      setPosition({
        left,
        minWidth: rect.width,
        bottom: window.innerHeight - rect.top + 6,
      });
    } else {
      setPosition({ left, minWidth: rect.width, top: rect.bottom + 6 });
    }
  }, []);

  const openMenu = () => {
    if (disabled || options.length === 0) return;
    setActiveIndex(selectedIndex >= 0 ? selectedIndex : 0);
    setOpen(true);
  };

  const closeMenu = (restoreFocus: boolean) => {
    setOpen(false);
    if (restoreFocus) triggerRef.current?.focus({ preventScroll: true });
  };

  const choose = (option: SelectOption) => {
    onChange(option.value);
    closeMenu(true);
  };

  useLayoutEffect(() => {
    if (!open) return;
    place();
  }, [open, place]);

  useEffect(() => {
    if (!open || !position) return;
    menuRef.current?.focus({ preventScroll: true });
  }, [open, position]);

  // The list is content-sized (never narrower than its trigger), so it can be
  // wider than the trigger to fit a label. Nudge it back inside the viewport if
  // that makes it spill past the right edge.
  useLayoutEffect(() => {
    if (!open || !position || !menuRef.current) return;
    const menu = menuRef.current.getBoundingClientRect();
    const overflow = menu.right - (window.innerWidth - 8);
    if (overflow <= 0.5) return;
    const nextLeft = Math.max(8, position.left - overflow);
    if (Math.abs(nextLeft - position.left) < 0.5) return;
    setPosition({ ...position, left: nextLeft });
  }, [open, position]);

  useEffect(() => {
    if (!open) return;
    const item = menuRef.current?.querySelector<HTMLElement>(
      `[data-index="${activeIndex}"]`,
    );
    item?.scrollIntoView({ block: "nearest" });
  }, [open, activeIndex]);

  useEffect(() => {
    if (!open) return;
    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target as Node;
      if (
        triggerRef.current?.contains(target) ||
        menuRef.current?.contains(target)
      ) {
        return;
      }
      setOpen(false);
    };
    const handleScroll = () => setOpen(false);
    document.addEventListener("pointerdown", handlePointerDown);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", handleScroll, true);
    return () => {
      document.removeEventListener("pointerdown", handlePointerDown);
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", handleScroll, true);
    };
  }, [open, place]);

  const handleMenuKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    switch (event.key) {
      case "Escape":
        event.preventDefault();
        closeMenu(true);
        break;
      case "ArrowDown":
        event.preventDefault();
        setActiveIndex((index) => (index + 1) % options.length);
        break;
      case "ArrowUp":
        event.preventDefault();
        setActiveIndex(
          (index) => (index - 1 + options.length) % options.length,
        );
        break;
      case "Home":
        event.preventDefault();
        setActiveIndex(0);
        break;
      case "End":
        event.preventDefault();
        setActiveIndex(options.length - 1);
        break;
      case "Enter":
      case " ":
        event.preventDefault();
        if (options[activeIndex]) choose(options[activeIndex]);
        break;
      case "Tab":
        closeMenu(false);
        break;
      default:
        break;
    }
  };

  const handleTriggerKeyDown = (event: React.KeyboardEvent) => {
    if (open) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      openMenu();
    }
  };

  return (
    <>
      <button
        ref={triggerRef}
        id={id}
        type="button"
        disabled={disabled}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-label={ariaLabel}
        onClick={() => (open ? closeMenu(false) : openMenu())}
        onKeyDown={handleTriggerKeyDown}
        className={`${TRIGGER_CLASSES} ${className}`}
      >
        {icon && <span className="shrink-0 text-faint">{icon}</span>}
        <span className="min-w-0 flex-1 truncate">
          {selected?.label ?? ""}
        </span>
        <FiChevronDown
          className={`h-3.5 w-3.5 shrink-0 text-muted transition-transform ${
            open ? "rotate-180" : ""
          }`}
        />
      </button>

      {open &&
        position &&
        createPortal(
          <div
            ref={menuRef}
            role="listbox"
            tabIndex={-1}
            aria-label={ariaLabel}
            onKeyDown={handleMenuKeyDown}
            style={{
              position: "fixed",
              left: `${position.left}px`,
              minWidth: `${position.minWidth}px`,
              width: "max-content",
              maxWidth: "min(24rem, calc(100vw - 1rem))",
              ...("top" in position
                ? { top: `${position.top}px` }
                : { bottom: `${position.bottom}px` }),
            }}
            className="z-[100] max-h-64 overflow-y-auto overscroll-contain rounded-xl border border-subtle bg-surface p-1 shadow-2xl focus:outline-none"
          >
            {options.map((option, index) => {
              const isSelected = option.value === value;
              return (
                <button
                  key={option.value}
                  type="button"
                  role="option"
                  aria-selected={isSelected}
                  data-index={index}
                  onClick={() => choose(option)}
                  onMouseEnter={() => setActiveIndex(index)}
                  className={`flex min-h-9 w-full items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-left text-xs transition-colors ${
                    isSelected
                      ? "bg-accent-primary/10 font-medium text-accent-primary"
                      : index === activeIndex
                        ? "bg-surface-hover text-primary"
                        : "text-secondary"
                  }`}
                >
                  <span className="min-w-0 truncate">{option.label}</span>
                  {isSelected && (
                    <FiCheck className="h-3.5 w-3.5 shrink-0" />
                  )}
                </button>
              );
            })}
          </div>,
          document.body,
        )}
    </>
  );
};

export default Select;
