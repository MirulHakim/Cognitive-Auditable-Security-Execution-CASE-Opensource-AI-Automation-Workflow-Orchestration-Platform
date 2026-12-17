"""CASE — workflow context built once per application lifespan."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request

from ..ai_intent.llm import LlmClient, get_llm_client
from ..audit.port import AuditLogger, NullAuditLogger
from ..integrations import DeliveryService
from ..security.services import VaultService
from ..security.store import SecurityStore
from ..security.whitelist import WhitelistStore
from ..storage.database import Database
from .config import WorkflowSettings, get_workflow_settings
from .db_query import run_query
from .delivery_outbox import DeliveryOutbox
from .document_repo import DocumentRepo
from .document_service import DocumentService
from .engine import WorkflowEngine
from .instance_repo import InstanceRepo
from .instance_service import InstanceService
from .lease_repo import LeaseRepo
from .template_repo import TemplateRepo
from .template_service import TemplateService


@dataclass(frozen=True, slots=True)
class WorkflowContext:
    settings: WorkflowSettings
    llm: LlmClient
    templates: TemplateRepo
    template_service: TemplateService
    instances: InstanceRepo
    instance_service: InstanceService
    documents: DocumentRepo
    document_service: DocumentService
    engine: WorkflowEngine
    # None only for an engine built without a database (unit tests).
    delivery_outbox: DeliveryOutbox | None = None


def build_workflow_context(
    database: Database,
    checkpointer: Any,
    audit: AuditLogger | None = None,
    vault: VaultService | None = None,
    llm: LlmClient | None = None,
) -> WorkflowContext:
    auditor = audit or NullAuditLogger()
    artifact_settings = get_workflow_settings()
    client = llm or get_llm_client()
    templates = TemplateRepo(database)
    instances = InstanceRepo(database)
    documents = DocumentRepo(database)
    document_service = DocumentService(documents, client, auditor)
    template_service = TemplateService(database, templates, client, auditor)

    async def query_runner(table: str, column: str, value: str, limit: int) -> list[dict[str, Any]]:
        return await run_query(database, table, column, value, limit)

    delivery = DeliveryService(vault, SecurityStore(database))
    outbox = DeliveryOutbox(database, delivery)
    whitelist = WhitelistStore(database)
    engine = WorkflowEngine(
        checkpointer=checkpointer,
        llm=client,
        vault=vault,
        query_runner=query_runner,
        document_service=document_service,
        delivery=delivery,
        outbox=outbox,
        whitelist=whitelist,
    )
    # Phase 1: the fence is only armed when the flag is on. Off keeps the
    # pre-Phase-1 behaviour exactly: no lease rows, no ownership checks.
    leases = (
        LeaseRepo(database, ttl_seconds=artifact_settings.lease_ttl_seconds)
        if artifact_settings.fence_enabled
        else None
    )
    instance_service = InstanceService(
        database,
        templates,
        instances,
        engine,
        client,
        vault=vault,
        audit=auditor,
        leases=leases,
        fence_enabled=artifact_settings.fence_enabled,
    )
    return WorkflowContext(
        settings=get_workflow_settings(),
        llm=client,
        templates=templates,
        template_service=template_service,
        instances=instances,
        instance_service=instance_service,
        documents=documents,
        document_service=document_service,
        engine=engine,
        delivery_outbox=outbox,
    )


def attach_workflow(app: FastAPI, context: WorkflowContext) -> None:
    app.state.workflow = context
    app.state.template_service = context.template_service
    app.state.instance_service = context.instance_service


def get_workflow_context(request: Request) -> WorkflowContext:
    context = getattr(request.app.state, "workflow", None)
    if context is None:
        from .errors import WorkflowError

        raise WorkflowError(503, "WORKFLOW_UNAVAILABLE", "The workflow engine is not ready")
    return context


__all__ = [
    "WorkflowContext",
    "build_workflow_context",
    "attach_workflow",
    "get_workflow_context",
]
