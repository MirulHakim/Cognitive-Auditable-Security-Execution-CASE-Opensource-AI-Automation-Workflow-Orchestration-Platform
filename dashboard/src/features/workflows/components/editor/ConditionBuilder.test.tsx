import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { ConditionBuilder } from "./ConditionBuilder";
import { buildCondition, parseCondition } from "./conditionExpression";

describe("condition expression <-> plain choices", () => {
  it("reads the stored grammar into choices", () => {
    expect(parseCondition("subject != ''")).toEqual({ field: "subject", rule: "not-empty", value: "" });
    expect(parseCondition("subject == ''")).toEqual({ field: "subject", rule: "empty", value: "" });
    expect(parseCondition("source == 'GMAIL'")).toEqual({ field: "source", rule: "is", value: "GMAIL" });
    expect(parseCondition("amount > 400")).toEqual({ field: "amount", rule: "more", value: "400" });
    expect(parseCondition("amount <= 10")).toEqual({ field: "amount", rule: "at-most", value: "10" });
  });

  it("refuses what the form cannot show", () => {
    expect(parseCondition("not a condition")).toBeNull();
    expect(parseCondition("subject === 'x'")).toBeNull();
  });

  it("writes choices back in the backend grammar", () => {
    expect(buildCondition({ field: "subject", rule: "not-empty", value: "" })).toBe("subject != ''");
    expect(buildCondition({ field: "source", rule: "is", value: "GMAIL" })).toBe("source == 'GMAIL'");
    expect(buildCondition({ field: "amount", rule: "more", value: "400" })).toBe("amount > 400");
    expect(buildCondition({ field: "amount", rule: "is", value: "400" })).toBe("amount == 400");
  });

  it("round-trips every expression it can read", () => {
    for (const expression of ["subject != ''", "body_text == 'Cuti'", "amount >= 5"]) {
      expect(buildCondition(parseCondition(expression)!)).toBe(expression);
    }
  });
});

function Harness({ initial, selection = false }: { initial: string; selection?: boolean }) {
  const [expression, setExpression] = useState(initial);
  return (
    <>
      <ConditionBuilder expression={expression} selection={selection} onChange={setExpression} />
      <output data-testid="stored">{expression}</output>
    </>
  );
}

describe("ConditionBuilder", () => {
  it("keeps the value box open after choosing 'is' with nothing typed yet", () => {
    render(<Harness initial="subject != ''" />);
    fireEvent.change(screen.getByLabelText("Rule"), { target: { value: "is" } });
    expect(screen.getByLabelText("Rule")).toHaveValue("is");

    fireEvent.change(screen.getByLabelText("Value"), { target: { value: "Cuti" } });
    expect(screen.getByTestId("stored")).toHaveTextContent("subject == 'Cuti'");
  });

  it("hides the value box for 'is empty' and 'is not empty'", () => {
    render(<Harness initial="subject != ''" />);
    expect(screen.queryByLabelText("Value")).toBeNull();
  });

  it("offers only source, subject and message for a selection condition", () => {
    render(<Harness initial="subject != ''" selection />);
    const options = Array.from(
      (screen.getByLabelText("Field to check") as HTMLSelectElement).options,
    ).map((option) => option.value);
    expect(options).toEqual(["source", "subject", "body"]);
  });

  it("lets a document field be checked through Other", () => {
    render(<Harness initial="amount > 400" />);
    expect(screen.getByLabelText("Field name")).toHaveValue("amount");
    expect(screen.getByLabelText("Rule")).toHaveValue("more");
    expect(screen.getByLabelText("Value")).toHaveValue("400");
  });

  it("keeps a hand-written check editable as text", () => {
    const onChange = vi.fn();
    render(<ConditionBuilder expression="weird ~ thing" selection={false} onChange={onChange} />);
    expect(screen.getByLabelText("Condition (written by hand)")).toHaveValue("weird ~ thing");
  });
});
