"""Gmail DKIM/SPF evidence: header parsing, trust rules and ingress wiring."""

from __future__ import annotations

import base64
import json
from email.message import EmailMessage
from typing import Any
from uuid import UUID

import pytest

from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.ingress import sources
from src.ingress.config import IngressSettings, get_ingress_settings
from src.ingress.dispatcher import IngressDispatcher, sender_identities
from src.ingress.gmail_auth import evaluate_gmail_auth
from src.ingress.worker import build_ingress_runtime
from src.security.tokens import sha256_hex
from src.standardization.adapters.gmail import auth_header_values

WS = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"
OPERATOR_ID = "11111111-1111-4111-8111-111111111111"
SENDER = "finance@company.com"

PASS_HEADER = (
    "mx.google.com; dkim=pass header.i=@company.com header.d=company.com; "
    "spf=pass (google.com: domain of finance@company.com designates 1.2.3.4) "
    "smtp.mailfrom=company.com; dmarc=pass"
)


def _raw_message(
    *,
    sender: str = SENDER,
    auth_headers: list[str] | None = None,
) -> dict[str, Any]:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "ops@company.com"
    message["Subject"] = "Invoice approval"
    message["Date"] = "Mon, 30 Nov 2026 09:00:00 +0000"
    for value in auth_headers or []:
        message["Authentication-Results"] = value
    message.set_content("Please approve the invoice.")
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii").rstrip("=")
    return {"id": "msg-auth-1", "raw": raw}


def _full_message(headers: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "id": "msg-auth-2",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": SENDER},
                {"name": "Date", "value": "Mon, 30 Nov 2026 09:00:00 +0000"},
                *[{"name": name, "value": value} for name, value in headers],
            ],
            "body": {"data": base64.urlsafe_b64encode(b"hello").decode("ascii")},
        },
    }


def _operator() -> dict[str, Any]:
    return {
        "operator_id": OPERATOR_ID,
        "display_name": "Operator",
        "email": "operator@example.com",
        "role": "operator",
    }


def _template() -> dict[str, Any]:
    return {
        "templateId": "tpl-1",
        "name": "Invoice workflow",
        "version": 1,
        "isActive": True,
        "reviewStatus": "APPROVED",
        "steps": [
            {
                "id": "step-1",
                "name": "Start",
                "type": "trigger_email",
                "description": "",
                "config": {"senderScope": "ANY_WHITELISTED"},
            },
            {
                "id": "step-2",
                "name": "Review",
                "type": "review",
                "description": "",
                "config": {},
            },
        ],
    }


class _Starter:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"instanceId": f"run-{len(self.calls)}"}


class _AllowGate:
    """Gate stand-in: records that it was asked and allows the sender."""

    def __init__(self) -> None:
        self.calls = 0

    async def authorize(self, **kwargs: Any) -> None:
        self.calls += 1


def _dispatcher(
    *,
    audit: AuditService,
    starter: _Starter,
    gate: Any,
    auth_required: bool,
) -> IngressDispatcher:
    async def provider(_operator: dict[str, Any]) -> list[dict[str, Any]]:
        return [_template()]

    return IngressDispatcher(
        workspace_id=WS,
        gate=gate,
        templates=provider,
        start_workflow=starter,
        audit=audit,
        gmail_auth_required=auth_required,
    )


# ---------------------------------------------------------------------------
# Header order
# ---------------------------------------------------------------------------


def test_raw_message_keeps_all_authentication_results_in_order():
    raw = _raw_message(
        auth_headers=[
            "mx.google.com; dkim=pass header.d=company.com; spf=pass smtp.mailfrom=company.com",
            "evil.example; dkim=pass header.d=company.com; spf=pass smtp.mailfrom=company.com",
        ]
    )
    values = auth_header_values(raw)
    assert len(values) == 2
    assert values[0].startswith("mx.google.com;")
    assert values[1].startswith("evil.example;")


