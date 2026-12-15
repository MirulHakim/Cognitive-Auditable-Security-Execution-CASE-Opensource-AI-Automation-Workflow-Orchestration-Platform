"""CASE — section keys for the first-timer guided tutorials.

The dashboard owns the tour content; this module only names the sections that
may be written to ``operators.completed_tutorials``. A closed allowlist keeps
the JSONB array bounded and rejects anything the UI does not define, so a
malformed client cannot grow the column without limit.
"""

from __future__ import annotations

# Keys are stable identifiers, not display labels: renaming a tour must not
# reset anybody's progress, and the builder shares the workflows section's
# navigation entry while still being a distinct screen.
TUTORIAL_SECTIONS: frozenset[str] = frozenset(
    {
        "dashboard",
        "workflows",
        "workflow-builder",
        "documents",
        "whitelist",
        "integrations",
        "audit",
        "operators",
        "settings",
        "runs",
        "run-detail",
        "notifications",
    }
)


def is_known_section(value: str) -> bool:
    return value in TUTORIAL_SECTIONS


def normalise_section(value: str) -> str:
    return (value or "").strip().lower()


__all__ = ["TUTORIAL_SECTIONS", "is_known_section", "normalise_section"]
