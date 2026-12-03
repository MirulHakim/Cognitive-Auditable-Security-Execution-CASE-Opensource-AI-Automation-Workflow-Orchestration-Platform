import React, {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import { FiCheck, FiChevronDown, FiSearch } from "react-icons/fi";

export interface SearchSelectOption {
  value: string;
  /** Shown when selected and as the primary line in the list (e.g. a name). */
  label: string;
  /** Secondary line, also searched (e.g. an email or Telegram id). */
  detail?: string;
}

interface SearchSelectProps {
  value: string;
  options: SearchSelectOption[];
  onChange: (value: string) => void;
  /** Closed state text when nothing is selected. */
  placeholder?: string;
  /** Text shown in the field while the list is open. */
  searchPlaceholder?: string;
  emptyLabel?: string;
  ariaLabel?: string;
  /** Layout overrides (width, margin). Visual styles are fixed. */
  className?: string;
  id?: string;
}

type MenuPosition =
  | { left: number; width: number; top: number }
  | { left: number; width: number; bottom: number };

const FIELD_CLASSES =
  "min-h-11 w-full rounded-lg border border-subtle bg-surface pl-8 pr-8 text-xs text-primary transition-colors placeholder:text-faint hover:border-strong focus:border-accent-primary focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-primary/30";

// UI-REGION: Searchable select — the field itself is the search input, so there
// is no separate trigger plus search box. Clicking or focusing it opens the
// list; typing narrows it by name, email, Telegram id/username or id; choosing
// closes it and the field shows the selected name. Portalled so the settings
// drawer never clips it, and keyboard operable (arrows, Home/End, Enter, Escape).
export const SearchSelect: React.FC<SearchSelectProps> = ({
  value,
  options,
  onChange,
  placeholder = "Choose an option",
  searchPlaceholder = "Search…",
  emptyLabel = "No matches",
  ariaLabel,
  className = "",
  id,
}) => {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const [position, setPosition] = useState<MenuPosition | null>(null);
  const fieldRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const listboxId = useId();

  const selected = options.find((option) => option.value === value);

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return options;
    return options.filter((option) =>
      `${option.label} ${option.detail ?? ""} ${option.value}`
        .toLowerCase()
        .includes(needle),
    );
  }, [options, query]);

  const closeMenu = useCallback((restoreFocus = false) => {
    setOpen(false);
    setQuery("");
    if (restoreFocus) inputRef.current?.focus({ preventScroll: true });
  }, []);

  const openMenu = useCallback(() => {
    setQuery("");
    const selectedIndex = options.findIndex((option) => option.value === value);
    setActiveIndex(selectedIndex >= 0 ? selectedIndex : 0);
    setOpen(true);
  }, [options, value]);

  const place = useCallback(() => {
    const field = fieldRef.current;
    if (!field) return;
    const rect = field.getBoundingClientRect();
    const width = Math.max(rect.width, 240);
    const left = Math.min(
      Math.max(8, rect.left),
      Math.max(8, window.innerWidth - width - 8),
    );
    const spaceBelow = window.innerHeight - rect.bottom;
    if (spaceBelow < 280 && rect.top > spaceBelow) {
      setPosition({ left, width, bottom: window.innerHeight - rect.top + 6 });
    } else {
      setPosition({ left, width, top: rect.bottom + 6 });
    }
  }, []);

  const choose = (option: SearchSelectOption) => {
    onChange(option.value);
    closeMenu(true);
  };

  useLayoutEffect(() => {
    if (open) place();
  }, [open, place]);

  // Keep the highlighted row inside the filtered list as the query narrows it.
  useEffect(() => {
    setActiveIndex((index) => Math.min(index, Math.max(0, filtered.length - 1)));
  }, [filtered.length]);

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
        fieldRef.current?.contains(target) ||
        menuRef.current?.contains(target)
      ) {
        return;
      }
      closeMenu();
    };
    // Scrolling inside the popover keeps it usable; page scroll closes it.
    const handleScroll = (event: Event) => {
      if (menuRef.current?.contains(event.target as Node)) return;
      closeMenu();
    };
    document.addEventListener("pointerdown", handlePointerDown);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", handleScroll, true);
    return () => {
      document.removeEventListener("pointerdown", handlePointerDown);
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", handleScroll, true);
    };
  }, [open, place, closeMenu]);

  const handleKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    switch (event.key) {
      case "Escape":
        event.preventDefault();
        // Close only the list, not the settings drawer behind it.
        event.stopPropagation();
        if (open) closeMenu(true);
        break;
      case "ArrowDown":
        event.preventDefault();
        if (!open) {
          openMenu();
        } else if (filtered.length) {
          setActiveIndex((index) => (index + 1) % filtered.length);
        }
        break;
      case "ArrowUp":
        event.preventDefault();
        if (!open) {
          openMenu();
        } else if (filtered.length) {
          setActiveIndex(
            (index) => (index - 1 + filtered.length) % filtered.length,
          );
        }
        break;
      case "Home":
        if (!open) break;
        event.preventDefault();
        setActiveIndex(0);
        break;
      case "End":
        if (!open) break;
        event.preventDefault();
        setActiveIndex(Math.max(0, filtered.length - 1));
        break;
      case "Enter":
        event.preventDefault();
        if (open && filtered[activeIndex]) choose(filtered[activeIndex]);
        break;
      case "Tab":
        if (open) closeMenu();
        break;
      default:
        break;
    }
  };

  return (
    <>
      <div ref={fieldRef} className={`relative ${className}`}>
        <FiSearch className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-faint" />
        <input
          ref={inputRef}
          id={id}
          type="text"
          role="combobox"
          aria-expanded={open}
          aria-controls={listboxId}
          aria-autocomplete="list"
          aria-activedescendant={
            open && filtered[activeIndex]
              ? `${listboxId}-option-${activeIndex}`
              : undefined
          }
          aria-label={ariaLabel}
          value={open ? query : (selected?.label ?? "")}
          onChange={(event) => {
            if (!open) openMenu();
            setQuery(event.target.value);
          }}
          onFocus={() => {
            if (!open) openMenu();
          }}
          onClick={() => {
            if (!open) openMenu();
          }}
          onKeyDown={handleKeyDown}
          placeholder={open ? searchPlaceholder : placeholder}
          spellCheck={false}
          autoComplete="off"
          className={FIELD_CLASSES}
        />
        <FiChevronDown
          className={`pointer-events-none absolute right-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted transition-transform ${
            open ? "rotate-180" : ""
          }`}
        />
      </div>

      {open &&
        position &&
        createPortal(
          <div
            ref={menuRef}
            style={{
              position: "fixed",
              left: `${position.left}px`,
              width: `${position.width}px`,
              ...("top" in position
                ? { top: `${position.top}px` }
                : { bottom: `${position.bottom}px` }),
            }}
            className="z-[100] rounded-xl border border-subtle bg-surface p-1.5 shadow-2xl"
          >
            <div
              id={listboxId}
              role="listbox"
              aria-label={ariaLabel}
              className="max-h-56 overflow-y-auto overscroll-contain"
            >
              {filtered.length === 0 ? (
                <p className="px-2.5 py-3 text-[11px] text-faint">{emptyLabel}</p>
              ) : (
                filtered.map((option, index) => {
                  const isSelected = option.value === value;
                  return (
                    <button
                      key={option.value}
                      id={`${listboxId}-option-${index}`}
                      type="button"
                      role="option"
                      aria-selected={isSelected}
                      data-index={index}
                      onClick={() => choose(option)}
                      onMouseEnter={() => setActiveIndex(index)}
                      className={`flex min-h-11 w-full items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left transition-colors ${
                        isSelected
                          ? "bg-accent-primary/10 text-accent-primary"
                          : index === activeIndex
                            ? "bg-surface-hover text-primary"
                            : "text-secondary"
                      }`}
                    >
                      <span className="min-w-0 flex-1">
                        <span
                          className={`block truncate text-xs ${
                            isSelected ? "font-medium" : ""
                          }`}
                        >
                          {option.label}
                        </span>
                        {option.detail && (
                          <span className="block truncate text-[11px] text-faint">
                            {option.detail}
                          </span>
                        )}
                      </span>
                      {isSelected && (
                        <FiCheck className="h-3.5 w-3.5 shrink-0" />
                      )}
                    </button>
                  );
                })
              )}
            </div>
          </div>,
          document.body,
        )}
    </>
  );
};

export default SearchSelect;
