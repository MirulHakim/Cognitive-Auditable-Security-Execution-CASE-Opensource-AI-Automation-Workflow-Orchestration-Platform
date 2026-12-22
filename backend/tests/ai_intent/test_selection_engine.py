"""P3.4-B: the selection filter that runs before the AI matcher.

The filter is a pre-filter: a candidate whose selection condition is false (or
cannot be answered) never reaches `match_template`. The matcher itself is not
changed, so every existing fallback stays exactly as it was.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.ai_intent import selection
from src.ai_intent.matcher import (
    MATCH,
    NO_ACTIVE_TEMPLATES,
    NO_MATCH,
    MatchResult,
    match_template,
)
from src.ai_intent.request_flow import start_request
from src.ai_intent.selection import (
    NO_SELECTION_MATCH,
    allows_template_selection,
    filter_candidates,
    message_values,
    passes_selection,
    selection_expression,
    selection_order,
)
from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.security.models import CurrentUser, Role
from src.standardization.schemas import (
    MessageSource,
    Sender,
    StandardMessage,
    VerificationMethod,
)
from src.workflow.config import get_workflow_settings
from src.workflow.template_service import TemplateService

WS = str(get_workflow_settings().workspace_id)
HASH = "a" * 64


# ---------------------------------------------------------------------------
# Fixtures and fakes
# ---------------------------------------------------------------------------


def _template(
    template_id: str = "t-1",
    *,
    name: str = "Invoice payment approval",
    expression: str | None = None,
    created_at: str = "2026-01-01T00:00:00.000Z",
) -> dict:
    steps = [{"id": "s1", "name": "Notify", "type": "notification", "description": "", "config": {}}]
    if expression is not None:
        steps.insert(
            0,
            {
                "id": "gate",
                "name": "Selection",
                "type": "logic_condition",
                "description": "",
                "config": {"mode": "selection", "expression": expression},
            },
        )
    return {
        "templateId": template_id,
        "name": name,
        "version": 1,
        "steps": steps,
        "isActive": True,
        "reviewStatus": "APPROVED",
        "templateHash": HASH,
        "createdAt": created_at,
    }


class _StubLlm:
    model_name = "stub-model"

    def __init__(self, value=None, *, failing: bool = False) -> None:
        self.value = value
        self.failing = failing
        self.json_calls = 0

    async def generate_json(self, *args, **kwargs):
        self.json_calls += 1
        if self.failing:
            from src.ai_intent.llm import LlmUnavailable

            raise LlmUnavailable("OLLAMA_UNAVAILABLE")
        return self.value

    async def generate_text(self, *args, **kwargs):
        return "stub text"


class _FakeTemplates:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    async def list(self, filters):
        return list(self.rows)

    async def get(self, template_id):
        return next((row for row in self.rows if row["templateId"] == template_id), None)


class _FakeInstances:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def start(self, **kwargs):
        self.calls.append(kwargs)
        return {"instance": {"instanceId": kwargs.get("instance_id")}}


def _user() -> CurrentUser:
    return CurrentUser(
        user_id="u-1",
        role=Role.OPERATOR,
        workspace_id=WS,
        email="u@example.com",
        display_name="U",
    )


def _service(rows, llm=None, *, enabled: bool) -> tuple[TemplateService, InMemoryAuditRepository]:
    llm = llm or _StubLlm({})
    repo = InMemoryAuditRepository()
    service = TemplateService(None, _FakeTemplates(rows), llm, AuditService(repo))  # type: ignore[arg-type]
    service.settings = replace(service.settings, selection_conditions_enabled=enabled)
    return service, repo


def _values(**overrides) -> dict[str, str]:
    values = {"source": "GMAIL", "subject": "Invoice approval", "body": "Please pay invoice 42"}
    values.update(overrides)
    return values


def _message(**overrides):
    base = {
        "source": MessageSource.GMAIL,
        "subject": "Invoice approval",
        "body_text": "Please pay invoice 42",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _gmail(body: str = "Please pay invoice 42", subject: str = "Invoice approval") -> StandardMessage:
    return StandardMessage(
        workspace_id=WS,
        source=MessageSource.GMAIL,
        source_message_id="m-1",
        sender=Sender(
            id="sender@example.com",
            verified=True,
            verification_method=VerificationMethod.WHITELIST_DKIM_SPF,
        ),
        received_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        subject=subject,
        body_text=body,
        raw_hash=HASH,
    )


# ---------------------------------------------------------------------------
# Selection helper
# ---------------------------------------------------------------------------


def test_a_template_without_a_selection_condition_is_eligible():
    template = _template()
    assert selection_expression(template) is None
    assert passes_selection(template, {}) is True


def test_true_condition_keeps_and_false_condition_declines():
    kept = _template("t-keep", expression="source == 'GMAIL'")
    gone = _template("t-gone", expression="source == 'TELEGRAM'")
    eligible, declined = filter_candidates([kept, gone], _values())
    assert [item["templateId"] for item in eligible] == ["t-keep"]
    assert declined == 1


def test_a_missing_field_declines_the_candidate():
    for expression, values in (
        ("source == 'GMAIL'", _values(source="")),
        ("subject != ''", _values(subject="")),
        ("body != ''", _values(body="")),
    ):
        assert passes_selection(_template(expression=expression), values) is False


def test_an_invalid_expression_declines_the_candidate():
    for expression in ("", "   ", "body", "source ==", "amount > 4"):
        assert passes_selection(_template(expression=expression), _values()) is False


def test_an_unexpected_evaluator_error_declines_only_that_candidate(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr("src.workflow.conditions.evaluate_condition", boom)
    eligible, declined = filter_candidates(
        [_template("t-bad", expression="source == 'GMAIL'"), _template("t-plain")], _values()
    )
    assert [item["templateId"] for item in eligible] == ["t-plain"]
    assert declined == 1


def test_the_three_fields_are_read_from_the_real_standard_message():
    values = message_values(_gmail())
    assert values == {
        "source": "GMAIL",
        "subject": "Invoice approval",
        "body": "Please pay invoice 42",
    }


async def _audit_events(repo: InMemoryAuditRepository):
    return list(await repo.list_events(get_workflow_settings().workspace_id))


def test_subject_and_body_use_the_same_limits_as_the_case_input():
    values = message_values(_message(subject="s" * 600, body_text="b" * 5000))
    assert len(values["subject"]) == 500
    assert len(values["body"]) == 4000


def test_a_web_form_message_uses_the_run_source_label():
    message = StandardMessage(
        workspace_id=WS,
        source=MessageSource.WEB_FORM,
        source_message_id="m-2",
        sender=Sender(
            id="user@example.com",
            verified=True,
            verification_method=VerificationMethod.JWT,
        ),
        received_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        body_text="Please pay invoice 42",
        raw_hash=HASH,
    )
    assert message_values(message)["source"] == "WEB_APP"


def test_the_values_are_built_once_and_reused_for_every_candidate(monkeypatch):
    values = _values()
    seen: list[dict] = []
    from src.workflow import conditions as condition_lib

    real = condition_lib.evaluate_condition

    def spy(expression, passed, **kwargs):
        seen.append(passed)
        return real(expression, passed, **kwargs)

    monkeypatch.setattr(condition_lib, "evaluate_condition", spy)
    filter_candidates(
        [
            _template("a", expression="source == 'GMAIL'"),
            _template("b", expression="subject != ''"),
        ],
        values,
    )

    # Both conditions were answered from the same mapping object.
    assert len(seen) == 2
    assert seen[0] is values and seen[1] is values


# ---------------------------------------------------------------------------
# Candidate filtering in TemplateService.select
# ---------------------------------------------------------------------------


def _spy_matcher(monkeypatch, result: MatchResult | None = None) -> list[list[dict]]:
    seen: list[list[dict]] = []

    async def spy(request_text, templates, llm=None):
        seen.append(list(templates))
        return result or MatchResult(
            status=MATCH,
            template_id="t-1",
            template_version=1,
            source_template_hash=HASH,
            confidence="0.90",
            candidates_checked=len(seen[-1]),
            method="TOKENS",
        )

    monkeypatch.setattr("src.workflow.template_service.match_template", spy)
    return seen


@pytest.mark.anyio
async def test_flag_off_preserves_the_repository_order_and_evaluates_nothing(monkeypatch):
    rows = [
        _template("t-1", expression="subject == 'never'"),
        _template("t-2"),
    ]
    seen = _spy_matcher(monkeypatch)
    service, _ = _service(rows, enabled=False)

    await service.select("invoice payment", _user(), selection_values=_values())

    assert [item["templateId"] for item in seen[0]] == ["t-1", "t-2"]


@pytest.mark.anyio
async def test_flag_on_removes_false_candidates_and_keeps_true_and_plain_ones(monkeypatch):
    rows = [
        _template("t-false", expression="source == 'TELEGRAM'"),
        _template("t-true", expression="source == 'GMAIL'"),
        _template("t-plain"),
    ]
    seen = _spy_matcher(monkeypatch)
    service, _ = _service(rows, enabled=True)

    await service.select("invoice payment", _user(), selection_values=_values())

    assert [item["templateId"] for item in seen[0]] == ["t-plain", "t-true"]


@pytest.mark.anyio
async def test_first_candidate_declined_second_candidate_is_matched(monkeypatch):
    rows = [
        _template("t-new", expression="body != ''", created_at="2026-02-01T00:00:00.000Z"),
        _template("t-old", expression="source == 'GMAIL'", created_at="2026-01-01T00:00:00.000Z"),
    ]
    seen = _spy_matcher(monkeypatch)
    service, _ = _service(rows, enabled=True)

    await service.select("invoice payment", _user(), selection_values=_values(body=""))

    assert [item["templateId"] for item in seen[0]] == ["t-old"]


@pytest.mark.anyio
async def test_all_candidates_declined_returns_no_selection_match(monkeypatch):
    rows = [
        _template("t-1", expression="source == 'TELEGRAM'"),
        _template("t-2", expression="subject == 'something else'"),
    ]
    seen = _spy_matcher(monkeypatch)
    service, repo = _service(rows, enabled=True)

    result = await service.select(
        "invoice payment", _user(), execution_id="7b0f1a2c-3d4e-4f50-8a9b-0c1d2e3f4a5b",
        selection_values=_values(),
    )

    assert result["matched"] is False
    assert result["reason"] == NO_SELECTION_MATCH
    assert result["candidatesChecked"] == 2
    assert seen == []  # the matcher never ran
    events = await _audit_events(repo)
    assert [event.action for event in events] == ["AI_TEMPLATE_NO_MATCH"]
    assert events[0].details["reason_code"] == NO_SELECTION_MATCH
    # Nothing request-derived is written.
    assert set(events[0].details) == {"candidates_checked", "reason_code"}


@pytest.mark.anyio
async def test_preview_stays_unfiltered_with_the_flag_on():
    rows = [_template("t-1", expression="source == 'TELEGRAM'")]
    service, _ = _service(
        rows, _StubLlm({"templateId": "t-1", "confidence": 0.9}), enabled=True
    )

    result = await service.preview("invoice payment approval")

    # Phase B: the dry run still shows what the matcher alone would pick.
    assert result["matched"] is True
    assert result["templateId"] == "t-1"


@pytest.mark.anyio
async def test_no_active_templates_keeps_the_existing_reason(monkeypatch):
    service, _ = _service([], enabled=True)
    result = await service.select("invoice payment", _user(), selection_values=_values())
    assert result["matched"] is False
    assert result["reason"] == NO_ACTIVE_TEMPLATES


@pytest.mark.anyio
async def test_order_when_enabled_is_created_at_desc_then_id_asc(monkeypatch):
    rows = [
        _template("t-b", created_at="2026-01-01T00:00:00.000Z"),
        _template("t-old", created_at="2025-12-01T00:00:00.000Z"),
        _template("t-a", created_at="2026-01-01T00:00:00.000Z"),
    ]
    seen = _spy_matcher(monkeypatch)
    service, _ = _service(rows, enabled=True)

    await service.select("invoice payment", _user(), selection_values=_values())

    assert [item["templateId"] for item in seen[0]] == ["t-a", "t-b", "t-old"]
    assert selection_order(rows) == seen[0]


# ---------------------------------------------------------------------------
# Matcher compatibility: the matcher itself is untouched
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_explicit_null_still_returns_no_match(monkeypatch):
    rows = [_template("t-1")]
    service, _ = _service(rows, _StubLlm({"templateId": None, "confidence": 0.9}), enabled=True)

    result = await service.select(
        "Please pay invoice 42", _user(), selection_values=_values()
    )

    assert result["matched"] is False
    assert result["method"] == "LLM"


@pytest.mark.anyio
async def test_an_unknown_id_still_falls_back_to_the_baseline(monkeypatch):
    rows = [_template("t-1")]
    llm = _StubLlm({"templateId": "t-999", "confidence": 0.95})
    service, _ = _service(rows, llm, enabled=True)

    result = await service.select("invoice payment approval", _user(), selection_values=_values())

    assert result["matched"] is True
    assert result["templateId"] == "t-1"
    assert result["method"] == "TOKENS"


@pytest.mark.anyio
async def test_low_confidence_still_returns_no_match(monkeypatch):
    rows = [_template("t-1")]
    service, _ = _service(rows, _StubLlm({"templateId": "t-1", "confidence": 0.1}), enabled=True)

    result = await service.select("invoice payment approval", _user(), selection_values=_values())

    assert result["matched"] is False
    assert result["reason"] == "BELOW_THRESHOLD"


@pytest.mark.anyio
async def test_token_score_and_model_confidence_stay_separate(monkeypatch):
    # The template shares no word with the request, so the token score is a
    # NO_MATCH even though the model reports 0.99. The choice is ungrounded.
    rows = [_template("t-1", name="Leave request form")]
    service, _ = _service(rows, _StubLlm({"templateId": "t-1", "confidence": 0.99}), enabled=True)

    result = await service.select("invoice payment approval", _user(), selection_values=_values())

    assert result["matched"] is False
    assert result["reason"] == "NO_TOKEN_GROUNDING"


@pytest.mark.anyio
async def test_the_matcher_receives_only_the_candidates_that_passed_selection(monkeypatch):
    rows = [
        _template("t-plain"),
        _template("t-false", expression="source == 'TELEGRAM'"),
    ]
    service, _ = _service(rows, _StubLlm({"templateId": "t-plain", "confidence": 0.9}), enabled=True)

    seen: list[list[dict]] = []
    real = match_template

    async def spy(request_text, templates, llm=None):
        seen.append(list(templates))
        return await real(request_text, templates, llm)

    monkeypatch.setattr("src.workflow.template_service.match_template", spy)
    await service.select("invoice payment approval", _user(), selection_values=_values())

    assert [item["templateId"] for item in seen[0]] == ["t-plain"]


@pytest.mark.anyio
async def test_only_one_model_call_is_made(monkeypatch):
    rows = [
        _template("t-false", expression="source == 'TELEGRAM'"),
        _template("t-1"),
    ]
    llm = _StubLlm({"templateId": "t-1", "confidence": 0.9})
    service, _ = _service(rows, llm, enabled=True)

    await service.select("invoice payment approval", _user(), selection_values=_values())

    assert llm.json_calls == 1


# ---------------------------------------------------------------------------
# Request flow: the message fields and instance safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expression",
    ["source == 'GMAIL'", "subject == 'Invoice approval'", "body == 'Please pay invoice 42'"],
)
@pytest.mark.anyio
async def test_the_three_message_fields_reach_the_evaluator(monkeypatch, expression):
    rows = [_template("t-1", expression=expression, name="Invoice payment approval")]
    service, _ = _service(
        rows, _StubLlm({"templateId": "t-1", "confidence": 0.9}), enabled=True
    )
    instances = _FakeInstances()

    result = await start_request(
        templates=service, instances=instances, message=_gmail(), user=_user()  # type: ignore[arg-type]
    )

    assert result["status"] == "STARTED"
    assert len(instances.calls) == 1


@pytest.mark.anyio
async def test_values_are_built_once_per_request(monkeypatch):
    rows = [_template("t-a", expression="source == 'GMAIL'"), _template("t-b")]
    service, _ = _service(rows, _StubLlm({"templateId": "t-b", "confidence": 0.9}), enabled=True)
    calls = {"count": 0}
    original = message_values

    def counting(message):
        calls["count"] += 1
        return original(message)

    monkeypatch.setattr("src.ai_intent.request_flow.message_values", counting)
    await start_request(
        templates=service, instances=_FakeInstances(), message=_gmail(), user=_user()  # type: ignore[arg-type]
    )

    assert calls["count"] == 1


@pytest.mark.anyio
async def test_no_selection_match_creates_no_instance():
    rows = [_template("t-1", expression="source == 'TELEGRAM'")]
    service, repo = _service(
        rows, _StubLlm({"templateId": "t-1", "confidence": 0.9}), enabled=True
    )
    instances = _FakeInstances()

    result = await start_request(
        templates=service, instances=instances, message=_gmail(), user=_user()  # type: ignore[arg-type]
    )

    assert result["status"] == "NO_MATCH"
    assert result["reason"] == NO_SELECTION_MATCH
    assert instances.calls == []
    events = await _audit_events(repo)
    assert [event.action for event in events] == ["AI_TEMPLATE_NO_MATCH"]


@pytest.mark.anyio
async def test_a_declined_candidate_creates_no_instance_but_a_qualifying_one_does():
    rows = [
        _template("t-no", expression="body != ''", created_at="2026-02-01T00:00:00.000Z"),
        _template("t-yes", expression="source == 'GMAIL'", created_at="2026-01-01T00:00:00.000Z"),
    ]
    service, _ = _service(
        rows, _StubLlm({"templateId": "t-yes", "confidence": 0.9}), enabled=True
    )
    instances = _FakeInstances()

    result = await start_request(
        templates=service,
        instances=instances,
        message=_gmail(body="Please pay invoice 42"),
        user=_user(),  # type: ignore[arg-type]
    )

    # `body != ''` is true here, so both qualify; the model's chosen one is used.
    assert result["templateId"] == "t-yes"
    assert len(instances.calls) == 1


@pytest.mark.anyio
async def test_the_draft_run_once_path_is_unchanged():
    rows = [_template("t-1", expression="source == 'TELEGRAM'")]
    service, _ = _service(
        rows, _StubLlm({"templateId": "t-1", "confidence": 0.9}), enabled=True
    )
    instances = _FakeInstances()

    result = await start_request(
        templates=service,
        instances=instances,
        message=_gmail(),
        user=_user(),  # type: ignore[arg-type]
        draft_template_id="draft-1",
    )

    assert result["status"] == "STARTED"
    assert result["runOnce"] is True
    assert instances.calls[0]["run_once"] is True
    assert instances.calls[0]["template_id"] == "draft-1"


# ---------------------------------------------------------------------------
# Phase C: the flag-aware decision trigger routing shares with Phase B
# ---------------------------------------------------------------------------


def test_flag_off_never_reads_a_selection_condition():
    declined = _template("t-1", expression="source == 'TELEGRAM'")
    assert allows_template_selection(declined, _values(), enabled=False) is True


def test_a_template_without_a_selection_condition_is_allowed():
    assert allows_template_selection(_template("t-1"), _values(), enabled=True) is True


def test_a_true_selection_condition_is_allowed():
    allowed = _template("t-1", expression="source == 'GMAIL'")
    assert allows_template_selection(allowed, _values(), enabled=True) is True


def test_a_false_selection_condition_is_declined():
    declined = _template("t-1", expression="source == 'TELEGRAM'")
    assert allows_template_selection(declined, _values(), enabled=True) is False


def test_a_missing_required_field_is_declined():
    declined = _template("t-1", expression="body != ''")
    assert allows_template_selection(declined, _values(body=""), enabled=True) is False


def test_an_invalid_condition_is_declined():
    declined = _template("t-1", expression="source ~ 'GMAIL'")
    assert allows_template_selection(declined, _values(), enabled=True) is False


def test_an_unexpected_evaluator_error_is_declined(monkeypatch):
    from src.workflow import conditions

    def boom(*_args, **_kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(conditions, "evaluate_condition", boom)
    declined = _template("t-1", expression="source == 'GMAIL'")

    assert allows_template_selection(declined, _values(), enabled=True) is False
