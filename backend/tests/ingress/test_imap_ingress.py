"""IMAP receiving: connection, cursor safety and audit coverage.

`imaplib` is replaced by an in-memory fake, so no network and no mailbox is
touched. Audit assertions use the real AuditService + InMemoryAuditRepository,
so a missing catalogue action or leaked PII fails here.
"""

from __future__ import annotations

import base64
import imaplib
import json
import logging
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Any
from uuid import UUID, uuid4

import pytest

from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.ingress import sources
from src.ingress.config import IngressSettings
from src.ingress.dispatcher import IngressDispatcher
from src.ingress.sources import ImapError
from src.ingress.worker import IngressRuntime, _gmail_cycle
from src.security.tokens import sha256_hex
from src.security.whitelist import IngressGate

WS = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"
OPERATOR_ID = "11111111-1111-4111-8111-111111111111"
OTHER_ID = "22222222-2222-4222-8222-222222222222"
SENDER = "finance@company.com"
SUBJECT = "Invoice approval"
BODY = "Please approve the invoice."
PASSWORD = "abcdefghijklmnop"

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def _rfc822(sender: str = SENDER) -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "ops@company.com"
    message["Subject"] = SUBJECT
    message["Date"] = "Mon, 30 Nov 2026 09:00:00 +0000"
    message.set_content(BODY)
    return message.as_bytes()


def _gmail_message(sender: str = SENDER) -> dict[str, Any]:
    raw = base64.urlsafe_b64encode(_rfc822(sender)).decode("ascii").rstrip("=")
    return {"id": "imap:43", "raw": raw}


class FakeImap:
    """Enough of `imaplib.IMAP4_SSL` for the receive path."""

    instances: list["FakeImap"] = []
    uids: list[int] = []
    bodies: dict[int, bytes] = {}
    failing_uids: set[int] = set()
    login_error: Exception | None = None
    fetch_error: Exception | None = None

    def __init__(self, host: str, port: int, timeout: float | None = None) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.credentials: tuple[str, str] | None = None
        self.selected: str | None = None
        self.commands: list[tuple[str, tuple[Any, ...]]] = []
        self.logged_out = False
        self.shutdown_called = False
        FakeImap.instances.append(self)

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        if FakeImap.login_error is not None:
            raise FakeImap.login_error
        self.credentials = (user, password)
        return ("OK", [b"logged in"])

    def select(self, mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.selected = mailbox
        return ("OK", [b"1"])

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        self.commands.append((command, args))
        if command == "search":
            return ("OK", [b" ".join(str(uid).encode() for uid in FakeImap.uids)])
        uid = int(args[0])
        if FakeImap.fetch_error is not None and uid not in FakeImap.bodies:
            raise FakeImap.fetch_error
        if uid in FakeImap.failing_uids:
            raise OSError("connection reset by peer")
        body = FakeImap.bodies.get(uid)
        if body is None:
            return ("OK", [None])
        return ("OK", [(b"1 (BODY[] {%d}" % len(body), body), b")"])

    def logout(self) -> tuple[str, list[bytes]]:
        self.logged_out = True
        return ("BYE", [b"bye"])

    def shutdown(self) -> None:
        self.shutdown_called = True


@pytest.fixture
def fake_imap(monkeypatch) -> type[FakeImap]:
    FakeImap.instances = []
    FakeImap.uids = []
    FakeImap.bodies = {}
    FakeImap.failing_uids = set()
    FakeImap.login_error = None
    FakeImap.fetch_error = None
    monkeypatch.setattr(sources.imaplib, "IMAP4_SSL", FakeImap)
    return FakeImap


def _secret(email: str = "Ops@Example.com", password: str = "abcd efgh ijkl mnop") -> str:
    return json.dumps({"email": email, "app_password": password})


def _operator(operator_id: str = OPERATOR_ID) -> dict[str, Any]:
    return {
        "operator_id": operator_id,
        "display_name": "Operator",
        "email": "operator@example.com",
        "role": "operator",
    }


class FakeVault:
    def __init__(self, secrets: dict[str, Any]) -> None:
        self.secrets = secrets

    async def decrypt_secret(self, operator_id: str, provider: str):
        value = self.secrets.get(operator_id)
        if isinstance(value, Exception):
            raise value
        return value


class Cursors:
    def __init__(self, values: dict[tuple[str, str], int] | None = None) -> None:
        self.values = dict(values or {})
        self.health: list[tuple[str, str, str]] = []

    async def get(self, operator_id: str, channel: str, account_key: str = "") -> int:
        return self.values.get((operator_id, channel), 0)

    async def set(
        self, operator_id: str, channel: str, value: int, account_key: str = ""
    ) -> None:
        self.values[(operator_id, channel)] = value

    async def adopt_legacy(
        self, operator_id: str, channel: str, account_key: str
    ) -> int:
        return self.values.get((operator_id, channel), 0)

    async def record_health(
        self,
        operator_id: str,
        channel: str,
        account_key: str,
        *,
        status: str,
        error_code: str | None = None,
        polled: bool = False,
    ) -> None:
        self.health.append((operator_id, channel, status))


class Operators:
    def __init__(self, operators: list[dict[str, Any]]) -> None:
        self.operators = operators

    async def operators_for(self, channel: str) -> list[dict[str, Any]]:
        return list(self.operators)


class FakeWhitelistStore:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = list(rows or [])

    async def matching_rules(self, workspace_id: str, operator_id: str, channel: str):
        return [
            row
            for row in self.rows
            if row["workspace_id"] == workspace_id
            and row["channel"] == channel
            and (
                row["scope"] == "WORKSPACE"
                or (row["scope"] == "PERSONAL" and row["operator_id"] == operator_id)
            )
        ]

    async def get(self, entry_id: str, workspace_id: str):
        return None


def _row(value: str = SENDER) -> dict[str, Any]:
    return {
        "id": uuid4(),
        "workspace_id": WS,
        "scope": "WORKSPACE",
        "operator_id": None,
        "channel": "GMAIL",
        "match_type": "EXACT",
        "identifier_value": value,
        "identifier_hash": sha256_hex(value),
        "label": None,
        "created_by": OPERATOR_ID,
        "created_at": datetime.now(timezone.utc),
    }


class Starter:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"instanceId": "run-1"}


