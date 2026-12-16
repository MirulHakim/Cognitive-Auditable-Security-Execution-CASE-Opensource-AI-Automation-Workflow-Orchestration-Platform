import { useEffect, useState } from "react";

export type RecipientChannel = "GMAIL" | "TELEGRAM";

const MAX_RECIPIENTS = 50;
const GMAIL_PATTERN = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;
const TELEGRAM_NUMERIC = /^-?\d{1,20}$/;
const TELEGRAM_HANDLE = /^[A-Za-z][A-Za-z0-9_]{2,31}$/;

/** Split an older single string or comma/newline text into separate entries. */
export function recipientValues(value: string | string[] | undefined | null): string[] {
  if (Array.isArray(value)) {
    return value.map((item) => String(item ?? "").trim()).filter(Boolean);
  }
  if (!value) return [];
  return String(value)
    .split(/[,;\n]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

export function canonicalRecipient(channel: RecipientChannel, value: string): string {
  let text = String(value ?? "").trim();
  if (channel === "TELEGRAM") {
    if (text.toLowerCase().startsWith("tg:")) text = text.slice(3).trim();
    text = text.replace(/^@/, "");
    return text.toLowerCase();
  }
  return text.toLowerCase();
}

export function isValidRecipient(channel: RecipientChannel, value: string): boolean {
  const text = String(value ?? "").trim();
  if (!text) return false;
  if (channel === "GMAIL") return GMAIL_PATTERN.test(text);
  let candidate = text;
  if (candidate.toLowerCase().startsWith("tg:")) candidate = candidate.slice(3).trim();
  candidate = candidate.replace(/^@/, "");
  return TELEGRAM_NUMERIC.test(candidate) || TELEGRAM_HANDLE.test(candidate);
}

interface RecipientListFieldProps {
  channel: RecipientChannel;
  value: string | string[] | undefined;
  onChange: (values: string[]) => void;
  /** Friendly whitelist labels keyed by canonical identifier. */
  labels?: Record<string, string>;
  label: string;
  placeholder?: string;
  help?: string;
}

/**
 * Add/remove list for several email addresses or Telegram chats, shown as
 * chips in the workflow builder. Reads legacy single-string values and writes
 * an array, so old workflows stay readable and new ones store one field.
 */
export default function RecipientListField({
  channel,
  value,
  onChange,
  labels = {},
  label,
  placeholder,
  help,
}: RecipientListFieldProps) {
  const [draft, setDraft] = useState("");
  const [error, setError] = useState<string | null>(null);
  const recipients = recipientValues(value);

  useEffect(() => {
    setError(null);
  }, [value]);

  const addRecipients = () => {
    const pieces = recipientValues(draft);
    if (pieces.length === 0) return;
    const next = [...recipients];
    const seen = new Set(next.map((item) => canonicalRecipient(channel, item)));
    let invalid: string | null = null;
    let duplicate = false;
    for (const piece of pieces) {
      if (!isValidRecipient(channel, piece)) {
        invalid =
          channel === "GMAIL"
            ? `"${piece}" is not a valid email address.`
            : `"${piece}" is not a valid Telegram id or username.`;
        continue;
      }
      const key = canonicalRecipient(channel, piece);
      if (seen.has(key)) {
        duplicate = true;
        continue;
      }
      if (next.length >= MAX_RECIPIENTS) {
        invalid = `At most ${MAX_RECIPIENTS} recipients can be added.`;
        break;
      }
      seen.add(key);
      next.push(piece);
    }
    if (next.length !== recipients.length) onChange(next);
    if (invalid) {
      setError(invalid);
      return;
    }
    if (pieces.length === 1 && duplicate) {
      setError("That recipient is already in the list.");
      return;
    }
    setDraft("");
    setError(null);
  };

  const removeRecipient = (target: string) => {
    const key = canonicalRecipient(channel, target);
    onChange(recipients.filter((item) => canonicalRecipient(channel, item) !== key));
    setError(null);
  };

  return (
    <div className="mb-3">
      <label className="mb-1.5 block text-[11px] font-semibold uppercase tracking-wider text-muted">
        {label}
      </label>
      <div className="flex gap-2">
        <input
          type="text"
          value={draft}
          aria-label={label}
          onChange={(event) => {
            setDraft(event.target.value);
            if (error) setError(null);
          }}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              addRecipients();
            }
          }}
          placeholder={placeholder}
          spellCheck={false}
          className="min-h-11 min-w-0 flex-1 rounded-lg border border-strong bg-background px-3 py-2 text-xs text-primary placeholder:text-faint focus:border-accent-primary focus:outline-none"
        />
        <button
          type="button"
          onClick={addRecipients}
          className="min-h-11 shrink-0 rounded-lg border border-accent-primary/40 bg-accent-primary/[0.08] px-3 text-xs font-semibold text-accent-primary hover:bg-accent-primary/15"
        >
          Add
        </button>
      </div>
      <p className="mt-1.5 text-[11px] text-faint">
        {help ??
          (channel === "GMAIL"
            ? "Add one or more email addresses. Press Enter or Add after each."
            : "Add one or more Telegram ids, tg:<id> or @usernames. Press Enter or Add after each.")}
      </p>
      {error && (
        <p role="alert" className="mt-1.5 text-[11px] font-medium text-danger">
          {error}
        </p>
      )}
      {recipients.length > 0 && (
        <ul className="mt-2 flex flex-wrap gap-1.5" aria-label={`${label} list`}>
          {recipients.map((recipient) => {
            const friendly = labels[canonicalRecipient(channel, recipient)];
            return (
              <li
                key={recipient}
                className="inline-flex max-w-full items-center gap-1.5 rounded-full border border-subtle bg-surface-sunken/60 py-1 pl-2.5 pr-1 text-[11px] text-primary"
              >
                <span className="min-w-0 break-all">
                  {recipient}
                  {friendly && (
                    <span className="ml-1 text-muted">({friendly})</span>
                  )}
                </span>
                <button
                  type="button"
                  aria-label={`Remove ${recipient}`}
                  onClick={() => removeRecipient(recipient)}
                  className="grid h-6 w-6 shrink-0 place-items-center rounded-full text-muted hover:bg-surface-hover hover:text-danger"
                >
                  ×
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
