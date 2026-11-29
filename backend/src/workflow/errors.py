"""CASE — Workflow errors.

Every failure keeps the dashboard envelope `{error: {code, message, details}}`
and a stable uppercase code, so the UI can branch without parsing prose.
"""

from __future__ import annotations

from typing import Any


class WorkflowError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


def not_found(message: str, details: Any = None) -> WorkflowError:
    return WorkflowError(404, "NOT_FOUND", message, details)


def conflict(message: str, details: Any = None) -> WorkflowError:
    return WorkflowError(409, "CONFLICT", message, details)


def unprocessable(message: str, details: Any = None) -> WorkflowError:
    return WorkflowError(422, "UNPROCESSABLE", message, details)


def forbidden(message: str, details: Any = None) -> WorkflowError:
    return WorkflowError(403, "FORBIDDEN", message, details)


def upstream(message: str, details: Any = None) -> WorkflowError:
    return WorkflowError(502, "UPSTREAM_UNAVAILABLE", message, details)


def invalid(message: str, code: str = "INVALID_REQUEST", details: Any = None) -> WorkflowError:
    return WorkflowError(400, code, message, details)


__all__ = [
    "WorkflowError",
    "not_found",
    "conflict",
    "unprocessable",
    "forbidden",
    "upstream",
    "invalid",
]
