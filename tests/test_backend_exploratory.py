from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from test_account_pool import FakeGateway, config
from test_admin_web import client_for, create_task, csrf_token, database, login

from relay.account_pool import AccountStore, MultiAccountGateway, WebAccountLoginService
from relay.contracts import ChatAccess, ResolvedMessageLink
from relay.models import ChannelCatalogEntry, RelayTask
from relay.task_service import TaskApplicationService, TaskValidationError
from relay.telegram_gateway import TelethonGateway

__all__ = ["database"]


class AccountCalls:
    def __init__(self):
        self.calls = []
        self.pool = SimpleNamespace()

    async def start(self, *args):
        self.calls.append(("start", args))
        return "isolated-login"

    async def complete(self, *args):
        self.calls.append(("complete", args))
        return {"password_required": True}

    async def cancel(self, *args):
        self.calls.append(("cancel", args))
        return True


@pytest.mark.parametrize(
    "path",
    [
        "login/start",
        "login/complete",
        "login/cancel",
        "rotation",
        "42/toggle",
    ],
)
@pytest.mark.parametrize("raw", ["[]", "null", '"not-an-object"', "{invalid"])
async def test_account_api_rejects_non_object_or_malformed_json_without_mutating(
    database, path, raw
):
    accounts = AccountCalls()
    client = await client_for(database, account_login=accounts)
    try:
        await login(client)
        response = await client.post(
            "/admin/api/accounts/" + path,
            data=raw,
            headers={
                "X-Relay-CSRF": await csrf_token(client),
                "Content-Type": "application/json",
            },
        )
        assert response.status == 400
        result = await response.json()
        assert result["ok"] is False and result["error"]
        assert not accounts.calls
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("key", "value", "error"),
    [
        ("api_hash", None, "invalid_api_hash"),
        ("api_hash", [], "invalid_api_hash"),
        ("phone", 12345, "invalid_phone"),
        ("label", {"name": "test"}, "invalid_label"),
        ("premium_expires_at", False, "invalid_premium_expiry"),
    ],
)
async def test_account_start_rejects_wrong_field_types_before_code_request(
    database, key, value, error
):
    accounts = AccountCalls()
    client = await client_for(database, account_login=accounts)
    try:
        await login(client)
        payload = {"api_id": 123, "api_hash": "a" * 32, "phone": "+8613800000000"}
        payload[key] = value
        response = await client.post(
            "/admin/api/accounts/login/start",
            json=payload,
            headers={"X-Relay-CSRF": await csrf_token(client)},
        )
        assert response.status == 400
        assert (await response.json())["error"] == error
        assert not accounts.calls
    finally:
        await client.close()


async def test_account_start_accepts_omitted_or_null_optional_premium_expiry(database):
    accounts = AccountCalls()
    client = await client_for(database, account_login=accounts)
    try:
        await login(client)
        headers = {"X-Relay-CSRF": await csrf_token(client)}
        payload = {"api_id": "123", "api_hash": "a" * 32, "phone": "+8613800000000"}
        for expiry in (None, "", "2027-01-01"):
            response = await client.post(
                "/admin/api/accounts/login/start",
                json={**payload, "premium_expires_at": expiry},
                headers=headers,
            )
            assert response.status == 200
            assert accounts.calls[-1] == (
                "start",
                (123, "a" * 32, "+8613800000000", "", expiry or None),
            )
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("key", "value"),
    [("login_id", 1), ("login_id", ""), ("code", 12345), ("password", None)],
)
async def test_login_completion_does_not_coerce_invalid_credentials(database, key, value):
    accounts = AccountCalls()
    client = await client_for(database, account_login=accounts)
    try:
        await login(client)
        payload = {"login_id": "isolated-login", "code": "12345", "password": ""}
        payload[key] = value
        response = await client.post(
            "/admin/api/accounts/login/complete",
            json=payload,
            headers={"X-Relay-CSRF": await csrf_token(client)},
        )
        assert response.status == 400
        assert (await response.json())["error"] == "invalid_login_input"
        assert not accounts.calls
    finally:
        await client.close()


@pytest.mark.parametrize("reader", [False, True])
async def test_enabling_online_account_is_idempotent_without_disconnect_or_replace(
    tmp_path, monkeypatch, reader
):
    account = config("42")
    gateway = FakeGateway("existing")
    disconnected = []

    async def disconnect():
        disconnected.append(True)

    def forbidden_factory(*_args, **_kwargs):
        raise AssertionError("An already online account must not be reconstructed")

    gateway.disconnect = disconnect
    monkeypatch.setattr(TelethonGateway, "from_credentials", forbidden_factory)
    pool = MultiAccountGateway(
        None if reader else FakeGateway("external"), AccountStore(tmp_path / "accounts.json")
    )
    await pool.store.upsert(account)
    pool.gateways.append((account, gateway))
    if reader:
        pool.primary = gateway
        pool._ready.set()
    before = list(pool.gateways)
    assert await pool.set_enabled("42", True)
    assert await pool.set_enabled("42", True)
    assert pool.gateways == before
    assert not disconnected
    assert (await pool.store.load())[0].enabled


@pytest.mark.parametrize("persist", [False, True])
async def test_failed_account_connection_is_closed_and_never_stored_or_registered(
    tmp_path, monkeypatch, persist
):
    gateway = FakeGateway("failed")
    disconnected = []

    async def connect():
        raise RuntimeError("isolated session is no longer authorized")

    async def disconnect():
        disconnected.append(True)

    gateway.connect, gateway.disconnect = connect, disconnect
    monkeypatch.setattr(TelethonGateway, "from_credentials", lambda *_args, **_kwargs: gateway)
    pool = MultiAccountGateway(None, AccountStore(tmp_path / "accounts.json"))
    with pytest.raises(RuntimeError, match="no longer authorized"):
        await pool.add_account(config("42"), persist=persist)
    assert disconnected == [True]
    assert not pool.gateways and not pool.has_reader
    assert not await pool.store.load()


