"""Automatic, request-specific names for generated documents.

Two different requests that use one template must produce two different,
sanitized file names. The AI's short title is used when it arrives; otherwise
the request itself names the file. A user's own `filenamePattern` still wins.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import docx
import pytest

from src.ai_intent.llm import LlmUnavailable
from src.audit.catalogue import find_forbidden_keys
from src.workflow.document_engine import (
    MAX_DOCUMENT_NAME,
    auto_document_name,
    extract_template_schema,
    naming_mode,
    render_filename,
    safe_filename_stem,
    store_file,
    take_suggested_filename,
)
from src.workflow.document_service import DocumentService
from src.workflow.instance_service import InstanceService
from src.workflow.outbound import resolve_plan
from tests.workflow.test_document_engine import (  # noqa: F401  (fixture)
    WS,
    _Repo,
    _docx_template,
    managed,
)

SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class _NamingLlm:
    """Returns a fixed customer name plus an optional AI title."""

    model_name = "fake-naming-model"

    def __init__(self, suggested: str | None) -> None:
        self.suggested = suggested
        self.prompts: list[str] = []

    async def generate_json(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        payload: dict[str, Any] = {"customer_name": "ACME"}
        if self.suggested is not None:
            payload["_suggested_filename"] = self.suggested
        return payload


class _OfflineLlm:
    model_name = "fake-offline-model"

    async def generate_json(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        raise LlmUnavailable("OLLAMA_UNAVAILABLE")


def _seed_template(repo: _Repo, name: str = "Invoice") -> str:
    data = _docx_template()
    storage = store_file(kind="templates", workspace_id=WS, fmt="DOCX", data=data)
    repo.templates["tpl-1"] = {
        "template_id": "tpl-1",
        "workspace_id": WS,
        "scope": "PERSONAL",
        "operator_id": "op-1",
        "name": name,
        "format": "DOCX",
        "storage_path": storage,
        "placeholders_json": extract_template_schema("DOCX", data, "invoice.docx"),
        "layout_blueprint_html": None,
        "size_bytes": len(data),
    }
    return "tpl-1"


def _state(case_input: dict[str, Any]) -> dict[str, Any]:
    return {
        "instanceId": "instance-1",
        "operatorId": "op-1",
        "operatorRole": "OPERATOR",
        "input": case_input,
        "events": [],
    }


async def _generate(
    service: DocumentService,
    *,
    template_id: str,
    case_input: dict[str, Any],
    filename_pattern: str = "",
) -> dict[str, Any]:
    return await service.generate_for_workflow(
        template_id=template_id,
        state=_state(case_input),
        output_scope="PERSONAL",
        filename_pattern=filename_pattern,
        fallback_name="Invoice",
        instructions=None,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case_input", "suggested", "expected"),
    [
        (
            {"subject": "Invoice for Acme Logistics", "customer_name": "ACME"},
            "Invoice Acme Logistics",
            "Invoice_Acme_Logistics.docx",
        ),
        (
            {"subject": "Leave request from Amirul", "customer_name": "Amirul"},
            "Leave Request Amirul",
            "Leave_Request_Amirul.docx",
        ),
    ],
)
async def test_two_requests_get_two_request_specific_names(
    managed: Path,
    case_input: dict[str, Any],
    suggested: str,
    expected: str,
) -> None:
    repo = _Repo()
    template_id = _seed_template(repo)
    llm = _NamingLlm(suggested)
    service = DocumentService(repo, llm)

    result = await _generate(service, template_id=template_id, case_input=case_input)

    # The one structured JSON pass asks for the short title as well.
    assert "_suggested_filename" in llm.prompts[0]
    assert result["fileName"] == expected
    assert result["namingMode"] == "AUTO"
    assert SAFE_NAME.match(result["fileName"])
    assert Path(result["file"]).is_file()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case_input", "expected"),
    [
        ({"subject": "Invoice Acme Logistics"}, "Invoice_Acme_Logistics.docx"),
        ({"subject": "Leave request Amirul"}, "Leave_request_Amirul.docx"),
    ],
)
async def test_a_stopped_model_names_the_file_from_the_request(
    managed: Path, case_input: dict[str, Any], expected: str
) -> None:
    repo = _Repo()
    template_id = _seed_template(repo)
    service = DocumentService(repo, _OfflineLlm())

    result = await _generate(service, template_id=template_id, case_input=case_input)

    assert result["fileName"] == expected
    assert result["namingMode"] == "AUTO"


@pytest.mark.anyio
async def test_a_pattern_still_wins_over_auto_naming(managed: Path) -> None:
    repo = _Repo()
    template_id = _seed_template(repo)
    service = DocumentService(repo, _NamingLlm("Ignored title"))

    result = await _generate(
        service,
        template_id=template_id,
        case_input={"customer_name": "ACME"},
        filename_pattern="Invoice_{{customer_name}}",
    )

    assert result["fileName"] == "Invoice_ACME.docx"
    assert result["namingMode"] == "PATTERN"


@pytest.mark.anyio
async def test_the_ai_title_never_reaches_the_template(managed: Path) -> None:
    repo = _Repo()
    template_id = _seed_template(repo)
    service = DocumentService(repo, _NamingLlm("Invoice Acme Logistics"))

    result = await _generate(
        service, template_id=template_id, case_input={"customer_name": "ACME"}
    )

    text = "\n".join(
        paragraph.text for paragraph in docx.Document(str(result["file"])).paragraphs
    )
    assert "_suggested_filename" not in text
    assert "Invoice Acme Logistics" not in text
    assert "ACME" in text


def test_take_suggested_filename_removes_the_reserved_key() -> None:
    payload = {"customer_name": "ACME", "_suggested_filename": "  Invoice   Acme  "}

    assert take_suggested_filename(payload) == "Invoice Acme"
    assert "_suggested_filename" not in payload


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("../../etc/passwd", "passwd"),
        ("..\\..\\windows\\system32", "system32"),
        ('Invoice: <Acme>|"Corp"?*', "Invoice_Acme_Corp"),
        ("bad\x00\x01name", "badname"),
        ("  many   spaces  ", "many_spaces"),
        ("a" * 200, "a" * MAX_DOCUMENT_NAME),
    ],
)
def test_safe_filename_stem_blocks_paths_and_reserved_characters(
    raw: str, expected: str
) -> None:
    assert safe_filename_stem(raw) == expected


def test_auto_name_keeps_one_canonical_extension() -> None:
    assert render_filename("report.pdf", fmt="DOCX", payload={}, case_input={}) == (
        "report.docx"
    )
    assert render_filename("report.docx", fmt="DOCX", payload={}, case_input={}) == (
        "report.docx"
    )
    assert (
        auto_document_name(
            fmt="XLSX",
            case_input={},
            template_name="Sales",
            suggested="Weekly Sales Report.xlsx",
        )
        == "Weekly_Sales_Report.xlsx"
    )


def test_the_deterministic_fallback_uses_the_template_and_the_date() -> None:
    name = auto_document_name(
        fmt="PDF",
        case_input={},
        template_name="Complaint Form",
        suggested="",
        now=datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc),
    )

    assert name == "Complaint_Form_2026-12-13.pdf"


def test_an_unusable_title_falls_back_to_the_request_text() -> None:
    name = auto_document_name(
        fmt="DOCX",
        case_input={"subject": "../../../etc/passwd"},
        template_name="Invoice",
        suggested="../..",
        now=datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc),
    )

    assert name == "passwd.docx"
    assert SAFE_NAME.match(name)


def test_blank_or_auto_means_auto_and_a_pattern_means_pattern() -> None:
    assert naming_mode("") == "AUTO"
    assert naming_mode(None) == "AUTO"
    assert naming_mode("  auto ") == "AUTO"
    assert naming_mode("Auto") == "AUTO"
    # The old default saved in existing workflows is read as AUTO: `{{name}}`
    # was never a real placeholder and made every file "Document.docx".
    assert naming_mode("Document_{{name}}") == "AUTO"
    assert naming_mode("Invoice_{{customer_name}}") == "PATTERN"


@pytest.mark.anyio
async def test_the_old_saved_pattern_now_gets_an_auto_name(managed: Path) -> None:
    repo = _Repo()
    template_id = _seed_template(repo)
    service = DocumentService(repo, _NamingLlm("Invoice Acme Logistics"))

    result = await _generate(
        service,
        template_id=template_id,
        case_input={"subject": "Invoice for Acme"},
        filename_pattern="Document_{{name}}",
    )

    assert result["fileName"] == "Invoice_Acme_Logistics.docx"
    assert result["namingMode"] == "AUTO"


def test_the_attachment_and_gate_two_preview_use_the_auto_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "Invoice_Acme_Logistics.docx"
    output.write_bytes(b"PK\x03\x04")
    monkeypatch.setattr("src.workflow.outbound.resolve_document", lambda _recorded: output)

    events = [
        {
            "stepType": "llm_agent",
            "result": {
                "text": '{"to": "ops@example.com", "subject": "S", "body": "B"}'
            },
        },
        {
            "stepType": "document",
            "status": "COMPLETED",
            "result": {
                "file": "opaque",
                "fileName": "Invoice_Acme_Logistics.docx",
                "documentId": "11111111-1111-4111-8111-111111111111",
            },
        },
    ]
    step = {
        "id": "send-1",
        "type": "gmail",
        "config": {"recipientMode": "ai", "attachGenerated": True},
    }
    plan = resolve_plan(
        step,
        case_input={},
        ai_text='{"to": "ops@example.com", "subject": "S", "body": "B"}',
        prior_events=events,
    )
    assert [name for _, name, _, _ in plan.deliverables] == [
        "Invoice_Acme_Logistics.docx"
    ]

    instance = {
        "input": {},
        "steps": [
            {"id": "ai-1", "type": "llm_agent", "config": {}},
            {"id": "doc-1", "type": "document", "config": {}},
            step,
        ],
    }
    previews = InstanceService._delivery_preview(instance, events)
    assert previews[0]["workflowDeliverables"] == ["Invoice_Acme_Logistics.docx"]


def test_safe_audit_details_never_hold_the_file_name() -> None:
    details = {
        "document_id": "11111111-1111-4111-8111-111111111111",
        "template_id": "tpl-1",
        "scope": "PERSONAL",
        "format": "DOCX",
        "size_bytes": 123,
        "naming_mode": "AUTO",
    }

    assert find_forbidden_keys(details) == []
    assert "filename" not in {key.lower() for key in details}
    assert "name" not in {key.lower() for key in details}