def test_full_payload_keeps_all_authentication_results_in_order():
    message = _full_message(
        [
            ("Authentication-Results", "mx.google.com; dkim=pass header.d=company.com; spf=pass smtp.mailfrom=company.com"),
            ("Authentication-Results", "evil.example; dkim=pass header.d=company.com; spf=pass smtp.mailfrom=company.com"),
        ]
    )
    values = auth_header_values(message)
    assert [value.split(";", 1)[0] for value in values] == ["mx.google.com", "evil.example"]


def test_missing_authentication_results_gives_empty_list():
    assert auth_header_values(_raw_message()) == []
    assert auth_header_values({}) == []


# ---------------------------------------------------------------------------
# Trust rules
# ---------------------------------------------------------------------------


def test_trusted_topmost_header_with_aligned_dkim_and_spf_passes():
    evidence = evaluate_gmail_auth(_raw_message(auth_headers=[PASS_HEADER]), from_addr=SENDER)
    assert evidence.ok is True
    assert evidence.reason_code == "DKIM_SPF_PASS"
    assert evidence.authserv == "mx.google.com"


def test_missing_header_fails_closed():
    evidence = evaluate_gmail_auth(_raw_message(), from_addr=SENDER)
    assert evidence.ok is False
    assert evidence.reason_code == "AUTH_RESULTS_MISSING"


def test_empty_authentication_results_header_fails_as_missing():
    raw = _raw_message(auth_headers=[""])
    assert auth_header_values(raw) == [""]
    evidence = evaluate_gmail_auth(raw, from_addr=SENDER)
    assert evidence.ok is False
    assert evidence.reason_code == "AUTH_RESULTS_MISSING"


    full = _full_message([("Authentication-Results", "")])
    evidence = evaluate_gmail_auth(full, from_addr=SENDER)
    assert evidence.ok is False
    assert evidence.reason_code == "AUTH_RESULTS_MISSING"


def test_untrusted_authserv_fails_closed():
    header = PASS_HEADER.replace("mx.google.com", "evil.example", 1)
    evidence = evaluate_gmail_auth(_raw_message(auth_headers=[header]), from_addr=SENDER)
    assert evidence.ok is False
    assert evidence.reason_code == "AUTH_RESULTS_UNTRUSTED"


def test_sender_supplied_header_below_topmost_cannot_turn_a_fail_into_pass():
    failing_top = (
        "mx.google.com; dkim=fail header.d=other.example; "
        "spf=fail smtp.mailfrom=other.example"
    )
    forged_below = (
        "mx.google.com; dkim=pass header.d=company.com; "
        "spf=pass smtp.mailfrom=company.com"
    )
    raw = _raw_message(auth_headers=[failing_top, forged_below])
    evidence = evaluate_gmail_auth(raw, from_addr=SENDER)
    assert evidence.ok is False
    assert evidence.reason_code == "DKIM_FAIL"


def test_unaligned_dkim_domain_fails():
    header = (
        "mx.google.com; dkim=pass header.d=other.example; "
        "spf=pass smtp.mailfrom=company.com"
    )
    evidence = evaluate_gmail_auth(_raw_message(auth_headers=[header]), from_addr=SENDER)
    assert evidence.ok is False
    assert evidence.reason_code == "DKIM_UNALIGNED"


def test_unaligned_spf_domain_fails():
    header = (
        "mx.google.com; dkim=pass header.d=company.com; "
        "spf=pass smtp.mailfrom=other.example"
    )
    evidence = evaluate_gmail_auth(_raw_message(auth_headers=[header]), from_addr=SENDER)
    assert evidence.ok is False
    assert evidence.reason_code == "SPF_UNALIGNED"


