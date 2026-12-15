import React, { useState } from "react";
import {
  FIELD_NAME,
  RULES,
  RUN_FIELDS,
  SELECTION_FIELDS,
  buildCondition,
  parseCondition,
  type ConditionParts,
  type RuleId,
} from "./conditionExpression";

/** A plain-language form for the condition grammar (see conditionExpression.ts). */

const OTHER = "__other__";

const selectClass =
  "w-full min-h-11 bg-background border border-strong rounded-lg px-3 py-2 text-xs text-primary focus:outline-none focus:border-accent-primary transition-colors";
const inputClass =
  "w-full bg-background border border-strong rounded-lg px-3 py-2 text-xs text-primary placeholder:text-faint focus:outline-none focus:border-accent-primary transition-colors";

interface ConditionBuilderProps {
  expression: string;
  /** Selection conditions may only read source, subject and body. */
  selection: boolean;
  onChange: (expression: string) => void;
}

export const ConditionBuilder: React.FC<ConditionBuilderProps> = ({
  expression,
  selection,
  onChange,
}) => {
  const fields = selection ? SELECTION_FIELDS : RUN_FIELDS;
  const parsed = parseCondition(expression);
  // "is" with no value yet is stored as `field == ''`, which reads back as
  // "is empty". Remember the rule the user picked so the value box stays.
  const [pickedRule, setPickedRule] = useState<RuleId | null>(null);
  // Something the form cannot show (hand-written or from an older editor):
  // keep it editable as text so nothing is lost.
  if (expression.trim() !== "" && !parsed) {
    return (
      <div>
        <input
          aria-label="Condition (written by hand)"
          type="text"
          value={expression}
          onChange={(e) => onChange(e.target.value)}
          spellCheck={false}
          className={`${inputClass} font-mono`}
        />
        <p className="mt-1.5 text-[11px] text-muted">
          This check was written by hand.{" "}
          <button
            type="button"
            className="underline hover:text-primary"
            onClick={() => onChange(buildCondition({ field: fields[0].value, rule: "not-empty", value: "" }))}
          >
            Start again with simple choices
          </button>
        </p>
      </div>
    );
  }

  const parts: ConditionParts = parsed ?? { field: fields[0].value, rule: "not-empty", value: "" };
  if (parts.value === "" && pickedRule) parts.rule = pickedRule;
  const known = fields.some((item) => item.value === parts.field);
  const rule = RULES.find((item) => item.id === parts.rule) ?? RULES[0];
  const update = (patch: Partial<ConditionParts>) => {
    const next = { ...parts, ...patch };
    if (!FIELD_NAME.test(next.field)) return;
    if (patch.rule) setPickedRule(patch.rule);
    onChange(buildCondition(next));
  };

  return (
    <div className="space-y-2">
      <select
        aria-label="Field to check"
        value={known ? parts.field : OTHER}
        onChange={(e) =>
          update({ field: e.target.value === OTHER ? "amount" : e.target.value })
        }
        className={selectClass}
      >
        {fields.map((item) => (
          <option key={item.value} value={item.value}>
            {item.label}
          </option>
        ))}
        {!selection && <option value={OTHER}>Other (from a document)…</option>}
      </select>

      {!known && !selection && (
        <input
          aria-label="Field name"
          type="text"
          value={parts.field}
          onChange={(e) => update({ field: e.target.value.trim() })}
          placeholder="e.g. amount"
          spellCheck={false}
          className={inputClass}
        />
      )}

      <select
        aria-label="Rule"
        value={rule.id}
        onChange={(e) => update({ rule: e.target.value as RuleId })}
        className={selectClass}
      >
        {RULES.map((item) => (
          <option key={item.id} value={item.id}>
            {item.label}
          </option>
        ))}
      </select>

      {rule.needsValue && (
        <input
          aria-label="Value"
          type="text"
          value={parts.value}
          onChange={(e) => update({ value: e.target.value })}
          placeholder={rule.op === "==" || rule.op === "!=" ? "e.g. Cuti" : "e.g. 400"}
          className={inputClass}
        />
      )}
    </div>
  );
};

export default ConditionBuilder;
