"""Real PostgreSQL fixtures for the Workflow Engine.

Nothing here uses an in-memory checkpointer: a checkpoint test that ran on
MemorySaver would prove nothing about a run surviving a restart. Every fixture
below talks to an actual PostgreSQL server with the real migrations, the real
AsyncPostgresSaver and the real audit repository.

The database is `case_test_workflow`, created once per pytest run and dropped
first, exactly like tests/audit/integration does for `case_test`. Defaults
follow docker-compose.yml (127.0.0.1:5433); a native server on 5432 is tried
next. If neither answers, the tests skip with the reason instead of pretending
to pass.

Settings:
  CASE_TEST_ADMIN_URL       postgresql://postgres:postgres@127.0.0.1:5433/postgres
  CASE_TEST_OWNER_PASSWORD  case_owner_dev
  CASE_TEST_APP_PASSWORD    case_app_dev
"""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.security.whitelist import WhitelistStore, identifier_hash
from src.security.models import CurrentUser, Role
from src.storage.database import Database
from src.storage.migrate import apply_migrations
from src.workflow.config import get_workflow_settings
from src.workflow.engine import WorkflowEngine
from src.workflow.instance_repo import InstanceRepo
from src.workflow.instance_service import InstanceService
from src.workflow.schemas import WorkflowStep
from src.workflow.template_repo import TemplateRepo
from src.workflow.template_service import TemplateService

OWNER_PASSWORD = os.environ.get("CASE_TEST_OWNER_PASSWORD", "case_owner_dev")
APP_PASSWORD = os.environ.get("CASE_TEST_APP_PASSWORD", "case_app_dev")
TEST_DB = "case_test_workflow"

CANDIDATE_ADMIN_URLS = (
    os.environ.get("CASE_TEST_ADMIN_URL"),
    "postgresql://postgres:postgres@127.0.0.1:5433/postgres",
    "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
)

CHECKPOINT_TABLES = "checkpoints, checkpoint_blobs, checkpoint_writes, checkpoint_migrations"


@dataclass(frozen=True)
class PgUrls:
    owner: str
    app: str


class StubLlm:
    """Deterministic stand-in for the shared Ollama client.

    `calls` counts generate_text invocations, so a test can prove that resuming
    a run did not execute a completed AI step a second time.
    """

    model_name = "stub-model"

    def __init__(self) -> None:
        self.calls = 0

    async def generate_text(self, *args: Any, **kwargs: Any) -> str:
        self.calls += 1
        return "stub text"

    async def generate_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    async def health(self) -> dict[str, Any]:
        return {"reachable": True, "models": [self.model_name]}


@dataclass
class Stack:
    db: Database
    templates: TemplateRepo
    template_service: TemplateService
    instances: InstanceRepo
    instance_service: InstanceService
    engine: WorkflowEngine
    llm: StubLlm


def build_stack(database: Database, checkpointer: Any, llm: StubLlm | None = None) -> Stack:
    client = llm or StubLlm()
    audit = AuditService(PostgresAuditRepository(database))
    templates = TemplateRepo(database)
    instances = InstanceRepo(database)
    engine = WorkflowEngine(
        checkpointer=checkpointer,
        llm=client,
        vault=None,
        whitelist=WhitelistStore(database),
    )
    return Stack(
        db=database,
        templates=templates,
        template_service=TemplateService(database, templates, client, audit),
        instances=instances,
        instance_service=InstanceService(
            database, templates, instances, engine, client, vault=None, audit=audit
        ),
        engine=engine,
        llm=client,
    )


def _create_checkpoint_tables(owner_url: str) -> None:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    async def setup() -> None:
        async with AsyncPostgresSaver.from_conn_string(owner_url) as saver:
            await saver.setup()

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(setup())