# ---------------------------------------------------------------------------
# Dispatcher wiring
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_required_gmail_auth_blocks_missing_header_before_the_gate_and_starts_nothing():
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    starter = _Starter()
    gate = _AllowGate()
    dispatcher = _dispatcher(audit=service, starter=starter, gate=gate, auth_required=True)

    outcome = await dispatcher.handle(
        channel="GMAIL",
        raw=_raw_message(auth_headers=[]),
        operator=_operator(),
    )

    assert outcome.blocked is True
    assert outcome.reason == "BLOCKED_DKIM_SPF_FAILED"
    assert starter.calls == []
    assert gate.calls == 0
    events = await repository.list_events(UUID(WS))
    rejected = next(e for e in events if e.action == "INGRESS_REJECTED_DKIM_FAIL")
    assert rejected.details["channel"] == "GMAIL"
    assert rejected.details["reason_code"] == "AUTH_RESULTS_MISSING"
    assert rejected.details["identifier_hash"] == sha256_hex(SENDER)
    assert SENDER not in json.dumps(rejected.details)


@pytest.mark.anyio
async def test_required_gmail_auth_allows_a_verified_sender_and_starts_mail_workflow():
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    starter = _Starter()
    gate = _AllowGate()
    dispatcher = _dispatcher(audit=service, starter=starter, gate=gate, auth_required=True)

    outcome = await dispatcher.handle(
        channel="GMAIL",
        raw=_raw_message(auth_headers=[PASS_HEADER]),
        operator=_operator(),
    )

    assert outcome.blocked is False
    assert outcome.triggered == ["tpl-1"]
    assert len(starter.calls) == 1
    assert gate.calls == 1
    events = await repository.list_events(UUID(WS))
    assert "INGRESS_REJECTED_DKIM_FAIL" not in [e.action for e in events]


@pytest.mark.anyio
async def test_required_gmail_auth_blocks_failed_topmost_header_despite_forged_header_below():
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    starter = _Starter()
    dispatcher = _dispatcher(
        audit=service, starter=starter, gate=_AllowGate(), auth_required=True
    )

    raw = _raw_message(
        auth_headers=[
            "mx.google.com; dkim=fail header.d=company.com; spf=fail smtp.mailfrom=company.com",
            PASS_HEADER,
        ]
    )
    outcome = await dispatcher.handle(channel="GMAIL", raw=raw, operator=_operator())

    assert outcome.blocked is True
    assert outcome.reason == "BLOCKED_DKIM_SPF_FAILED"
    assert starter.calls == []
    events = await repository.list_events(UUID(WS))
    rejected = next(e for e in events if e.action == "INGRESS_REJECTED_DKIM_FAIL")
    assert rejected.details["reason_code"] == "DKIM_FAIL"


@pytest.mark.anyio
async def test_gmail_auth_check_is_off_by_default():
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    starter = _Starter()
    dispatcher = _dispatcher(
        audit=service, starter=starter, gate=_AllowGate(), auth_required=False
    )

    outcome = await dispatcher.handle(
        channel="GMAIL",
        raw=_raw_message(auth_headers=[]),
        operator=_operator(),
    )

    assert outcome.blocked is False
    assert outcome.triggered == ["tpl-1"]
    events = await repository.list_events(UUID(WS))
    assert "INGRESS_REJECTED_DKIM_FAIL" not in [e.action for e in events]


@pytest.mark.anyio
async def test_required_gmail_auth_rejects_unconfirmed_sender_without_calling_whitelist_gate():
    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    gate = _AllowGate()
    dispatcher = _dispatcher(
        audit=service, starter=_Starter(), gate=gate, auth_required=True
    )

    outcome = await dispatcher.handle(
        channel="GMAIL",
        raw=_raw_message(auth_headers=["mx.google.com; dkim=pass header.d=other.example; spf=pass smtp.mailfrom=company.com"]),
        operator=_operator(),
    )

    assert outcome.blocked is True
    assert gate.calls == 0