async def _no_templates(operator: dict[str, Any]) -> list[dict[str, Any]]:
    return []


def _runtime(
    *,
    dispatcher: Any,
    cursors: Cursors,
    operators: list[dict[str, Any]] | None = None,
    secrets: dict[str, Any] | None = None,
    audit: Any = None,
) -> IngressRuntime:
    return IngressRuntime(
        workspace_id=WS,
        settings=IngressSettings(True, 3, 30, 20, "imap.gmail.com", 993, 12),
        vault=FakeVault(
            secrets
            if secrets is not None
            else {OPERATOR_ID: _secret(), OTHER_ID: _secret("other@example.com")}
        ),
        dispatcher=dispatcher,
        templates=_no_templates,
        cursors=cursors,
        operators=Operators(operators or [_operator()]),
        audit=audit,
    )


# ---------------------------------------------------------------------------
# Connection and credential handling
# ---------------------------------------------------------------------------


async def test_latest_uid_uses_the_vault_secret_with_ssl_and_closes(fake_imap):
    FakeImap.uids = [3, 7, 5]

    uid = await sources.gmail_latest_uid(
        secret=_secret(), host="imap.gmail.com", port=993, timeout=12
    )

    assert uid == 7
    (client,) = FakeImap.instances
    assert (client.host, client.port, client.timeout) == ("imap.gmail.com", 993, 12.0)
    # Lower-cased address, App Password with the display spaces removed.
    assert client.credentials == ("ops@example.com", PASSWORD)
    assert client.selected == "INBOX"
    assert client.logged_out is True


async def test_fetch_reads_only_new_uids_without_marking_them_seen(fake_imap):
    FakeImap.uids = [4, 5, 6]
    FakeImap.bodies = {5: _rfc822(), 6: _rfc822()}

    messages = await sources.fetch_gmail_messages(
        secret=_secret(), last_uid=4, host="imap.gmail.com", port=993, limit=20
    )

    assert [uid for uid, _ in messages] == [5, 6]
    (client,) = FakeImap.instances
    fetch_commands = [args for command, args in client.commands if command == "fetch"]
    assert fetch_commands == [("5", "(BODY.PEEK[])"), ("6", "(BODY.PEEK[])")]
    assert client.logged_out is True
    raw = base64.urlsafe_b64decode(messages[0][1]["raw"] + "===")
    assert b"Invoice approval" in raw


