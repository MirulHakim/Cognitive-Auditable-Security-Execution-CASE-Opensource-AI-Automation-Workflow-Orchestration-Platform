"""Prompt regression tests for drafting, template generation and XLSX.

The deterministic tests use fixed cases and stub models. The local model checks
are opt-in: set ``CASE_PROMPT_REGRESSION_LIVE=1`` and run this file with a local
Ollama model available. They use the same fixed cases and check the real prompt
output for sheet counts, headers, placeholders and error codes.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import types
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

from src.ai_intent.config import AiSettings, get_ai_settings
from src.ai_intent.drafter import (
    build_prompt,
    build_repair_prompt,
    draft_template,
    grounded_purpose,
    repair_draft,
)
from src.ai_intent.llm import LlmClient, LlmUnavailable
from src.workflow.document_engine import (
    DocumentError,
    compile_custom_document,
    echoes_the_shape,
    schema_prompt,
    synthesize_custom_payload,
    synthesize_payload,
)
from src.workflow.rules import validate_ai_draft
from src.workflow.schemas import (
    FORBIDDEN_STEP_TYPES,
    NODE_BY_TYPE,
    NODE_CATALOGUE,
    CreateTemplateRequest,
)

from .prompt_regression_cases import DRAFT_CASES, TEMPLATE_CASES, XLSX_CASES

LIVE = os.getenv("CASE_PROMPT_REGRESSION_LIVE", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
LIVE_REASON = "Set CASE_PROMPT_REGRESSION_LIVE=1 to run local Ollama prompt checks."


def _catalogue() -> list[dict[str, Any]]:
    return [
        {
            "type": node.type,
            "title": node.title,
            "category": node.category,
            "description": node.description,
            "settings": {field.key: field.default for field in node.fields},
        }
        for node in NODE_CATALOGUE
    ]


class _StubLlm:
    model_name = "stub-model"

    def __init__(self, payloads: Any) -> None:
        self.payloads = payloads if isinstance(payloads, list) else [payloads]
        self.prompts: list[str] = []

    async def generate_json(self, prompt: str, **_kwargs: Any) -> Any:
        self.prompts.append(prompt)
        index = min(len(self.prompts) - 1, len(self.payloads) - 1)
        return self.payloads[index]


def _settings(**overrides: Any) -> AiSettings:
    values: dict[str, Any] = {
        "base_url": "http://ollama.test",
        "model": "test-model",
        "temperature": 0.0,
        "timeout_seconds": 5.0,
        "ocr_enabled": False,
        "max_text_chars": 1000,
        "max_concurrent_calls": 1,
        "max_queued_calls": 2,
        "queue_timeout_seconds": 1.0,
    }
    values.update(overrides)
    return AiSettings(**values)


def _fake_ollama(monkeypatch: pytest.MonkeyPatch, chat: Any) -> None:
    class _FakeAsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def chat(self, **kwargs: Any) -> Any:
            return await chat(**kwargs)

    monkeypatch.setitem(
        sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_FakeAsyncClient)
    )


def _live_settings() -> AiSettings:
    base = get_ai_settings()
    model = os.getenv("CASE_PROMPT_REGRESSION_MODEL", "").strip() or base.model
    return replace(
        base,
        model=model,
        temperature=0.0,
        timeout_seconds=120.0,
        draft_timeout_seconds=120.0,
        max_concurrent_calls=1,
        max_queued_calls=8,
        queue_timeout_seconds=60.0,
    )


async def _live_client() -> LlmClient:
    client = LlmClient(_live_settings())
    health = await client.health()
    if not health.get("reachable"):
        pytest.skip("Local Ollama is not reachable.")
    return client


# ---------------------------------------------------------------------------
# Deterministic prompt and fixed-case checks
# ---------------------------------------------------------------------------


def test_intent_drafting_prompts_keep_the_fixed_case_contract() -> None:
    catalogue = _catalogue()
    for case in DRAFT_CASES:
        prompt = build_prompt(case["request"], catalogue)
        assert case["request"] in prompt
        assert "Never add an approval" in prompt
        assert "config" in prompt
        assert "purpose" in prompt
        assert "reason" in prompt
        assert "Allowed node types" in prompt

        repair = build_repair_prompt(
            case["request"],
            case["answer"],
            [
                {
                    "rule": "document-title",
                    "message": "The document needs a title.",
                    "stepId": "step-3",
                }
            ],
        )
        assert case["request"] in repair
        assert "document-title" in repair
        assert "The document needs a title." in repair


@pytest.mark.anyio
async def test_intent_drafting_fixed_cases_parse_and_validate() -> None:
    catalogue = _catalogue()
    for case in DRAFT_CASES:
        llm = _StubLlm(case["answer"])
        draft, question = await draft_template(case["request"], catalogue, llm)

        assert question is None
        assert draft is not None
        request = CreateTemplateRequest.model_validate(
            {key: value for key, value in draft.items() if key != "reason"}
        )
        assert [step.type for step in request.steps] == case["expected_step_types"]
        assert validate_ai_draft(request.name, request.steps, case["request"]) == []
        assert all(step.type in NODE_BY_TYPE for step in request.steps)
        assert not any(step.type in FORBIDDEN_STEP_TYPES for step in request.steps)
        assert draft.get("purpose") is None or grounded_purpose(
            draft["purpose"], case["request"]
        )
        assert case["request"] in llm.prompts[0]


@pytest.mark.anyio
async def test_intent_repair_uses_the_fixed_issue() -> None:
    case = DRAFT_CASES[0]
    issue = {
        "rule": "document-title",
        "message": "The document needs a title.",
        "stepId": "step-3",
    }
    llm = _StubLlm(case["answer"])

    repaired = await repair_draft(case["request"], case["answer"], [issue], llm)

    assert repaired is not None
    assert case["request"] in llm.prompts[0]
    assert "document-title" in llm.prompts[0]
    assert "The document needs a title." in llm.prompts[0]


def test_template_generation_prompts_list_placeholders_and_loops() -> None:
    for case in TEMPLATE_CASES:
        prompt = schema_prompt(case["schema"], case["context"], case["instructions"])
        for key in case["expected_placeholders"]:
            assert key in prompt
        for loop in case["schema"].get("loops") or []:
            assert loop["name"] in prompt
            for field in loop["fields"]:
                assert field["key"] in prompt
        assert case["instructions"] in prompt
        assert "Workflow data (JSON)" in prompt


@pytest.mark.anyio
async def test_template_generation_fixed_cases_fill_all_placeholders() -> None:
    for case in TEMPLATE_CASES:
        llm = _StubLlm(case["answer"])
        payload, used_ai, model = await synthesize_payload(
            llm, case["schema"], case["context"], case["instructions"]
        )

        assert used_ai is True
        assert model == "stub-model"
        for key in case["expected_placeholders"]:
            assert payload[key] == case["answer"][key]
        for loop in case["schema"].get("loops") or []:
            assert payload[loop["name"]] == case["answer"][loop["name"]]
        assert case["instructions"] in llm.prompts[0]


@pytest.mark.anyio
async def test_template_generation_missing_placeholder_returns_error_code() -> None:
    case = TEMPLATE_CASES[0]
    answer = {key: value for key, value in case["answer"].items() if key != "invoice_number"}
    llm = _StubLlm(answer)

    with pytest.raises(DocumentError) as caught:
        await synthesize_payload(
            llm, case["schema"], case["context"], case["instructions"]
        )

    assert caught.value.code == "DOCUMENT_REQUIRED_VALUE_MISSING"


@pytest.mark.anyio
async def test_multisheet_xlsx_fixed_cases_return_sheet_counts_and_headers(
    tmp_path: Path,
) -> None:
    for case in XLSX_CASES:
        llm = _StubLlm(case["answer"])
        payload, used_ai, model = await synthesize_custom_payload(
            llm, "XLSX", case["context"], case["instructions"]
        )

        assert used_ai is True
        assert model == "stub-model"
        sheets = payload["sheets"]
        assert len(sheets) == len(case["expected_sheets"])
        for sheet, expected in zip(sheets, case["expected_sheets"]):
            assert sheet["name"] == expected["name"]
            assert sheet["headers"] == expected["headers"]
        assert echoes_the_shape(payload) is False

        prompt = llm.prompts[0]
        for expected in case["expected_sheets"]:
            assert expected["name"] in prompt
        assert 'one object in "sheets" for each worksheet' in prompt
        assert "Do not return only the first worksheet." in prompt
        assert "Reminder: list every requested worksheet" in prompt

        target = tmp_path / f"{case['id']}.xlsx"
        compile_custom_document(fmt="XLSX", payload=payload, target=target)
        workbook = load_workbook(target)
        try:
            assert workbook.sheetnames == [
                expected["name"] for expected in case["expected_sheets"]
            ]
            for expected in case["expected_sheets"]:
                sheet = workbook[expected["name"]]
                assert [
                    sheet.cell(row=1, column=index + 1).value
                    for index in range(len(expected["headers"]))
                ] == expected["headers"]
        finally:
            workbook.close()


@pytest.mark.anyio
async def test_multisheet_xlsx_repair_uses_the_fixed_missing_sheet_case() -> None:
    case = XLSX_CASES[0]
    incomplete = {
        "title": case["answer"]["title"],
        "sheets": case["answer"]["sheets"][:-1],
    }
    llm = _StubLlm([incomplete, case["answer"]])

    payload, used_ai, model = await synthesize_custom_payload(
        llm, "XLSX", case["context"], case["instructions"]
    )

    assert used_ai is True
    assert model == "stub-model"
    assert len(payload["sheets"]) == len(case["expected_sheets"])
    assert len(llm.prompts) == 2
    assert "Missing requested worksheet(s): Summary." in llm.prompts[1]


@pytest.mark.anyio
async def test_multisheet_xlsx_placeholder_answer_falls_back() -> None:
    case = XLSX_CASES[0]
    placeholder = {
        "title": "T",
        "sheets": [
            {"name": "Employees", "headers": ["Column"], "rows": [["value"]]},
            {"name": "Expenses", "headers": ["Header"], "rows": [["value"]]},
            {"name": "Summary", "headers": ["Field", "Value"], "rows": []},
        ],
    }
    llm = _StubLlm(placeholder)

    payload, used_ai, model = await synthesize_custom_payload(
        llm, "XLSX", case["context"], case["instructions"]
    )

    assert used_ai is False
    assert model is None
    assert "sheets" not in payload
    assert payload["headers"] == list(case["context"]["case"].keys())


# ---------------------------------------------------------------------------
# Truncation and error-code checks
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_truncated_answer_returns_error_code_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def chat(**_kwargs: Any) -> Any:
        return {
            "message": {"content": '{"title": "T", "sheets": []}'},
            "done": True,
            "done_reason": "length",
        }

    _fake_ollama(monkeypatch, chat)
    client = LlmClient(_settings())

    with pytest.raises(LlmUnavailable) as caught:
        await client.generate_json("prompt")
    assert caught.value.reason_code == "OLLAMA_TRUNCATED"

    xlsx_case = XLSX_CASES[0]
    payload, used_ai, model = await synthesize_custom_payload(
        client, "XLSX", xlsx_case["context"], xlsx_case["instructions"]
    )
    assert used_ai is False
    assert model is None
    assert "sheets" not in payload

    template_case = TEMPLATE_CASES[0]
    payload, used_ai, model = await synthesize_payload(
        client,
        template_case["schema"],
        template_case["context"],
        template_case["instructions"],
    )
    assert used_ai is False
    assert model is None
    assert all(key in payload for key in template_case["expected_placeholders"])

    with pytest.raises(LlmUnavailable) as draft_error:
        await draft_template(DRAFT_CASES[0]["request"], _catalogue(), client)
    assert draft_error.value.reason_code == "OLLAMA_TRUNCATED"


@pytest.mark.anyio
async def test_invalid_json_returns_error_code(monkeypatch: pytest.MonkeyPatch) -> None:
    async def chat(**_kwargs: Any) -> Any:
        return {
            "message": {"content": "not json"},
            "done": True,
            "done_reason": "stop",
        }

    _fake_ollama(monkeypatch, chat)
    client = LlmClient(_settings())

    with pytest.raises(LlmUnavailable) as caught:
        await client.generate_json("prompt")
    assert caught.value.reason_code == "OLLAMA_INVALID_JSON"


@pytest.mark.anyio
async def test_busy_queue_returns_error_code(monkeypatch: pytest.MonkeyPatch) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def chat(**_kwargs: Any) -> Any:
        entered.set()
        await release.wait()
        return {
            "message": {"content": '{"ok": true}'},
            "done": True,
            "done_reason": "stop",
        }

    _fake_ollama(monkeypatch, chat)
    client = LlmClient(
        _settings(max_concurrent_calls=1, max_queued_calls=0, queue_timeout_seconds=1.0)
    )

    first = asyncio.create_task(client.generate_json("first"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        with pytest.raises(LlmUnavailable) as caught:
            await client.generate_json("second")
        assert caught.value.reason_code == "OLLAMA_BUSY"
    finally:
        release.set()
        assert await first == {"ok": True}


# ---------------------------------------------------------------------------
# Opt-in local Ollama checks
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
async def test_live_intent_drafting_fixed_cases() -> None:
    client = await _live_client()
    catalogue = _catalogue()
    for case in DRAFT_CASES:
        draft, question = await draft_template(case["request"], catalogue, client)
        assert question is None, case["id"]
        assert draft is not None, case["id"]
        request = CreateTemplateRequest.model_validate(
            {key: value for key, value in draft.items() if key != "reason"}
        )
        assert request.name.strip(), case["id"]
        assert request.steps, case["id"]
        assert all(step.type in NODE_BY_TYPE for step in request.steps), case["id"]
        assert not any(
            step.type in FORBIDDEN_STEP_TYPES for step in request.steps
        ), case["id"]
        assert validate_ai_draft(request.name, request.steps, case["request"]) == [], case["id"]
        if draft.get("purpose"):
            assert grounded_purpose(draft["purpose"], case["request"]), case["id"]


@pytest.mark.anyio
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
async def test_live_template_generation_fixed_cases() -> None:
    client = await _live_client()
    for case in TEMPLATE_CASES:
        payload, used_ai, model = await synthesize_payload(
            client, case["schema"], case["context"], case["instructions"]
        )
        assert used_ai is True, case["id"]
        assert model, case["id"]
        for key in case["expected_placeholders"]:
            assert key in payload, case["id"]
            assert payload[key] == case["answer"][key], case["id"]
        for loop in case["schema"].get("loops") or []:
            assert isinstance(payload.get(loop["name"]), list), case["id"]
            assert payload[loop["name"]] == case["answer"][loop["name"]], case["id"]


@pytest.mark.anyio
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
async def test_live_multisheet_xlsx_fixed_cases(tmp_path: Path) -> None:
    client = await _live_client()
    for case in XLSX_CASES:
        payload, used_ai, model = await synthesize_custom_payload(
            client, "XLSX", case["context"], case["instructions"]
        )
        assert used_ai is True, case["id"]
        assert model, case["id"]
        sheets = payload.get("sheets")
        assert isinstance(sheets, list), case["id"]
        assert len(sheets) == len(case["expected_sheets"]), case["id"]
        names = [str(sheet.get("name", "")).strip().casefold() for sheet in sheets]
        expected_names = [
            expected["name"].casefold() for expected in case["expected_sheets"]
        ]
        assert set(names) == set(expected_names), case["id"]
        assert echoes_the_shape(payload) is False, case["id"]
        for sheet in sheets:
            headers = sheet.get("headers")
            assert isinstance(headers, list) and headers, case["id"]
            assert all(str(header).strip() for header in headers), case["id"]

        target = tmp_path / f"live-{case['id']}.xlsx"
        compile_custom_document(fmt="XLSX", payload=payload, target=target)
        workbook = load_workbook(target)
        try:
            assert len(workbook.sheetnames) == len(case["expected_sheets"]), case["id"]
        finally:
            workbook.close()
