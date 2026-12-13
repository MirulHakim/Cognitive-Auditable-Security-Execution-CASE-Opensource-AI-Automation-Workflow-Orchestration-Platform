import React, { useState } from "react";
import { FiCheckCircle, FiCpu, FiInbox, FiX } from "react-icons/fi";
import {
  draftForRequest,
  errorMessage,
  type RequestExtraction,
} from "../../../api/client";
import type { Template } from "../../../api/types";

interface RequestDraftModalProps {
  onClose: () => void;
  /** The draft is saved; the caller opens it and refreshes the list. */
  onDrafted: (template: Template) => void;
}

const URGENCY_STYLE: Record<RequestExtraction["urgency"], string> = {
  LOW: "border-subtle bg-surface-hover text-muted",
  NORMAL: "border-subtle bg-surface-hover text-secondary",
  HIGH: "border-warning/40 bg-warning/10 text-warning",
  URGENT: "border-danger/40 bg-danger/10 text-danger",
};

const Facts: React.FC<{ extraction: RequestExtraction }> = ({ extraction }) => (
  <div className="rounded-lg border border-subtle bg-background p-3 space-y-2 text-[11px]">
    <div className="flex flex-wrap items-center gap-1.5">
      <span className="px-1.5 py-0.5 rounded border border-subtle bg-surface-hover text-[10px] text-muted">
        {extraction.language === "ms" ? "Malay" : extraction.language === "en" ? "English" : "Unknown language"}
      </span>
      {extraction.intent && (
        <span className="text-secondary font-medium">{extraction.intent}</span>
      )}
      <span
        className={`px-1.5 py-0.5 rounded-full border text-[10px] font-medium ${URGENCY_STYLE[extraction.urgency]}`}
      >
        {extraction.urgency}
      </span>
    </div>

    <div>
      <p className="text-[10px] uppercase tracking-wider text-faint">
        Facts stated in the request
      </p>
      {extraction.facts.length === 0 ? (
        <p className="text-muted">No structured facts were found.</p>
      ) : (
        <ul className="mt-1 space-y-0.5">
          {extraction.facts.map((fact) => (
            <li key={fact.field} className="break-words text-secondary">
              <span className="font-mono text-[10px] text-faint">{fact.field}</span>
              {" — "}
              {fact.value}
            </li>
          ))}
        </ul>
      )}
    </div>

    {extraction.assumptions.length > 0 && (
      <div>
        <p className="text-[10px] uppercase tracking-wider text-faint">
          AI assumptions (never used as facts)
        </p>
        <ul className="mt-1 space-y-0.5 text-muted">
          {extraction.assumptions.map((item) => (
            <li key={item} className="break-words">
              {item}
            </li>
          ))}
        </ul>
      </div>
    )}

    {extraction.missingFields.length > 0 && (
      <div>
        <p className="text-[10px] uppercase tracking-wider text-faint">
          Missing before drafting
        </p>
        <p className="break-words text-warning">
          {extraction.missingFields.join(", ")}
        </p>
      </div>
    )}
  </div>
);

/**
 * One operator action: draft a template for a single unmatched request.
 *
 * Inbound Gmail/Telegram requests are drafted automatically on NO_MATCH (see
 * ai_intent/request_flow.auto_draft); this modal covers the ones the AI could
 * not draft, and requests from elsewhere. The request
 * text is read in English or Malay, missing details get a question first, and the
 * saved draft stays pending and inactive: it runs once for this request and a
 * human must approve it before a later request can match it.
 */
