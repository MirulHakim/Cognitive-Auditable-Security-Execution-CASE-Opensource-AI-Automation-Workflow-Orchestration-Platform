"""A NO_MATCH inbound request is drafted straight away and waits at Gate 1.

Unit tests: the template service and the instance service are fakes, and the
extraction is patched, so only the request-flow decisions are under test. The
real database path is in tests/workflow/integration/test_auto_draft.py.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.ai_intent import request_flow
from src.ai_intent.drafter import draft_template
from src.ai_intent.extraction import ExtractionError
from src.ai_intent.llm import LlmUnavailable
from src.ai_intent.request_flow import DRAFT_EXPLANATION, start_request
from src.security.models import CurrentUser, Role
from src.standardization.schemas import MessageSource
from src.workflow.config import get_workflow_settings
from src.workflow.errors import upstream

WS = get_workflow_settings().workspace_id
NO_MATCH_WHY = "None of the templates handle beekeeping permits."
DRAFT_WHY = "The steps review the permit request and summarise it for the approver."

NO_MATCH_DECISION = {
    "matched": False,
    "reason": "NO_CONFIDENT_MATCH",
    "candidatesChecked": 2,
    "method": "LLM",
    "intentLabel": "permit application",
    "confidence": "0.12",
    "explanation": NO_MATCH_WHY,
}

DRAFTED = {
    "templateId": "draft-1",
    "name": "Beekeeping permit",
    "reviewStatus": "PENDING",
    "isActive": False,
}


class _Templates:
    """Answers select() with a NO_MATCH and generate() with a PENDING draft."""

    def __init__(self, *, generated=None, error=None) -> None:
        self._generated = {"template": DRAFTED, "reason": DRAFT_WHY} if generated is None else generated
        self._error = error
        self.prompts: list[str] = []
        self.operator_requested: list[bool] = []

    async def select(self, text, user, *, execution_id=None, selection_values=None):
        return dict(NO_MATCH_DECISION)

    async def generate(self, prompt, user, *, execution_id=None, operator_requested=True):
        self.prompts.append(prompt)
        self.operator_requested.append(operator_requested)
        if self._error is not None:
            raise self._error
        return self._generated


class _Instances:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def start(self, **kwargs):
        self.calls.append(kwargs)
        return {"instance": {"instanceId": kwargs.get("instance_id")}}


def _extraction(*, missing: list[str] | None = None, question: str | None = None):
    return SimpleNamespace(
        needs_clarification=bool(missing or question),
        missingFields=list(missing or []),
        clarificationQuestion=question,
        fields=lambda: {"location": "Jalan Ampang"},
    )


@pytest.fixture
def extracted(monkeypatch):
    """Patch the extraction call; the value can be swapped per test."""
    state = {"result": _extraction(), "calls": 0, "wanted": None}

    async def fake_extract(text, llm, *, wanted_fields=None):
        state["calls"] += 1
        state["wanted"] = wanted_fields
        result = state["result"]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(request_flow, "extract_request", fake_extract)
    return state


def _user() -> CurrentUser:
    return CurrentUser(
        user_id="u-1", role=Role.OPERATOR, workspace_id=WS, email="u@example.com", display_name="U"
    )


def _message():
    return SimpleNamespace(
        source=MessageSource.GMAIL,
        subject="Permit",
        body_text="I would like a permit for a rooftop beekeeping hive.",
    )


def _attachment_message(*, body="", subject=None):
    return SimpleNamespace(
        source=MessageSource.GMAIL,
        subject=subject,
        body_text=body,
        attachments=[
            SimpleNamespace(
                filename="invoice-2026.pdf",
                mime_type="application/pdf",
                size_bytes=1234,
            )
        ],
    )


async def _start(templates, instances, *, llm=object(), request_ref=None):
    return await start_request(
        templates=templates,
        instances=instances,
        message=_message(),
        user=_user(),
        execution_id=str(uuid4()),
        request_ref=request_ref,
        request_llm=llm,
    )


# ---------------------------------------------------------------------------
# A draft is made and the run waits at Gate 1
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_grounded_facts_cannot_override_the_message_fields(extracted):
    extracted["result"] = _extraction()
    extracted["result"].fields = lambda: {
        "source": "AI-CLAIM",
        "message": "invented body",
        "subject": "Hijacked subject",
        "location": "Jalan Ampang",
    }
    instances = _Instances()

    await _start(_Templates(), instances)

    case_input = instances.calls[0]["case_input"]
    assert case_input["source"] == "GMAIL"
    assert case_input["subject"] == "Permit"
    assert case_input["message"] == "I would like a permit for a rooftop beekeeping hive."
    assert case_input["location"] == "Jalan Ampang"


@pytest.mark.anyio
async def test_a_no_match_is_drafted_and_started_once(extracted):
    templates, instances = _Templates(), _Instances()

    result = await _start(templates, instances, request_ref="b" * 64)

    assert result["status"] == "STARTED"
    assert result["drafted"] is True
    assert result["runOnce"] is True
    call = instances.calls[0]
    assert call["template_id"] == "draft-1"
    assert call["run_once"] is True
    # The AI did not select an approved template, so no AI selection is claimed.
    assert call["ai_template_id"] is None
    # The run keeps the ingress lineage, like a matched request.
    assert call["request_ref"] == "b" * 64
    assert call["source"] == "GMAIL"
    # Grounded facts become run input fields, as for a hand-made draft.
    assert call["case_input"]["location"] == "Jalan Ampang"
    assert call["case_input"]["subject"] == "Permit"


@pytest.mark.anyio
async def test_gate_1_explains_the_draft(extracted):
    instances = _Instances()

    await _start(_Templates(), instances)

    assert instances.calls[0]["ai_decision"] == {
        "confidence": "0.12",
        "explanation": DRAFT_WHY,
        "intentLabel": "permit application",
        "method": "LLM",
        "drafted": True,
        "noMatchExplanation": NO_MATCH_WHY,
        "draftName": "Beekeeping permit",
        "missingDetails": [],
        "clarificationQuestion": None,
        # The match evidence is carried separately from the audit string. An LLM
        # match has no lexical similarity, and the model did not self-report a
        # score here, so these are empty rather than invented.
        "confidenceBasis": None,
        "modelConfidence": None,
        "lexicalSimilarity": None,
        "matchedTerms": None,
        "ambiguous": False,
        "reasonCode": "NO_CONFIDENT_MATCH",
        # The keyword match was not a model fallback: the model answered.
        "fallbackReason": None,
        # No chosen template, so there is no lead over another template and no
        # nearest competitor for the Gate 1 warning.
        "scoreMargin": None,
        "marginCompetitorId": None,
        "marginCompetitorName": None,
        "marginCompetitorScore": None,
        "marginTiedOthers": None,
    }


@pytest.mark.anyio
async def test_a_draft_without_a_reason_still_says_what_happened(extracted):
    instances = _Instances()

    await _start(_Templates(generated={"template": DRAFTED, "reason": None}), instances)

    assert instances.calls[0]["ai_decision"]["explanation"] == DRAFT_EXPLANATION


@pytest.mark.anyio
async def test_the_draft_prompt_carries_only_the_extracted_facts(extracted):
    templates = _Templates()

    await _start(templates, _Instances())

    assert "- location: Jalan Ampang" in templates.prompts[0]
    assert "invent nothing else" in templates.prompts[0]


@pytest.mark.anyio
async def test_an_automatic_draft_is_not_recorded_as_an_operator_request(extracted):
    templates = _Templates()

    await _start(templates, _Instances())

    # No TEMPLATE_REQUESTED: provenance then reads AI_DRAFTED_NEW.
    assert templates.operator_requested == [False]


# ---------------------------------------------------------------------------
# No draft can be made: the request stays a plain NO_MATCH
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_without_auto_draft_a_no_match_starts_nothing(extracted):
    templates, instances = _Templates(), _Instances()

    result = await _start(templates, instances, llm=None)

    assert result["status"] == "NO_MATCH"
    assert result["explanation"] == NO_MATCH_WHY
    assert extracted["calls"] == 0
    assert instances.calls == []


@pytest.mark.anyio
async def test_missing_details_are_drafted_and_shown_at_gate_1(extracted):
    question = "What is your employee ID?"
    extracted["result"] = _extraction(missing=["employee ID", "department"], question=question)
    instances = _Instances()

    result = await _start(_Templates(), instances)

    # The sender cannot be asked from here; the approver decides at Gate 1.
    assert result["status"] == "STARTED"
    decision = instances.calls[0]["ai_decision"]
    assert decision["missingDetails"] == ["employee ID", "department"]
    assert decision["clarificationQuestion"] == question


def test_request_text_includes_attachment_metadata_only():
    message = _attachment_message(body="see attached")

    text = request_flow.request_text(message)

    assert text == (
        "see attached\n\n"
        "Attachments:\n- invoice-2026.pdf (application/pdf, 1234 bytes)"
    )


@pytest.mark.anyio
async def test_an_attachment_only_request_is_drafted_not_skipped_as_too_short(extracted):
    templates, instances = _Templates(), _Instances()
    message = _attachment_message(body=".")

    result = await start_request(
        templates=templates,
        instances=instances,
        message=message,
        user=_user(),
        execution_id=str(uuid4()),
        request_llm=object(),
    )

    assert result["status"] == "STARTED"
    assert result["drafted"] is True
    assert extracted["calls"] == 1
    assert "invoice-2026.pdf" in templates.prompts[0]
    # The stored message stays the sender's own text; attachment metadata is not
    # copied into the case input.
    assert instances.calls[0]["case_input"]["message"] == "."


@pytest.mark.anyio
async def test_attachment_metadata_reaches_matching(extracted):
    class _SpyTemplates(_Templates):
        def __init__(self):
            super().__init__()
            self.text = None

        async def select(self, text, user, *, execution_id=None, selection_values=None):
            self.text = text
            return await super().select(text, user, execution_id=execution_id)

    templates = _SpyTemplates()
    result = await start_request(
        templates=templates,
        instances=_Instances(),
        message=_attachment_message(body="."),
        user=_user(),
        execution_id=str(uuid4()),
        request_llm=object(),
    )

    assert result["drafted"] is True
    assert templates.text is not None
    assert "invoice-2026.pdf" in templates.text
    assert "application/pdf" in templates.text


@pytest.mark.anyio
async def test_a_match_with_an_attachment_reads_the_validated_fields(extracted):
    instances = _Instances()
    message = _attachment_message(body=".")

    result = await start_request(
        templates=_MatchingTemplates(),
        instances=instances,
        message=message,
        user=_user(),
        execution_id=str(uuid4()),
        request_llm=object(),
    )

    assert result["status"] == "STARTED"
    assert extracted["calls"] == 1
    assert extracted["wanted"] == ["location", "leave_end_date"]
    assert instances.calls[0]["case_input"]["location"] == "Jalan Ampang"


@pytest.mark.anyio
async def test_a_request_too_short_to_read_is_not_drafted(extracted):
    templates, instances = _Templates(), _Instances()

    result = await start_request(
        templates=templates,
        instances=instances,
        message=SimpleNamespace(source=MessageSource.TELEGRAM, subject=None, body_text="/start"),
        user=_user(),
        execution_id=str(uuid4()),
        request_llm=object(),
    )

    assert result["status"] == "NO_MATCH"
    assert extracted["calls"] == 0
    assert templates.prompts == []
    assert instances.calls == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure",
    [LlmUnavailable("OLLAMA_UNAVAILABLE"), ExtractionError("EXTRACTION_INVALID", "bad answer")],
)
async def test_an_unreadable_request_is_not_drafted(extracted, failure):
    extracted["result"] = failure
    instances = _Instances()

    result = await _start(_Templates(), instances)

    assert result["status"] == "NO_MATCH"
    assert instances.calls == []


@pytest.mark.anyio
async def test_a_failed_draft_is_not_started(extracted):
    instances = _Instances()
    failing = _Templates(error=upstream("AI template generation failed.", {"reason": "OLLAMA_UNAVAILABLE"}))

    result = await _start(failing, instances)

    assert result["status"] == "NO_MATCH"
    assert instances.calls == []


@pytest.mark.anyio
async def test_a_draft_that_asks_a_question_is_not_started(extracted):
    instances = _Instances()
    asking = _Templates(generated={"needsClarification": True, "question": "Which road?"})

    result = await _start(asking, instances)

    assert result["status"] == "NO_MATCH"
    assert instances.calls == []


@pytest.mark.anyio
async def test_an_active_draft_is_refused(extracted):
    instances = _Instances()
    active = {**DRAFTED, "reviewStatus": "APPROVED", "isActive": True}

    result = await _start(_Templates(generated={"template": active, "reason": DRAFT_WHY}), instances)

    assert result["status"] == "NO_MATCH"
    assert instances.calls == []


# ---------------------------------------------------------------------------
# A MATCH reads the fields its template validates from this request
# ---------------------------------------------------------------------------

MATCH_DECISION = {
    "matched": True,
    "templateId": "leave-1",
    "templateVersion": 1,
    "confidence": "0.95",
    "candidatesChecked": 1,
    "method": "LLM",
    "intentLabel": "leave request",
    "explanation": "This is a leave request.",
}


class _MatchingTemplates:
    """select() answers a MATCH; get() returns the template's stored steps."""

    def __init__(self, steps=None, *, missing: bool = False) -> None:
        self._steps = (
            [
                {"id": "s1", "type": "review", "config": {}},
                {
                    "id": "s2",
                    "type": "validation",
                    "config": {"requiredFields": ["location", "leave_end_date", "location"]},
                },
            ]
            if steps is None
            else steps
        )
        self._missing = missing

    async def select(self, text, user, *, execution_id=None, selection_values=None):
        return dict(MATCH_DECISION)

    async def get(self, template_id):
        if self._missing:
            from src.workflow.errors import not_found

            raise not_found("gone")
        return {"templateId": template_id, "steps": self._steps}


