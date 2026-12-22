"""Priority 4 — execution history and audit integration.

Real PostgreSQL, real checkpointer and the real `AuditService` over the real
`PostgresAuditRepository`; only Ollama is a stub. The tests read the history
(`workflow_instances` + `step_runs`) and the audit trail (`audit_events`) back
from the database, so a claimed outcome and a recorded outcome have to agree.

Covered:

* a delivered run's history (template, version, statuses, steps) survives a
  restart (4A),
* a failed and a cancelled run are history as such, never success (4A),
* the exact AI audit contracts: AI_TEMPLATE_SELECTED, AI_TEMPLATE_NO_MATCH,
  AI_TEMPLATE_DRAFTED, AI_CONTENT_GENERATED (4B/4C),
* a failed audit write rolls the gate claim back and the retry logs once (4D),
* one request is traceable from its draft to its simulated delivery and its
  history agrees with its audit trail (4E).
"""

from __future__ import annotations

import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from psycopg.rows import dict_row

from src.ai_intent.request_flow import start_request
from src.audit.catalogue import AuditAction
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
HASH = re.compile(r"^[a-f0-9]{64}$")
DECIMAL = re.compile(r"^\d+(\.\d+)?$")
TARGET = re.compile(r"^[a-z_]+:[A-Za-z0-9_/:.\-]+$")
STUB_TEXT = "stub text"
# The draft names its destination: Phase 5 refuses a recipient the request
# never states, so the request itself carries the address here.
DRAFT_PROMPT = (
    "Design a workflow for a blocked drain report and email the report to "
    "a@example.com"
)
REQUEST_BODY = "A blocked drain outside the house floods the whole road"


class _TraceLlm:
    """Answers matching, drafting and content generation from one prompt."""

    model_name = "trace-model"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def generate_json(self, prompt: str, **kwargs):
        self.prompts.append(prompt)
        if "Allowed node types" in prompt:
            return {
                "name": "Drain flooding case",
                "steps": [
                    {"id": "notice-1", "name": "Notify the case", "type": "logic_condition", "config": {"expression": "subject != ''"}},
                    {
                        "id": "ai-1",
                        "name": "Summarise",
                        "type": "llm_agent",
                        "config": {"instruction": "Summarise the case."},
                    },
                    {
                        "id": "doc-1",
                        "name": "Write the report",
                        "type": "document",
                        "config": {"title": "Drain report", "templateFormat": "HTML"},
                    },
                    {
                        "id": "send-1",
                        "name": "Send",
                        "type": "gmail",
                        "config": {"emailRecipient": "a@example.com"},
                    },
                ],
            }
        if "Pick the one template" in prompt:
            return {"templateId": None, "confidence": 0.1, "intentLabel": "drain report"}
        return {"intentLabel": "drain report", "confidence": 0.5}

    async def generate_text(self, prompt: str, **kwargs) -> str:
        return STUB_TEXT

    async def health(self) -> dict:
        return {"reachable": True, "models": [self.model_name]}


class _ChooseLlm:
    """Names one existing template, like the model's own choice."""

    model_name = "choose-model"

    def __init__(self) -> None:
        self.chosen: str | None = None

    async def generate_json(self, *args, **kwargs):
        return {"templateId": self.chosen, "confidence": 0.92}

    async def generate_text(self, *args, **kwargs) -> str:
        return STUB_TEXT

    async def health(self) -> dict:
        return {"reachable": True, "models": [self.model_name]}


def _message(body: str = REQUEST_BODY) -> StandardMessage:
    return StandardMessage(
        workspace_id=WS,
        source=MessageSource.WEB_FORM,
        source_message_id=str(uuid4()),
        sender=Sender(
            id="resident@example.com",
            verified=True,
            verification_method=VerificationMethod.JWT,
        ),
        received_at=datetime.now(timezone.utc),
        subject=None,
        body_text=body,
        raw_hash="a" * 64,
    )


async def _rows(db, sql: str, params=()) -> list[dict]:
    async with db.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return await cur.fetchall()


