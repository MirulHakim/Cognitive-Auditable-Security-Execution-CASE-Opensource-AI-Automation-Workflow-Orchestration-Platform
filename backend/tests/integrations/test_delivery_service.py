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
    gets: list[tuple[str, dict[str, Any]]] = []
    reply: Any = {"ok": True}
    post_status: int = 200
    get_reply: Any = {"ok": True}
    get_status: int = 200

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def __aenter__(self) -> "FakeHttpClient":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def post(self, url: str, **kwargs: Any) -> FakeResponse:
        FakeHttpClient.posts.append((url, kwargs))
        return FakeResponse(FakeHttpClient.reply, FakeHttpClient.post_status)

    async def get(self, url: str, **kwargs: Any) -> FakeResponse:
        FakeHttpClient.gets.append((url, kwargs))
        return FakeResponse(FakeHttpClient.get_reply, FakeHttpClient.get_status)


class FakeSequenceHttpClient:
    posts: list[tuple[str, dict[str, Any]]] = []
    replies: list[tuple[Any, int]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def __aenter__(self) -> "FakeSequenceHttpClient":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def post(self, url: str, **kwargs: Any) -> FakeResponse:
        FakeSequenceHttpClient.posts.append((url, kwargs))
        reply, status = FakeSequenceHttpClient.replies.pop(0)
        return FakeResponse(reply, status)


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


async def test_telegram_sends_the_caption_with_the_document(monkeypatch) -> None:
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
        "sendDocument"
    ]
    _, document = FakeHttpClient.posts[0]
    assert document["data"] == {"chat_id": "-100123456", "caption": "Ready"}
    assert document["files"]["document"][0] == "report.pdf"


async def test_telegram_accepts_a_caption_at_the_character_limit(monkeypatch) -> None:
    FakeHttpClient.posts = []
    FakeHttpClient.reply = {"ok": True}
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))
    caption = "x" * 1024

    await service.deliver(
        provider="telegram",
        operator_id="op-1",
        recipient="-100123456",
        body=caption,
        attachments=[("report.pdf", "application/pdf", b"%PDF-1.4")],
    )

    _, document = FakeHttpClient.posts[0]
    assert document["data"] == {"chat_id": "-100123456", "caption": caption}


async def test_telegram_rejects_a_caption_over_the_character_limit(monkeypatch) -> None:
    FakeHttpClient.posts = []
    FakeHttpClient.reply = {"ok": True}
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="telegram",
            operator_id="op-1",
            recipient="-100123456",
            body="x" * 1025,
            attachments=[("report.pdf", "application/pdf", b"%PDF-1.4")],
        )

    assert exc.value.code == "TELEGRAM_CAPTION_TOO_LONG"
    assert exc.value.may_have_sent is False
    assert FakeHttpClient.posts == []


async def test_telegram_puts_the_caption_only_on_the_first_document(monkeypatch) -> None:
    FakeHttpClient.posts = []
    FakeHttpClient.reply = {"ok": True}
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    await service.deliver(
        provider="telegram",
        operator_id="op-1",
        recipient="-100123456",
        body="Ready",
        attachments=[
            ("report.pdf", "application/pdf", b"%PDF-1.4"),
            ("appendix.docx", "application/msword", b"PK"),
        ],
    )

    assert [url.rsplit("/", 1)[-1] for url, _ in FakeHttpClient.posts] == [
        "sendDocument",
        "sendDocument",
    ]
    _, first = FakeHttpClient.posts[0]
    assert first["data"] == {"chat_id": "-100123456", "caption": "Ready"}
    _, second = FakeHttpClient.posts[1]
    assert second["data"] == {"chat_id": "-100123456"}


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


async def test_telegram_sends_a_text_only_message(monkeypatch) -> None:
    FakeHttpClient.posts = []
    FakeHttpClient.reply = {"ok": True}
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    await service.deliver(
        provider="telegram",
        operator_id="op-1",
        recipient="-100123456",
        body="Only text",
    )

    assert [url.rsplit("/", 1)[-1] for url, _ in FakeHttpClient.posts] == [
        "sendMessage"
    ]
    _, message = FakeHttpClient.posts[0]
    assert message["json"] == {"chat_id": "-100123456", "text": "Only text"}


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

    assert exc.value.code == "TELEGRAM_CHAT_NOT_FOUND"