@pytest.mark.anyio
async def test_a_match_reads_the_fields_its_template_validates(extracted):
    instances = _Instances()

    result = await _start(_MatchingTemplates(), instances)

    assert result["status"] == "STARTED"
    assert result["drafted"] is False
    # The model is told the exact names the validation step checks, once each.
    assert extracted["wanted"] == ["location", "leave_end_date"]
    case_input = instances.calls[0]["case_input"]
    assert case_input["location"] == "Jalan Ampang"
    # The message itself is never replaced by a fact.
    assert case_input["subject"] == "Permit"
    assert case_input["source"] == "GMAIL"


@pytest.mark.anyio
async def test_a_match_without_a_validation_step_does_not_read_the_request(extracted):
    instances = _Instances()

    await _start(_MatchingTemplates(steps=[{"id": "s1", "type": "review", "config": {}}]), instances)

    assert extracted["calls"] == 0
    assert "location" not in instances.calls[0]["case_input"]


@pytest.mark.anyio
async def test_a_match_still_starts_when_the_request_cannot_be_read(extracted):
    extracted["result"] = LlmUnavailable("OLLAMA_UNAVAILABLE")
    instances = _Instances()

    result = await _start(_MatchingTemplates(), instances)

    assert result["status"] == "STARTED"
    assert "location" not in instances.calls[0]["case_input"]