async def test_a_failed_fetch_stops_the_page_and_keeps_the_earlier_messages(fake_imap):
    FakeImap.uids = [5, 6, 7]
    FakeImap.bodies = {5: _rfc822(), 6: _rfc822(), 7: _rfc822()}
    FakeImap.failing_uids = {6}

    messages = await sources.fetch_gmail_messages(
        secret=_secret(), last_uid=4, host="imap.gmail.com", port=993, limit=20
    )

    # 6 is retried next cycle: the cursor can only reach 5.
    assert [uid for uid, _ in messages] == [5]
    assert FakeImap.instances[0].logged_out is True


async def test_a_refused_login_raises_a_code_and_closes_the_connection(fake_imap):
    FakeImap.login_error = imaplib.IMAP4.error(
        "BAD [AUTHENTICATIONFAILED] Invalid credentials for ops@example.com"
    )

    with pytest.raises(ImapError) as raised:
        await sources.gmail_latest_uid(secret=_secret(), host="imap.gmail.com", port=993)

    assert raised.value.code == sources.IMAP_AUTH_FAILED
    # The server reply can echo the mailbox; only the code leaves the function.
    assert "ops@example.com" not in str(raised.value)
    assert PASSWORD not in str(raised.value)
    assert FakeImap.instances[0].logged_out is True


async def test_a_timeout_is_reported_as_a_timeout_code(fake_imap):
    FakeImap.login_error = TimeoutError("timed out")

    with pytest.raises(ImapError) as raised:
        await sources.gmail_latest_uid(secret=_secret(), host="imap.gmail.com", port=993)

    assert raised.value.code == sources.IMAP_TIMEOUT


async def test_an_unusable_secret_never_opens_a_connection(fake_imap):
    with pytest.raises(ImapError) as raised:
        await sources.gmail_latest_uid(secret="not-json", host="imap.gmail.com", port=993)

    assert raised.value.code == sources.IMAP_CREDENTIAL_INVALID
    assert FakeImap.instances == []


# ---------------------------------------------------------------------------
# Worker: cursors and audit on the failure paths
# ---------------------------------------------------------------------------


class RecordingDispatcher:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def handle(
        self,
        *,
        channel: str,
        raw: dict[str, Any],
        operator: dict[str, Any],
        templates=None,
        claim_id: str | None = None,
    ):
        self.messages.append(raw)
        return None


async def test_a_failed_poll_keeps_the_cursor_and_writes_a_safe_audit_line(
    monkeypatch, caplog
):
    async def failing_fetch(**kwargs: Any):
        raise ImapError(sources.IMAP_TIMEOUT)

    monkeypatch.setattr("src.ingress.worker.fetch_gmail_messages", failing_fetch)
    dispatcher = RecordingDispatcher()
    cursors = Cursors({(OPERATOR_ID, "GMAIL"): 10})

    with caplog.at_level(logging.WARNING):
        await _gmail_cycle(_runtime(dispatcher=dispatcher, cursors=cursors))

    assert cursors.values[(OPERATOR_ID, "GMAIL")] == 10
    assert dispatcher.messages == []
    assert "action=INGRESS_POLL_FAILED" in caplog.text
    assert "IMAP_TIMEOUT" in caplog.text
    assert SENDER not in caplog.text
    assert PASSWORD not in caplog.text


async def test_a_failed_credential_is_audited_and_does_not_stop_the_next_operator(
    monkeypatch, caplog
):
    async def fake_fetch(**kwargs: Any):
        return [(43, _gmail_message())]

    monkeypatch.setattr("src.ingress.worker.fetch_gmail_messages", fake_fetch)
    dispatcher = RecordingDispatcher()
    runtime = _runtime(
        dispatcher=dispatcher,
        cursors=Cursors({(OPERATOR_ID, "GMAIL"): 10, (OTHER_ID, "GMAIL"): 10}),
        operators=[_operator(OPERATOR_ID), _operator(OTHER_ID)],
        secrets={OPERATOR_ID: RuntimeError("vault unavailable"), OTHER_ID: _secret()},
    )

    with caplog.at_level(logging.WARNING):
        await _gmail_cycle(runtime)

    # The healthy operator still read its page.
    assert len(dispatcher.messages) == 1
    assert "CREDENTIAL_UNAVAILABLE" in caplog.text
    assert "vault unavailable" not in caplog.text


