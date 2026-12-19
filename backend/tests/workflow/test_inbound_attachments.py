"""Focused tests for staged inbound Gmail/Telegram attachments.

Ingress stages raw bytes under opaque ids and never reads document content.
The Workflow intake step reads the staged bytes with the shared reader only
after Gate 1, then discards the staged file.
"""

from __future__ import annotations

import os
import time

import pytest
from langgraph.checkpoint.memory import MemorySaver

from src.ingress.attachments import RawAttachment, stage_attachments
from src.workflow import inbound_attachments as staging
from src.workflow.document_engine import DocumentError
from src.workflow.engine import WorkflowEngine


@pytest.fixture
def staging_root(tmp_path, monkeypatch):
    root = tmp_path / "inbound_attachments"
    root.mkdir()
    monkeypatch.setattr(staging, "inbound_root", lambda: root)
    return root


class _StubLlm:
    model_name = "stub-model"

    async def generate_text(self, *args, **kwargs):
        return "stub text"

    async def generate_json(self, *args, **kwargs):
        return {}

    async def health(self):
        return {"reachable": True, "models": ["stub-model"]}


def _state(instance_id: str, refs: list[dict], *, with_intake: bool = True) -> dict:
    steps = [{"id": "review-1", "name": "Review", "type": "review", "description": "", "config": {}}]
    if with_intake:
        steps.insert(
            0,
            {
                "id": "intake-1",
                "name": "Read attachment",
                "type": "intake",
                "description": "",
                "config": {},
            },
        )
    return {
        "instanceId": instance_id,
        "operatorId": "op-1",
        "templateName": "Inbound attachment test",
        "input": {"body_text": "See attached."},
        "steps": steps,
        "cursor": 0,
        "outcome": "RUNNING",
        "finalStatus": None,
        "failureCode": None,
        "events": [],
        "inboundAttachments": refs,
    }


def test_stage_round_trip_uses_opaque_id_and_cleans_up(staging_root):
    refs = stage_attachments(
        [RawAttachment(file_name="letter.txt", mime_type="text/plain", data=b"Paip bocor.")]
    )

    assert len(refs) == 1
    ref = refs[0]
    assert set(ref) == {"stagingId", "fileName", "mimeType", "bytes", "fileHash"}
    assert staging_root.joinpath(ref["stagingId"]).read_bytes() == b"Paip bocor."
    assert staging.load_staged_attachment(ref) == b"Paip bocor."

    staging.discard_staged_attachments(refs)
    assert list(staging_root.iterdir()) == []


def test_stage_refuses_invalid_ids_tampering_bounds_and_extra_files(staging_root, monkeypatch):
    with pytest.raises(staging.StagedAttachmentError) as traversal:
        staging.load_staged_attachment({"stagingId": "../secret", "fileHash": "x"})
    assert traversal.value.code == "ATTACHMENT_UNAVAILABLE"

    ref = stage_attachments(
        [RawAttachment(file_name="letter.txt", mime_type="text/plain", data=b"original")]
    )[0]
    staging_root.joinpath(ref["stagingId"]).write_bytes(b"tampered")
    with pytest.raises(staging.StagedAttachmentError) as integrity:
        staging.load_staged_attachment(ref)
    assert integrity.value.code == "ATTACHMENT_INTEGRITY_FAILED"
    staging.discard_staged_attachments([ref])

    monkeypatch.setattr(staging, "MAX_INBOUND_ATTACHMENT_BYTES", 4)
    bounded = stage_attachments(
        [
            RawAttachment(file_name="big.txt", mime_type="text/plain", data=b"12345"),
            RawAttachment(file_name="empty.txt", mime_type="text/plain", data=b""),
        ]
    )
    assert [item["errorCode"] for item in bounded] == ["FILE_TOO_LARGE", "EMPTY_FILE"]
    assert list(staging_root.iterdir()) == []

    monkeypatch.setattr(staging, "MAX_INBOUND_ATTACHMENT_BYTES", 100)
    monkeypatch.setattr(staging, "MAX_INBOUND_ATTACHMENTS", 2)
    many = stage_attachments(
        [
            RawAttachment(file_name=f"{index}.txt", mime_type="text/plain", data=b"ok")
            for index in range(3)
        ]
    )
    assert len(many) == 3
    assert many[-1]["errorCode"] == "TOO_MANY_ATTACHMENTS"
    assert len(list(staging_root.iterdir())) == 2
    staging.discard_staged_attachments(many)


