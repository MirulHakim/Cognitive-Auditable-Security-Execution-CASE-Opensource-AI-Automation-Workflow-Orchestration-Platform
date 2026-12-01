"""Review is only required for AI-drafted templates.

A manual template is authored by the operator in the canvas, so it is approved
as soon as it is saved. An AI draft is unverified until someone reads it.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest

from src.security.models import CurrentUser, Role
from src.workflow.config import get_workflow_settings
from src.workflow.errors import WorkflowError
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
            "name": "Manual flow",
            "version": 1,
            "steps": [
                {
                    "id": "s1",
                    "name": "Review",
                    "type": "review",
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
    return [WorkflowStep(id="s1", name="Review", type="review")]


def test_manual_templates_are_approved_and_ai_drafts_wait() -> None:
    assert initial_review("MANUAL")[0] == "APPROVED"
    assert initial_review("AI_DRAFTED")[0] == "PENDING"


@pytest.mark.anyio
async def test_creating_a_manual_template_skips_review() -> None:
    repository = _Templates()
    service = TemplateService(_Db(), repository, _Llm())  # type: ignore[arg-type]

    template = await service.create("Manual flow", _steps(), _user())

    assert repository.created is not None
    assert repository.created["review_status"] == "APPROVED"
    assert template["reviewStatus"] == "APPROVED"


@pytest.mark.anyio
async def test_an_approved_manual_template_stays_editable() -> None:
    repository = _UpdatableTemplates("APPROVED", "MANUAL")
    service = TemplateService(_Db(), repository, _Llm())  # type: ignore[arg-type]

    updated = await service.update(
        "t-1", UpdateTemplateRequest(name="Renamed flow"), _user()
    )

    assert repository.row["name"] == "Renamed flow"
    assert updated["reviewStatus"] == "APPROVED"


@pytest.mark.anyio
async def test_an_approved_ai_draft_is_still_frozen() -> None:
    repository = _UpdatableTemplates("APPROVED", "AI_DRAFTED")
    service = TemplateService(_Db(), repository, _Llm())  # type: ignore[arg-type]

    with pytest.raises(WorkflowError) as caught:
        await service.update("t-1", UpdateTemplateRequest(name="Renamed flow"), _user())

    assert caught.value.status_code == 409
    assert repository.row["name"] == "Manual flow"