@pytest.mark.parametrize("api_id", [2**31, 9999999999])
async def test_api_id_outside_telegram_signed_integer_range_is_rejected_before_connecting(
    tmp_path, api_id
):
    pool = MultiAccountGateway(None, AccountStore(tmp_path / "accounts.json"))
    service = WebAccountLoginService(pool)
    with pytest.raises(ValueError, match="^invalid_api_id$"):
        await service.start(api_id, "a" * 32, "+8613800000000", "")
    assert not service.pending and not pool.has_reader


async def test_enable_reconnects_an_offline_stored_account(tmp_path, monkeypatch):
    account = config("42")
    offline = FakeGateway("offline")
    offline.client.is_connected = lambda: False
    replacement = FakeGateway("replacement")
    creations = []

    def factory(*_args, **_kwargs):
        creations.append(True)
        return replacement

    monkeypatch.setattr(TelethonGateway, "from_credentials", factory)
    pool = MultiAccountGateway(None, AccountStore(tmp_path / "accounts.json"))
    await pool.store.upsert(account)
    pool.gateways.append((account, offline))
    pool.primary = offline
    assert await pool.set_enabled("42", True)
    assert creations == [True]
    assert pool.primary is replacement and pool.gateways == [(account, replacement)]
    assert await pool.set_enabled("42", True)
    assert creations == [True]


async def test_reconnecting_offline_reader_rebinds_live_updates_to_existing_takeover(
    tmp_path, monkeypatch
):
    account = config("42")
    offline = FakeGateway("offline reader")
    offline.client.is_connected = lambda: False
    takeover = FakeGateway("healthy sender")
    replacement = FakeGateway("reconnected account")
    listeners = []
    offline.install_live_handler = lambda _callback: None
    takeover.install_live_handler = lambda callback: listeners.append(callback)
    monkeypatch.setattr(TelethonGateway, "from_credentials", lambda *_args, **_kwargs: replacement)
    pool = MultiAccountGateway(None, AccountStore(tmp_path / "accounts.json"))
    await pool.store.upsert(account)
    pool.primary = offline
    pool.gateways = [(account, offline), (config("43"), takeover)]

    async def on_live_message(_message):
        pass

    pool.install_live_handler(on_live_message)
    assert await pool.set_enabled("42", True)
    assert pool.primary is takeover
    assert pool._listener_gateway is takeover
    assert listeners == [on_live_message]
    assert replacement in [gateway for _, gateway in pool.gateways]


async def test_failed_connection_cleanup_does_not_replace_the_original_error(tmp_path, monkeypatch):
    gateway = FakeGateway("failed")

    async def connect():
        raise RuntimeError("connection was rejected")

    async def disconnect():
        raise OSError("cleanup also failed")

    gateway.connect, gateway.disconnect = connect, disconnect
    monkeypatch.setattr(TelethonGateway, "from_credentials", lambda *_args, **_kwargs: gateway)
    pool = MultiAccountGateway(None, AccountStore(tmp_path / "accounts.json"))
    with pytest.raises(RuntimeError, match="connection was rejected"):
        await pool.add_account(config("42"))
    assert not pool.has_reader and not await pool.store.load()


class DraftGateway:
    async def inspect_chat_access(self, chat_id):
        return ChatAccess(chat_id, str(chat_id), True, True, True)

    async def latest_message_id(self, chat_id):
        return 20

    async def expand_album_boundary(self, chat_id, message_id):
        return message_id, message_id


async def test_confirmation_rechecks_stale_task_draft_against_committed_graph(database):
    gateway = DraftGateway()
    async with database.session() as session:
        service = TaskApplicationService(session, gateway)
        draft_a_b = await service.prepare_draft(ResolvedMessageLink(-101, "A", 1, None, None), -202)
    async with database.session() as session:
        service = TaskApplicationService(session, gateway)
        reverse = await service.prepare_draft(ResolvedMessageLink(-202, "B", 1, None, None), -101)
        await service.create(reverse, 1)
    with pytest.raises(TaskValidationError, match="搬运循环"):
        async with database.session() as session:
            await TaskApplicationService(session, gateway).create(draft_a_b, 1)
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(RelayTask)) == 1


@pytest.mark.parametrize(
    ("ready", "catalogs", "with_task"),
    [
        (False, [], False),
        (True, [], False),
        (True, ["source", "receiver"], False),
        (True, ["source", "receiver"], True),
    ],
)
async def test_overview_onboarding_reports_actual_account_channels_and_task_state(
    database, ready, catalogs, with_task
):
    async with database.session() as session:
        for index, kind in enumerate(catalogs):
            session.add(ChannelCatalogEntry(kind=kind, chat_id=-1001 - index, title=kind))
    if with_task:
        await create_task(database)

    async def premium():
        return False

    gateway = SimpleNamespace(has_reader=ready, account_is_premium=premium)
    client = await client_for(database, gateway=gateway)
    try:
        await login(client)
        response = await client.get("/admin/api/overview")
        assert response.status == 200
        value = await response.json()
        assert value["onboarding"] == {
            "account_ready": ready,
            "source_channels": catalogs.count("source"),
            "receiver_channels": catalogs.count("receiver"),
        }
        assert value["summary"]["tasks"] == int(with_task)
    finally:
        await client.close()