def test_prune_removes_only_staged_files_older_than_the_ttl(staging_root):
    refs = stage_attachments(
        [
            RawAttachment(file_name="old.txt", mime_type="text/plain", data=b"old"),
            RawAttachment(file_name="new.txt", mime_type="text/plain", data=b"new"),
        ]
    )
    old_path = staging_root / refs[0]["stagingId"]
    old_time = time.time() - 120
    os.utime(old_path, (old_time, old_time))

    removed = staging.prune_staged_attachments(max_age_seconds=60)

    assert removed == 1
    assert not old_path.exists()
    assert (staging_root / refs[1]["stagingId"]).exists()
    staging.discard_staged_attachments(refs)


@pytest.mark.anyio
async def test_engine_reads_staged_file_only_after_gate1_then_discards_it(
    staging_root, monkeypatch
):
    ref = stage_attachments(
        [RawAttachment(file_name="letter.txt", mime_type="text/plain", data=b"Paip bocor.")]
    )[0]
    staged_path = staging_root / ref["stagingId"]
    calls = []
    from src.ai_intent import file_reader

    real_read_upload = file_reader.read_upload

    def spy(**kwargs):
        calls.append(kwargs)
        return real_read_upload(**kwargs)

    monkeypatch.setattr("src.workflow.engine.read_upload", spy)
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)

    started = await engine.start(_state("run-staged-ok", [ref]))
    assert engine.interrupt_of(started)["gate"] == 1
    assert calls == []
    assert staged_path.exists()

    resumed = await engine.resume(
        "run-staged-ok", {"approved": True, "by": "u-1", "comments": None}
    )
    assert engine.interrupt_of(resumed)["gate"] == 2
    assert len(calls) == 1
    assert not staged_path.exists()

    intake = next(event for event in resumed["events"] if event["stepType"] == "intake")
    assert intake["status"] == "COMPLETED"
    assert intake["result"]["source"] == "INBOUND"
    assert "Paip bocor." in intake["result"]["text"]
    assert intake["result"]["fileHashes"] == [ref["fileHash"]]
    assert intake["result"]["attachmentCount"] == 1
    assert "Paip bocor." in resumed["input"]["intake.intake-1"]


@pytest.mark.anyio
async def test_engine_fails_cleanly_when_staged_file_is_missing(staging_root):
    refs = stage_attachments(
        [RawAttachment(file_name="letter.txt", mime_type="text/plain", data=b"gone")]
    )
    staging.discard_staged_attachments(refs)
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)

    await engine.start(_state("run-staged-missing", refs))
    result = await engine.resume(
        "run-staged-missing", {"approved": True, "by": "u-1", "comments": None}
    )

    assert result["finalStatus"] == "FAILED"
    assert result["failureCode"] == "ATTACHMENT_UNAVAILABLE"
    assert result["inboundAttachments"] == []
    failed = next(event for event in result["events"] if event["stepType"] == "intake")
    assert failed["status"] == "FAILED"
    assert failed["result"]["reason"] == "ATTACHMENT_UNAVAILABLE"


@pytest.mark.anyio
async def test_engine_discards_staged_file_when_gate1_is_rejected(staging_root):
    ref = stage_attachments(
        [RawAttachment(file_name="letter.txt", mime_type="text/plain", data=b"reject me")]
    )[0]
    staged_path = staging_root / ref["stagingId"]
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)

    await engine.start(_state("run-staged-reject", [ref]))
    result = await engine.resume(
        "run-staged-reject", {"approved": False, "by": "u-1", "comments": None}
    )

    assert result["finalStatus"] == "REJECTED_GATE1"
    assert result["inboundAttachments"] == []
    assert not staged_path.exists()