async def _history(db, instance_id: str) -> dict:
    instance = (
        await _rows(
            db,
            "SELECT template_id, template_name, template_version, status, "
            "       current_step, cursor_index, final_status, failure_code, closed_at "
            "  FROM workflow_instances WHERE instance_id = %s",
            (instance_id,),
        )
    )[0]
    runs = await _rows(
        db,
        "SELECT step_id, status, started_at, finished_at FROM step_runs "
        " WHERE instance_id = %s ORDER BY started_at, run_id",
        (instance_id,),
    )
    return {"instance": instance, "runs": {run["step_id"]: run for run in runs}}


async def _audit_rows(db, execution_id: str) -> list[dict]:
    return await _rows(
        db,
        "SELECT seq, execution_id, action, actor_id, actor_role, source, "
        "       target_type, target_id, outcome, details "
        "  FROM audit_events WHERE execution_id = %s ORDER BY seq",
        (execution_id,),
    )


async def _approved(stack, user, name: str, steps: list[WorkflowStep]) -> dict:
    created = await stack.template_service.create(name, steps, user)
    return await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )


def _steps(document_format: str = "HTML") -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify the case", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="ai-1",
            name="Summarise",
            type="llm_agent",
            config={"instruction": "Summarise the case."},
        ),
        WorkflowStep(
            id="doc-1",
            name="Write the letter",
            type="document",
            config={"title": "Decision letter", "templateFormat": document_format},
        ),
        WorkflowStep(
            id="send-1",
            name="Send",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


# ---------------------------------------------------------------------------
# 4A — execution history
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_delivered_run_keeps_its_history_and_survives_a_restart(
    stack, restart_stack, user, approved_template, db
) -> None:
    started = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    await stack.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )
    await stack.instance_service.respond(
        instance_id, approved=True, comments="Send it.", user=user
    )

    history = await _history(db, instance_id)
    instance = history["instance"]
    assert str(instance["template_id"]) == approved_template["templateId"]
    assert instance["template_name"] == approved_template["name"]
    assert instance["template_version"] == approved_template["version"] == 1
    assert instance["status"] == "COMPLETED"
    assert instance["final_status"] == "DELIVERED"
    assert instance["current_step"] is None
    assert instance["failure_code"] is None
    assert instance["closed_at"] is not None
    assert instance["cursor_index"] == len(approved_template["steps"])

    runs = history["runs"]
    assert set(runs) == {"gate_1", "notice-1", "ai-1", "gate_2", "send-1"}
    assert runs["gate_1"]["status"] == "APPROVED"
    assert runs["gate_2"]["status"] == "APPROVED"
    for step_id in ("notice-1", "ai-1", "send-1"):
        assert runs[step_id]["status"] == "COMPLETED"
    for run in runs.values():
        assert run["started_at"] is not None and run["finished_at"] is not None

    async with restart_stack() as restarted:
        after_restart = await restarted.instance_service.detail(instance_id)
    assert restarted.llm.calls == 0

    assert after_restart["instance"]["status"] == "COMPLETED"
    assert after_restart["instance"]["finalStatus"] == "DELIVERED"
    assert after_restart["instance"]["templateVersion"] == 1
    assert after_restart["pendingApproval"] is None
    assert {run["stepId"] for run in after_restart["stepRuns"]} == set(runs)

    rows = await _audit_rows(db, instance_id)
    closed = next(row for row in rows if row["action"] == A.EXECUTION_CLOSED.value)
    assert closed["details"]["final_status"] == after_restart["instance"]["finalStatus"]
    assert [row["action"] for row in rows].count(A.JOB_DELIVERED.value) == 1