class _FetchImap:
    """Minimal IMAP_SSL stand-in so the real fetch path parses a real message."""

    raw_bytes: bytes = b""

    def __init__(self, host: str, port: int, timeout: float | None = None) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        return ("OK", [b"logged in"])

    def select(self, mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        return ("OK", [b"1"])

    def response(self, key: str) -> tuple[str, list[bytes]]:
        return (key, [b"7"])

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        if command == "search":
            return ("OK", [b"43"])
        body = self.raw_bytes
        return ("OK", [(b"1 (BODY[] {%d}" % len(body), body), b")"])

    def logout(self) -> tuple[str, list[bytes]]:
        return ("BYE", [b"bye"])

    def shutdown(self) -> None:
        pass


def _raw_bytes(message: dict[str, Any]) -> bytes:
    encoded = message["raw"]
    return base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))


async def _fetched_gmail(auth_headers: list[str]) -> dict[str, Any]:
    _FetchImap.raw_bytes = _raw_bytes(_raw_message(auth_headers=auth_headers))
    import imaplib

    original = imaplib.IMAP4_SSL
    imaplib.IMAP4_SSL = _FetchImap  # type: ignore[assignment]
    try:
        secret = json.dumps(
            {"email": "ops@example.com", "app_password": "abcd efgh ijkl mnop"}
        )
        page = await sources.fetch_gmail_messages(
            secret=secret,
            last_uid=42,
            host="imap.gmail.com",
            port=993,
            limit=20,
        )
    finally:
        imaplib.IMAP4_SSL = original  # type: ignore[assignment]
    assert len(page) == 1
    uid, raw = page[0]
    assert uid == 43
    return raw


@pytest.mark.anyio
async def test_real_fetch_and_sender_identities_with_gmail_auth_required():
    raw = await _fetched_gmail([PASS_HEADER])
    assert sender_identities("GMAIL", raw) == (SENDER,)

    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    starter = _Starter()
    gate = _AllowGate()
    dispatcher = _dispatcher(audit=service, starter=starter, gate=gate, auth_required=True)

    outcome = await dispatcher.handle(
        channel="GMAIL", raw=raw, operator=_operator()
    )

    assert outcome.blocked is False
    assert outcome.triggered == ["tpl-1"]
    assert len(starter.calls) == 1
    assert gate.calls == 1


@pytest.mark.anyio
async def test_real_fetch_without_auth_header_is_blocked_when_required():
    raw = await _fetched_gmail([])
    assert sender_identities("GMAIL", raw) == (SENDER,)

    repository = InMemoryAuditRepository()
    service = AuditService(repository)
    starter = _Starter()
    gate = _AllowGate()
    dispatcher = _dispatcher(audit=service, starter=starter, gate=gate, auth_required=True)

    outcome = await dispatcher.handle(
        channel="GMAIL", raw=raw, operator=_operator()
    )

    assert outcome.blocked is True
    assert outcome.reason == "BLOCKED_DKIM_SPF_FAILED"
    assert starter.calls == []
    assert gate.calls == 0


def test_ingress_settings_reads_gmail_auth_required(monkeypatch):
    monkeypatch.setenv("INGRESS_GMAIL_AUTH_REQUIRED", "true")
    get_ingress_settings.cache_clear()
    try:
        assert get_ingress_settings().gmail_auth_required is True
    finally:
        monkeypatch.delenv("INGRESS_GMAIL_AUTH_REQUIRED", raising=False)
        get_ingress_settings.cache_clear()


def test_build_ingress_runtime_passes_gmail_auth_required_to_dispatcher():
    settings = IngressSettings(
        enabled=False,
        telegram_interval_seconds=3,
        gmail_interval_seconds=30,
        batch_size=20,
        imap_host="imap.gmail.com",
        imap_port=993,
        gmail_auth_required=True,
    )
    runtime = build_ingress_runtime(
        database=object(),
        vault=object(),
        audit=AuditService(InMemoryAuditRepository()),
        templates=lambda operator: None,
        start_workflow=lambda **kwargs: None,
        workspace_id=WS,
        settings=settings,
    )
    assert runtime.dispatcher._gmail_auth_required is True