@pytest.mark.parametrize(
    ("status", "description", "code"),
    [
        (403, "Forbidden: bot was blocked by the user", "TELEGRAM_BLOCKED_BY_USER"),
        (403, "Forbidden: the bot can't send messages to the bot", "TELEGRAM_BOT_TO_BOT_FORBIDDEN"),
        (403, "Forbidden: not enough rights to send text messages to the chat", "TELEGRAM_MISSING_RIGHTS"),
        (400, "Bad Request: chat not found", "TELEGRAM_CHAT_NOT_FOUND"),
        (429, "Too Many Requests: retry after 5", "TELEGRAM_RATE_LIMITED"),
    ],
)
async def test_telegram_send_refusals_have_clear_safe_error_codes(
    monkeypatch, status: int, description: str, code: str
) -> None:
    FakeHttpClient.posts = []
    FakeHttpClient.reply = {"ok": False, "description": description}
    monkeypatch.setattr(FakeHttpClient, "post_status", status)
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="telegram",
            operator_id="op-1",
            recipient="-12345",
            body="x",
        )

    assert exc.value.code == code
    assert exc.value.may_have_sent is False
    assert exc.value.retryable is (code == "TELEGRAM_RATE_LIMITED")
    assert "123456:abcdefghij" not in exc.value.message
    assert "-12345" not in exc.value.message


async def test_telegram_document_refusal_preserves_may_have_sent(monkeypatch) -> None:
    FakeSequenceHttpClient.posts = []
    FakeSequenceHttpClient.replies = [
        ({"ok": True}, 200),
        (
            {
                "ok": False,
                "description": "Forbidden: not enough rights to send documents to the chat",
            },
            403,
        ),
    ]
    monkeypatch.setattr("httpx.AsyncClient", FakeSequenceHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="telegram",
            operator_id="op-1",
            recipient="-12345",
            body="Caption",
            attachments=[
                ("report.pdf", "application/pdf", b"%PDF-1.4"),
                ("appendix.pdf", "application/pdf", b"%PDF-1.4"),
            ],
        )

    assert exc.value.code == "TELEGRAM_MISSING_RIGHTS"
    assert exc.value.may_have_sent is True
    assert len(FakeSequenceHttpClient.posts) == 2


async def test_telegram_username_destination_is_passed_as_chat_id(monkeypatch) -> None:
    FakeHttpClient.posts = []
    FakeHttpClient.reply = {"ok": True}
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    await service.deliver(
        provider="telegram",
        operator_id="op-1",
        recipient="@public_channel",
        body="Ready",
        attachments=[("report.pdf", "application/pdf", b"%PDF-1.4")],
    )

    assert len(FakeHttpClient.posts) == 1
    _, document = FakeHttpClient.posts[0]
    assert document["data"] == {"chat_id": "@public_channel", "caption": "Ready"}


async def test_telegram_get_chat_accepts_a_public_channel_username(monkeypatch) -> None:
    FakeHttpClient.gets = []
    FakeHttpClient.get_status = 200
    FakeHttpClient.get_reply = {
        "ok": True,
        "result": {
            "id": -100987654321,
            "type": "channel",
            "username": "public_channel",
            "active_usernames": ["public_channel", "public_alias"],
        },
    }
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    resolved = await service.validate_telegram_destination(
        operator_id="op-1",
        destination="@public_channel",
        destination_type="USERNAME",
    )

    assert resolved == {
        "id": "-100987654321",
        "type": "channel",
        "username": "@public_channel",
    }
    url, kwargs = FakeHttpClient.gets[0]
    assert url.endswith("/getChat")
    assert kwargs["params"] == {"chat_id": "@public_channel"}


async def test_telegram_get_chat_accepts_a_public_supergroup_username(monkeypatch) -> None:
    FakeHttpClient.gets = []
    FakeHttpClient.get_status = 200
    FakeHttpClient.get_reply = {
        "ok": True,
        "result": {
            "id": -100111222333,
            "type": "supergroup",
            "username": "public_group",
        },
    }
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    resolved = await service.validate_telegram_destination(
        operator_id="op-1",
        destination="@public_group",
        destination_type="USERNAME",
    )

    assert resolved["type"] == "supergroup"
    assert resolved["username"] == "@public_group"


