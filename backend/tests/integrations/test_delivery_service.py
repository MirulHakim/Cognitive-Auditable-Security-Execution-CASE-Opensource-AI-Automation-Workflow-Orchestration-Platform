"""Unit tests for the canonical integrations delivery service.

The provider network calls are mocked at the module boundary (aiosmtplib for
Gmail, httpx for Telegram), so nothing leaves the machine. Credentials come
from a fake vault, mirroring the shared VaultService contract.
"""

from __future__ import annotations

from typing import Any

import pytest

from src.integrations import DeliveryError, DeliveryService

pytestmark = pytest.mark.anyio


class FakeVault:
    def __init__(self, secrets: dict[str, str | None], *, fail: bool = False) -> None:
        self.secrets = secrets
        self.fail = fail
        self.calls: list[tuple[str, str]] = []

    async def decrypt_secret(self, operator_id: str, provider: str) -> str | None:
        self.calls.append((operator_id, provider))
        if self.fail:
            raise RuntimeError("the vault is unreachable")
        return self.secrets.get(provider)


class FakeSmtp:
    instances: list["FakeSmtp"] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.sent: list[Any] = []
        self.login_pair: tuple[str, str] | None = None
        self.quit_called = False
        FakeSmtp.instances.append(self)

    async def connect(self) -> None:
        return None

    async def login(self, username: str, password: str) -> None:
        self.login_pair = (username, password)

    async def send_message(self, message: Any) -> None:
        self.sent.append(message)

    async def quit(self) -> None:
        self.quit_called = True


class FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> Any:
        return self._payload


class FakeHttpClient:
    posts: list[tuple[str, dict[str, Any]]] = []
    reply: Any = {"ok": True}

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def __aenter__(self) -> "FakeHttpClient":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def post(self, url: str, **kwargs: Any) -> FakeResponse:
        FakeHttpClient.posts.append((url, kwargs))
        return FakeResponse(FakeHttpClient.reply)


GMAIL_SECRET = '{"app_password": "abcdefghijklmnop", "email": "sender@gmail.com"}'


async def test_gmail_uses_starttls_and_the_sealed_credential(monkeypatch) -> None:
    FakeSmtp.instances = []
    monkeypatch.setattr("aiosmtplib.SMTP", FakeSmtp)
    service = DeliveryService(FakeVault({"gmail": GMAIL_SECRET}))

    await service.deliver(
        provider="gmail",
        operator_id="op-1",
        recipient="finance@example.com",
        subject="Q3",
        body="Approved",
        attachments=[("report.pdf", "application/pdf", b"%PDF-1.4")],
    )

    smtp = FakeSmtp.instances[0]
    assert smtp.kwargs["hostname"] == "smtp.gmail.com"
    assert smtp.kwargs["port"] == 587
    assert smtp.kwargs["start_tls"] is True
    assert smtp.login_pair == ("sender@gmail.com", "abcdefghijklmnop")
    sent = smtp.sent[0]
    assert sent["To"] == "finance@example.com"
    assert [part.get_filename() for part in sent.iter_attachments()] == ["report.pdf"]
    assert smtp.quit_called is True


async def test_invalid_gmail_credential_is_a_structured_error(monkeypatch) -> None:
    opened: list[dict[str, Any]] = []

    def open_smtp(**kwargs: Any) -> FakeSmtp:
        opened.append(kwargs)
        return FakeSmtp(**kwargs)

    monkeypatch.setattr("aiosmtplib.SMTP", open_smtp)
    # The app password is missing: the sealed secret is unusable.
    service = DeliveryService(FakeVault({"gmail": '{"email": "sender@gmail.com"}'}))

    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="gmail", operator_id="op-1", recipient="a@example.com", body="b"
        )

    assert exc.value.code == "GMAIL_CREDENTIAL_INVALID"
    assert opened == []


async def test_telegram_sends_the_message_then_each_document(monkeypatch) -> None:
    FakeHttpClient.posts = []
    FakeHttpClient.reply = {"ok": True}
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    await service.deliver(
        provider="telegram",
        operator_id="op-1",
        recipient="-100123456",
        body="Ready",
        attachments=[("report.pdf", "application/pdf", b"%PDF-1.4")],
    )

    assert [url.rsplit("/", 1)[-1] for url, _ in FakeHttpClient.posts] == [
        "sendMessage",
        "sendDocument",
    ]
    _, message = FakeHttpClient.posts[0]
    assert message["json"] == {"chat_id": "-100123456", "text": "Ready"}
    _, document = FakeHttpClient.posts[1]
    assert document["data"] == {"chat_id": "-100123456"}
    assert document["files"]["document"][0] == "report.pdf"


async def test_telegram_sends_only_the_document_when_the_text_is_empty(monkeypatch) -> None:
    # A workflow step that sends a generated report and leaves the message
    # blank must not call sendMessage: Telegram refuses empty text.
    FakeHttpClient.posts = []
    FakeHttpClient.reply = {"ok": True}
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    await service.deliver(
        provider="telegram",
        operator_id="op-1",
        recipient="1103193915",
        body="",
        attachments=[("report.docx", "application/msword", b"PK")],
    )

    assert [url.rsplit("/", 1)[-1] for url, _ in FakeHttpClient.posts] == [
        "sendDocument"
    ]
    _, document = FakeHttpClient.posts[0]
    assert document["data"] == {"chat_id": "1103193915"}


async def test_telegram_with_no_text_and_no_file_is_a_clear_error(monkeypatch) -> None:
    FakeHttpClient.posts = []
    FakeHttpClient.reply = {"ok": True}
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="telegram", operator_id="op-1", recipient="1103193915", body="   "
        )

    assert exc.value.code == "TELEGRAM_MESSAGE_EMPTY"
    assert FakeHttpClient.posts == []


async def test_telegram_refusal_propagates_a_structured_error(monkeypatch) -> None:
    FakeHttpClient.posts = []
    FakeHttpClient.reply = {"ok": False, "description": "Bad Request: chat not found"}
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="telegram", operator_id="op-1", recipient="-1", body="x"
        )

    assert exc.value.code == "TELEGRAM_DELIVERY_FAILED"


async def test_missing_credential_is_a_failure_not_a_simulated_send() -> None:
    vault = FakeVault({"gmail": None})
    service = DeliveryService(vault)

    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="gmail", operator_id="op-1", recipient="a@example.com", body="b"
        )

    assert exc.value.code == "INTEGRATION_NOT_CONNECTED"
    assert vault.calls == [("op-1", "gmail")]


async def test_unreachable_vault_never_reports_a_delivery() -> None:
    service = DeliveryService(FakeVault({}, fail=True))

    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="gmail", operator_id="op-1", recipient="a@example.com", body="b"
        )

    assert exc.value.code == "INTEGRATION_NOT_CONNECTED"


async def test_service_without_a_vault_is_simulated_not_live() -> None:
    service = DeliveryService()

    assert service.configured is False
    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="gmail", operator_id="op-1", recipient="a@example.com", body="b"
        )

    assert exc.value.code == "INTEGRATION_NOT_CONFIGURED"


async def test_only_gmail_and_telegram_can_deliver() -> None:
    service = DeliveryService(FakeVault({}))

    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="smtp", operator_id="op-1", recipient="a@example.com", body="b"
        )

    assert exc.value.code == "UNSUPPORTED_PROVIDER"
