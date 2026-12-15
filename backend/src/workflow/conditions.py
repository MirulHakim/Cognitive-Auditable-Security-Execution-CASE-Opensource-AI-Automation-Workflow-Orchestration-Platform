"""CASE — one safe condition grammar, two different policies.

An IF/ELSE step and the workflow-selection filter read the same small
expression language::

    field <operator> value        e.g.  amount > 400
                                        complainant != ''

The grammar is one regular expression and a few comparisons. There is no
``eval`` and no code execution, so an operator can never run Python inside a
template.

The two callers need different behaviour when the field is absent:

* **Execution (today).** A missing field is just ``None``. ``!=`` is then true
  and ``==`` is false. That is the shipped behaviour and it must not change, so
  the default policy here is exactly that.
* **Selection (Phase B, not activated yet).** A missing field must refuse the
  candidate instead of silently matching. Pass ``fail_closed=True`` to raise
  :class:`ConditionFieldMissing`.

One parser for both means the two decisions cannot drift apart.
"""

from __future__ import annotations

import re
from typing import Any

#: `field operator value`. Group 3 is non-greedy so trailing spaces belong to
#: the end anchor, not the value.
CONDITION_PATTERN = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_.]*)\s*(!=|==|>=|<=|>|<)\s*(.*?)\s*$"
)

#: Every operator the grammar understands, in the order the pattern tries them.
OPERATORS = ("==", "!=", ">", "<", ">=", "<=")


class ConditionInvalid(ValueError):
    """The expression is not in the grammar.

    Each caller maps this to its own error type, so the engine keeps returning
    ``StepFailure("CONDITION_INVALID", ...)`` and validation keeps returning a
    rule violation.
    """


class ConditionFieldMissing(Exception):
    """A fail-closed evaluation found no usable value for the condition field."""

    def __init__(self, field: str) -> None:
        super().__init__(f"The condition field '{field}' has no value.")
        self.field = field


def parse_condition(expression: str | None) -> tuple[str, str, str]:
    """Split an expression into ``(field, operator, expected literal)``.

    Raises :class:`ConditionInvalid` when the expression does not match the
    grammar. The expected literal is unquoted, exactly as the engine has always
    compared it.
    """
    match = CONDITION_PATTERN.match(str(expression or ""))
    if not match:
        raise ConditionInvalid("The condition could not be understood.")
    field, operator, raw = match.groups()
    return field, operator, raw.strip().strip("'\"")


def field_of(expression: str | None) -> str:
    """The field an expression reads, for validation messages."""
    return parse_condition(expression)[0]


def _is_missing(value: Any) -> bool:
    """None, or blank text, counts as missing. Everything else has a value."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


def evaluate_condition(
    expression: str | None,
    values: dict[str, Any] | None,
    *,
    fail_closed: bool = False,
) -> bool:
    """Evaluate one condition against a flat mapping of case or message fields.

    With ``fail_closed`` a missing or blank field raises
    :class:`ConditionFieldMissing` instead of comparing ``None``. The default
    keeps the engine's long-standing behaviour unchanged.
    """
    field, operator, expected_text = parse_condition(expression)
    actual = (values or {}).get(field)
    if fail_closed and _is_missing(actual):
        raise ConditionFieldMissing(field)

    expected: Any = expected_text
    if isinstance(actual, str):
        actual_value: Any = actual
    else:
        try:
            actual_value = float(actual)
            expected = float(expected_text)
        except (TypeError, ValueError):
            actual_value = actual

    if operator == "!=":
        return actual_value != expected
    if operator == "==":
        return actual_value == expected

    try:
        left, right = float(actual_value), float(expected)
    except (TypeError, ValueError):
        return False
    if operator == ">":
        return left > right
    if operator == "<":
        return left < right
    if operator == ">=":
        return left >= right
    return left <= right


__all__ = [
    "CONDITION_PATTERN",
    "OPERATORS",
    "ConditionInvalid",
    "ConditionFieldMissing",
    "parse_condition",
    "field_of",
    "evaluate_condition",
]