async def test_telegram_get_chat_rejects_a_private_username(monkeypatch) -> None:
    FakeHttpClient.get_status = 200
    FakeHttpClient.get_reply = {
        "ok": True,
        "result": {"id": 555, "type": "private", "username": "private_user"},
    }
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    with pytest.raises(DeliveryError) as exc:
        await service.validate_telegram_destination(
            operator_id="op-1",
            destination="@private_user",
            destination_type="USERNAME",
        )

    assert exc.value.code == "TELEGRAM_USERNAME_PRIVATE"
    assert "numeric chat ID" in exc.value.message


@pytest.mark.parametrize(
    ("status", "description", "code"),
    [
        (400, "Bad Request: chat not found", "TELEGRAM_USERNAME_INVALID"),
        (400, "Bad Request: username_invalid", "TELEGRAM_USERNAME_INVALID"),
        (403, "Forbidden: bot is not a member of the channel chat", "TELEGRAM_USERNAME_INACCESSIBLE"),
        (429, "Too Many Requests: retry after 5", "TELEGRAM_RATE_LIMITED"),
    ],
)
async def test_telegram_get_chat_rejects_invalid_or_inaccessible_username(
    monkeypatch, status: int, description: str, code: str
) -> None:
    FakeHttpClient.get_status = status
    FakeHttpClient.get_reply = {"ok": False, "description": description}
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    with pytest.raises(DeliveryError) as exc:
        await service.validate_telegram_destination(
            operator_id="op-1",
            destination="@unknown_channel",
            destination_type="USERNAME",
        )

    assert exc.value.code == code


async def test_telegram_destination_validation_rejects_an_unknown_type() -> None:
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    with pytest.raises(DeliveryError) as exc:
        await service.validate_telegram_destination(
            operator_id="op-1",
            destination="@public_channel",
            destination_type="OTHER",
        )

    assert exc.value.code == "TELEGRAM_DESTINATION_INVALID"


async def test_telegram_numeric_destination_validation_checks_syntax() -> None:
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    with pytest.raises(DeliveryError) as exc:
        await service.validate_telegram_destination(
            operator_id="op-1",
            destination="@public_channel",
            destination_type="NUMERIC",
        )

    assert exc.value.code == "TELEGRAM_DESTINATION_INVALID"


async def test_telegram_numeric_destination_uses_get_chat(monkeypatch) -> None:
    FakeHttpClient.gets = []
    FakeHttpClient.get_status = 200
    FakeHttpClient.get_reply = {
        "ok": True,
        "result": {
            "id": -100123456789,
            "type": "supergroup",
            "username": "public_group",
        },
    }
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    resolved = await service.validate_telegram_destination(
        operator_id="op-1",
        destination="-100123456789",
        destination_type="NUMERIC",
    )

    assert resolved == {
        "id": "-100123456789",
        "type": "supergroup",
        "username": "@public_group",
    }
    url, kwargs = FakeHttpClient.gets[0]
    assert url.endswith("/getChat")
    assert kwargs["params"] == {"chat_id": "-100123456789"}


@pytest.mark.parametrize(
    ("status", "description", "code", "message_part"),
    [
        (400, "Bad Request: chat not found", "TELEGRAM_CHAT_NOT_FOUND", "could not find"),
        (400, "Bad Request: chat_id_invalid", "TELEGRAM_CHAT_NOT_FOUND", "could not find"),
        (
            403,
            "Forbidden: bot is not a member of the channel chat",
            "TELEGRAM_CHAT_INACCESSIBLE",
            "cannot access",
        ),
    ],
)
async def test_telegram_numeric_get_chat_rejects_missing_or_inaccessible_chat(
    monkeypatch, status: int, description: str, code: str, message_part: str
) -> None:
    FakeHttpClient.get_status = status
    FakeHttpClient.get_reply = {"ok": False, "description": description}
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    with pytest.raises(DeliveryError) as exc:
        await service.validate_telegram_destination(
            operator_id="op-1",
            destination="-100123456789",
            destination_type="NUMERIC",
        )

    assert exc.value.code == code
    assert message_part in exc.value.message.lower()
    assert "123456:abcdefghij" not in exc.value.message
    assert "-100123456789" not in exc.value.message


