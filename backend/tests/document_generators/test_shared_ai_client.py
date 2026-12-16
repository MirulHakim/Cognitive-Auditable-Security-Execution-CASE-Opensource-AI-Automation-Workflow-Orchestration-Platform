"""CASE — the document CLIs use the one shared AI client.

`pdfgen.py`, `docsgen.py` and `excelgen.py` used to import `ChatOllama` and hold
a hardcoded Tailscale host. These tests pin the integration instead: one client,
one configuration source (Workspace Settings), schema-shaped output, the same
unavailable-model failure, and no model call or audit write in the generator.
"""

import importlib
import json
import sys
import types
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.ai_intent.llm import (
    MAX_CONTEXT_TOKENS,
    MAX_OUTPUT_TOKENS,
    LlmClient,
    LlmUnavailable,
)
from src.document_generators.pdf.schemas import PDFDocumentSchema
from src.document_generators.word.word_schemas import WordDocumentSchema
from src.document_generators.xlsx.excel_schemas import ExcelDocumentSchema
from src.security.workspace import WorkspaceRuntime, reset_runtime, set_runtime

PDF = "src.document_generators.pdf.pdfgen"
WORD = "src.document_generators.word.docsgen"
EXCEL = "src.document_generators.xlsx.excelgen"

REQUEST = "A Q3 report for five staff"

GENERATORS = [
    pytest.param(
        PDF,
        "draft_pdf",
        PDFDocumentSchema,
        {
            "filename": "q3.pdf",
            "document_title": "Q3 report",
            "subtitle": None,
            "sections": [],
            "table": None,
        },
        id="pdf",
    ),
    pytest.param(
        WORD,
        "draft_word",
        WordDocumentSchema,
        {
            "filename": "charter.docx",
            "document_title": "Project charter",
            "author_or_subtitle": None,
            "sections": [],
        },
        id="word",
    ),
    pytest.param(
        EXCEL,
        "draft_excel",
        ExcelDocumentSchema,
        {"filename": "inventory.xlsx", "title": "Inventory", "sheets": []},
        id="excel",
    ),
]


class _StubClient:
    """Stands in for the shared client and records what a generator asks for."""

    model_name = "qwen3.5:9b"

    def __init__(self, answer: dict | None = None, *, failing: bool = False) -> None:
        self.calls: list[dict] = []
        self._answer = answer or {}
        self._failing = failing

    async def generate_structured(self, prompt, schema, **kwargs):
        self.calls.append({"prompt": prompt, "schema": schema, **kwargs})
        if self._failing:
            raise LlmUnavailable("OLLAMA_UNAVAILABLE")
        return schema.model_validate(self._answer)


def _runtime() -> WorkspaceRuntime:
    return WorkspaceRuntime(
        workspace_name="CASE",
        ollama_base_url="http://10.1.2.3:11434",
        ollama_model="mistral-small:24b",
        ollama_api_key="workspace-key",
        smtp_host="smtp.gmail.com",
        smtp_port=587,
        smtp_user=None,
        smtp_password=None,
    )


# ---------------------------------------------------------------------------
# The generators hold no client of their own (source and module attributes)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("module_path", [PDF, WORD, EXCEL])
def test_generator_source_has_no_private_client_or_host(module_path):
    module = importlib.import_module(module_path)
    source = Path(module.__file__).read_text(encoding="utf-8")
    for banned in (
        "ChatOllama",
        "langchain_ollama",
        "langchain_core",
        "OLLAMA_HOST",
        "100.99.95.105",
    ):
        assert banned not in source, f"{module_path} still contains {banned!r}"
    assert "get_llm_client" in source
    assert "log_event" not in source


@pytest.mark.parametrize("module_path", [PDF, WORD, EXCEL])
def test_generator_builds_no_client_at_import(module_path):
    module = importlib.import_module(module_path)
    assert not hasattr(module, "llm")
    assert not hasattr(module, "structured_llm")
    assert not hasattr(module, "OLLAMA_HOST")


# ---------------------------------------------------------------------------
# Each generator asks the shared client for schema-shaped data
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("module_path, func_name, schema, answer", GENERATORS)
async def test_generator_uses_the_shared_client(module_path, func_name, schema, answer):
    module = importlib.import_module(module_path)
    client = _StubClient(answer)

    result = await getattr(module, func_name)(REQUEST, client)

    assert isinstance(result, schema)
    (call,) = client.calls
    assert call["prompt"] == REQUEST
    assert call["schema"] is schema
    assert call["system"] == module.system_prompt
    assert call["temperature"] == module.TEMPERATURE


