import React, { useState } from "react";
import { FiPlus, FiX } from "react-icons/fi";
import type { NodeField } from "../../../lib/nodeCatalog";

interface NodeSettingsFieldsProps {
  fields: NodeField[];
  config: Record<string, unknown>;
  onChange: (key: string, value: unknown) => void;
  disabled?: boolean;
}

const label = "text-[10px] font-bold uppercase tracking-wider text-muted";
const control =
  "mt-1 w-full bg-background border border-subtle rounded-lg px-2.5 py-1.5 text-xs text-primary focus:outline-none focus:border-accent-primary/50 disabled:opacity-60";

function ChipList({
  value,
  placeholder,
  disabled,
  onChange,
}: {
  value: string[];
  placeholder?: string;
  disabled?: boolean;
  onChange: (next: string[]) => void;
}) {
  const [draft, setDraft] = useState("");

  const add = () => {
    const entry = draft.trim();
    if (!entry) return;
    if (!value.includes(entry)) onChange([...value, entry]);
    setDraft("");
  };

  return (
    <div className="mt-1 space-y-1.5">
      <div className="flex flex-wrap gap-1.5">
        {value.length === 0 && <span className="text-[10px] text-faint">None yet.</span>}
        {value.map((entry) => (
          <span
            key={entry}
            className="inline-flex items-center gap-1 rounded border border-subtle bg-surface-hover px-1.5 py-0.5 text-[10px] text-secondary"
          >
            {entry}
            <button
              type="button"
              disabled={disabled}
              onClick={() => onChange(value.filter((item) => item !== entry))}
              className="text-faint hover:text-danger disabled:opacity-40"
              aria-label={`Remove ${entry}`}
            >
              <FiX className="w-2.5 h-2.5" />
            </button>
          </span>
        ))}
      </div>
      <div className="flex gap-1.5">
        <input
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              add();
            }
          }}
          placeholder={placeholder}
          disabled={disabled}
          className={control}
        />
        <button
          type="button"
          onClick={add}
          disabled={disabled || draft.trim() === ""}
          className="shrink-0 inline-flex items-center gap-1 rounded-lg border border-subtle px-2 text-[10px] text-secondary hover:bg-surface-hover disabled:opacity-40"
        >
          <FiPlus className="w-3 h-3" />
          Add
        </button>
      </div>
    </div>
  );
}

/**
 * Renders one node's settings from the catalogue's field list. Every node type
 * therefore gets its own panel without a bespoke component per type.
 */
export const NodeSettingsFields: React.FC<NodeSettingsFieldsProps> = ({
  fields,
  config,
  onChange,
  disabled,
}) => {
  if (fields.length === 0) {
    return (
      <p className="text-[10px] text-faint">This step has nothing extra to set up.</p>
    );
  }

  return (
    <div className="space-y-3">
      {fields.map((field) => {
        const raw = config[field.key];
        const value = raw === undefined ? field.default : raw;

        if (field.kind === "checkbox") {
          return (
            <label key={field.key} className="flex items-start gap-2 text-[11px] text-secondary">
              <input
                type="checkbox"
                checked={Boolean(value)}
                disabled={disabled}
                onChange={(event) => onChange(field.key, event.target.checked)}
                className="mt-0.5 accent-[var(--accent-primary,#6366f1)]"
              />
              <span>
                {field.label}
                {field.help && <span className="block text-[10px] text-faint">{field.help}</span>}
              </span>
            </label>
          );
        }

        if (field.kind === "multiselect") {
          const selected = Array.isArray(value) ? (value as string[]) : [];
          return (
            <div key={field.key}>
              <span className={label}>{field.label}</span>
              <div className="mt-1.5 flex flex-wrap gap-1.5">
                {(field.options ?? []).map((option) => {
                  const active = selected.includes(option);
                  return (
                    <button
                      key={option}
                      type="button"
                      disabled={disabled}
                      onClick={() => {
                        const next = active
                          ? selected.filter((entry) => entry !== option)
                          : [...selected, option];
                        onChange(field.key, next.length > 0 ? next : [option]);
                      }}
                      className={`px-2 py-1 rounded border text-[10px] font-mono uppercase transition-colors disabled:opacity-60 ${
                        active
                          ? "border-accent-primary/50 bg-accent-primary/10 text-accent-primary"
                          : "border-subtle text-muted hover:border-strong"
                      }`}
                    >
                      {option}
                    </button>
                  );
                })}
              </div>
              {field.help && <p className="mt-1 text-[10px] text-faint">{field.help}</p>}
            </div>
          );
        }

        if (field.kind === "chips") {
          return (
            <div key={field.key}>
              <span className={label}>{field.label}</span>
              <ChipList
                value={Array.isArray(value) ? (value as string[]).map(String) : []}
                placeholder={field.placeholder}
                disabled={disabled}
                onChange={(next) => onChange(field.key, next)}
              />
              {field.help && <p className="mt-1 text-[10px] text-faint">{field.help}</p>}
            </div>
          );
        }

        if (field.kind === "select") {
          return (
            <label key={field.key} className="block">
              <span className={label}>{field.label}</span>
              <select
                value={String(value ?? "")}
                disabled={disabled}
                onChange={(event) => onChange(field.key, event.target.value)}
                className={control}
              >
                {(field.options ?? []).map((option) => (
                  <option key={option} value={option}>
                    {field.optionLabels?.[option] ?? (option === "" ? "Not set" : option)}
                  </option>
                ))}
              </select>
              {field.help && <p className="mt-1 text-[10px] text-faint">{field.help}</p>}
            </label>
          );
        }

        if (field.kind === "textarea") {
          return (
            <label key={field.key} className="block">
              <span className={label}>{field.label}</span>
              <textarea
                value={String(value ?? "")}
                rows={3}
                disabled={disabled}
                placeholder={field.placeholder}
                onChange={(event) => onChange(field.key, event.target.value)}
                className={control}
              />
              {field.help && <p className="mt-1 text-[10px] text-faint">{field.help}</p>}
            </label>
          );
        }

        if (field.kind === "number") {
          return (
            <label key={field.key} className="block">
              <span className={label}>{field.label}</span>
              <input
                type="number"
                value={value === undefined || value === null ? "" : Number(value)}
                min={field.min}
                max={field.max}
                step="any"
                disabled={disabled}
                onChange={(event) =>
                  onChange(field.key, event.target.value === "" ? null : Number(event.target.value))
                }
                className={control}
              />
              {field.help && <p className="mt-1 text-[10px] text-faint">{field.help}</p>}
            </label>
          );
        }

        return (
          <label key={field.key} className="block">
            <span className={label}>{field.label}</span>
            <input
              value={String(value ?? "")}
              placeholder={field.placeholder}
              disabled={disabled}
              onChange={(event) => onChange(field.key, event.target.value)}
              className={control}
            />
            {field.help && <p className="mt-1 text-[10px] text-faint">{field.help}</p>}
          </label>
        );
      })}
    </div>
  );
};

export default NodeSettingsFields;
