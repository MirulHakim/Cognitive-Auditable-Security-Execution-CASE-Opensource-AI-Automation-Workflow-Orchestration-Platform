"""Every new template waits for a person before it can run.

A manual template is authored in the canvas, but it starts PENDING and inactive
just like an AI draft. A human approval is the only path to an active template.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest

from src.security.models import CurrentUser, Role
from src.workflow.config import get_workflow_settings
from src.workflow.errors import WorkflowError
from src.workflow.instance_service import template_executable
from src.workflow.schemas import UpdateTemplateRequest, WorkflowStep
from src.workflow.template_service import TemplateService, initial_review

WS = str(get_workflow_settings().workspace_id)


class _Db:
    @asynccontextmanager
    async def transaction(self):
        yield None


class _UpdatableTemplates:
    """One stored template row plus the writes update() performs."""

    def __init__(self, review_status: str, origin: str) -> None:
        self.row: dict[str, Any] = {
            "templateId": "t-1",
            "lineageId": "l-1",
            "name": "Manual flow",
            "version": 1,
            "steps": [
                {
                    "id": "s1",
                    "name": "Notify",
                    "type": "notification",
                    "description": "",
                    "config": {},
                }
            ],
            "origin": origin,
            "isActive": False,
            "reviewStatus": review_status,
            "templateHash": None,
        }

    async def get(
        self, template_id: str, *, session: Any = None, for_update: bool = False
    ) -> dict[str, Any]:
        return dict(self.row)

    async def lock_versions(self, lineage_id: str, *, session: Any = None) -> None:
        return None

    async def update_fields(self, template_id: str, **kwargs: Any) -> None:
        self.row.update({key: value for key, value in kwargs.items() if key != "session"})

    async def set_hash(self, template_id: str, template_hash: str) -> None:
        self.row["templateHash"] = template_hash

    async def reviews(self, template_id: str) -> list[dict[str, Any]]:
        return []


class _Templates:
    def __init__(self) -> None:
        self.created: dict[str, Any] | None = None

    async def create(self, **kwargs: Any) -> dict[str, Any]:
        self.created = kwargs
        return {
            "templateId": "t-1",
            "name": kwargs["name"],
            "version": 1,
            "origin": kwargs["origin"],
            "reviewStatus": kwargs["review_status"],
            "isActive": False,
        }


class _Llm:
    model_name = "test-model"


def _user() -> CurrentUser:
    return CurrentUser(
        user_id="op-1",
        role=Role.OPERATOR,
        workspace_id=WS,
        email="op@example.com",
        display_name="Op",
    )


def _steps() -> list[WorkflowStep]:
    return [WorkflowStep(id="s1", name="Notify", type="notification")]


def test_every_new_template_starts_pending() -> None:
    assert initial_review("MANUAL")[0] == "PENDING"
    assert initial_review("AI_DRAFTED")[0] == "PENDING"


@pytest.mark.anyio
async def test_creating_a_manual_template_waits_for_review() -> None:
    repository = _Templates()
    service = TemplateService(_Db(), repository, _Llm())  # type: ignore[arg-type]

    template = await service.create("Manual flow", _steps(), _user())

    assert repository.created is not None
    assert repository.created["review_status"] == "PENDING"
    assert repository.created["origin"] == "MANUAL"
    assert template["reviewStatus"] == "PENDING"
    assert template["isActive"] is False


@pytest.mark.anyio
async def test_an_approved_manual_template_cannot_be_edited() -> None:
    # P3.1 F2: approved templates are immutable whatever their origin.
    repository = _UpdatableTemplates("APPROVED", "MANUAL")
    service = TemplateService(_Db(), repository, _Llm())  # type: ignore[arg-type]

    with pytest.raises(WorkflowError) as caught:
        await service.update("t-1", UpdateTemplateRequest(name="Renamed flow"), _user())

    assert caught.value.status_code == 409
    assert repository.row["name"] == "Manual flow"


@pytest.mark.anyio
async def test_a_pending_manual_template_is_still_editable() -> None:
    repository = _UpdatableTemplates("PENDING", "MANUAL")
    service = TemplateService(_Db(), repository, _Llm())  # type: ignore[arg-type]

    updated = await service.update(
        "t-1", UpdateTemplateRequest(name="Renamed flow"), _user()
    )

    assert repository.row["name"] == "Renamed flow"
    assert updated["reviewStatus"] == "PENDING"


@pytest.mark.anyio
async def test_creating_a_manual_template_never_calls_the_ai() -> None:
    """Manual drafting is independent of Ollama: no model call, by construction."""

    class _UnavailableLlm:
        model_name = "offline"

        def __getattr__(self, name: str):
            raise AssertionError(f"manual creation must not use the AI ({name})")

    repository = _Templates()
    service = TemplateService(_Db(), repository, _UnavailableLlm())  # type: ignore[arg-type]
    template = await service.create("Manual flow", _steps(), _user())

    assert repository.created is not None
    assert repository.created["origin"] == "MANUAL"
    assert template["isActive"] is False


def test_a_pending_manual_draft_cannot_run_even_once() -> None:
    """Run-once is only for an AI draft of one request, never a manual draft."""
    manual = {"origin": "MANUAL", "reviewStatus": "PENDING", "isActive": False}
    assert template_executable(manual) is False
    assert template_executable(manual, run_once=True) is False
    approved = {"origin": "MANUAL", "reviewStatus": "APPROVED", "isActive": True}
    assert template_executable(approved) is True


@pytest.mark.anyio
async def test_an_invalid_manual_template_is_refused_at_save() -> None:
    repository = _Templates()
    service = TemplateService(_Db(), repository, _Llm())  # type: ignore[arg-type]
    # A terminal send with another step after it breaks the workflow rules.
    steps = [
        WorkflowStep(id="s1", name="Notify", type="notification"),
        WorkflowStep(id="s2", name="Send", type="gmail", config={"recipientMode": "manual"}),
        WorkflowStep(id="s3", name="Notify", type="notification"),
    ]
    with pytest.raises(WorkflowError) as caught:
        await service.create("Broken flow", steps, _user())
    assert caught.value.status_code == 422
    assert repository.created is None


@pytest.mark.anyio
async def test_an_approved_ai_draft_is_still_frozen() -> None:
    repository = _UpdatableTemplates("APPROVED", "AI_DRAFTED")
    service = TemplateService(_Db(), repository, _Llm())  # type: ignore[arg-type]

    with pytest.raises(WorkflowError) as caught:
        await service.update("t-1", UpdateTemplateRequest(name="Renamed flow"), _user())

    assert caught.value.status_code == 409
    assert repository.row["name"] == "Manual flow"
