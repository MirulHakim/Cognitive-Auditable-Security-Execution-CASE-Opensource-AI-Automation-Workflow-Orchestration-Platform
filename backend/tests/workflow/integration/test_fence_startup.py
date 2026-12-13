"""Phase 1 — the composed FastAPI lifespan with checkpoint fencing.

These tests enter the real `server.lifespan` that uvicorn runs, against a
disposable database (`case_test_workflow`, created by the `pg_urls` fixture).
A hand-built checkpointer cannot prove that application startup fails closed,
so nothing here builds the saver itself for the positive cases.

Every environment value is set with `monkeypatch`, which restores it at the end
of the test: the machine's own configuration is never changed, and no test
touches a shared or development database.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import psycopg
import pytest

from src.ingress.config import get_ingress_settings
from src.workflow import fenced_saver
from src.workflow.config import get_workflow_settings
from src.workflow.fenced_saver import FenceUnavailable

pytestmark = pytest.mark.integration


def _clear_settings() -> None:
    get_workflow_settings.cache_clear()
    get_ingress_settings.cache_clear()


@pytest.fixture
def app_env(pg_urls, monkeypatch):
    """Point the real app at the disposable database; flag chosen per test."""

    def apply(*, fence: bool) -> None:
        monkeypatch.setenv("DATABASE_URL", pg_urls.app)
        monkeypatch.setenv("WORKFLOW_FENCE_ENABLED", "true" if fence else "false")
        # The listeners are AMIRUL-owned network workers; keep them out of a test.
        monkeypatch.setenv("INGRESS_LISTENERS_ENABLED", "false")
        monkeypatch.setenv("CASE_WORKSPACE_ID", "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b")
        monkeypatch.setenv("AUTH_MODE", "mock")
        _clear_settings()

    try:
        yield apply
    finally:
        _clear_settings()


@asynccontextmanager
async def _lifespan():
    """Enter the application's real lifespan, exactly as uvicorn does."""
    import server

    async with server.app.router.lifespan_context(server.app):
        yield server.app


@pytest.mark.anyio
async def test_startup_succeeds_with_a_valid_fence(pg_urls, fence, app_env) -> None:
    app_env(fence=True)
    async with _lifespan() as app:
        workflow = app.state.workflow
        assert workflow is not None
        assert app.state.database is not None
        assert workflow.instance_service._fence is True
        assert workflow.instance_service._leases is not None
        assert workflow.settings.fence_enabled is True


@pytest.mark.anyio
async def test_startup_fails_when_a_trigger_is_missing(pg_urls, fence, app_env) -> None:
    app_env(fence=True)
    with psycopg.connect(pg_urls.owner, autocommit=True) as owner:
        owner.execute("DROP TRIGGER case_checkpoint_writes_fence ON checkpoint_writes")

    with pytest.raises(FenceUnavailable):
        async with _lifespan():
            pytest.fail("startup completed without the DELETE/INSERT/UPDATE fence")


@pytest.mark.anyio
async def test_startup_fails_when_a_trigger_is_disabled(pg_urls, fence, app_env) -> None:
    app_env(fence=True)
    with psycopg.connect(pg_urls.owner, autocommit=True) as owner:
        owner.execute("ALTER TABLE checkpoints DISABLE TRIGGER case_checkpoints_fence")

    with pytest.raises(FenceUnavailable):
        async with _lifespan():
            pytest.fail("startup completed with a disabled trigger")


@pytest.mark.anyio
async def test_startup_fails_with_wrong_trigger_events(pg_urls, fence, app_env) -> None:
    app_env(fence=True)
    with psycopg.connect(pg_urls.owner, autocommit=True) as owner:
        owner.execute("DROP TRIGGER case_checkpoint_blobs_fence ON checkpoint_blobs")
        owner.execute(
            "CREATE TRIGGER case_checkpoint_blobs_fence BEFORE INSERT "
            "ON checkpoint_blobs FOR EACH ROW EXECUTE FUNCTION case_checkpoint_fence()"
        )

    with pytest.raises(FenceUnavailable):
        async with _lifespan():
            pytest.fail("startup completed with a trigger that lost UPDATE/DELETE")


@pytest.mark.anyio
async def test_startup_fails_with_an_incompatible_dependency(
    pg_urls, fence, app_env, monkeypatch
) -> None:
    app_env(fence=True)
    monkeypatch.setitem(fenced_saver.COMPATIBLE_VERSIONS, "langgraph", "0.0.1")

    with pytest.raises(FenceUnavailable):
        async with _lifespan():
            pytest.fail("startup completed with an incompatible checkpoint dependency")


@pytest.mark.anyio
async def test_startup_with_the_flag_off_is_unchanged(pg_urls, app_env) -> None:
    app_env(fence=False)
    with psycopg.connect(pg_urls.app, autocommit=True) as conn:
        before = int(
            conn.execute("SELECT count(*) FROM workflow_run_leases").fetchone()[0]
        )
    async with _lifespan() as app:
        workflow = app.state.workflow
        assert workflow is not None
        assert workflow.settings.fence_enabled is False
        assert workflow.instance_service._fence is False
        # No lease repository, no probe, no lease row: the pre-Phase-1 path.
        assert workflow.instance_service._leases is None
        async with app.state.database.connection() as conn:
            row = await (
                await conn.execute("SELECT count(*) FROM workflow_run_leases")
            ).fetchone()
        # Startup itself creates no lease (other tests in the session may have).
        assert int(row[0]) == before


# ---------------------------------------------------------------------------
# Configuration must be safe before any connection is opened
# ---------------------------------------------------------------------------


def test_a_heartbeat_that_cannot_beat_twice_per_ttl_is_refused(
    pg_urls, app_env, monkeypatch
) -> None:
    app_env(fence=True)
    monkeypatch.setenv("WORKFLOW_LEASE_TTL_SECONDS", "60")
    monkeypatch.setenv("WORKFLOW_HEARTBEAT_SECONDS", "30")
    _clear_settings()
    with pytest.raises(RuntimeError):
        get_workflow_settings()


def test_a_reconcile_window_longer_than_the_ttl_is_refused(
    pg_urls, app_env, monkeypatch
) -> None:
    app_env(fence=True)
    monkeypatch.setenv("WORKFLOW_LEASE_TTL_SECONDS", "30")
    monkeypatch.setenv("WORKFLOW_HEARTBEAT_SECONDS", "10")
    monkeypatch.setenv("WORKFLOW_RECONCILE_SECONDS", "60")
    _clear_settings()
    with pytest.raises(RuntimeError):
        get_workflow_settings()