@pytest.fixture(scope="session")
def pg_urls() -> PgUrls:
    admin_url = None
    for candidate in CANDIDATE_ADMIN_URLS:
        if not candidate:
            continue
        try:
            admin = psycopg.connect(candidate, autocommit=True, connect_timeout=3)
        except psycopg.OperationalError:
            continue
        admin_url = candidate
        break
    else:
        pytest.skip("PostgreSQL not reachable on 5433 or 5432; start it with `docker compose up -d`")

    with admin:
        roles = {
            row[0]
            for row in admin.execute(
                "SELECT rolname FROM pg_roles WHERE rolname IN ('case_owner', 'case_app')"
            )
        }
        if roles != {"case_owner", "case_app"}:
            pytest.skip("roles case_owner / case_app are missing: run backend/db/init/01_roles.sql as postgres")
        admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        admin.execute(f"CREATE DATABASE {TEST_DB} OWNER case_owner")

    urls = PgUrls(
        owner=make_conninfo(admin_url, dbname=TEST_DB, user="case_owner", password=OWNER_PASSWORD),
        app=make_conninfo(admin_url, dbname=TEST_DB, user="case_app", password=APP_PASSWORD),
    )

    apply_migrations(urls.owner)
    # The checkpointer owns its four tables (UNIFICATION_PLAN §3 exception) and
    # only case_owner may create them; the app connects as case_app.
    _create_checkpoint_tables(urls.owner)
    with psycopg.connect(urls.owner, autocommit=True) as owner:
        owner.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {CHECKPOINT_TABLES} TO case_app")
        owner.execute(
            "INSERT INTO operators (operator_id, display_name, role, email) VALUES "
            "  ('u-operator', 'Operator', 'operator', 'operator@example.com'), "
            "  ('u-approver', 'Approver', 'admin', 'approver@example.com') "
            "ON CONFLICT (operator_id) DO NOTHING"
        )
    return urls


@pytest.fixture
def anyio_backend():
    """psycopg's async mode cannot run on Windows' default ProactorEventLoop."""
    return "asyncio", {"loop_factory": asyncio.SelectorEventLoop}


@pytest.fixture
async def db(pg_urls: PgUrls) -> AsyncIterator[Database]:
    async with Database(pg_urls.app, max_size=10) as database:
        yield database


GATE2_ALLOWED_RECIPIENTS = ("a@example.com", "ops@example.com")


@pytest.fixture(scope="session", autouse=True)
def gate2_whitelist(pg_urls: PgUrls) -> None:
    """Allow the recipients the shared test templates send to.

    Gate 2 refuses a resolved Gmail/Telegram destination that is absent from the
    layered whitelist, so the suite's own addresses must be listed once. The
    rows are inserted directly: this is test setup, not an audited whitelist
    change.

    Only these two addresses are added, and every refusal test uses a different
    address in the same run. So this seed cannot make an unlisted destination
    pass without the check being proven to work.
    """
    workspace_id = str(get_workflow_settings().workspace_id)
    with psycopg.connect(pg_urls.app, autocommit=True) as conn:
        for address in GATE2_ALLOWED_RECIPIENTS:
            conn.execute(
                "INSERT INTO ingress_whitelist_entries "
                "  (workspace_id, scope, channel, match_type, identifier_value, "
                "   identifier_hash, created_by) "
                "SELECT %s, 'WORKSPACE', 'GMAIL', 'EXACT', %s, %s, 'u-approver' "
                " WHERE NOT EXISTS (SELECT 1 FROM ingress_whitelist_entries "
                "   WHERE workspace_id = %s AND scope = 'WORKSPACE' "
                "     AND channel = 'GMAIL' AND match_type = 'EXACT' "
                "     AND identifier_value = %s)",
                (
                    workspace_id,
                    address,
                    identifier_hash("GMAIL", address),
                    workspace_id,
                    address,
                ),
            )


@pytest.fixture
async def checkpointer(pg_urls: PgUrls):
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    async with AsyncPostgresSaver.from_conn_string(pg_urls.app) as saver:
        yield saver


@pytest.fixture
def stack(db: Database, checkpointer) -> Stack:
    return build_stack(db, checkpointer)


@pytest.fixture
def custom_stack(db: Database, checkpointer) -> Callable[[Any], Stack]:
    """A stack on the shared database whose LLM the test supplies.

    Matching tests need a model that names a template (or refuses), and the
    safety net has to be proven with a model that is down.
    """

    def make(llm: Any) -> Stack:
        return build_stack(db, checkpointer, llm)

    return make


@pytest.fixture
def restart_stack(pg_urls: PgUrls) -> Callable[[], Any]:
    """A fresh pool + saver + services: what a backend restart looks like."""

    @asynccontextmanager
    async def make() -> AsyncIterator[Stack]:
        async with Database(pg_urls.app, max_size=4) as database:
            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

            async with AsyncPostgresSaver.from_conn_string(pg_urls.app) as saver:
                yield build_stack(database, saver)

    return make