async def test_a_failed_baseline_is_audited_and_sets_no_cursor(monkeypatch, caplog):
    async def failing_latest(**kwargs: Any):
        raise ImapError(sources.IMAP_CONNECT_FAILED)

    monkeypatch.setattr("src.ingress.worker.gmail_latest_uid", failing_latest)
    cursors = Cursors()

    with caplog.at_level(logging.WARNING):
        await _gmail_cycle(_runtime(dispatcher=RecordingDispatcher(), cursors=cursors))

    assert cursors.values == {}
    assert "IMAP_CONNECT_FAILED" in caplog.text


async def test_a_failed_poll_is_persisted_in_the_audit_trail(monkeypatch, caplog):
    async def failing_fetch(**kwargs: Any):
        raise ImapError(sources.IMAP_TIMEOUT)

    monkeypatch.setattr("src.ingress.worker.fetch_gmail_messages", failing_fetch)
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    cursors = Cursors({(OPERATOR_ID, "GMAIL"): 10})

    with caplog.at_level(logging.WARNING):
        await _gmail_cycle(
            _runtime(dispatcher=RecordingDispatcher(), cursors=cursors, audit=service)
        )

    events = await repository.list_events(UUID(WS))
    assert [event.action for event in events] == ["INGRESS_POLL_FAILED"]
    event = events[0]
    assert event.details == {"channel": "GMAIL", "error_code": "IMAP_TIMEOUT"}
    assert event.outcome.value == "FAILURE"
    assert event.actor_id == OPERATOR_ID
    # Catalogued now: the pending-mapping fallback must not fire.
    assert "audit.mapping_pending" not in caplog.text
    assert cursors.values[(OPERATOR_ID, "GMAIL")] == 10


class _ScriptedFetch:
    """Each call takes the next outcome: an ImapError code, or [] for a good poll."""

    def __init__(self, *outcomes: str | list) -> None:
        self.outcomes = list(outcomes)

    async def __call__(self, **kwargs: Any):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, str):
            raise ImapError(outcome)
        return outcome


async def _poll_failures_after(monkeypatch, *outcomes: str | list) -> list:
    monkeypatch.setattr("src.ingress.worker.fetch_gmail_messages", _ScriptedFetch(*outcomes))
    repository = InMemoryAuditRepository()
    runtime = _runtime(
        dispatcher=RecordingDispatcher(),
        cursors=Cursors({(OPERATOR_ID, "GMAIL"): 10}),
        audit=AuditService(repository),
    )
    for _ in outcomes:
        await _gmail_cycle(runtime)
    events = await repository.list_events(UUID(WS))
    return [e.details["error_code"] for e in events if e.action == "INGRESS_POLL_FAILED"]


async def test_the_same_failure_every_cycle_is_audited_once(monkeypatch):
    codes = await _poll_failures_after(
        monkeypatch, sources.IMAP_AUTH_FAILED, sources.IMAP_AUTH_FAILED, sources.IMAP_AUTH_FAILED
    )
    assert codes == [sources.IMAP_AUTH_FAILED]


async def test_a_different_failure_is_a_new_state_and_is_audited(monkeypatch):
    codes = await _poll_failures_after(
        monkeypatch, sources.IMAP_TIMEOUT, sources.IMAP_TIMEOUT, sources.IMAP_AUTH_FAILED
    )
    assert codes == [sources.IMAP_TIMEOUT, sources.IMAP_AUTH_FAILED]


async def test_a_failure_after_recovery_is_audited_again(monkeypatch):
    codes = await _poll_failures_after(
        monkeypatch, sources.IMAP_TIMEOUT, [], sources.IMAP_TIMEOUT
    )
    assert codes == [sources.IMAP_TIMEOUT, sources.IMAP_TIMEOUT]


class _FlakyAudit:
    """Fails the first write, then records into the real service."""

    def __init__(self, service: AuditService) -> None:
        self.service = service
        self.calls = 0

    async def log_event(self, **kwargs: Any) -> None:
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("audit store unavailable")
        await self.service.log_event(**kwargs)


async def test_a_failed_audit_write_is_retried_on_the_next_cycle(monkeypatch):
    monkeypatch.setattr(
        "src.ingress.worker.fetch_gmail_messages",
        _ScriptedFetch(sources.IMAP_TIMEOUT, sources.IMAP_TIMEOUT),
    )
    repository = InMemoryAuditRepository()
    runtime = _runtime(
        dispatcher=RecordingDispatcher(),
        cursors=Cursors({(OPERATOR_ID, "GMAIL"): 10}),
        audit=_FlakyAudit(AuditService(repository)),
    )

    await _gmail_cycle(runtime)  # the audit write fails: nothing remembered
    await _gmail_cycle(runtime)  # same failure, so it is recorded now

    events = await repository.list_events(UUID(WS))
    assert [e.action for e in events] == ["INGRESS_POLL_FAILED"]


