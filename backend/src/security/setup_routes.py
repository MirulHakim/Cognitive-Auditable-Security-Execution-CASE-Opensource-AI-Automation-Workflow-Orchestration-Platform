"""CASE — Workspace setup HTTP API (post-login wizard).

Every response is private/no-store, and no endpoint ever returns a plaintext
secret or a ciphertext. Mutations are admin-only and same-origin.

    GET   /api/setup/status       signed-in members: the safe setup snapshot
    POST  /api/setup/test-ollama  admin: probe {base}/api/tags (5s timeout)
    POST  /api/setup/complete     admin: validate, verify SMTP, seal, persist
    PATCH /api/setup/settings     admin: update name / Ollama / SMTP later
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .deps import (
    SecurityError,
    get_current_user,
    get_security_context,
    require_admin,
    require_same_origin,
)
from .models import CurrentUser
from .workspace import WorkspaceError

router = APIRouter(
    prefix="/api/setup",
    tags=["setup"],
    dependencies=[Depends(require_same_origin)],
)


def _service(context: Any) -> Any:
    service = getattr(context, "workspace", None)
    if service is None:
        raise SecurityError(503, "SETUP_UNAVAILABLE", "Workspace settings are not ready")
    return service


def _no_store(response: Response) -> None:
    response.headers["cache-control"] = "private, no-store"


async def _call(awaitable: Any) -> dict[str, Any]:
    """Translate a setup failure into the shared error envelope's exception."""
    try:
        return await awaitable
    except WorkspaceError as exc:
        raise SecurityError(exc.status_code, exc.code, exc.message, exc.details) from None


class OllamaTestBody(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    ollama_base_url: str = Field(alias="ollamaBaseUrl", min_length=1, max_length=500)
    ollama_api_key: str | None = Field(default=None, alias="ollamaApiKey", max_length=4096)


class SetupCompleteBody(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    workspace_name: str = Field(alias="workspaceName", min_length=1, max_length=120)
    ollama_base_url: str = Field(alias="ollamaBaseUrl", min_length=1, max_length=500)
    ollama_model: str = Field(alias="ollamaModel", min_length=1, max_length=120)
    ollama_api_key: str | None = Field(default=None, alias="ollamaApiKey", max_length=4096)
    smtp_user: str | None = Field(default=None, alias="smtpUser", max_length=254)
    smtp_app_password: str | None = Field(default=None, alias="smtpAppPassword", max_length=128)
    skip_smtp: bool = Field(default=False, alias="skipSmtp")


class SetupUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    workspace_name: str | None = Field(
        default=None, alias="workspaceName", min_length=1, max_length=120
    )
    ollama_base_url: str | None = Field(
        default=None, alias="ollamaBaseUrl", min_length=1, max_length=500
    )
    ollama_model: str | None = Field(
        default=None, alias="ollamaModel", min_length=1, max_length=120
    )
    ollama_api_key: str | None = Field(default=None, alias="ollamaApiKey", max_length=4096)
    smtp_user: str | None = Field(default=None, alias="smtpUser", max_length=254)
    smtp_app_password: str | None = Field(default=None, alias="smtpAppPassword", max_length=128)


@router.get("/status")
async def setup_status(
    _user: CurrentUser = Depends(get_current_user),
    context: Any = Depends(get_security_context),
):
    service = _service(context)
    response = JSONResponse(await _call(service.status()))
    _no_store(response)
    return response


@router.post("/test-ollama")
async def test_ollama(
    body: OllamaTestBody,
    _user: CurrentUser = Depends(require_admin),
    context: Any = Depends(get_security_context),
):
    service = _service(context)
    result = await _call(
        service.test_ollama(
            base_url=body.ollama_base_url, api_key=body.ollama_api_key
        )
    )
    response = JSONResponse(result)
    _no_store(response)
    return response


@router.post("/complete")
async def complete_setup(
    body: SetupCompleteBody,
    user: CurrentUser = Depends(require_admin),
    context: Any = Depends(get_security_context),
):
    service = _service(context)
    result = await _call(
        service.complete(
            user=user,  # the audited actor of WORKSPACE_SETTINGS_UPDATED
            workspace_name=body.workspace_name,
            ollama_base_url=body.ollama_base_url,
            ollama_model=body.ollama_model,
            ollama_api_key=body.ollama_api_key,
            smtp_user=body.smtp_user,
            smtp_app_password=body.smtp_app_password,
            skip_smtp=body.skip_smtp,
        )
    )
    response = JSONResponse(result)
    _no_store(response)
    return response


@router.patch("/settings")
async def update_setup(
    body: SetupUpdateBody,
    user: CurrentUser = Depends(require_admin),
    context: Any = Depends(get_security_context),
):
    service = _service(context)
    result = await _call(
        service.update(
            user=user,  # the audited actor of WORKSPACE_SETTINGS_UPDATED
            workspace_name=body.workspace_name,
            ollama_base_url=body.ollama_base_url,
            ollama_model=body.ollama_model,
            ollama_api_key=body.ollama_api_key,
            smtp_user=body.smtp_user,
            smtp_app_password=body.smtp_app_password,
        )
    )
    response = JSONResponse(result)
    _no_store(response)
    return response


__all__ = ["router"]
