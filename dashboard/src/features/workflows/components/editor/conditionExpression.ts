/**
 * The backend's one condition grammar (backend/src/workflow/conditions.py):
 * `field <operator> value`, read into plain choices and written back.
 *
 * The user picks "Subject" + "is not empty"; the stored expression is still
 * `subject != ''`, so nothing changes for the engine or for saved workflows.
 */

/** Same pattern as CONDITION_PATTERN in conditions.py. */
const CONDITION_PATTERN = /^\s*([A-Za-z_][A-Za-z0-9_.]*)\s*(!=|==|>=|<=|>|<)\s*(.*?)\s*$/;
export const FIELD_NAME = /^[A-Za-z_][A-Za-z0-9_.]*$/;

export type RuleId =
  | "empty"
  | "not-empty"
  | "is"
  | "is-not"
  | "more"
  | "less"
  | "at-least"
  | "at-most";

export const RULES: { id: RuleId; label: string; op: string; needsValue: boolean }[] = [
  { id: "not-empty", label: "is not empty", op: "!=", needsValue: false },
  { id: "empty", label: "is empty", op: "==", needsValue: false },
  { id: "is", label: "is", op: "==", needsValue: true },
  { id: "is-not", label: "is not", op: "!=", needsValue: true },
  { id: "more", label: "is more than", op: ">", needsValue: true },
  { id: "less", label: "is less than", op: "<", needsValue: true },
  { id: "at-least", label: "is at least", op: ">=", needsValue: true },
  { id: "at-most", label: "is at most", op: "<=", needsValue: true },
];

/** Selection may read only these (SELECTION_FIELDS in schemas.py). */
export const SELECTION_FIELDS = [
  { value: "source", label: "Where it came from" },
  { value: "subject", label: "Subject" },
  { value: "body", label: "Message" },
];

/** What a running case usually carries (ingress/dispatcher.py). */
export const RUN_FIELDS = [
  { value: "subject", label: "Subject" },
  { value: "body_text", label: "Message text" },
  { value: "source", label: "Where it came from" },
  { value: "sender_name", label: "Sender name" },
];

export interface ConditionParts {
  field: string;
  rule: RuleId;
  value: string;
}

/** Read a stored expression into form parts, or null when the form cannot show it. */
export function parseCondition(expression: string): ConditionParts | null {
  const match = CONDITION_PATTERN.exec(expression ?? "");
  if (!match) return null;
  const [, field, op, raw] = match;
  if (raw.startsWith("=")) return null;
  const value = raw.trim().replace(/^['"]|['"]$/g, "");
  if (value === "" && (op === "==" || op === "!=")) {
    return { field, rule: op === "==" ? "empty" : "not-empty", value: "" };
  }
  const rule = RULES.find((item) => item.op === op && item.needsValue);
  return rule ? { field, rule: rule.id, value } : null;
}

/** Write form parts back as the backend expression. */
export function buildCondition(parts: ConditionParts): string {
  const rule = RULES.find((item) => item.id === parts.rule) ?? RULES[0];
  if (!rule.needsValue) return `${parts.field} ${rule.op} ''`;
  const value = parts.value.trim();
  const numeric = value !== "" && !Number.isNaN(Number(value));
  if (rule.op !== "==" && rule.op !== "!=") return `${parts.field} ${rule.op} ${value}`;
  return numeric ? `${parts.field} ${rule.op} ${value}` : `${parts.field} ${rule.op} '${value}'`;
}
