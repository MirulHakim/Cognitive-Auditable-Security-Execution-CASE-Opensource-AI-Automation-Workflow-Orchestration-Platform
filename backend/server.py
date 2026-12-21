"""CASE — the one unified FastAPI application.

Composition:

    Audit (immutable) — owns the event chain and the provenance sealer
    Security          — Google sign-in, RBAC, invitations, presence, vault
    AI Intent         — one Ollama client and file reading
    Workflow          — templates, LangGraph gates, documents

`audit_lifespan` is wrapped, never replaced: it creates the single Database and
the AuditService, and every other module receives those objects. The LangGraph
checkpointer keeps its own autocommit connection to the same database (the one
documented exception in UNIFICATION_PLAN §3).
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent
load_dotenv(BACKEND_DIR / ".env")

# psycopg's async mode cannot run on Windows' ProactorEventLoop. This must be
# set before uvicorn creates its loop.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from src.ai_intent.request_flow import start_request
from src.ai_intent.routes import router as ai_router
from src.audit.errors import AuditValidationError, ProvenanceError
from src.audit.routes import (
    audit_lifespan,
    register_error_handlers as register_audit_errors,
    router as audit_router,
)
from src.audit.service import AuditService
from src.security import attach_security, setup_router
from src.security.config import get_settings
from src.security.deps import SecurityError
from src.security.routes import router as security_router
from src.security.whitelist_routes import router as whitelist_router
from src.security.tokens import TokenError, verify_session
from src.workflow import attach_workflow, build_workflow_context
from src.workflow.config import get_workflow_settings
from src.workflow.fenced_saver import (
    FencedPostgresSaver,
    assert_fence_available,
)
from src.workflow.document_routes import router as document_router
from src.workflow.errors import WorkflowError
from src.workflow.routes import router as workflow_router
from src.ingress import (
    build_ingress_runtime,
    get_ingress_settings,
    ingress_router,
    start_ingress_workers,
    stop_ingress_workers,
)

logger = logging.getLogger(__name__)

# The Audit read API's temporary auth reads X-Mock-* headers. Development only;
# deployment sets AUTH_MODE to the real provider once it exists.
os.environ.setdefault("AUTH_MODE", "mock")

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with audit_lifespan(app):  # creates app.state.database + audit_service
        database = getattr(app.state, "database", None)
        audit = getattr(app.state, "audit_service", None)
        assert isinstance(audit, AuditService)

        security = attach_security(app, database, audit) if database is not None else None
        if security is not None:
            # Project the persisted workspace row into the in-memory runtime the
            # AI client and mailer read. A missing table (pre-migration) must
            # not stop the app: the setup wizard can still be reached.
            try:
                await security.workspace.load_runtime()
            except Exception:
                logger.warning("workspace settings unavailable at startup", exc_info=True)

        async with AsyncExitStack() as stack:
            # Persistence is a hard requirement (D3): a run must survive a restart.
            # There is deliberately no in-memory fallback -- if the Postgres
            # checkpointer cannot start, startup fails loudly instead of running
            # workflows whose progress would be silently lost.
            checkpointer = None
            if database is not None:
                conninfo = os.environ.get("DATABASE_URL")
                if not conninfo:
                    raise RuntimeError("DATABASE_URL is required for workflow checkpoints")
                workflow_settings = get_workflow_settings()
                if workflow_settings.fence_enabled:
                    # Phase 1: a fenced saver is not optional when the flag is
                    # on. The probe fails closed: a missing trigger or a changed
                    # private API aborts startup instead of running unfenced.
                    checkpointer = await stack.enter_async_context(
                        FencedPostgresSaver.from_conn_string(conninfo)
                    )
                    probe = await assert_fence_available(
                        checkpointer,
                        ttl_seconds=workflow_settings.lease_ttl_seconds,
                    )
                    logger.info(
                        "LangGraph checkpointer: PostgreSQL (lease-fenced) %s", probe
                    )
                else:
                    checkpointer = await stack.enter_async_context(
                        AsyncPostgresSaver.from_conn_string(conninfo)
                    )
                    logger.info("LangGraph checkpointer: PostgreSQL")

            workflow = (
                build_workflow_context(
                    database,
                    checkpointer,
                    audit,
                    vault=security.vault if security is not None else None,
                )
                if database is not None
                else None
            )
            if workflow is not None:
                attach_workflow(app, workflow)
                try:
                    filled = await workflow.template_service.backfill_hashes()
                    if filled:
                        logger.info("workflow template hashes backfilled count=%s", filled)
                except Exception:
                    logger.warning("workflow template hash backfill skipped", exc_info=True)

            app.state.security = security
            app.state.workflow = workflow

            # Inbound Gmail/Telegram listeners share this lifespan: they stop
            # when the app stops and never open their own pool or credential path.
            ingress_tasks: list[asyncio.Task] = []
            if security is not None and workflow is not None and database is not None:
                try:
                    runtime = build_ingress_runtime(
                        database=database,
                        vault=security.vault,
                        audit=audit,
                        templates=lambda operator: workflow.template_service.list(
                            {"is_active": "true", "status": "APPROVED"}
                        ),
                        start_workflow=lambda **kwargs: workflow.instance_service.start(
                            **kwargs
                        ),
                        # A replayed message adopts the run it already
                        # started instead of creating a second one.
                        existing_workflow=lambda instance_id: (
                            workflow.instance_service.detail(instance_id)
                        ),
                        # A free-form inbound request (no trigger template for
                        # its channel) is classified by the same AI Intent flow
                        # the web app uses, through the shared services.
                        # request_llm reads the request itself: a NO_MATCH is
                        # drafted (it runs once and waits at Gate 1), and a
                        # MATCH gets the fields its template validates.
                        start_request=lambda **kwargs: start_request(
                            templates=workflow.template_service,
                            instances=workflow.instance_service,
                            documents=workflow.document_service,
                            request_llm=workflow.llm,
                            **kwargs,
                        ),
                        workspace_id=str(settings.workspace_id),
                        settings=get_ingress_settings(),
                        documents=workflow.document_service,
                        template_selector=workflow.template_service,
                    )
                    ingress_tasks = start_ingress_workers(runtime)
                    app.state.ingress_tasks = ingress_tasks
                except Exception:
                    logger.warning("ingress listeners unavailable", exc_info=True)
            try:
                yield
            finally:
                await stop_ingress_workers(ingress_tasks)


app = FastAPI(
    title="CASE — Cognitive Auditable Security Execution",
    description="Unified security, workflow engine, AI intent and audit trail",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_origins),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["authorization", "content-type", "accept", "x-operator-id"],
)


@app.middleware("http")
async def audit_identity_bridge(request: Request, call_next):
    """Translate the verified security session into Audit's mock headers.

    Audit's auth module is read-only for this consolidation, so the bridge lives
    here: the browser never gets to choose its audit role. Any client-supplied
    X-Mock-* header is dropped first; only a session verified against the live
    operator row can add them back. Without a session the headers stay absent and
    Audit returns 401.
    """
    if request.url.path.startswith("/api/v1/audit"):
        raw = [
            (key, value)
            for key, value in request.scope.get("headers", [])
            if not key.lower().startswith(b"x-mock-")
        ]
        migrated = False
        store = getattr(request.app.state, "security_store", None)
        if store is not None:
            header = request.headers.get("authorization", "")
            token = header[7:].strip() if header.lower().startswith("bearer ") else None
            token = token or request.cookies.get(settings.session_cookie)
            try:
                claims = verify_session(settings, token)
                if claims.get("workspace_id") == str(settings.workspace_id):
                    operator = await store.get_operator(claims["sub"])
                    if operator is not None and operator.get("revoked_at") is None:
                        raw.extend(
                            [
                                (b"x-mock-user", str(operator["operator_id"]).encode()),
                                (b"x-mock-role", str(operator["role"]).upper().encode()),
                                (b"x-mock-workspace", str(settings.workspace_id).encode()),
                            ]
                        )
                        migrated = True
            except TokenError:
                pass
        if not migrated:
            logger.debug("audit bridge: no verified session for %s", request.url.path)
        request.scope["headers"] = raw
    return await call_next(request)


# ---------------------------------------------------------------------------
# Errors: Audit keeps its envelope; security/workflow share the error envelope
# the dashboard already parses.
# ---------------------------------------------------------------------------


def _error(status_code: int, code: str, message: str, details=None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "details": details or {}}},
    )


@app.exception_handler(SecurityError)
async def security_error_handler(_request: Request, exc: SecurityError) -> JSONResponse:
    return _error(exc.status_code, exc.code, exc.message, exc.details)


@app.exception_handler(WorkflowError)
async def workflow_error_handler(_request: Request, exc: WorkflowError) -> JSONResponse:
    return _error(exc.status_code, exc.code, exc.message, exc.details)


@app.exception_handler(AuditValidationError)
async def audit_validation_handler(_request: Request, exc: AuditValidationError) -> JSONResponse:
    return _error(400, exc.code, str(exc))


@app.exception_handler(ProvenanceError)
async def provenance_handler(_request: Request, exc: ProvenanceError) -> JSONResponse:
    return _error(409, exc.code, str(exc))


@app.exception_handler(RequestValidationError)
async def validation_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    fields = [".".join(str(part) for part in item.get("loc", ())[1:]) for item in exc.errors()]
    return _error(422, "VALIDATION_ERROR", "Some fields are not valid.", {"fields": fields})


register_audit_errors(app)

app.include_router(audit_router)
app.include_router(security_router)
app.include_router(whitelist_router)
app.include_router(ingress_router)
app.include_router(setup_router)
app.include_router(workflow_router)
app.include_router(document_router)
app.include_router(ai_router)


@app.get("/health")
async def health() -> dict[str, object]:
    return {
        "status": "ok",
        "database": getattr(app.state, "database", None) is not None,
        "workflow": getattr(app.state, "workflow", None) is not None,
        # There is no in-memory fallback: the checkpointer is Postgres or startup failed.
        "checkpointer": "postgres" if getattr(app.state, "workflow", None) is not None else None,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "server:app",
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
        reload=False,
        loop="asyncio",
    )