export const RequestDraftModal: React.FC<RequestDraftModalProps> = ({
  onClose,
  onDrafted,
}) => {
  const [executionId, setExecutionId] = useState("");
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [question, setQuestion] = useState<string | null>(null);
  const [extraction, setExtraction] = useState<RequestExtraction | null>(null);
  const [drafted, setDrafted] = useState<Template | null>(null);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (busy) return;
    setError(null);
    const reference = executionId.trim();
    const body = text.trim();
    if (!reference) {
      setError("Paste the request reference (execution id) reported for the unmatched request.");
      return;
    }
    if (body.length < 20) {
      setError("Describe the request: what case it is and what outcome is needed.");
      return;
    }

    setBusy(true);
    try {
      const result = await draftForRequest(reference, body);
      setExtraction(result.extraction);
      if (result.kind === "clarification") {
        setQuestion(result.question);
        setDrafted(null);
        return;
      }
      setQuestion(null);
      setDrafted(result.template);
    } catch (caught) {
      setQuestion(null);
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm p-4">
      <div className="bg-surface border border-subtle rounded-2xl w-[calc(100vw-2rem)] max-w-lg max-h-[90dvh] flex flex-col shadow-2xl overflow-hidden">
        <div className="p-4 border-b border-subtle flex items-center justify-between">
          <h3 className="text-sm font-semibold text-primary flex items-center gap-2">
            <FiInbox className="w-4 h-4 text-accent-primary" />
            Draft for an unmatched request
          </h3>
          <button
            type="button"
            onClick={onClose}
            className="text-muted hover:text-primary p-1 rounded-lg hover:bg-surface-hover"
            aria-label="Close request draft"
          >
            <FiX className="w-4 h-4" />
          </button>
        </div>

        <form onSubmit={submit} className="p-4 space-y-3 overflow-y-auto">
          <p className="text-xs text-muted leading-relaxed">
            An unmatched email or Telegram request is drafted automatically when
            the AI can read it. Use this for one it could not draft: paste the
            request reference from the classification result, then the request
            itself (English or Malay). The AI asks for anything it cannot read, and
            the draft stays pending and inactive until a person approves it.
          </p>

          <label className="block">
            <span className="text-[10px] uppercase tracking-wider text-faint">
              Request reference (execution id)
            </span>
            <input
              value={executionId}
              onChange={(event) => setExecutionId(event.target.value)}
              placeholder="e.g. 6d1f0a4e-9c52-4f9b-9b4a-3a7e1f2c8d10"
              className="mt-1 w-full bg-background border border-subtle rounded-lg px-3 py-2 font-mono text-xs text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary/50"
            />
          </label>

          <label className="block">
            <span className="text-[10px] uppercase tracking-wider text-faint">
              Request text
            </span>
            <textarea
              value={text}
              onChange={(event) => setText(event.target.value)}
              rows={5}
              disabled={drafted !== null}
              placeholder={
                "e.g. Saya ingin membuat aduan kerosakan jalan di Jalan Ampang. Sila baiki segera.\n" +
                "or: Please approve the supplier invoice payment for RM 1,200."
              }
              className="mt-1 w-full bg-background border border-subtle rounded-lg px-3 py-2 text-xs text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary/50 disabled:opacity-60"
            />
          </label>

          {error && (
            <p className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger">
              {error}
            </p>
          )}

          {extraction && <Facts extraction={extraction} />}

          {question && (
            <div className="rounded-lg border border-warning/40 bg-warning/10 px-3 py-2.5 text-xs text-warning">
              <p className="font-semibold">The AI needs one detail first</p>
              <p className="mt-0.5 break-words">{question}</p>
              <p className="mt-1 text-[11px] text-warning/80">
                Nothing was created. Edit the request text to include it, then submit again.
              </p>
            </div>
          )}

          {drafted && (
            <div className="rounded-lg border border-success/30 bg-success/10 px-3 py-2.5 text-xs text-success">
              <p className="flex items-center gap-1.5 font-semibold">
                <FiCheckCircle className="w-3.5 h-3.5" />
                Draft saved — pending, inactive, and runs once
              </p>
              <p className="mt-1 break-words text-success/80">
                “{drafted.name}” runs only for this request until someone approves
                it; a rejected or pending draft is never offered to another request.
              </p>
            </div>
          )}

          <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
            <button
              type="button"
              onClick={onClose}
              className="inline-flex min-h-11 w-full items-center justify-center px-3 py-2 rounded-lg border border-strong text-xs text-secondary hover:bg-surface-hover sm:w-auto"
            >
              {drafted ? "Close" : "Cancel"}
            </button>
            {drafted ? (
              <button
                type="button"
                onClick={() => onDrafted(drafted)}
                className="inline-flex min-h-11 w-full items-center justify-center gap-2 px-3.5 py-2 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast text-xs font-semibold sm:w-auto"
              >
                <FiCpu className="w-3.5 h-3.5" />
                Open in Workflow Builder
              </button>
            ) : (
              <button
                type="submit"
                disabled={busy}
                className="inline-flex min-h-11 w-full items-center justify-center gap-2 px-3.5 py-2 rounded-lg bg-accent-primary hover:bg-accent-primary-hover text-accent-contrast text-xs font-semibold disabled:opacity-50 sm:w-auto"
              >
                {busy && (
                  <span className="w-3.5 h-3.5 border-2 border-accent-contrast/40 border-t-accent-contrast rounded-full animate-spin" />
                )}
                {busy ? "Reading…" : "Draft for this request"}
              </button>
            )}
          </div>
        </form>
      </div>
    </div>
  );
};

export default RequestDraftModal;
