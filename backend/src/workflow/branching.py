"""CASE — IF/ELSE execution routing (mode = "branch").

A run is still a linear list of steps with a cursor, because that is what the
checkpointer, `current_step`, the gate payloads and the existing history API
understand. A branch adds one thing to that list: a navigation table.

An IF/ELSE node in `branch` mode names three steps:

    config: {
        "mode": "branch",
        "expression": "priority == 'HIGH'",
        "routes": {"true": "notify-urgent", "false": "notify-normal", "join": "close"}
    }

and the plan lays them out in that order:

    ... [condition c] [TRUE block: t .. falsy-1] [FALSE block: f .. j-1] [join j] ...

Execution: the condition evaluates, the cursor jumps to the chosen block's first
step, the block runs in list order, and after the last step of the TRUE block the
cursor jumps to the join. The FALSE block ends right before the join, so it needs
no jump. Only the selected block executes; the other is stepped over, and the
checkpointed cursor means a resume never re-enters a block it has left.

The order rule (c < t < f < j) is what makes the layout unambiguous, so the
business rules refuse any other arrangement with a rule name instead of guessing.
Nested branches are refused for the same reason.

Nothing here evaluates a condition or runs a step: `conditions.py` owns the DSL
and the engine owns execution. This module only answers "where next?".
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

BRANCH_KEYS = ("true", "false", "join")
BRANCH_MODE = "branch"


def _as_step(step: Any) -> dict[str, Any]:
    """A plain mapping for a stored dict or a validated WorkflowStep."""
    if isinstance(step, dict):
        return step
    effective = getattr(step, "effective_config", None)
    config = effective() if callable(effective) else (getattr(step, "config", None) or {})
    return {
        "id": getattr(step, "id", ""),
        "type": getattr(step, "type", ""),
        "config": config,
    }


def routes_of(step: Any) -> dict[str, str] | None:
    """The complete route map of a branching step, or None.

    None means "not a branching IF/ELSE": an informational condition, a
    selection condition, or a branch with no usable routes. Validation decides
    whether that last case may be saved; execution never guesses.
    """
    step = _as_step(step)
    if step.get("type") != "logic_condition":
        return None
    config = step.get("config") or {}
    if str(config.get("mode") or "").strip().lower() != BRANCH_MODE:
        return None
    raw = config.get("routes")
    if not isinstance(raw, dict):
        return None
    routes: dict[str, str] = {}
    for key in BRANCH_KEYS:
        value = str(raw.get(key) or "").strip()
        if not value:
            return None
        routes[key] = value
    return routes


@dataclass(frozen=True, slots=True)
class BranchPlan:
    """Where each step goes next, for the list it was built from."""

    index_by_id: dict[str, int]
    routes: dict[str, dict[str, int]]
    # After executing the step at this index, continue here instead of i+1.
    jump: dict[int, int]

    def next_after(self, index: int) -> int:
        return self.jump.get(index, index + 1)

    def target(self, step_id: str, matched: bool) -> int | None:
        table = self.routes.get(step_id)
        if not table:
            return None
        return table["true"] if matched else table["false"]


def branch_plan(steps: Iterable[dict[str, Any]]) -> BranchPlan:
    """Build the navigation table from the stored step list."""
    steps = [_as_step(step) for step in steps]
    index_by_id = {
        str(step.get("id") or ""): index for index, step in enumerate(steps)
    }
    routes: dict[str, dict[str, int]] = {}
    jump: dict[int, int] = {}
    for index, step in enumerate(steps):
        table = routes_of(step)
        if table is None:
            continue
        try:
            true_index = index_by_id[table["true"]]
            false_index = index_by_id[table["false"]]
            join_index = index_by_id[table["join"]]
        except KeyError:
            # Invalid layout: validation refuses it before it can run. Leaving
            # it out means the step executes as an informational condition and
            # the run cannot silently take a wrong path.
            continue
        routes[str(step["id"])] = {
            "true": true_index,
            "false": false_index,
            "join": join_index,
        }
        # The TRUE block is [true_index, false_index); its last step jumps to
        # the join, jumping over the FALSE block.
        last_true = false_index - 1
        if last_true >= true_index:
            jump[last_true] = join_index
    return BranchPlan(index_by_id=index_by_id, routes=routes, jump=jump)


def branch_regions(steps: list[Any]) -> list[tuple[int, int, int, int]]:
    """(condition, true_start, false_start, join) indices for validation."""
    steps = [_as_step(step) for step in steps]
    index_by_id = {str(step.get("id") or ""): i for i, step in enumerate(steps)}
    regions: list[tuple[int, int, int, int]] = []
    for index, step in enumerate(steps):
        table = routes_of(step)
        if table is None:
            continue
        if not all(name in index_by_id for name in table.values()):
            continue
        regions.append(
            (
                index,
                index_by_id[table["true"]],
                index_by_id[table["false"]],
                index_by_id[table["join"]],
            )
        )
    return regions


__all__ = [
    "BRANCH_KEYS",
    "BRANCH_MODE",
    "BranchPlan",
    "branch_plan",
    "branch_regions",
    "routes_of",
]
