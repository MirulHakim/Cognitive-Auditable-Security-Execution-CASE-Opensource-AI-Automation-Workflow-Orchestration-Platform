"""Cookie-authenticated mutations accept a same-origin request.

A request whose Origin names the host it was sent to cannot be a forged
cross-site request. The allowlist stays as the fallback for a proxy that
rewrites `Host`, and for browser origins that differ from the API host.
"""

from __future__ import annotations

from uuid import UUID

import pytest
from starlette.requests import Request

from src.security.config import SecuritySettings
from src.security.deps import SecurityError, require_same_origin

SETTINGS = SecuritySettings(
    workspace_id=UUID("6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"),
    dashboard_url="http://localhost:5174",
    public_url="http://localhost:5174",
    cors_origins=("http://localhost:5174",),
)


def _request(method: str, headers: dict[str, str], scheme: str = "http") -> Request:
    raw = [(key.lower().encode(), value.encode()) for key, value in headers.items()]
    return Request(
        {
            "type": "http",
            "method": method,
            "scheme": scheme,
            "server": ("127.0.0.1", 8000),
            "path": "/api/auth/tutorials/complete",
            "query_string": b"",
            "headers": raw,
        }
    )


@pytest.mark.anyio
async def test_a_dev_port_that_matches_the_host_is_allowed() -> None:
    # The walkthrough used a second dev server on 5176; the allowlist only
    # named 5174, so Skip answered 403 and the section was never saved.
    request = _request(
        "POST",
        {"origin": "http://127.0.0.1:5176", "host": "127.0.0.1:5176"},
    )

    await require_same_origin(request, SETTINGS)


@pytest.mark.anyio
async def test_a_configured_origin_is_allowed_when_the_proxy_rewrites_host() -> None:
    request = _request(
        "POST",
        {"origin": "http://localhost:5174", "host": "backend:8000"},
    )

    await require_same_origin(request, SETTINGS)


@pytest.mark.anyio
async def test_a_cross_site_origin_is_still_refused() -> None:
    request = _request(
        "POST",
        {"origin": "https://evil.example", "host": "127.0.0.1:8000"},
    )

    with pytest.raises(SecurityError) as failure:
        await require_same_origin(request, SETTINGS)

    assert failure.value.status_code == 403
    assert failure.value.code == "ORIGIN_NOT_ALLOWED"


@pytest.mark.anyio
async def test_reads_and_clients_without_an_origin_pass() -> None:
    await require_same_origin(
        _request("POST", {"host": "127.0.0.1:8000"}),
        SETTINGS,
    )
    await require_same_origin(
        _request("GET", {"origin": "https://evil.example", "host": "127.0.0.1:8000"}),
        SETTINGS,
    )
