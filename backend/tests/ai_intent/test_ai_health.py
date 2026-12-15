"""`GET /api/ai/health` reports reachability, never the workspace API key.

The route always answers 200 with the operator's model: a stopped Ollama is
reported as `reachable: false` instead of a 5xx, and the body carries the
model name, a boolean and the model list - never the endpoint token.

The unreachable probe is a real `LlmClient` pointed at a closed port, and the
reachable one talks to a real local HTTP server, so neither is mocked.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest
from fastapi import FastAPI

from src.ai_intent.config import AiSettings
from src.ai_intent.llm import LlmClient
from src.ai_intent.routes import router as ai_router
from src.security.deps import get_current_user
from src.security.models import CurrentUser, Role
from src.workflow.config import get_workflow_settings

WS = str(get_workflow_settings().workspace_id)


def _admin() -> CurrentUser:
    return CurrentUser(
        user_id="u-admin",
        role=Role.ADMIN,
        workspace_id=WS,
        email="admin@example.com",
        display_name="Admin",
    )


def _app(monkeypatch, base_url: str, *, model: str) -> FastAPI:
    settings = AiSettings(
        base_url=base_url,
        model=model,
        temperature=0.2,
        timeout_seconds=2.0,
        ocr_enabled=True,
        max_text_chars=1000,
    )
    monkeypatch.setattr("src.ai_intent.routes.get_llm_client", lambda: LlmClient(settings))
    app = FastAPI()
    app.include_router(ai_router)
    app.dependency_overrides[get_current_user] = lambda: _admin()
    return app


class _Tags(BaseHTTPRequestHandler):
    """A real `/api/tags` endpoint, so reachability is not a stub either."""

    def do_GET(self) -> None:  # noqa: N802 - http.server names its handlers
        if self.path != "/api/tags":
            self.send_error(404)
            return
        data = json.dumps({"models": [{"name": "first-model"}, {"name": "second-model"}]}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        """Keep the test output free of the server's stderr logging."""


@pytest.mark.anyio
async def test_health_reports_a_reachable_model_and_its_names(monkeypatch) -> None:
    server = HTTPServer(("127.0.0.1", 0), _Tags)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        app = _app(monkeypatch, f"http://127.0.0.1:{server.server_port}", model="health-model")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/ai/health")
    finally:
        server.shutdown()
        server.server_close()

    assert response.status_code == 200
    assert response.json() == {
        "model": "health-model",
        "reachable": True,
        "models": ["first-model", "second-model"],
    }


@pytest.mark.anyio
async def test_health_reports_a_stopped_model_without_failing(monkeypatch) -> None:
    app = _app(monkeypatch, "http://127.0.0.1:9", model="unreachable-model")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/ai/health")

    assert response.status_code == 200
    body = response.json()
    assert body == {"model": "unreachable-model", "reachable": False, "models": []}
    assert "Bearer" not in response.text