@pytest.fixture
def fence(pg_urls: PgUrls):
    """Install the checkpoint triggers for one Phase 1 test, then remove them.

    The triggers are installed here rather than session-wide on purpose: with
    the flag off the app writes checkpoints without a lease, so an active
    fence would reject every run in the rest of the suite.
    """
    from src.storage.fence_setup import ensure_fence

    ensure_fence(pg_urls.owner)
    try:
        yield
    finally:
        with psycopg.connect(pg_urls.owner, autocommit=True) as owner:
            owner.execute("DROP TRIGGER IF EXISTS case_checkpoints_fence ON checkpoints")
            owner.execute(
                "DROP TRIGGER IF EXISTS case_checkpoint_blobs_fence ON checkpoint_blobs"
            )
            owner.execute(
                "DROP TRIGGER IF EXISTS case_checkpoint_writes_fence ON checkpoint_writes"
            )


@dataclass
class FencedStack:
    db: Database
    templates: TemplateRepo
    template_service: TemplateService
    instances: InstanceRepo
    instance_service: InstanceService
    engine: WorkflowEngine
    llm: StubLlm
    leases: Any
    saver: Any


@pytest.fixture
async def fenced(pg_urls: PgUrls, db: Database, fence) -> AsyncIterator[FencedStack]:
    """The real fenced stack: FencedPostgresSaver, lease repo, probe green."""
    from src.workflow.fenced_saver import FencedPostgresSaver, assert_fence_available
    from src.workflow.lease_repo import LeaseRepo

    async with FencedPostgresSaver.from_conn_string(pg_urls.app) as saver:
        await assert_fence_available(saver, ttl_seconds=60)
        client = StubLlm()
        audit = AuditService(PostgresAuditRepository(db))
        templates = TemplateRepo(db)
        instances = InstanceRepo(db)
        engine = WorkflowEngine(
            checkpointer=saver,
            llm=client,
            vault=None,
            whitelist=WhitelistStore(db),
        )
        leases = LeaseRepo(db, ttl_seconds=60, owner="test-owner")
        service = InstanceService(
            db,
            templates,
            instances,
            engine,
            client,
            vault=None,
            audit=audit,
            leases=leases,
            fence_enabled=True,
        )
        yield FencedStack(
            db=db,
            templates=templates,
            template_service=TemplateService(db, templates, client, audit),
            instances=instances,
            instance_service=service,
            engine=engine,
            llm=client,
            leases=leases,
            saver=saver,
        )


@pytest.fixture
def user() -> CurrentUser:
    return CurrentUser(
        user_id="u-operator",
        role=Role.OPERATOR,
        workspace_id=get_workflow_settings().workspace_id,
        email="operator@example.com",
        display_name="Operator",
    )


@pytest.fixture
def approver() -> CurrentUser:
    return CurrentUser(
        user_id="u-approver",
        role=Role.ADMIN,
        workspace_id=get_workflow_settings().workspace_id,
        email="approver@example.com",
        display_name="Approver",
    )


def _steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Process the refund request", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(id="ai-1", name="Summarise", type="llm_agent", config={"instruction": "Summarise the case."}),
        WorkflowStep(id="send-1", name="Send the outcome", type="gmail", config={"emailRecipient": "a@example.com"}),
    ]


@pytest.fixture
async def approved_template(stack: Stack, user: CurrentUser) -> dict[str, Any]:
    created = await stack.template_service.create("Refund request", _steps(), user)
    # Every new template starts PENDING and inactive, so it needs a human
    # approval before the matcher/start path may use it.
    return await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )


@pytest.fixture
async def fresh_candidates(db: Database) -> None:
    """Start a test with no other approved template switched on.

    The session database is shared between test files, so earlier files leave
    approved, active templates behind. The matcher sizes its prompt from that
    catalogue and deliberately falls back to keywords when the prompt no longer
    fits, which hides the model path these tests are about. Deactivating the
    leftovers (never deleting them) isolates the candidate set without changing
    production behaviour.
    """
    async with db.transaction() as tx:
        await tx.execute("UPDATE workflow_templates SET is_active = FALSE WHERE is_active")


@pytest.fixture
def audit_actions(db: Database) -> Callable[[str], Any]:
    async def read(execution_id: str) -> list[str]:
        async with db.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT action FROM audit_events WHERE execution_id = %s ORDER BY seq",
                    (execution_id,),
                )
                return [row[0] for row in await cur.fetchall()]

    return read


__all__ = [
    "PgUrls",
    "Stack",
    "StubLlm",
    "approved_template",
    "audit_actions",
    "build_stack",
    "checkpointer",
    "db",
    "pg_urls",
    "restart_stack",
    "stack",
]