@pytest.mark.anyio
@pytest.mark.parametrize("module_path, func_name, schema, answer", GENERATORS)
async def test_generator_defaults_to_the_shared_getter(
    monkeypatch, module_path, func_name, schema, answer
):
    module = importlib.import_module(module_path)
    client = _StubClient(answer)
    monkeypatch.setattr(module, "get_llm_client", lambda: client)

    await getattr(module, func_name)(REQUEST)

    assert [call["schema"] for call in client.calls] == [schema]


@pytest.mark.anyio
@pytest.mark.parametrize("module_path, func_name, schema, answer", GENERATORS)
async def test_generator_surfaces_an_unavailable_model(
    module_path, func_name, schema, answer
):
    module = importlib.import_module(module_path)

    with pytest.raises(LlmUnavailable) as caught:
        await getattr(module, func_name)(REQUEST, _StubClient(failing=True))

    assert caught.value.reason_code == "OLLAMA_UNAVAILABLE"


# ---------------------------------------------------------------------------
# The shared client follows Workspace Settings, and still validates answers
# ---------------------------------------------------------------------------


def test_shared_client_follows_workspace_settings():
    runtime = _runtime()
    set_runtime(runtime)
    try:
        base_url, model, token = LlmClient()._target()
    finally:
        reset_runtime()

    assert (base_url, model, token) == (
        runtime.ollama_base_url,
        runtime.ollama_model,
        runtime.ollama_api_key,
    )


@pytest.mark.anyio
async def test_structured_call_uses_workspace_settings_and_the_schema(monkeypatch):
    recorded: dict = {}
    answer = {"filename": "q3.pdf", "document_title": "Q3", "subtitle": None,
              "sections": [], "table": None}

    class _FakeAsyncClient:
        def __init__(self, **kwargs) -> None:
            recorded["client"] = kwargs

        async def chat(self, **kwargs):
            recorded["chat"] = kwargs
            return {"message": {"content": json.dumps(answer)}}

    monkeypatch.setitem(sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_FakeAsyncClient))
    set_runtime(_runtime())
    try:
        result = await LlmClient().generate_structured(
            "Draft a Q3 report", PDFDocumentSchema, system="Be brief", temperature=0.1
        )
    finally:
        reset_runtime()

    assert isinstance(result, PDFDocumentSchema)
    assert recorded["client"]["host"] == "http://10.1.2.3:11434"
    assert recorded["client"]["headers"] == {"authorization": "Bearer workspace-key"}
    assert recorded["chat"]["model"] == "mistral-small:24b"
    assert recorded["chat"]["format"] == PDFDocumentSchema.model_json_schema()
    # The request states its own context window and answer bound (C-SAM-P1).
    assert recorded["chat"]["options"] == {
        "temperature": 0.1,
        "num_ctx": MAX_CONTEXT_TOKENS,
        "num_predict": MAX_OUTPUT_TOKENS,
    }
    # A thinking model must not burn the budget and answer with empty content.
    assert recorded["chat"]["think"] is False
    assert recorded["chat"]["messages"] == [
        {"role": "system", "content": "Be brief"},
        {"role": "user", "content": "Draft a Q3 report"},
    ]


@pytest.mark.anyio
async def test_generate_json_still_asks_for_json_mode(monkeypatch):
    recorded: dict = {}

    class _FakeAsyncClient:
        def __init__(self, **kwargs) -> None:
            pass

        async def chat(self, **kwargs):
            recorded["chat"] = kwargs
            return {"message": {"content": json.dumps({"ok": True})}}

    monkeypatch.setitem(sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_FakeAsyncClient))

    assert await LlmClient().generate_json("Give me an object") == {"ok": True}
    assert recorded["chat"]["format"] == "json"


@pytest.mark.anyio
async def test_structured_answer_must_be_json(monkeypatch):
    class _FakeAsyncClient:
        def __init__(self, **kwargs) -> None:
            pass

        async def chat(self, **kwargs):
            return {"message": {"content": "not json at all"}}

    monkeypatch.setitem(sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_FakeAsyncClient))

    with pytest.raises(LlmUnavailable) as caught:
        await LlmClient().generate_structured("Draft", PDFDocumentSchema)
    assert caught.value.reason_code == "OLLAMA_INVALID_JSON"


@pytest.mark.anyio
async def test_structured_answer_is_validated_by_pydantic(monkeypatch):
    class _FakeAsyncClient:
        def __init__(self, **kwargs) -> None:
            pass

        async def chat(self, **kwargs):
            return {"message": {"content": json.dumps({"filename": "x.pdf"})}}

    monkeypatch.setitem(sys.modules, "ollama", types.SimpleNamespace(AsyncClient=_FakeAsyncClient))

    with pytest.raises(ValidationError):
        await LlmClient().generate_structured("Draft", PDFDocumentSchema)
