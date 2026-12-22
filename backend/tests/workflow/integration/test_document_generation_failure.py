"""Priority 1 follow-up — a ``document`` step whose generation actually fails.

Two real failure modes of ``src/workflow/documents.py``:

* a template format the builders do not support is refused before any builder
  runs, and
* the builder itself raising is reported as ``DOCUMENT_GENERATION_FAILED``.

Both must fail the run, must never reach the delivery step, and must never
leave a downloadable document behind.
"""

from __future__ import annotations

import pytest

from src.audit.catalogue import AuditAction
from src.workflow.errors import WorkflowError
from src.workflow.schemas import WorkflowStep

pytestmark = pytest.mark.integration

A = AuditAction


async def _approved(stack, user, steps, name: str):
    created = await stack.template_service.create(name, steps, user)
    return await stack.template_service.approve(
        created["templateId"], user, "Approved for the test."
    )


def _document_steps(template_format: str) -> list[WorkflowStep]:
    return [
        WorkflowStep(id="notice-1", name="Notify", type="logic_condition", config={"expression": "subject != ''"}),
        WorkflowStep(
            id="doc-1",
            name="Write the report",
            type="document",
            config={"templateFormat": template_format, "title": "Case report"},
        ),
        WorkflowStep(
            id="send-1",
            name="Send",
            type="gmail",
            config={"emailRecipient": "a@example.com"},
        ),
    ]


@pytest.mark.anyio
async def test_an_unsupported_format_fails_the_run_and_delivers_nothing(
    stack, user, audit_actions
) -> None:
    template = await _approved(stack, user, _document_steps("TXT"), "Bad format case")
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
    assert detail["instance"]["finalStatus"] == "FAILED"
    assert detail["instance"]["failureCode"] == "UNSUPPORTED_DOCUMENT_FORMAT"

    runs = {run["stepId"]: run for run in detail["stepRuns"]}
    assert runs["notice-1"]["status"] == "COMPLETED"
    assert runs["doc-1"]["status"] == "FAILED"
    assert runs["doc-1"]["result"]["reason"] == "UNSUPPORTED_DOCUMENT_FORMAT"
    # The failure stops the run before the terminal connector.
    assert "send-1" not in runs

    # There is no file to download, so the document route refuses too.
    with pytest.raises(WorkflowError):
        await stack.instance_service.document(instance_id, "doc-1")

    actions = await audit_actions(instance_id)
    assert actions.count(A.EXECUTION_FAILED.value) == 1
    assert actions.count(A.EXECUTION_CLOSED.value) == 1
    assert A.DOCUMENT_GENERATED.value not in actions
    assert A.JOB_DELIVERED.value not in actions
    # The body was drafted by the AI, then discarded because no file could be
    # written; a failed step is not audited as AI content (see the report).
    assert stack.llm.calls == 1
    assert A.AI_CONTENT_GENERATED.value not in actions


@pytest.mark.anyio
async def test_a_builder_crash_is_recorded_as_a_document_generation_failure(
    stack, user, audit_actions, monkeypatch
) -> None:
    from src.workflow import documents

    def boom(*args, **kwargs):
        raise RuntimeError("the document builder ran out of memory")

    # Force the real builder boundary to fail; the error handling is the code
    # under test, not a stand-in for it.
    monkeypatch.setattr(documents, "_build", boom)

    template = await _approved(stack, user, _document_steps("PDF"), "Builder crash case")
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
    assert detail["instance"]["finalStatus"] == "FAILED"
    assert detail["instance"]["failureCode"] == "DOCUMENT_GENERATION_FAILED"

    runs = {run["stepId"]: run for run in detail["stepRuns"]}
    assert runs["doc-1"]["status"] == "FAILED"
    assert runs["doc-1"]["result"]["reason"] == "DOCUMENT_GENERATION_FAILED"
    assert "send-1" not in runs

    with pytest.raises(WorkflowError):
        await stack.instance_service.document(instance_id, "doc-1")

    actions = await audit_actions(instance_id)
    assert actions.count(A.EXECUTION_FAILED.value) == 1
    assert actions.count(A.EXECUTION_CLOSED.value) == 1
    assert A.DOCUMENT_GENERATED.value not in actions
    assert A.JOB_DELIVERED.value not in actions
