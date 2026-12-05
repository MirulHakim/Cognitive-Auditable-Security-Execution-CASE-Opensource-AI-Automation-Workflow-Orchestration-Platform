"""Business rules ("can this workflow actually run?").

Structural validation (Pydantic) proves the payload has the right shape. These
rules decide whether the *workflow* makes sense: a trigger can only open it, an
approval needs a validation before it, terminal connectors can only close it, and
each node's settings are complete enough to execute.

Each violation is returned as ``{rule, message, stepId?}`` — the shape the
dashboard already renders.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from .config import get_workflow_settings
from .schemas import (
    FORBIDDEN_STEP_TYPES,
    NODE_BY_TYPE,
    TERMINAL_TYPES,
    TRIGGER_TYPES,
    WorkflowStep,
)


def _violation(rule: str, message: str, step_id: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"rule": rule, "message": message}
    if step_id:
        payload["stepId"] = step_id
    return payload


def validate_business_rules(
    name: str,
    steps: list[WorkflowStep] | list[dict[str, Any]],
    *,
    max_steps: int | None = None,
    supported_roles: Iterable[str] | None = None,
    supported_channels: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    settings = get_workflow_settings()
    max_steps = max_steps or settings.max_steps
    roles = tuple(supported_roles or settings.supported_roles)
    channels = tuple(supported_channels or settings.supported_channels)

    issues: list[dict[str, Any]] = []

    if not name.strip():
        issues.append(_violation("name-required", "The workflow needs a name."))

    if len(steps) > max_steps:
        issues.append(
            _violation(
                "max-steps",
                f"A workflow can have at most {max_steps} steps. This one has {len(steps)}.",
            )
        )

    seen: set[str] = set()
    for step in steps:
        step_id = step.id if isinstance(step, WorkflowStep) else step.get("id", "")
        if step_id in seen:
            issues.append(_violation("duplicate-step-id", f"Two steps share the same id ('{step_id}').", step_id))
        seen.add(step_id)

    if not steps:
        return issues

    def step_type(step: WorkflowStep | dict[str, Any]) -> str:
        return step.type if isinstance(step, WorkflowStep) else str(step.get("type", ""))

    def step_id(step: WorkflowStep | dict[str, Any]) -> str:
        return step.id if isinstance(step, WorkflowStep) else str(step.get("id", ""))

    def config_of(step: WorkflowStep | dict[str, Any]) -> dict[str, Any]:
        if isinstance(step, WorkflowStep):
            return step.effective_config()
        merged = dict(NODE_BY_TYPE[step["type"]].defaults) if step.get("type") in NODE_BY_TYPE else {}
        merged.update(step.get("config") or {})
        return merged

    types = [step_type(step) for step in steps]

    # --- D7: gates are engine steps, never template steps ------------------
    for index, kind in enumerate(types):
        if kind in FORBIDDEN_STEP_TYPES:
            issues.append(
                _violation(
                    "gate-step-forbidden",
                    "The approval gates are part of the engine and cannot be a step. Remove it.",
                    step_id(steps[index]),
                )
            )

    # --- where triggers may sit -------------------------------------------
    trigger_positions = [index for index, kind in enumerate(types) if kind in TRIGGER_TYPES]
    if len(trigger_positions) > 1:
        issues.append(
            _violation(
                "single-trigger",
                "Only one starter is allowed. Remove the extra one.",
                step_id(steps[trigger_positions[1]]),
            )
        )
    for position in trigger_positions:
        if position != 0:
            issues.append(
                _violation(
                    "trigger-first",
                    "A starter has to be the first step.",
                    step_id(steps[position]),
                )
            )

    # --- the opening step --------------------------------------------------
    if types and types[0] not in TRIGGER_TYPES and types[0] != "review":
        issues.append(
            _violation(
                "review-first",
                "The first step must be a starter or a review.",
                step_id(steps[0]),
            )
        )

    # --- terminal connectors close the flow --------------------------------
    for index, kind in enumerate(types):
        if kind in TERMINAL_TYPES and index != len(types) - 1:
            issues.append(
                _violation(
                    "terminal-last",
                    "Gmail and Telegram have to be the last step.",
                    step_id(steps[index]),
                )
            )

    # --- per-node settings -------------------------------------------------
    for step, kind in zip(steps, types):
        node = NODE_BY_TYPE.get(kind)  # type: ignore[arg-type]
        if node is None:
            issues.append(_violation("unknown-node", f"This step type is not available ('{kind}').", step_id(step)))
            continue
        config = config_of(step)

        assigned = config.get("assignedRole") or ""
        if assigned and assigned not in roles:
            issues.append(
                _violation(
                    "assigned-role",
                    f"'{assigned}' is not a role you can pick. Use: {', '.join(roles)}.",
                    step_id(step),
                )
            )

        if kind == "notification":
            channel = config.get("channel") or "email"
            if channel not in channels:
                issues.append(
                    _violation(
                        "notification-channel",
                        f"Messages can only go by {', '.join(channels)}.",
                        step_id(step),
                    )
                )

        if kind in {"gmail", "telegram"}:
            recipient_mode = str(config.get("recipientMode") or "manual").lower()
            if recipient_mode not in {"manual", "ai"}:
                issues.append(
                    _violation(
                        "recipient-mode",
                        "Choose whether you or the AI picks who this send goes to.",
                        step_id(step),
                    )
                )

        if kind == "intake" and not config.get("acceptedFileTypes"):
            issues.append(
                _violation("intake-file-types", "Choose at least one allowed file type.", step_id(step))
            )

        if kind in {"llm_agent", "agent_react"} and not str(config.get("instruction") or "").strip():
            issues.append(
                _violation("llm-instruction", "This AI step needs an instruction.", step_id(step))
            )

        if kind == "document":
            template_id = str(config.get("templateId") or "").strip()
            output_format = str(config.get("outputFormat") or "DOCX").upper()
            output_scope = str(config.get("outputScope") or "PERSONAL").upper()
            if output_format not in {"DOCX", "XLSX", "PDF", "JSON"}:
                issues.append(
                    _violation(
                        "document-format",
                        "Choose DOCX, XLSX, PDF or JSON for this document.",
                        step_id(step),
                    )
                )
            if output_scope not in {"PERSONAL", "WORKSPACE"}:
                issues.append(
                    _violation(
                        "document-scope",
                        "Choose whether this document is Personal or Workspace.",
                        step_id(step),
                    )
                )
            if not template_id and not str(config.get("title") or "").strip():
                issues.append(
                    _violation("document-title", "The document needs a title.", step_id(step))
                )


        if kind == "db_query":
            from .schemas import QUERYABLE_TABLES

            table = str(config.get("table") or "")
            if table not in QUERYABLE_TABLES:
                issues.append(
                    _violation(
                        "query-table",
                        f"You can't read the table '{table}'. Use one of: {', '.join(QUERYABLE_TABLES)}.",
                        step_id(step),
                    )
                )

        if kind == "logic_condition" and not str(config.get("expression") or "").strip():
            issues.append(
                _violation("logic-expression", "This branch needs a condition.", step_id(step))
            )

        if kind in {"trigger_email", "trigger_telegram"}:
            scope = str(config.get("senderScope") or "ANY_WHITELISTED").upper()
            if scope not in {"ANY_WHITELISTED", "SPECIFIC_WHITELISTED"}:
                issues.append(
                    _violation(
                        "trigger-sender-scope",
                        "Choose who may start this workflow: anyone in the whitelist, or one specific person.",
                        step_id(step),
                    )
                )
            elif scope == "SPECIFIC_WHITELISTED" and not str(
                config.get("whitelistEntryId") or ""
            ).strip():
                issues.append(
                    _violation(
                        "trigger-sender-required",
                        "Choose the whitelisted person who may start this workflow.",
                        step_id(step),
                    )
                )

    return issues


_SPACE = re.compile(r"\s+")


def _norm(value: str) -> str:
    return _SPACE.sub(" ", str(value or "").casefold()).strip()


def validate_ai_draft(
    name: str,
    steps: list[WorkflowStep],
    request_text: str = "",
) -> list[dict[str, Any]]:
    """Business rules plus the settings execution will actually read (fix A).

    The model's steps are untrusted: each one must carry the settings its node
    needs in its own config (a catalogue default is not a decision the model
    made), and it may only name a destination the request itself states.
    """
    issues = validate_business_rules(name, steps)
    request = _norm(request_text)
    for step in steps:
        own = dict(step.config or {})
        if step.type in {"llm_agent", "agent_react"}:
            instruction = str(own.get("instruction") or step.instruction or "").strip()
            if not instruction:
                issues.append(
                    _violation("llm-instruction", "This AI step needs an instruction.", step.id)
                )
        if step.type == "document":
            template_id = str(own.get("templateId") or "").strip()
            title = str(own.get("title") or "").strip()
            if not template_id and not title:
                issues.append(
                    _violation("document-title", "The document needs a title.", step.id)
                )
            if template_id and template_id != "CUSTOM_FORMAT":
                issues.append(
                    _violation(
                        "document-template",
                        "The AI cannot reference a document template it was not given.",
                        step.id,
                    )
                )
        if step.type == "logic_condition" and not str(
            own.get("expression") or ""
        ).strip():
            issues.append(
                _violation("logic-expression", "This branch needs a condition.", step.id)
            )
        if step.type == "db_query":
            table = str(own.get("table") or "").strip()
            column = str(own.get("filterColumn") or "").strip()
            if not table:
                issues.append(
                    _violation("query-table", "This lookup needs a table.", step.id)
                )
            elif not column:
                issues.append(
                    _violation(
                        "query-column", "This lookup needs a column to check.", step.id
                    )
                )
        if step.type == "document_reader" and not [
            name for name in (own.get("grantedFiles") or []) if str(name).strip()
        ]:
            issues.append(
                _violation("reader-files", "This reader needs at least one file.", step.id)
            )
        if step.type == "http_request":
            endpoint = str(own.get("endpoint") or "").strip()
            if not endpoint.startswith("https://") or _norm(endpoint) not in request:
                issues.append(
                    _violation(
                        "http-endpoint",
                        "The endpoint must be an https address stated in the request.",
                        step.id,
                    )
                )
        if step.type in {"gmail", "telegram"}:
            key = "emailRecipient" if step.type == "gmail" else "telegramChatId"
            destination = str(own.get(key) or "").strip()
            if destination and _norm(destination) not in request:
                issues.append(
                    _violation(
                        "recipient-invented",
                        "The AI cannot invent a recipient; leave it blank or use one the request states.",
                        step.id,
                    )
                )
    return issues