@pytest.mark.anyio
async def test_a_match_without_request_llm_keeps_the_plain_input(extracted):
    instances = _Instances()

    await _start(_MatchingTemplates(), instances, llm=None)

    assert extracted["calls"] == 0
    assert set(instances.calls[0]["case_input"]) == {"subject", "message", "source"}


def test_required_fields_reads_every_validation_step_once():
    steps = [
        {"type": "validation", "config": {"requiredFields": ["a", " b ", ""]}},
        {"type": "review", "config": {"requiredFields": ["ignored"]}},
        {"type": "validation", "config": {"requiredFields": ["b", "c"]}},
        {"type": "validation"},
    ]

    assert request_flow.required_fields(steps) == ["a", "b", "c"]


def test_the_extraction_prompt_names_the_wanted_fields():
    from src.ai_intent.extraction import build_extraction_prompt

    prompt = build_extraction_prompt("Saya mohon cuti 2 hari.", ["leave_end_date", "location"])
    assert "leave_end_date, location" in prompt
    assert "use exactly that field name" in prompt
    assert "use exactly that field name" not in build_extraction_prompt("Saya mohon cuti 2 hari.")


# ---------------------------------------------------------------------------
# The drafter passes the model's reason along
# ---------------------------------------------------------------------------


class _DraftLlm:
    def __init__(self, answer) -> None:
        self._answer = answer

    async def generate_json(self, *args, **kwargs):
        return self._answer


@pytest.mark.anyio
async def test_the_drafter_keeps_the_model_reason():
    draft, question = await draft_template(
        "permit request", [], _DraftLlm({"name": "Permit", "steps": [], "reason": DRAFT_WHY})
    )

    assert question is None
    assert draft == {"name": "Permit", "steps": [], "reason": DRAFT_WHY}


@pytest.mark.anyio
async def test_the_drafter_ignores_a_reason_that_is_not_text():
    draft, _ = await draft_template(
        "permit request", [], _DraftLlm({"name": "Permit", "steps": [], "reason": 7})
    )

    assert draft == {"name": "Permit", "steps": []}
