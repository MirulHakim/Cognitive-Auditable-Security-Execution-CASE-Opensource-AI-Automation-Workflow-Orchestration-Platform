"""Priority 3 — the AI lifecycle against real PostgreSQL.

`test_request_draft.py` (HTTP draft) and `test_request_matching.py` (selection)
already run on PostgreSQL, so this file does not repeat them. What is added here:

* a draft cannot activate itself (409) and no AI activation is recorded (A),
* the match confidence is stored as the contract's string, in the row (B),
* an unsupported request is closed (REQUEST_UNSUPPORTED -> EXECUTION_CLOSED
  UNSUPPORTED), sealed once, and a failed seal keeps the decision (C),
* the four AI events and their persisted fields (scenario D),
* one template/one decision per request, correct run->template link, and a
  no-match run leaving no instance behind (scenario E).

Only the model is a stub; the database, the services, the audit repository and
the provenance sealer are real.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

import pytest
from psycopg.rows import dict_row

from src.ai_intent.request_flow import reject_request, start_request
from src.audit.catalogue import (
    REQUIRED_DETAILS,
    REQUIRED_PRIOR_GATE,
    AuditAction,
    find_forbidden_keys,
)
from src.audit.repository import PostgresAuditRepository
from src.audit.service import AuditService
from src.audit.verifier import verify_chain
from src.standardization.schemas import (
    MessageSource,
    Sender,
    StandardMessage,
    VerificationMethod,
)
from src.standardization.utils import sha256_hex
from src.workflow.config import get_workflow_settings
from src.workflow.errors import WorkflowError
from src.workflow.schemas import WorkflowStep

pytestmark = pytest.mark.integration

A = AuditAction
WS = str(get_workflow_settings().workspace_id)

PROMPT = "A resident reports a blocked drain beside the market entrance."
NO_MATCH_TEXT = "A permit for a rooftop beekeeping hive in the city centre."
AI_TEXT = "The blocked drain is beside the market entrance."


async def _fetch(db, query: str, params: tuple = ()) -> list[dict[str, Any]]:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(query, params)
            return list(await cur.fetchall())


async def _count(db, query: str, params: tuple = ()) -> int:
    return int((await _fetch(db, query, params))[0]["count"])


def _message(
    body: str, source: MessageSource = MessageSource.WEB_FORM
) -> StandardMessage:
    return StandardMessage(
        workspace_id=WS,
        source=source,
        source_message_id=str(uuid4()),
        sender=Sender(
            id="resident@example.com",
            verified=True,
            # The model requires the source's own verification method.
            verification_method=(
                VerificationMethod.WHITELIST
                if source == MessageSource.TELEGRAM
                else VerificationMethod.JWT
            ),
        ),
        received_at=datetime.now(timezone.utc),
        subject=None,
        body_text=body,
        raw_hash="a" * 64,
    )


def _review_steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="review-1", name="Review the case", type="review"),
        WorkflowStep(
            id="send-1",
            name="Send the outcome",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


def _content_steps() -> list[WorkflowStep]:
    return [
        WorkflowStep(id="review-1", name="Review the case", type="review"),
        WorkflowStep(
            id="ai-1",
            name="Summarise the case",
            type="llm_agent",
            config={"instruction": "Summarise the case."},
        ),
        WorkflowStep(
            id="send-1",
            name="Send the outcome",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


def _document_steps(fmt: str) -> list[WorkflowStep]:
    return [
        WorkflowStep(id="review-1", name="Review the case", type="review"),
        WorkflowStep(
            id="doc-1",
            name="Generate the report",
            type="document",
            config={
                "templateId": "CUSTOM_FORMAT",
                "outputFormat": fmt,
                "outputScope": "PERSONAL",
            },
        ),
    ]


class _StubLlm:
    """Stands in for the shared Ollama client; records what it was asked."""

    model_name = "stub-ai-model"

    def __init__(self) -> None:
        self.chosen: str | None = None
        self.prompts: list[str] = []

    async def generate_json(self, prompt: str, **kwargs) -> dict[str, Any]:
        self.prompts.append(prompt)
        return {"templateId": self.chosen, "confidence": 0.92, "intentLabel": "drain"}

    async def generate_text(self, prompt: str, **kwargs) -> str:
        self.prompts.append(prompt)
        return AI_TEXT

    async def health(self) -> dict[str, Any]:
        return {"reachable": True, "models": [self.model_name]}


class _DraftLlm(_StubLlm):
    """The drafting call: a valid template that is only a draft."""

    def __init__(self) -> None:
        super().__init__()
        self.drafts = 0

    async def generate_json(self, prompt: str, **kwargs) -> dict[str, Any]:
        self.prompts.append(prompt)
        self.drafts += 1
        return {
            "name": f"Blocked drain complaint {self.drafts}",
            "steps": [
                {
                    "id": "step-1",
                    "name": "Review the complaint",
                    "type": "review",
                    "description": "An officer reads the complaint.",
                    "config": {},
                }
            ],
        }


class _CountingSealer:
    """The real sealer, counting the attempts it is asked to make."""

    def __init__(self, delegate: AuditService) -> None:
        self._delegate = delegate
        self.calls: list[str] = []

    async def seal_provenance(self, workspace_id: str, execution_id: str):
        self.calls.append(execution_id)
        return await self._delegate.seal_provenance(workspace_id, execution_id)


class _FailingSealer:
    def __init__(self) -> None:
        self.calls = 0

    async def seal_provenance(self, workspace_id: str, execution_id: str):
        self.calls += 1
        raise RuntimeError("audit sealing is unavailable")


def _assert_ai_row(row: dict[str, Any], llm: _StubLlm) -> None:
    assert row["event_type"] == "AI_DECISION"
    assert row["actor_type"] == "AI"
    assert row["actor_id"] == llm.model_name
    assert row["actor_role"] == "AI"
    assert row["source"] == "SYSTEM"
    assert find_forbidden_keys(row["details"]) == []


async def _ai_rows(db, execution_id: str) -> dict[str, dict[str, Any]]:
    rows = await _fetch(
        db,
        "SELECT action, event_type, actor_type, actor_id, actor_role, source, details "
        "FROM audit_events WHERE execution_id = %s AND action LIKE 'AI\\_%%'",
        (execution_id,),
    )
    return {row["action"]: row for row in rows}


# ---------------------------------------------------------------------------
# A — a draft stays pending and cannot activate itself
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_an_ai_draft_stays_pending_and_cannot_activate_itself(
    custom_stack, user, audit_actions, db
) -> None:
    stack = custom_stack(_DraftLlm())
    run_id = str(uuid4())

    draft = (await stack.template_service.generate(PROMPT, user, execution_id=run_id))[
        "template"
    ]

    assert draft["origin"] == "AI_DRAFTED"
    assert draft["reviewStatus"] == "PENDING"
    assert draft["isActive"] is False

    with pytest.raises(WorkflowError) as refused:
        await stack.template_service.activate(draft["templateId"], user)

    assert refused.value.status_code == 409
    assert refused.value.code == "CONFLICT"
    assert refused.value.details["reviewStatus"] == "PENDING"

    (stored,) = await _fetch(
        db,
        "SELECT is_active, origin FROM workflow_templates WHERE template_id = %s",
        (UUID(draft["templateId"]),),
    )
    assert (stored["is_active"], stored["origin"]) == (False, "AI_DRAFTED")

    actions = await audit_actions(run_id)
    assert A.TEMPLATE_ACTIVATED.value not in actions
    assert A.TEMPLATE_APPROVED.value not in actions
    assert actions.count(A.AI_TEMPLATE_DRAFTED.value) == 1

    row = (await _ai_rows(db, run_id))[A.AI_TEMPLATE_DRAFTED.value]
    _assert_ai_row(row, stack.llm)
    details = row["details"]
    REQUIRED_DETAILS[A.AI_TEMPLATE_DRAFTED].model_validate(details)
    assert details["template_id"] == draft["templateId"]
    assert details["prompt_hash"] == sha256_hex(PROMPT.strip())
    assert PROMPT not in json.dumps(details)


# ---------------------------------------------------------------------------
# B — the confidence is the contract's string in the stored row
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_match_confidence_is_stored_as_the_required_string(
    custom_stack, user, db
) -> None:
    stack = custom_stack(_StubLlm())
    name = f"Blocked drain complaint {uuid4().hex[:8]}"
    created = await stack.template_service.create(name, _review_steps(), user)
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    stack.llm.chosen = template["templateId"]
    run_id = str(uuid4())

    result = await start_request(
        templates=stack.template_service,
        instances=stack.instance_service,
        message=_message(name),
        user=user,
        execution_id=run_id,
    )
    assert result["status"] == "STARTED"

    (row,) = await _fetch(
        db,
        "SELECT details, jsonb_typeof(details->'confidence') AS kind "
        "FROM audit_events WHERE execution_id = %s AND action = %s",
        (run_id, A.AI_TEMPLATE_SELECTED.value),
    )
    assert row["kind"] == "string"
    assert 0.0 <= float(row["details"]["confidence"]) <= 1.0
    REQUIRED_DETAILS[A.AI_TEMPLATE_SELECTED].model_validate(row["details"])


# ---------------------------------------------------------------------------
# C — closing an unsupported request, and a failed seal
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_no_match_request_is_closed_unsupported_and_sealed_once(
    db, user
) -> None:
    audit = AuditService(PostgresAuditRepository(db))
    sealer = _CountingSealer(audit)
    run_id = str(uuid4())

    result = await reject_request(
        user=user,
        execution_id=run_id,
        audit=audit,
        sealer=sealer,
        reason_code="no template matched this request",
    )

    assert result == {
        "status": "UNSUPPORTED",
        "executionId": run_id,
        "reason": "NO_TEMPLATE_MATCHED_THIS_REQUEST",
        "sealed": True,
    }
    assert sealer.calls == [run_id]

    rows = await _fetch(
        db,
        "SELECT action, details FROM audit_events WHERE execution_id = %s ORDER BY seq",
        (run_id,),
    )
    assert [row["action"] for row in rows][:2] == [
        A.REQUEST_UNSUPPORTED.value,
        A.EXECUTION_CLOSED.value,
    ]
    # The seal is logged after the close, so it is never inside its own lineage.
    assert [row["action"] for row in rows][2:] == [A.PROVENANCE_RECORDED.value]
    # Only a machine code, never the operator's text.
    assert rows[0]["details"] == {"reason_code": "NO_TEMPLATE_MATCHED_THIS_REQUEST"}
    assert rows[1]["details"] == {"final_status": "UNSUPPORTED"}
    REQUIRED_DETAILS[A.EXECUTION_CLOSED].model_validate(rows[1]["details"])

    # It never started, so no execution row and no template copy exists.
    assert await _count(
        db, "SELECT count(*) FROM workflow_instances WHERE instance_id = %s", (UUID(run_id),)
    ) == 0
    assert await _count(
        db,
        "SELECT count(*) FROM audit_events WHERE execution_id = %s "
        "AND action = 'TEMPLATE_INSTANTIATED'",
        (run_id,),
    ) == 0

    # The seal ran, once, and recorded the closed request as unsupported.
    (record,) = await _fetch(
        db,
        "SELECT result, event_ids FROM provenance_records WHERE execution_id = %s",
        (run_id,),
    )
    assert record["result"]["final_status"] == "UNSUPPORTED"
    assert len(record["event_ids"]) == 2

    chain = await verify_chain(PostgresAuditRepository(db), UUID(WS))
    assert chain.is_verified


@pytest.mark.anyio
async def test_a_failed_seal_is_reported_and_keeps_the_decision(db, user) -> None:
    audit = AuditService(PostgresAuditRepository(db))
    sealer = _FailingSealer()
    run_id = str(uuid4())

    result = await reject_request(
        user=user, execution_id=run_id, audit=audit, sealer=sealer
    )

    assert result["status"] == "UNSUPPORTED"
    assert result["sealed"] is False
    assert sealer.calls == 1

    rows = await _fetch(
        db,
        "SELECT action FROM audit_events WHERE execution_id = %s ORDER BY seq",
        (run_id,),
    )
    assert [row["action"] for row in rows] == [
        A.REQUEST_UNSUPPORTED.value,
        A.EXECUTION_CLOSED.value,
    ]
    # Nothing was reopened, rewritten or half-sealed.
    assert await _count(
        db, "SELECT count(*) FROM provenance_records WHERE execution_id = %s", (run_id,)
    ) == 0
    assert (await verify_chain(PostgresAuditRepository(db), UUID(WS))).is_verified


# ---------------------------------------------------------------------------
# D — the four AI events and their persisted fields
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_classification_events_keep_the_ai_contract(
    custom_stack, user, db
) -> None:
    stack = custom_stack(_StubLlm())

    # AI_TEMPLATE_DRAFTED
    draft_run = str(uuid4())
    draft = await custom_stack(_DraftLlm()).template_service.generate(
        PROMPT, user, execution_id=draft_run
    )
    assert draft["template"]["origin"] == "AI_DRAFTED"

    # AI_TEMPLATE_SELECTED
    name = f"Blocked drain complaint {uuid4().hex[:8]}"
    created = await stack.template_service.create(name, _review_steps(), user)
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    stack.llm.chosen = template["templateId"]
    selected_run = str(uuid4())
    started = await start_request(
        templates=stack.template_service,
        instances=stack.instance_service,
        message=_message(name),
        user=user,
        execution_id=selected_run,
    )
    assert started["status"] == "STARTED"

    # AI_TEMPLATE_NO_MATCH
    stack.llm.chosen = None
    miss_run = str(uuid4())
    missed = await start_request(
        templates=stack.template_service,
        instances=stack.instance_service,
        message=_message(NO_MATCH_TEXT),
        user=user,
        execution_id=miss_run,
    )
    assert missed["status"] == "NO_MATCH"

    drafted = (await _ai_rows(db, draft_run))[A.AI_TEMPLATE_DRAFTED.value]
    selected = (await _ai_rows(db, selected_run))[A.AI_TEMPLATE_SELECTED.value]
    no_match = (await _ai_rows(db, miss_run))[A.AI_TEMPLATE_NO_MATCH.value]

    for row in (drafted, selected, no_match):
        _assert_ai_row(row, stack.llm)
        REQUIRED_DETAILS[AuditAction(row["action"])].model_validate(row["details"])

    assert selected["details"]["template_id"] == template["templateId"]
    assert selected["details"]["source_template_hash"] == template["templateHash"]
    assert no_match["details"]["candidates_checked"] >= 0

    # Nothing about the request itself or the chosen template text is stored.
    for row in (drafted, selected, no_match):
        rendered = json.dumps(row["details"])
        for text in (PROMPT, NO_MATCH_TEXT, name):
            assert text not in rendered


@pytest.mark.anyio
async def test_content_generation_is_logged_after_gate1_with_only_hashes(
    custom_stack, user, db
) -> None:
    stack = custom_stack(_StubLlm())
    name = f"Blocked drain case {uuid4().hex[:8]}"
    created = await stack.template_service.create(name, _content_steps(), user)
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    run_id = str(uuid4())

    started = await stack.instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
        instance_id=run_id,
    )
    instance_id = started["instance"]["instanceId"]

    paused = await stack.instance_service.respond(
        instance_id, approved=True, comments="Run it.", user=user
    )
    assert paused["instance"]["status"] == "PAUSED"
    assert paused["pendingApproval"]["step"]["id"] == "gate_2"

    actions = [
        row["action"]
        for row in await _fetch(
            db,
            "SELECT action FROM audit_events WHERE execution_id = %s ORDER BY seq",
            (run_id,),
        )
    ]
    assert actions.count(A.AI_CONTENT_GENERATED.value) == 1
    # The content step only ever runs behind Gate 1's approval.
    assert actions.index(A.GATE1_APPROVED.value) < actions.index(
        A.AI_CONTENT_GENERATED.value
    )
    assert REQUIRED_PRIOR_GATE[A.AI_CONTENT_GENERATED] is A.GATE1_APPROVED

    content = (await _ai_rows(db, run_id))[A.AI_CONTENT_GENERATED.value]
    _assert_ai_row(content, stack.llm)
    details = content["details"]
    assert details["step_id"] == "ai-1"
    assert details["output_hash"] == sha256_hex(AI_TEXT)
    assert details["output_chars"] == len(AI_TEXT)
    assert details["model"] == stack.llm.model_name
    # The generated body never reaches the audit trail.
    assert AI_TEXT not in json.dumps(details)


# ---------------------------------------------------------------------------
# E — one decision per request, and the run points at the template it used
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_one_draft_per_request_and_a_run_links_its_own_template(
    custom_stack, user, db
) -> None:
    draft_stack = custom_stack(_DraftLlm())
    first_run, second_run = str(uuid4()), str(uuid4())

    first = (
        await draft_stack.template_service.generate(PROMPT, user, execution_id=first_run)
    )["template"]
    second = (
        await draft_stack.template_service.generate(PROMPT, user, execution_id=second_run)
    )["template"]

    templates = await _fetch(
        db,
        "SELECT template_id, count(*) OVER (PARTITION BY template_id) AS copies "
        "FROM workflow_templates WHERE template_id IN (%s, %s)",
        (UUID(first["templateId"]), UUID(second["templateId"])),
    )
    assert len(templates) == 2
    assert {row["copies"] for row in templates} == {1}

    drafted = await _fetch(
        db,
        "SELECT execution_id, details->>'template_id' AS template_id "
        "FROM audit_events WHERE action = %s AND execution_id IN (%s, %s)",
        (A.AI_TEMPLATE_DRAFTED.value, first_run, second_run),
    )
    assert sorted(row["execution_id"] for row in drafted) == sorted(
        [first_run, second_run]
    )
    assert {row["template_id"] for row in drafted} == {
        first["templateId"],
        second["templateId"],
    }

    reviews = await _fetch(
        db,
        "SELECT template_id, status FROM template_reviews "
        "WHERE template_id IN (%s, %s)",
        (UUID(first["templateId"]), UUID(second["templateId"])),
    )
    assert len(reviews) == 2
    assert {row["status"] for row in reviews} == {"PENDING"}

    # A matched request starts under its own execution id and keeps its template.
    stack = custom_stack(_StubLlm())
    run_id = str(uuid4())
    name = f"Blocked drain case {uuid4().hex[:8]}"
    created = await stack.template_service.create(name, _review_steps(), user)
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    stack.llm.chosen = template["templateId"]
    started = await start_request(
        templates=stack.template_service,
        instances=stack.instance_service,
        message=_message(name),
        user=user,
        execution_id=run_id,
    )
    instance_id = started["instance"]["instance"]["instanceId"]
    assert instance_id == run_id

    (instance,) = await _fetch(
        db,
        "SELECT template_id, status FROM workflow_instances WHERE instance_id = %s",
        (UUID(instance_id),),
    )
    assert instance["template_id"] == UUID(template["templateId"])
    assert instance["status"] in {"RUNNING", "PAUSED"}

    # An unmatched request leaves no execution row, and its AI event stays linked
    # to the request id it was received under.
    stack.llm.chosen = None
    miss_run = str(uuid4())
    missed = await start_request(
        templates=stack.template_service,
        instances=stack.instance_service,
        message=_message(NO_MATCH_TEXT),
        user=user,
        execution_id=miss_run,
    )
    assert missed["status"] == "NO_MATCH"
    assert await _count(
        db, "SELECT count(*) FROM workflow_instances WHERE instance_id = %s", (UUID(miss_run),)
    ) == 0
    assert set((await _ai_rows(db, miss_run))) == {A.AI_TEMPLATE_NO_MATCH.value}

    # Every AI decision written by these requests belongs to exactly one request.
    orphans = await _count(
        db,
        "SELECT count(*) FROM audit_events WHERE action LIKE 'AI\\_%%' "
        "AND execution_id IS NULL",
    )
    assert orphans == 0


# ---------------------------------------------------------------------------
# F — an AI-started run resolves to its originating request
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_an_ai_started_run_records_its_request_reference_once(
    custom_stack, user, db
) -> None:
    stack = custom_stack(_StubLlm())
    name = f"Blocked drain provenance {uuid4().hex[:8]}"
    created = await stack.template_service.create(name, _review_steps(), user)
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    stack.llm.chosen = template["templateId"]

    run_id = str(uuid4())
    request_ref = sha256_hex(f"telegram-update-{run_id}")
    std_hash = sha256_hex(f"standardized-message-{run_id}")

    started = await start_request(
        templates=stack.template_service,
        instances=stack.instance_service,
        message=_message(name, source=MessageSource.TELEGRAM),
        user=user,
        execution_id=run_id,
        request_ref=request_ref,
        std_message_output_hash=std_hash,
    )
    assert started["status"] == "STARTED"

    (received,) = await _fetch(
        db,
        "SELECT details FROM audit_events WHERE execution_id = %s AND action = %s",
        (run_id, A.JOB_RECEIVED.value),
    )
    assert received["details"]["channel"] == "TELEGRAM"
    assert received["details"]["request_ref"] == request_ref
    assert received["details"]["std_message_output_hash"] == std_hash

    # A retried start is a clean conflict on the run's own id (P3.2 F5) and
    # must not add a second run-level JOB_RECEIVED (the copy is written in the
    # rolled-back transaction).
    with pytest.raises(WorkflowError) as refused:
        await start_request(
            templates=stack.template_service,
            instances=stack.instance_service,
            message=_message(name, source=MessageSource.TELEGRAM),
            user=user,
            execution_id=run_id,
            request_ref=request_ref,
            std_message_output_hash=std_hash,
        )
    assert refused.value.status_code == 409
    assert await _count(
        db,
        "SELECT count(*) FROM audit_events WHERE execution_id = %s AND action = %s",
        (run_id, A.JOB_RECEIVED.value),
    ) == 1

    await stack.instance_service.cancel(run_id, user)
    audit = AuditService(PostgresAuditRepository(db))
    record = await audit.repository.get_provenance(UUID(WS), run_id)
    assert record is not None
    assert record.objective.source.value == "TELEGRAM"
    assert record.objective.request_ref == request_ref
    assert record.objective.std_message_output_hash == std_hash


# ---------------------------------------------------------------------------
# G — a format conflict records no selection and can be closed
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_format_conflict_has_no_selection_event_and_can_be_closed(
    custom_stack, user, db, fresh_candidates, audit_actions
) -> None:
    stack = custom_stack(_StubLlm())
    name = f"Format conflict case {uuid4().hex[:8]}"
    created = await stack.template_service.create(name, _document_steps("DOCX"), user)
    template = await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )
    stack.llm.chosen = template["templateId"]
    run_id = str(uuid4())
    audit = AuditService(PostgresAuditRepository(db))
    await audit.log_event(
        workspace_id=WS,
        actor="u-ingress",
        role="OPERATOR",
        action=A.JOB_RECEIVED.value,
        target=f"execution:{run_id}",
        source="WEB_FORM",
        outcome="SUCCESS",
        details={},
        execution_id=run_id,
    )

    result = await start_request(
        templates=stack.template_service,
        instances=stack.instance_service,
        message=_message(
            "Generate a PDF report containing a title and summary."
        ),
        user=user,
        execution_id=run_id,
    )

    assert result["status"] == "UNSUPPORTED"
    assert result["reason"] == "DOCUMENT_FORMAT_CONFLICT"
    assert result["error"]["code"] == "DOCUMENT_FORMAT_CONFLICT"
    assert await audit_actions(run_id) == [A.JOB_RECEIVED.value]
    assert await _count(
        db,
        "SELECT count(*) FROM audit_events WHERE execution_id = %s AND action = %s",
        (run_id, A.AI_TEMPLATE_SELECTED.value),
    ) == 0

    rejected = await reject_request(
        user=user,
        execution_id=run_id,
        audit=audit,
        sealer=audit,
        reason_code="DOCUMENT_FORMAT_CONFLICT",
        ledger=audit.repository,
        db=db,
    )

    assert rejected["status"] == "UNSUPPORTED"
    assert rejected["sealed"] is True
    assert await audit_actions(run_id) == [
        A.JOB_RECEIVED.value,
        A.REQUEST_UNSUPPORTED.value,
        A.EXECUTION_CLOSED.value,
        A.PROVENANCE_RECORDED.value,
    ]
    assert await _count(
        db, "SELECT count(*) FROM workflow_instances WHERE instance_id = %s", (UUID(run_id),)
    ) == 0
    (record,) = await _fetch(
        db,
        "SELECT result FROM provenance_records WHERE execution_id = %s",
        (run_id,),
    )
    assert record["result"]["final_status"] == "UNSUPPORTED"
    assert (await verify_chain(PostgresAuditRepository(db), UUID(WS))).is_verified
