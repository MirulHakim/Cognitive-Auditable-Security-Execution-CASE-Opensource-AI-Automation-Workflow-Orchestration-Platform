"""CASE — provider failures carry a retry/uncertain classification.

The provider calls are mocked at the module boundary (aiosmtplib for Gmail,
httpx for Telegram), so nothing leaves the machine. Neither provider supports
a client idempotency key, so a failure that may have been accepted must be
reported as `may_have_sent`.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from src.integrations import DeliveryError, DeliveryService

pytestmark = pytest.mark.anyio

GMAIL_SECRET = '{"app_password": "abcdefghijklmnop", "email": "sender@gmail.com"}'


class _Vault:
    def __init__(self, secret: str) -> None:
        self.secret = secret

    async def decrypt_secret(self, operator_id: str, provider: str) -> str | None:
        return self.secret


class _SmtpBase:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def quit(self) -> None:
        return None


class _SmtpConnectFails(_SmtpBase):
    async def connect(self) -> None:
        raise RuntimeError("connection refused")


class _SmtpSendFails(_SmtpBase):
    async def connect(self) -> None:
        return None

    async def login(self, username: str, password: str) -> None:
        return None

    async def send_message(self, message: Any) -> None:
        raise RuntimeError("connection lost after submission")


async def test_a_gmail_signin_failure_is_retryable_and_not_sent(monkeypatch) -> None:
    monkeypatch.setattr("aiosmtplib.SMTP", _SmtpConnectFails)
    service = DeliveryService(_Vault(GMAIL_SECRET))

    with pytest.raises(DeliveryError) as refused:
        await service.deliver(
            provider="gmail", operator_id="op-1", recipient="a@example.com", body="b"
        )

    assert refused.value.code == "GMAIL_SIGNIN_FAILED"
    assert refused.value.retryable is True
    assert refused.value.may_have_sent is False


async def test_a_gmail_send_failure_may_have_been_accepted(monkeypatch) -> None:
    monkeypatch.setattr("aiosmtplib.SMTP", _SmtpSendFails)
    service = DeliveryService(_Vault(GMAIL_SECRET))

    with pytest.raises(DeliveryError) as refused:
        await service.deliver(
            provider="gmail", operator_id="op-1", recipient="a@example.com", body="b"
        )

    assert refused.value.code == "GMAIL_DELIVERY_FAILED"
    assert refused.value.retryable is True
    assert refused.value.may_have_sent is True


class _HttpNoConnection:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def __aenter__(self) -> "_HttpNoConnection":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def post(self, url: str, **kwargs: Any) -> Any:
        raise httpx.ConnectError("telegram unreachable")


class _HttpMessageOkDocumentFails:
    posts = 0

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def __aenter__(self) -> "_HttpMessageOkDocumentFails":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def post(self, url: str, **kwargs: Any) -> Any:
        _HttpMessageOkDocumentFails.posts += 1
        if _HttpMessageOkDocumentFails.posts > 1:
            raise RuntimeError("connection lost after the message")
        return _Response({"ok": True})


class _Response:
    status_code = 200

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


async def test_a_telegram_connection_failure_is_not_sent(monkeypatch) -> None:
    monkeypatch.setattr("httpx.AsyncClient", _HttpNoConnection)
    service = DeliveryService(_Vault("123456:abcdefghij"))

    with pytest.raises(DeliveryError) as refused:
        await service.deliver(
            provider="telegram", operator_id="op-1", recipient="-1", body="x"
        )

    assert refused.value.code == "TELEGRAM_DELIVERY_FAILED"
    assert refused.value.retryable is True
    assert refused.value.may_have_sent is False


async def test_a_telegram_caption_document_connect_failure_is_not_sent(
    monkeypatch,
) -> None:
    monkeypatch.setattr("httpx.AsyncClient", _HttpNoConnection)
    service = DeliveryService(_Vault("123456:abcdefghij"))

    with pytest.raises(DeliveryError) as refused:
        await service.deliver(
            provider="telegram",
            operator_id="op-1",
            recipient="-1",
            body="x",
            attachments=[("report.pdf", "application/pdf", b"%PDF-1.4")],
        )

    assert refused.value.code == "TELEGRAM_DELIVERY_FAILED"
    assert refused.value.retryable is True
    assert refused.value.may_have_sent is False


class _HttpTimeout:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def __aenter__(self) -> "_HttpTimeout":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def post(self, url: str, **kwargs: Any) -> Any:
        raise RuntimeError("timeout after request left the machine")


async def test_a_telegram_caption_document_timeout_is_uncertain(monkeypatch) -> None:
    monkeypatch.setattr("httpx.AsyncClient", _HttpTimeout)
    service = DeliveryService(_Vault("123456:abcdefghij"))

    with pytest.raises(DeliveryError) as refused:
        await service.deliver(
            provider="telegram",
            operator_id="op-1",
            recipient="-1",
            body="x",
            attachments=[("report.pdf", "application/pdf", b"%PDF-1.4")],
        )

    assert refused.value.code == "TELEGRAM_DELIVERY_FAILED"
    assert refused.value.retryable is True
    assert refused.value.may_have_sent is True


async def test_a_telegram_document_failure_after_the_first_document_is_uncertain(
    monkeypatch,
) -> None:
    _HttpMessageOkDocumentFails.posts = 0
    monkeypatch.setattr("httpx.AsyncClient", _HttpMessageOkDocumentFails)
    service = DeliveryService(_Vault("123456:abcdefghij"))

    with pytest.raises(DeliveryError) as refused:
        await service.deliver(
            provider="telegram",
            operator_id="op-1",
            recipient="-1",
            body="x",
            attachments=[
                ("report.pdf", "application/pdf", b"%PDF-1.4"),
                ("appendix.pdf", "application/pdf", b"%PDF-1.4"),
            ],
        )

    assert refused.value.code == "TELEGRAM_DELIVERY_FAILED"
    assert refused.value.retryable is True
    assert refused.value.may_have_sent is True