@pytest.mark.anyio
async def test_engine_source_intake_rejects_invalid_file_after_gate1(staging_root):
    ref = stage_attachments(
        [RawAttachment(file_name="sales.csv", mime_type="text/csv", data=b"\x00\x01binary")]
    )[0]
    staged_path = staging_root / ref["stagingId"]
    state = _state("run-source-invalid", [ref])
    state["steps"][0]["config"] = {
        "acceptedFileTypes": ["csv", "xlsx"],
        "spreadsheetSource": True,
    }
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)

    started = await engine.start(state)
    assert engine.interrupt_of(started)["gate"] == 1
    assert staged_path.exists()

    result = await engine.resume(
        "run-source-invalid", {"approved": True, "by": "u-1", "comments": None}
    )
    assert result["finalStatus"] == "FAILED"
    assert result["failureCode"] == "FILE_SIGNATURE_MISMATCH"
    assert result["inboundAttachments"] == []
    assert not staged_path.exists()


@pytest.mark.anyio
async def test_engine_source_intake_rejects_unsupported_file_type_after_gate1(staging_root):
    ref = stage_attachments(
        [RawAttachment(file_name="notes.pdf", mime_type="application/pdf", data=b"%PDF-1.4")]
    )[0]
    staged_path = staging_root / ref["stagingId"]
    state = _state("run-source-wrong-type", [ref])
    state["steps"][0]["config"] = {
        "acceptedFileTypes": ["csv", "xlsx"],
        "spreadsheetSource": True,
    }
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)

    await engine.start(state)
    result = await engine.resume(
        "run-source-wrong-type", {"approved": True, "by": "u-1", "comments": None}
    )
    assert result["finalStatus"] == "FAILED"
    assert result["failureCode"] == "FILE_TYPE_NOT_ALLOWED"
    assert result["inboundAttachments"] == []
    assert not staged_path.exists()


@pytest.mark.anyio
async def test_engine_discards_staged_file_when_no_intake_step_exists(staging_root):
    ref = stage_attachments(
        [RawAttachment(file_name="letter.txt", mime_type="text/plain", data=b"no intake")]
    )[0]
    staged_path = staging_root / ref["stagingId"]
    engine = WorkflowEngine(checkpointer=MemorySaver(), llm=_StubLlm(), vault=None)

    await engine.start(_state("run-staged-no-intake", [ref], with_intake=False))
    resumed = await engine.resume(
        "run-staged-no-intake", {"approved": True, "by": "u-1", "comments": None}
    )

    assert engine.interrupt_of(resumed)["gate"] == 2
    assert not any(event["stepType"] == "intake" for event in resumed["events"])
    assert not staged_path.exists()


class _FailingDocumentService:
    async def generate_for_workflow(self, **kwargs):
        raise DocumentError(
            "DOCUMENT_RENDER_FAILED", "The template could not be rendered.", 500
        )


@pytest.mark.anyio
async def test_engine_keeps_staged_file_when_document_step_fails_before_gate2(
    staging_root,
):
    ref = stage_attachments(
        [RawAttachment(file_name="template.docx", mime_type="text/plain", data=b"bytes")]
    )[0]
    staged_path = staging_root / ref["stagingId"]
    state = _state("run-document-failure", [ref], with_intake=False)
    state["steps"] = [
        {
            "id": "doc-1",
            "name": "Document",
            "type": "document",
            "description": "",
            "config": {"templateId": "template-1"},
        }
    ]
    engine = WorkflowEngine(
        checkpointer=MemorySaver(),
        llm=_StubLlm(),
        vault=None,
        document_service=_FailingDocumentService(),
    )

    await engine.start(state)
    failed = await engine.resume(
        "run-document-failure", {"approved": True, "by": "u-1", "comments": None}
    )

    assert failed["finalStatus"] == "FAILED"
    assert failed["failureCode"] == "DOCUMENT_RENDER_FAILED"
    assert failed["inboundAttachments"] == [ref]
    assert staged_path.exists()
    assert staging.load_staged_attachment(ref) == b"bytes"