async def test_telegram_numeric_get_chat_rejects_a_different_chat_id(monkeypatch) -> None:
    FakeHttpClient.get_status = 200
    FakeHttpClient.get_reply = {
        "ok": True,
        "result": {"id": -100999999999, "type": "supergroup"},
    }
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    with pytest.raises(DeliveryError) as exc:
        await service.validate_telegram_destination(
            operator_id="op-1",
            destination="-100123456789",
            destination_type="NUMERIC",
        )

    assert exc.value.code == "TELEGRAM_DESTINATION_UNVERIFIED"


async def test_telegram_get_chat_rejects_a_non_public_or_mismatched_username(
    monkeypatch,
) -> None:
    FakeHttpClient.get_status = 200
    FakeHttpClient.get_reply = {
        "ok": True,
        "result": {"id": -1001, "type": "channel", "username": "other_channel"},
    }
    monkeypatch.setattr("httpx.AsyncClient", FakeHttpClient)
    service = DeliveryService(FakeVault({"telegram": "123456:abcdefghij"}))

    with pytest.raises(DeliveryError) as exc:
        await service.validate_telegram_destination(
            operator_id="op-1",
            destination="@public_channel",
            destination_type="USERNAME",
        )

    assert exc.value.code == "TELEGRAM_USERNAME_UNSUPPORTED"


async def test_missing_credential_is_a_failure_not_a_simulated_send() -> None:
    vault = FakeVault({"gmail": None})
    service = DeliveryService(vault)

    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="gmail", operator_id="op-1", recipient="a@example.com", body="b"
        )

    assert exc.value.code == "INTEGRATION_NOT_CONNECTED"
    assert vault.calls == [("op-1", "gmail")]


async def test_missing_telegram_credential_is_a_failure_not_a_simulated_send() -> None:
    vault = FakeVault({"telegram": None})
    service = DeliveryService(vault)

    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="telegram", operator_id="op-1", recipient="-1", body="x"
        )

    assert exc.value.code == "INTEGRATION_NOT_CONNECTED"
    assert vault.calls == [("op-1", "telegram")]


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


async def test_unconfigured_vault_stays_simulated_instead_of_looking_live() -> None:
    vault = FakeVault({"gmail": GMAIL_SECRET})
    vault.configured = False
    service = DeliveryService(vault)

    assert service.configured is False
    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="gmail", operator_id="op-1", recipient="a@example.com", body="b"
        )

    assert exc.value.code == "INTEGRATION_NOT_CONFIGURED"
    assert vault.calls == []
    with pytest.raises(DeliveryError) as check:
        await service.validate_telegram_destination(
            operator_id="op-1", destination="-100123456", destination_type="NUMERIC_CHAT_ID"
        )
    assert check.value.code == "INTEGRATION_NOT_CONFIGURED"
    assert vault.calls == []


async def test_invalid_gmail_header_is_a_structured_error_without_connecting(monkeypatch) -> None:
    opened: list[dict[str, Any]] = []

    def open_smtp(**kwargs: Any) -> FakeSmtp:
        opened.append(kwargs)
        return FakeSmtp(**kwargs)

    monkeypatch.setattr("aiosmtplib.SMTP", open_smtp)
    service = DeliveryService(FakeVault({"gmail": GMAIL_SECRET}))

    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="gmail",
            operator_id="op-1",
            recipient="a@example.com",
            subject="Report\r\nBcc: leak@example.com",
            body="b",
        )

    assert exc.value.code == "GMAIL_MESSAGE_INVALID"
    assert exc.value.retryable is False
    assert exc.value.may_have_sent is False
    assert opened == []


async def test_only_gmail_and_telegram_can_deliver() -> None:
    service = DeliveryService(FakeVault({}))

    with pytest.raises(DeliveryError) as exc:
        await service.deliver(
            provider="smtp", operator_id="op-1", recipient="a@example.com", body="b"
        )

    assert exc.value.code == "UNSUPPORTED_PROVIDER"