# ---------------------------------------------------------------------------
# End-to-end: intake, standardisation and gate decisions reach the audit log
# ---------------------------------------------------------------------------


async def test_a_gmail_page_reaches_the_audit_trail_without_raw_pii(monkeypatch):
    async def fake_fetch(**kwargs: Any):
        return [(43, _gmail_message())]

    monkeypatch.setattr("src.ingress.worker.fetch_gmail_messages", fake_fetch)
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    starter = Starter()
    dispatcher = IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(FakeWhitelistStore([_row()]), audit=service, workspace_id=WS),
        templates=_no_templates,
        start_workflow=starter,
        audit=service,
    )
    cursors = Cursors({(OPERATOR_ID, "GMAIL"): 42})

    await _gmail_cycle(
        _runtime(dispatcher=dispatcher, cursors=cursors, audit=service)
    )

    events = await repository.list_events(UUID(WS))
    actions = [event.action for event in events]
    assert actions.index("JOB_RECEIVED") < actions.index("MESSAGE_STANDARDIZED")
    assert cursors.values[(OPERATOR_ID, "GMAIL")] == 43

    received = next(e for e in events if e.action == "JOB_RECEIVED")
    standardized = next(e for e in events if e.action == "MESSAGE_STANDARDIZED")
    assert received.source.value == "GMAIL"
    assert received.details["identifier_hash"] == sha256_hex(SENDER)
    assert received.details["request_ref"] == standardized.details["request_ref"]

    dumped = json.dumps([event.details for event in events])
    for secret in (SENDER, SUBJECT, BODY, PASSWORD):
        assert secret not in dumped


async def test_an_unlisted_sender_is_rejected_and_cursored_past(monkeypatch):
    async def fake_fetch(**kwargs: Any):
        return [(43, _gmail_message())]

    monkeypatch.setattr("src.ingress.worker.fetch_gmail_messages", fake_fetch)
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    starter = Starter()
    dispatcher = IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(FakeWhitelistStore([]), audit=service, workspace_id=WS),
        templates=_no_templates,
        start_workflow=starter,
        audit=service,
    )
    cursors = Cursors({(OPERATOR_ID, "GMAIL"): 42})

    await _gmail_cycle(
        _runtime(dispatcher=dispatcher, cursors=cursors, audit=service)
    )

    assert starter.calls == []
    assert cursors.values[(OPERATOR_ID, "GMAIL")] == 43
    events = await repository.list_events(UUID(WS))
    rejected = next(e for e in events if e.action == "INGRESS_REJECTED_NOT_WHITELISTED")
    assert rejected.details["reason_code"] == "BLOCKED_NOT_WHITELISTED"
    assert SENDER not in json.dumps(rejected.details)


async def test_a_message_with_no_readable_sender_is_rejected_and_skipped(monkeypatch):
    async def fake_fetch(**kwargs: Any):
        # No RFC 822 body at all: the Gmail adapter cannot read a sender.
        return [(43, {"id": "imap:43", "raw": ""})]

    monkeypatch.setattr("src.ingress.worker.fetch_gmail_messages", fake_fetch)
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    dispatcher = IngressDispatcher(
        workspace_id=WS,
        gate=IngressGate(FakeWhitelistStore([_row()]), audit=service, workspace_id=WS),
        templates=_no_templates,
        start_workflow=Starter(),
        audit=service,
    )
    cursors = Cursors({(OPERATOR_ID, "GMAIL"): 42})

    await _gmail_cycle(
        _runtime(dispatcher=dispatcher, cursors=cursors, audit=service)
    )

    # No readable sender still goes through the gate, so the block is the
    # catalogued rejection with reason BLOCKED_INVALID_SENDER — never a silent
    # accept, and never a workflow start.
    events = await repository.list_events(UUID(WS))
    rejected = next(e for e in events if e.action == "INGRESS_REJECTED_NOT_WHITELISTED")
    assert rejected.details["reason_code"] == "BLOCKED_INVALID_SENDER"
    assert rejected.details["channel"] == "GMAIL"
    assert SENDER not in json.dumps(rejected.details)
    # A message that can never parse must not block the mailbox forever.
    assert cursors.values[(OPERATOR_ID, "GMAIL")] == 43
