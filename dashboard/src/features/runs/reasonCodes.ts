/**
 * Plain words for the matcher's reason code. The backend supplies the code;
 * this map only explains it. An unknown code is never printed as-is.
 */
export const REASON_TEXT: Record<string, string> = {
  NO_CONFIDENT_MATCH: "No workflow shared enough meaningful keywords with the request.",
  BELOW_THRESHOLD: "The AI's best guess was too uncertain to use.",
  NO_TOKEN_GROUNDING: "The AI's choice was not supported by the request text.",
  AMBIGUOUS_MATCH: "More than one workflow fits this request about equally.",
  NO_ACTIVE_TEMPLATES:
    "No approved workflow is active, so there was nothing to match against.",
};

/**
 * The text for a reason code, or `fallback` for an unknown code, or null when
 * there is no code at all. A matched decision has no reason code.
 */
export function reasonText(
  code: string | null | undefined,
  fallback?: string,
): string | null {
  if (!code) return null;
  return REASON_TEXT[code] ?? fallback ?? null;
}

/**
 * Plain words for why keyword matching decided because the model call failed.
 * The codes come from the AI client's failure reasons. An unknown code is
 * never printed as-is: it gets a safe sentence.
 */
const FALLBACK_TEXT: Record<string, string> = {
  OLLAMA_UNAVAILABLE:
    "The AI model was not reachable, so keyword matching chose this workflow instead.",
  OLLAMA_TIMEOUT:
    "The AI model took too long to answer, so keyword matching chose this workflow instead.",
  OLLAMA_SDK_MISSING:
    "The AI client is not installed on this server, so keyword matching chose this workflow instead.",
};
const FALLBACK_UNKNOWN =
  "The AI model did not give a usable answer, so keyword matching chose this workflow instead.";

/** The outage note for a keyword fallback, or null when the AI answered. */
export function fallbackText(code: string | null | undefined): string | null {
  if (!code) return null;
  return FALLBACK_TEXT[code] ?? FALLBACK_UNKNOWN;
}
