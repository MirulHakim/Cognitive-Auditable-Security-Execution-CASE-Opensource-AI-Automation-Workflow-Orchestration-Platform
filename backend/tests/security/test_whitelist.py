"""Layered ingress whitelist: evaluation, isolation, RBAC and audit privacy.

The store is an in-memory fake so these tests never need PostgreSQL. The audit
assertions use the real AuditService + InMemoryAuditRepository, so an action
that is missing from the catalogue or details that carry a raw sender would fail
here rather than in production.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from src.audit.repository import InMemoryAuditRepository
from src.audit.service import AuditService
from src.security.deps import SecurityError, get_current_user, get_database
from src.standardization.service import standardize_message
from src.security.models import CurrentUser, Role
from src.security.tokens import sha256_hex
from src.security.whitelist import (
    IngressBlocked,
    IngressGate,
    WhitelistService,
    entry_matches_any,
    evaluate_ingress,
    evaluate_ingress_identities,
    log_pending_mapping,
    normalize_identifier,
)
from src.security.whitelist_routes import router as whitelist_router, whitelist_service

WS = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"
WS_UUID = UUID(WS)
OPERATOR_A = "11111111-1111-4111-8111-111111111111"
OPERATOR_B = "22222222-2222-4222-8222-222222222222"
ADMIN_ID = "33333333-3333-4333-8333-333333333333"


def _row(
    *,
    scope: str,
    channel: str,
    match_type: str,
    value: str,
    operator_id: str | None = None,
    label: str | None = None,
    workspace_id: str = WS,
) -> dict:
    return {
        "id": uuid4(),
        "workspace_id": workspace_id,
        "scope": scope,
        "operator_id": operator_id,
        "channel": channel,
        "match_type": match_type,
        "identifier_value": value,
        "identifier_hash": sha256_hex(value),
        "label": label,
        "created_by": ADMIN_ID if scope == "WORKSPACE" else operator_id,
        "created_at": datetime.now(timezone.utc),
    }


class FakeWhitelistStore:
    def __init__(self, rows: list[dict] | None = None) -> None:
        self.rows = list(rows or [])
        self.created: list[dict] = []
        self.deleted: list[str] = []

    async def list_for(self, workspace_id: str, operator_id: str):
        workspace_rows = [
            row
            for row in self.rows
            if row["workspace_id"] == workspace_id and row["scope"] == "WORKSPACE"
        ]
        personal_rows = [
            row
            for row in self.rows
            if row["workspace_id"] == workspace_id
            and row["scope"] == "PERSONAL"
            and row["operator_id"] == operator_id
        ]
        return workspace_rows, personal_rows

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
        for row in self.rows:
            if str(row["id"]) == str(entry_id) and row["workspace_id"] == workspace_id:
                return row
        return None

    async def create(
        self,
        *,
        workspace_id: str,
        scope: str,
        operator_id: str | None,
        channel: str,
        match_type: str,
        identifier_value: str,
        identifier_hash_value: str,
        label: str | None,
        created_by: str,
        session=None,
    ):
        row = {
            "id": uuid4(),
            "workspace_id": workspace_id,
            "scope": scope,
            "operator_id": operator_id,
            "channel": channel,
            "match_type": match_type,
            "identifier_value": identifier_value,
            "identifier_hash": identifier_hash_value,
            "label": label,
            "created_by": created_by,
            "created_at": datetime.now(timezone.utc),
        }
        self.rows.append(row)
        self.created.append(row)
        return row

    async def delete(self, entry_id: str, workspace_id: str, session=None):
        for index, row in enumerate(self.rows):
            if str(row["id"]) == str(entry_id) and row["workspace_id"] == workspace_id:
                self.deleted.append(str(entry_id))
                return self.rows.pop(index)
        return None


def _user(operator_id: str, role: Role = Role.OPERATOR) -> CurrentUser:
    return CurrentUser(
        user_id=operator_id,
        role=role,
        workspace_id=WS_UUID,
        email="operator@example.com",
        display_name="Operator",
    )


async def _evaluate(store: FakeWhitelistStore, operator_id: str, sender: str, channel="GMAIL"):
    return await evaluate_ingress(
        store=store,
        workspace_id=WS,
        operator_id=operator_id,
        channel=channel,
        sender_identifier=sender,
    )


# ---------------------------------------------------------------------------
# Layered evaluation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_workspace_exact_rule_allows_sender():
    store = FakeWhitelistStore(
        [_row(scope="WORKSPACE", channel="GMAIL", match_type="EXACT", value="finance@company.com")]
    )
    decision = await _evaluate(store, OPERATOR_A, " Finance@Company.com ")
    assert decision.allowed is True
    assert decision.matched_scope == "WORKSPACE"
    assert decision.reason_code == "ALLOWED_WORKSPACE_EXACT"
    assert decision.matched_entry_id is not None


@pytest.mark.anyio
async def test_workspace_domain_rule_allows_any_address_at_domain():
    store = FakeWhitelistStore(
        [_row(scope="WORKSPACE", channel="GMAIL", match_type="DOMAIN", value="@company.com")]
    )
    decision = await _evaluate(store, OPERATOR_A, "someone@company.com")
    assert decision.allowed is True
    assert decision.matched_scope == "WORKSPACE"
    assert decision.reason_code == "ALLOWED_WORKSPACE_DOMAIN"


@pytest.mark.anyio
async def test_personal_rule_allows_only_its_owner():
    store = FakeWhitelistStore(
        [
            _row(
                scope="PERSONAL",
                channel="GMAIL",
                match_type="EXACT",
                value="alice@example.com",
                operator_id=OPERATOR_A,
            )
        ]
    )
    allowed = await _evaluate(store, OPERATOR_A, "alice@example.com")
    assert allowed.allowed is True
    assert allowed.matched_scope == "PERSONAL"
    assert allowed.reason_code == "ALLOWED_PERSONAL_EXACT"


@pytest.mark.anyio
async def test_absent_from_both_layers_is_blocked():
    store = FakeWhitelistStore(
        [_row(scope="WORKSPACE", channel="GMAIL", match_type="EXACT", value="finance@company.com")]
    )
    decision = await _evaluate(store, OPERATOR_A, "intruder@elsewhere.com")
    assert decision.allowed is False
    assert decision.matched_scope is None
    assert decision.matched_entry_id is None
    assert decision.reason_code == "BLOCKED_NOT_WHITELISTED"


@pytest.mark.anyio
async def test_personal_lists_are_strictly_isolated_between_operators():
    store = FakeWhitelistStore(
        [
            _row(
                scope="PERSONAL",
                channel="GMAIL",
                match_type="EXACT",
                value="alice@example.com",
                operator_id=OPERATOR_A,
            ),
            _row(
                scope="PERSONAL",
                channel="GMAIL",
                match_type="DOMAIN",
                value="@a-only.com",
                operator_id=OPERATOR_A,
            ),
        ]
    )
    assert (await _evaluate(store, OPERATOR_A, "alice@example.com")).allowed is True
    assert (await _evaluate(store, OPERATOR_A, "bob@a-only.com")).allowed is True

    # Operator B owns neither rule.
    blocked_exact = await _evaluate(store, OPERATOR_B, "alice@example.com")
    blocked_domain = await _evaluate(store, OPERATOR_B, "bob@a-only.com")
    assert blocked_exact.allowed is False
    assert blocked_exact.reason_code == "BLOCKED_NOT_WHITELISTED"
    assert blocked_domain.allowed is False


@pytest.mark.anyio
async def test_telegram_ids_match_exactly_and_ignore_domain_rules():
    store = FakeWhitelistStore(
        [
            _row(scope="WORKSPACE", channel="TELEGRAM", match_type="EXACT", value="123456789"),
            _row(scope="PERSONAL", channel="TELEGRAM", match_type="EXACT", value="ops_bot", operator_id=OPERATOR_A),
        ]
    )
    assert (await _evaluate(store, OPERATOR_A, "123456789", "TELEGRAM")).allowed is True
    assert (await _evaluate(store, OPERATOR_A, "@OPS_BOT", "TELEGRAM")).allowed is True
    # "tg:<id>" is the standardisation form of the same sender.
    assert (await _evaluate(store, OPERATOR_A, "tg:123456789", "TELEGRAM")).allowed is True
    assert (await _evaluate(store, OPERATOR_B, "ops_bot", "TELEGRAM")).allowed is False


def test_domain_is_rejected_for_telegram():
    with pytest.raises(Exception) as exc:
        normalize_identifier("TELEGRAM", "DOMAIN", "@company.com")
    assert getattr(exc.value, "code", "") == "DOMAIN_NOT_SUPPORTED"


# ---------------------------------------------------------------------------
# Multi-identity matching (a Telegram sender has an id and, maybe, a username)
# ---------------------------------------------------------------------------


def test_entry_matches_any_accepts_one_of_the_identities():
    rule = _row(
        scope="PERSONAL",
        channel="TELEGRAM",
        match_type="EXACT",
        value="samorynn",
        operator_id=OPERATOR_A,
    )
    assert entry_matches_any(rule, "TELEGRAM", ("777001", "samorynn")) is True
    assert entry_matches_any(rule, "TELEGRAM", ("777001", "other_name")) is False


@pytest.mark.anyio
async def test_a_username_rule_matches_the_identity_set():
    store = FakeWhitelistStore(
        [
            _row(
                scope="PERSONAL",
                channel="TELEGRAM",
                match_type="EXACT",
                value="samorynn",
                operator_id=OPERATOR_A,
            )
        ]
    )
    decision = await evaluate_ingress_identities(
        store=store,
        workspace_id=WS,
        operator_id=OPERATOR_A,
        channel="TELEGRAM",
        sender_identities=("777001", "samorynn"),
    )
    assert decision.allowed is True
    assert decision.matched_scope == "PERSONAL"
    assert decision.reason_code == "ALLOWED_PERSONAL_EXACT"


@pytest.mark.anyio
async def test_a_numeric_rule_matches_the_same_identity_set():
    store = FakeWhitelistStore(
        [_row(scope="WORKSPACE", channel="TELEGRAM", match_type="EXACT", value="777001")]
    )
    decision = await evaluate_ingress_identities(
        store=store,
        workspace_id=WS,
        operator_id=OPERATOR_A,
        channel="TELEGRAM",
        sender_identities=("777001", "samorynn"),
    )
    assert decision.allowed is True
    assert decision.matched_scope == "WORKSPACE"
    assert decision.reason_code == "ALLOWED_WORKSPACE_EXACT"


@pytest.mark.anyio
async def test_a_personal_identity_match_still_requires_the_owner():
    store = FakeWhitelistStore(
        [
            _row(
                scope="PERSONAL",
                channel="TELEGRAM",
                match_type="EXACT",
                value="samorynn",
                operator_id=OPERATOR_A,
            )
        ]
    )
    decision = await evaluate_ingress_identities(
        store=store,
        workspace_id=WS,
        operator_id=OPERATOR_B,
        channel="TELEGRAM",
        sender_identities=("777001", "samorynn"),
    )
    assert decision.allowed is False
    assert decision.reason_code == "BLOCKED_NOT_WHITELISTED"


@pytest.mark.anyio
async def test_an_identity_set_with_no_readable_value_is_blocked():
    decision = await evaluate_ingress_identities(
        store=FakeWhitelistStore(),
        workspace_id=WS,
        operator_id=OPERATOR_A,
        channel="TELEGRAM",
        sender_identities=("", "   "),
    )
    assert decision.allowed is False
    assert decision.reason_code == "BLOCKED_INVALID_SENDER"


@pytest.mark.anyio
async def test_gmail_exact_and_domain_matching_is_unchanged():
    store = FakeWhitelistStore(
        [
            _row(scope="WORKSPACE", channel="GMAIL", match_type="EXACT", value="finance@company.com"),
            _row(scope="WORKSPACE", channel="GMAIL", match_type="DOMAIN", value="@company.com"),
        ]
    )
    exact = await evaluate_ingress_identities(
        store=store,
        workspace_id=WS,
        operator_id=OPERATOR_A,
        channel="GMAIL",
        sender_identities=(" Finance@Company.com ",),
    )
    domain = await evaluate_ingress_identities(
        store=store,
        workspace_id=WS,
        operator_id=OPERATOR_A,
        channel="GMAIL",
        sender_identities=("person@company.com",),
    )
    blocked = await evaluate_ingress_identities(
        store=store,
        workspace_id=WS,
        operator_id=OPERATOR_A,
        channel="GMAIL",
        sender_identities=("person@elsewhere.com",),
    )
    assert exact.reason_code == "ALLOWED_WORKSPACE_EXACT"
    assert domain.reason_code == "ALLOWED_WORKSPACE_DOMAIN"
    assert blocked.allowed is False


@pytest.mark.anyio
async def test_a_telegram_domain_rule_never_matches_even_if_one_exists():
    """Defence in depth: the API refuses DOMAIN for Telegram; matching must too."""
    store = FakeWhitelistStore(
        [_row(scope="WORKSPACE", channel="TELEGRAM", match_type="DOMAIN", value="@company.com")]
    )
    decision = await evaluate_ingress_identities(
        store=store,
        workspace_id=WS,
        operator_id=OPERATOR_A,
        channel="TELEGRAM",
        sender_identities=("777001", "samorynn"),
    )
    assert decision.allowed is False


# ---------------------------------------------------------------------------
# Intake gate
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_gate_blocks_before_any_workflow_can_start():
    gate = IngressGate(FakeWhitelistStore(), workspace_id=WS)
    with pytest.raises(IngressBlocked) as exc:
        await gate.authorize(
            workspace_id=WS,
            operator_id=OPERATOR_A,
            channel="TELEGRAM",
            sender_identifier="999999",
        )
    assert exc.value.decision.allowed is False


@pytest.mark.anyio
async def test_standardize_message_never_produces_a_message_for_a_blocked_sender():
    """The gate sits in the intake path, ahead of the channel adapter."""
    gate = IngressGate(FakeWhitelistStore(), workspace_id=WS)
    with pytest.raises(IngressBlocked):
        await standardize_message(
            "GMAIL",
            {},  # the gate rejects before the payload is parsed
            workspace_id=WS,
            ingress=gate,
            operator_id=OPERATOR_A,
            sender_identifier="intruder@elsewhere.com",
        )


# ---------------------------------------------------------------------------
# RBAC
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_operator_cannot_create_workspace_rule():
    service = WhitelistService(FakeWhitelistStore(), workspace_id=WS)
    with pytest.raises(SecurityError) as exc:
        await service.add(
            _user(OPERATOR_A),
            scope="WORKSPACE",
            channel="GMAIL",
            match_type="EXACT",
            identifier="finance@company.com",
        )
    assert exc.value.status_code == 403
    assert exc.value.code == "FORBIDDEN"


@pytest.mark.anyio
async def test_operator_cannot_delete_workspace_or_another_personal_rule():
    store = FakeWhitelistStore(
        [
            _row(scope="WORKSPACE", channel="GMAIL", match_type="EXACT", value="finance@company.com"),
            _row(
                scope="PERSONAL",
                channel="GMAIL",
                match_type="EXACT",
                value="alice@example.com",
                operator_id=OPERATOR_A,
            ),
        ]
    )
    service = WhitelistService(store, workspace_id=WS)
    workspace_id_rule = store.rows[0]["id"]
    personal_a_rule = store.rows[1]["id"]

    with pytest.raises(SecurityError) as exc:
        await service.remove(_user(OPERATOR_B), str(workspace_id_rule))
    assert exc.value.status_code == 403

    with pytest.raises(SecurityError) as second:
        await service.remove(_user(OPERATOR_B), str(personal_a_rule))
    assert second.value.status_code == 403
    assert store.deleted == []


@pytest.mark.anyio
async def test_admin_can_create_and_remove_a_workspace_rule():
    store = FakeWhitelistStore()
    service = WhitelistService(store, workspace_id=WS)
    entry = await service.add(
        _user(ADMIN_ID, Role.ADMIN),
        scope="WORKSPACE",
        channel="GMAIL",
        match_type="DOMAIN",
        identifier="Company.com",
        label="Company",
    )
    assert entry["identifier"] == "@company.com"
    assert store.created[0]["operator_id"] is None
    assert store.created[0]["identifier_hash"] == sha256_hex("@company.com")

    result = await service.remove(_user(ADMIN_ID, Role.ADMIN), entry["id"])
    assert result["deleted"] is True


# ---------------------------------------------------------------------------
# API envelope
# ---------------------------------------------------------------------------


class _FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeDatabase:
    def transaction(self):
        return _FakeTransaction()


def _api(service: WhitelistService, user: CurrentUser) -> FastAPI:
    app = FastAPI()
    app.include_router(whitelist_router)

    @app.exception_handler(SecurityError)
    async def _handler(_request: Request, exc: SecurityError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[whitelist_service] = lambda: service
    app.dependency_overrides[get_database] = lambda: _FakeDatabase()
    return app


@pytest.mark.anyio
async def test_api_returns_the_shared_error_envelope_for_rbac():
    service = WhitelistService(FakeWhitelistStore(), workspace_id=WS)
    app = _api(service, _user(OPERATOR_A))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/whitelist",
            json={
                "scope": "WORKSPACE",
                "channel": "GMAIL",
                "matchType": "EXACT",
                "identifier": "finance@company.com",
            },
        )
    assert response.status_code == 403
    body = response.json()
    assert body["error"]["code"] == "FORBIDDEN"
    assert set(body["error"]) == {"code", "message", "details"}


# ---------------------------------------------------------------------------
# Audit integration and PII-free fallback
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_add_remove_and_block_audit_only_hashes_identifiers():
    repository = InMemoryAuditRepository()
    audit = AuditService(repository)
    store = FakeWhitelistStore()
    service = WhitelistService(store, audit=audit, workspace_id=WS)
    admin = _user(ADMIN_ID, Role.ADMIN)

    raw_email = "very.private.person@company.com"
    entry = await service.add(
        admin,
        scope="WORKSPACE",
        channel="GMAIL",
        match_type="EXACT",
        identifier=raw_email,
    )
    await service.remove(admin, entry["id"])

    gate = IngressGate(store, audit=audit, workspace_id=WS)
    raw_chat = "987654321"
    with pytest.raises(IngressBlocked):
        await gate.authorize(
            workspace_id=WS,
            operator_id=OPERATOR_A,
            channel="TELEGRAM",
            sender_identifier=raw_chat,
        )

    events = await repository.list_events(WS_UUID)
    assert [event.action for event in events] == [
        "WHITELIST_ADDED",
        "WHITELIST_REMOVED",
        "INGRESS_REJECTED_NOT_WHITELISTED",
    ]

    added, removed, blocked = events
    assert added.details["identifier_hash"] == sha256_hex(raw_email)
    assert removed.details["identifier_hash"] == sha256_hex(raw_email)
    assert blocked.details["identifier_hash"] == sha256_hex(raw_chat)
    assert blocked.details["channel"] == "TELEGRAM"

    serialized = json.dumps([event.details for event in events])
    assert raw_email not in serialized
    assert raw_chat not in serialized
    assert "@company.com" not in serialized
    assert all(len(event.details["identifier_hash"]) == 64 for event in events)


def test_pending_mapping_fallback_logs_hash_only(caplog):
    caplog.set_level(logging.WARNING, logger="src.security.whitelist")
    raw_email = "future.person@example.com"
    digest = sha256_hex(raw_email)

    # A deliberately unlisted action exercises the fallback kept for future,
    # uncatalogued actions. It must never carry the raw sender.
    log_pending_mapping(
        "WHITELIST_FUTURE_ACTION",
        actor=ADMIN_ID,
        role="ADMIN",
        source="WEB_APP",
        target="whitelist:future",
        workspace_id=WS,
        correlation_id=None,
        details={"identifier_hash": digest},
    )

    assert "WHITELIST_FUTURE_ACTION" in caplog.text
    assert digest in caplog.text
    assert raw_email not in caplog.text