@pytest.mark.anyio
async def test_a_failed_run_is_history_as_failed_and_never_as_success(
    stack, restart_stack, user, db
) -> None:
    template = await _approved(stack, user, "Failed history case", _steps("TXT"))
    started = await stack.instance_service.start(
        template_id=template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    detail = await stack.instance_service.respond(
        instance_id, approved=True, comments="Run it.", user=user
    )
    assert detail["instance"]["status"] == "FAILED"

    history = await _history(db, instance_id)
    instance = history["instance"]
    assert instance["status"] == "FAILED"
    assert instance["final_status"] == "FAILED"
    assert instance["failure_code"] == "UNSUPPORTED_DOCUMENT_FORMAT"
    assert instance["current_step"] is None
    assert instance["closed_at"] is not None
    assert history["runs"]["doc-1"]["status"] == "FAILED"
    assert history["runs"]["doc-1"]["finished_at"] is not None
    assert "send-1" not in history["runs"]

    async with restart_stack() as restarted:
        after_restart = await restarted.instance_service.detail(instance_id)
        with pytest.raises(WorkflowError) as refused:
            await restarted.instance_service.respond(
                instance_id, approved=True, comments=None, user=user
            )
    assert refused.value.status_code == 409
    assert after_restart["instance"]["status"] == "FAILED"
    assert after_restart["instance"]["finalStatus"] == "FAILED"

    actions = [row["action"] for row in await _audit_rows(db, instance_id)]
    assert actions.count(A.EXECUTION_FAILED.value) == 1
    assert actions.count(A.EXECUTION_CLOSED.value) == 1
    assert A.JOB_DELIVERED.value not in actions


@pytest.mark.anyio
async def test_a_cancelled_run_is_history_as_cancelled_and_never_as_success(
    stack, restart_stack, user, approved_template, db
) -> None:
    started = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    await stack.instance_service.respond(
        instance_id, approved=True, comments=None, user=user
    )
    cancelled = await stack.instance_service.cancel(instance_id, user)
    assert cancelled["instance"]["status"] == "CANCELLED"

    history = await _history(db, instance_id)
    instance = history["instance"]
    assert instance["status"] == "CANCELLED"
    assert instance["final_status"] == "CANCELLED"
    assert instance["current_step"] is None
    assert instance["closed_at"] is not None
    # The steps that ran before Gate 2 are kept; Gate 2 never decided.
    assert set(history["runs"]) == {"gate_1", "notice-1", "ai-1"}
    assert history["runs"]["gate_1"]["status"] == "APPROVED"

    async with restart_stack() as restarted:
        after_restart = await restarted.instance_service.detail(instance_id)
    assert after_restart["instance"]["status"] == "CANCELLED"
    assert after_restart["instance"]["finalStatus"] == "CANCELLED"

    rows = await _audit_rows(db, instance_id)
    actions = [row["action"] for row in rows]
    assert actions.count(A.EXECUTION_CANCELLED.value) == 1
    assert actions.count(A.EXECUTION_CLOSED.value) == 1
    assert A.JOB_DELIVERED.value not in actions
    closed = next(row for row in rows if row["action"] == A.EXECUTION_CLOSED.value)
    assert closed["details"]["final_status"] == "CANCELLED"


@pytest.mark.anyio
async def test_the_history_records_the_template_version_that_executed(
    stack, user, approver, db
) -> None:
    v1 = await _approved(stack, user, "Versioned history case", _steps())
    # P3.1 F2: a new version waits for review; a person makes it the approved one.
    v2 = await stack.template_service.create_version(v1["templateId"], approver)
    v2 = await stack.template_service.approve(v2["templateId"], approver, "Version two.")

    started = await stack.instance_service.start(
        template_id=v2["templateId"], case_input={"complainant": "A"}, user=user
    )
    instance_id = started["instance"]["instanceId"]

    history = await _history(db, instance_id)
    assert history["instance"]["template_version"] == 2
    assert str(history["instance"]["template_id"]) == v2["templateId"]
    assert history["instance"]["template_name"] == "Versioned history case"

    rows = await _audit_rows(db, instance_id)
    instantiated = next(
        row for row in rows if row["action"] == A.TEMPLATE_INSTANTIATED.value
    )
    assert instantiated["details"]["template_version"] == 2
    assert instantiated["details"]["template_id"] == v2["templateId"]
    # History and audit name the same template version.
    assert instantiated["details"]["template_version"] == history["instance"][
        "template_version"
    ]


# ---------------------------------------------------------------------------
# 4B/4C — audit event contracts
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_ai_template_selection_uses_the_exact_contract(
    custom_stack, user, db, fresh_candidates
) -> None:
    stack = custom_stack(_ChooseLlm())
    # The name shares words with REQUEST_BODY so the model choice is grounded
    # (P3.2 F7); this test is about the audit contract, not the matcher score.
    template = await _approved(stack, user, "Blocked drain contract case", _steps())
    stack.llm.chosen = template["templateId"]

    message = _message()
    run_id = str(uuid4())
    result = await start_request(
        templates=stack.template_service,
        instances=stack.instance_service,
        message=message,
        user=user,
        execution_id=run_id,
    )
    assert result["status"] == "STARTED"

    rows = await _audit_rows(db, run_id)
    selected = next(row for row in rows if row["action"] == A.AI_TEMPLATE_SELECTED.value)
    details = selected["details"]

    assert set(details) == {
        "template_id",
        "template_version",
        "source_template_hash",
        "confidence",
    }
    assert details["template_id"] == template["templateId"]
    assert isinstance(details["template_version"], int)
    assert details["template_version"] == 1
    assert HASH.fullmatch(details["source_template_hash"])
    assert isinstance(details["confidence"], str)
    assert DECIMAL.fullmatch(details["confidence"])
    # The reported score is evidence-based, not the model's own 0.92 estimate.
    assert details["confidence"] != "0.92"

    assert selected["actor_id"] == "choose-model"
    assert selected["actor_role"] == "AI"
    assert selected["source"] == "SYSTEM"
    assert selected["target_type"] == "template"
    assert selected["target_id"] == template["templateId"]
    assert selected["execution_id"] == run_id
    # The request itself never reaches the audit trail.
    rendered = json.dumps(details)
    assert message.body_text not in rendered
    assert "resident@example.com" not in rendered


@pytest.mark.anyio
async def test_a_request_is_traceable_from_its_draft_to_its_simulated_delivery(
    custom_stack, user, db, fresh_candidates
) -> None:
    stack = custom_stack(_TraceLlm())
    # One unrelated active template keeps the matcher on its model path with a
    # NO_CONFIDENT_MATCH decision, instead of earlier test files' leftovers.
    await _approved(
        stack,
        user,
        "Unrelated holiday booking case",
        [
            WorkflowStep(
                id="notice-1",
                name="Notify the holiday desk",
                type="notification",
                config={},
            )
        ],
    )
    message = _message()
    run_id = str(uuid4())
    path: Path | None = None
    try:
        first = await start_request(
            templates=stack.template_service,
            instances=stack.instance_service,
            message=message,
            user=user,
            execution_id=run_id,
        )
        assert first["status"] == "NO_MATCH"

        drafted = await stack.template_service.generate(
            DRAFT_PROMPT, user, execution_id=run_id
        )
        template_id = drafted["template"]["templateId"]

        second = await start_request(
            templates=stack.template_service,
            instances=stack.instance_service,
            message=message,
            user=user,
            execution_id=run_id,
            draft_template_id=template_id,
        )
        assert second["status"] == "STARTED"
        assert second["runOnce"] is True
        instance_id = second["instance"]["instance"]["instanceId"]
        assert instance_id == run_id

        paused = await stack.instance_service.respond(
            instance_id, approved=True, comments="Run it.", user=user
        )
        assert paused["pendingApproval"]["step"]["id"] == "gate_2"
        run = next(item for item in paused["stepRuns"] if item["stepId"] == "doc-1")
        path = Path(run["result"]["file"])

        delivered = await stack.instance_service.respond(
            instance_id, approved=True, comments="Send it.", user=user
        )
        assert delivered["instance"]["finalStatus"] == "DELIVERED"

        rows = await _audit_rows(db, run_id)
        assert [row["action"] for row in rows] == [
            A.AI_TEMPLATE_NO_MATCH.value,
            A.TEMPLATE_REQUESTED.value,
            A.TEMPLATE_CREATED.value,
            A.AI_TEMPLATE_DRAFTED.value,
            A.AI_TEMPLATE_NO_MATCH.value,
            A.TEMPLATE_INSTANTIATED.value,
            A.GATE1_SUBMITTED.value,
            A.GATE1_APPROVED.value,
            A.EXECUTION_STARTED.value,
            A.AI_CONTENT_GENERATED.value,
            A.AI_CONTENT_GENERATED.value,
            A.DOCUMENT_GENERATED.value,
            A.GATE2_APPROVED.value,
            A.JOB_DELIVERED.value,
            A.EXECUTION_CLOSED.value,
            A.PROVENANCE_RECORDED.value,
        ]
        assert all(row["execution_id"] == run_id for row in rows)

        by_action: dict[str, list[dict]] = {}
        for row in rows:
            by_action.setdefault(row["action"], []).append(row)

        # AI_TEMPLATE_NO_MATCH: counts and a machine reason code.
        no_match = by_action[A.AI_TEMPLATE_NO_MATCH.value][0]
        assert {"candidates_checked", "reason_code"} <= set(no_match["details"])
        assert isinstance(no_match["details"]["candidates_checked"], int)
        assert isinstance(no_match["details"]["reason_code"], str)
        assert no_match["details"]["reason_code"] == "NO_CONFIDENT_MATCH"
        assert no_match["actor_role"] == "AI"
        assert no_match["source"] == "SYSTEM"
        assert no_match["actor_id"] == "trace-model"

        # AI_TEMPLATE_DRAFTED: the template, its hash and the prompt's hash,
        # never the prompt.
        ai_drafted = by_action[A.AI_TEMPLATE_DRAFTED.value][0]
        assert set(ai_drafted["details"]) == {
            "template_id",
            "template_version",
            "template_hash",
            "prompt_hash",
        }
        assert ai_drafted["details"]["template_id"] == template_id
        assert isinstance(ai_drafted["details"]["template_version"], int)
        assert HASH.fullmatch(ai_drafted["details"]["template_hash"])
        assert ai_drafted["details"]["prompt_hash"] == sha256_hex(DRAFT_PROMPT.strip())
        assert ai_drafted["actor_id"] == "trace-model"
        assert ai_drafted["actor_role"] == "AI"
        assert ai_drafted["source"] == "SYSTEM"
        assert ai_drafted["target_type"] == "template"
        assert ai_drafted["target_id"] == template_id

        # AI_CONTENT_GENERATED: only the hash and length of the output.
        content = by_action[A.AI_CONTENT_GENERATED.value]
        assert {row["details"]["step_id"] for row in content} == {"ai-1", "doc-1"}
        for row in content:
            assert set(row["details"]) == {
                "step_id",
                "output_hash",
                "output_chars",
                "model",
            }
            assert row["details"]["output_hash"] == sha256_hex(STUB_TEXT)
            assert row["details"]["output_chars"] == len(STUB_TEXT)
            assert row["actor_id"] == "trace-model"
            assert row["actor_role"] == "AI"
            assert row["source"] == "SYSTEM"

        # Every event carries a well-formed `<type>:<id>` target and an actor.
        # PROVENANCE_RECORDED is written by Audit itself as SYSTEM; every other
        # event is the workflow's: the AI ones as AI, the rest as the operator.
        ai_actions = {A.AI_TEMPLATE_NO_MATCH.value, A.AI_TEMPLATE_DRAFTED.value,
                      A.AI_CONTENT_GENERATED.value}
        for row in rows:
            assert TARGET.fullmatch(f"{row['target_type']}:{row['target_id']}")
            assert row["actor_id"]
            if row["action"] == A.PROVENANCE_RECORDED.value:
                assert row["actor_role"] == "SYSTEM"
            elif row["action"] in ai_actions:
                assert row["actor_role"] == "AI"
            else:
                assert row["actor_role"] == "OPERATOR"
                assert row["actor_id"] == user.user_id

        # No raw prompt, request text, content, address or comment text.
        rendered = json.dumps([row["details"] for row in rows], sort_keys=True)
        for secret in (
            REQUEST_BODY,
            DRAFT_PROMPT,
            STUB_TEXT,
            "resident@example.com",
            "a@example.com",
            "Send it.",
        ):
            assert secret not in rendered

        # The audit trail and the execution history agree on the outcome.
        history = await _history(db, instance_id)
        closed = by_action[A.EXECUTION_CLOSED.value][0]
        assert closed["details"]["final_status"] == "DELIVERED"
        assert history["instance"]["final_status"] == "DELIVERED"
        assert history["instance"]["status"] == "COMPLETED"
        assert history["runs"]["doc-1"]["status"] == "COMPLETED"

        # Delivery is recorded as simulated, never as a real send.
        delivered_row = by_action[A.JOB_DELIVERED.value][0]
        details = delivered_row["details"]
        assert details["channel"] == "GMAIL"
        assert details["delivered"] is False
        assert details["mode"] == "simulated"
        # develop records the delivery plan (mode, attachment count, hashes),
        # still without the address or the attachment itself.
        assert details["destination_mode"] in {"MANUAL", "AI"}
        assert isinstance(details["attachment_count"], int)
        assert len(details["attachment_ids"]) == details["attachment_count"]
        for attachment_id in details["attachment_ids"]:
            assert HASH.fullmatch(attachment_id)
        for key in ("identifier_hash", "recipient_hash"):
            assert HASH.fullmatch(details[key])

        # The provenance record covers every event of the request, once.
        provenance = by_action[A.PROVENANCE_RECORDED.value][0]
        assert provenance["details"]["event_count"] == len(rows) - 1
        assert HASH.fullmatch(provenance["details"]["lineage_hash"])
        assert HASH.fullmatch(provenance["details"]["record_hash"])
    finally:
        if path is not None and path.is_file():
            path.unlink()
        html_dir = get_workflow_settings().documents_root / "html"
        if html_dir.is_dir() and not any(html_dir.iterdir()):
            shutil.rmtree(html_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 4D — audit failure and consistency
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_failed_audit_append_rolls_the_gate_claim_back(
    stack, user, approved_template, db, audit_actions, monkeypatch
) -> None:
    started = await stack.instance_service.start(
        template_id=approved_template["templateId"],
        case_input={"complainant": "A"},
        user=user,
    )
    instance_id = started["instance"]["instanceId"]
    repository = stack.instance_service._audit._repository
    original = repository.append

    async def refuse(*args, **kwargs):
        raise RuntimeError("audit storage is unavailable")

    monkeypatch.setattr(repository, "append", refuse)
    with pytest.raises(RuntimeError):
        await stack.instance_service.respond(
            instance_id, approved=True, comments="Go.", user=user
        )
    monkeypatch.setattr(repository, "append", original)

    # Nothing was claimed and no step moved: the gate is still waiting, and the
    # audit trail has no decision and no start.
    detail = await stack.instance_service.detail(instance_id)
    assert detail["instance"]["status"] == "PAUSED"
    assert detail["pendingApproval"]["step"]["id"] == "gate_1"
    assert detail["stepRuns"] == []
    assert stack.llm.calls == 0
    actions = await audit_actions(instance_id)
    assert A.GATE1_APPROVED.value not in actions
    assert A.EXECUTION_STARTED.value not in actions

    # Retrying after the audit store recovers logs the decision exactly once.
    retried = await stack.instance_service.respond(
        instance_id, approved=True, comments="Go.", user=user
    )
    assert retried["pendingApproval"]["step"]["id"] == "gate_2"
    actions = await audit_actions(instance_id)
    assert actions.count(A.GATE1_APPROVED.value) == 1
    assert actions.count(A.EXECUTION_STARTED.value) == 1
    assert actions.count(A.GATE1_SUBMITTED.value) == 1
