from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from telethon.errors import (
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)

import relay.account_pool as account_pool
from relay.account_pool import AccountStore, MultiAccountGateway, WebAccountLoginService
from relay.telegram_gateway import TelethonGateway


class LoginClient:
    def __init__(self) -> None:
        self.connected = False
        self.disconnects = 0
        self.sent_phones: list[str] = []
        self.sign_ins: list[dict[str, Any]] = []
        self.requires_password = False
        self.code_error: Exception | None = None
        self.password_error: Exception | None = None
        self.send_error: Exception | None = None
        self.send_started = asyncio.Event()
        self.send_release: asyncio.Event | None = None
        self.sign_started = asyncio.Event()
        self.sign_release: asyncio.Event | None = None
        self.me = SimpleNamespace(id=123456789, first_name="搬运测试号", username="relay_test")
        self.session = SimpleNamespace(save=lambda: "stored-authorized-session")

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False
        self.disconnects += 1

    def is_connected(self) -> bool:
        return self.connected

    async def send_code_request(self, phone: str) -> SimpleNamespace:
        self.sent_phones.append(phone)
        self.send_started.set()
        if self.send_release is not None:
            await self.send_release.wait()
        if self.send_error is not None:
            raise self.send_error
        return SimpleNamespace(phone_code_hash="sent-request-code-hash")

    async def sign_in(self, **kwargs: Any) -> None:
        self.sign_ins.append(kwargs)
        self.sign_started.set()
        if self.sign_release is not None:
            await self.sign_release.wait()
        if "password" in kwargs:
            if self.password_error is not None:
                raise self.password_error
            return
        if self.code_error is not None:
            raise self.code_error
        if self.requires_password:
            raise SessionPasswordNeededError(request=None)

    async def get_me(self) -> SimpleNamespace:
        return self.me


class AuthenticatedGateway:
    def __init__(self, label: str) -> None:
        self.label = label
        self.client = SimpleNamespace(
            is_connected=lambda: True,
            get_me=self.get_me,
        )
        self.listeners: list[Any] = []

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    async def get_me(self) -> SimpleNamespace:
        return SimpleNamespace(premium=False, deleted=False, restricted=False)

    def install_live_handler(self, callback: Any) -> None:
        self.listeners.append(callback)


@dataclass
class LoginHarness:
    service: WebAccountLoginService
    clients: list[LoginClient]
    next_client: LoginClient | None = None

    async def start(self, *, label: str = "", phone: str = "+8613800000000") -> str:
        return await self.service.start(123, "a" * 32, phone, label)


@pytest_asyncio.fixture
async def login_harness(tmp_path, monkeypatch):
    pool = MultiAccountGateway(None, AccountStore(tmp_path / "accounts.json"))
    harness = LoginHarness(WebAccountLoginService(pool), [])

    def client_factory(*_args: Any, **_kwargs: Any) -> LoginClient:
        client = harness.next_client or LoginClient()
        harness.next_client = None
        harness.clients.append(client)
        return client

    monkeypatch.setattr(account_pool, "TelegramClient", client_factory)
    monkeypatch.setattr(
        TelethonGateway,
        "from_credentials",
        lambda *_args, **kwargs: AuthenticatedGateway(kwargs["label"]),
    )
    yield harness
    await harness.service.close()


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("api_id", 0, "invalid_api_id"),
        ("api_id", True, "invalid_api_id"),
        ("api_id", "123", "invalid_api_id"),
        ("api_hash", "bad", "invalid_api_hash"),
        ("phone", "13800000000", "invalid_phone"),
        ("phone", "+013800000000", "invalid_phone"),
        ("label", "长" * 81, "invalid_label"),
        ("premium_expires_at", "2026-02-31", "invalid_premium_expiry"),
    ],
)
async def test_start_validates_before_any_client_or_code_request(
    login_harness, field, value, error
) -> None:
    payload = dict(api_id=123, api_hash="a" * 32, phone="+8613800000000", label="")
    payload[field] = value
    with pytest.raises(ValueError, match=f"^{error}$"):
        await login_harness.service.start(**payload)
    assert not login_harness.clients
    assert not login_harness.service.pending


async def test_code_login_uses_matching_hash_and_registers_shared_reader(login_harness) -> None:
    harness = login_harness

    async def callback(_message) -> None:
        pass

    harness.service.pool.install_live_handler(callback)
    login_id = await harness.start()
    client = harness.clients[0]
    result = await harness.service.complete(login_id, "12345")

    assert result == {
        "password_required": False,
        "account_id": "123456789",
        "label": "搬运测试号",
    }
    assert client.sign_ins == [
        {
            "phone": "+8613800000000",
            "code": "12345",
            "phone_code_hash": "sent-request-code-hash",
        }
    ]
    assert client.disconnects == 1
    assert not harness.service.pending
    assert not harness.service._expiry_tasks
    assert harness.service.pool.has_reader
    await harness.service.pool.wait_until_ready()
    assert harness.service.pool.primary.listeners == [callback]
    stored = await harness.service.pool.store.load()
    assert len(stored) == 1
    assert stored[0].string_session == "stored-authorized-session"
    assert stored[0].phone_hint == "***0000"
    public = (await harness.service.pool.public_accounts())[0]
    assert public["id"] == "123456789" and public["reader"] is True
    assert not {"api_hash", "string_session", "phone", "password", "code"} & public.keys()


@pytest.mark.parametrize(
    ("label", "first_name", "username", "expected"),
    [
        ("网页指定名称", "真实昵称", "username", "网页指定名称"),
        ("", "真实昵称", "username", "真实昵称"),
        ("", None, "username", "username"),
        ("", None, None, "123456789"),
    ],
)
async def test_label_preserves_web_choice_or_telegram_identity(
    login_harness, label, first_name, username, expected
) -> None:
    login_id = await login_harness.start(label=label)
    login_harness.clients[0].me.first_name = first_name
    login_harness.clients[0].me.username = username
    assert (await login_harness.service.complete(login_id, "12345"))["label"] == expected


async def test_password_step_does_not_resubmit_consumed_code(login_harness) -> None:
    login_id = await login_harness.start()
    client = login_harness.clients[0]
    client.requires_password = True
    assert await login_harness.service.complete(login_id, "12345") == {"password_required": True}
    pending = login_harness.service.pending[login_id]
    assert pending.password_required and pending.attempts == 0
    assert not hasattr(pending, "code") and not hasattr(pending, "password")

    result = await login_harness.service.complete(login_id, password="user-two-factor-password")
    assert result["password_required"] is False
    assert client.sign_ins[1:] == [{"password": "user-two-factor-password"}]
    assert client.disconnects == 1


async def test_web_single_request_with_password_remains_supported(login_harness) -> None:
    login_id = await login_harness.start(label="web account")
    client = login_harness.clients[0]
    client.requires_password = True
    result = await login_harness.service.complete(login_id, "12345", "two-factor-password")
    assert result["label"] == "web account"
    assert len(client.sign_ins) == 2
    assert client.sign_ins[1] == {"password": "two-factor-password"}


async def test_invalid_code_can_retry_without_exposing_rpc_context(login_harness) -> None:
    login_id = await login_harness.start()
    client = login_harness.clients[0]
    client.code_error = PhoneCodeInvalidError(request="PRIVATE OTP CONTEXT")
    with pytest.raises(ValueError) as exc:
        await login_harness.service.complete(login_id, "00000")
    assert str(exc.value) == "invalid_code" and exc.value.__cause__ is None
    assert login_harness.service.pending[login_id].attempts == 1
    assert client.connected
    client.code_error = None
    assert (await login_harness.service.complete(login_id, "12345"))["account_id"] == "123456789"


async def test_invalid_password_can_retry_without_resubmitting_code(login_harness) -> None:
    login_id = await login_harness.start()
    client = login_harness.clients[0]
    client.requires_password = True
    await login_harness.service.complete(login_id, "12345")
    client.password_error = PasswordHashInvalidError(request="PRIVATE PASSWORD CONTEXT")
    with pytest.raises(ValueError) as exc:
        await login_harness.service.complete(login_id, password="incorrect-password")
    assert str(exc.value) == "invalid_password" and exc.value.__cause__ is None
    assert login_harness.service.pending[login_id].attempts == 1
    client.password_error = None
    await login_harness.service.complete(login_id, password="correct-password")
    assert sum("code" in call for call in client.sign_ins) == 1
    assert sum("password" in call for call in client.sign_ins) == 2


@pytest.mark.parametrize("kind", ["rpc_code", "rpc_password", "malformed_code", "long_password"])
async def test_five_failed_attempts_destroy_session(login_harness, kind) -> None:
    login_id = await login_harness.start()
    client = login_harness.clients[0]
    if kind in {"rpc_password", "long_password"}:
        client.requires_password = True
        await login_harness.service.complete(login_id, "12345")
    if kind == "rpc_code":
        client.code_error = PhoneCodeInvalidError(request=None)
    if kind == "rpc_password":
        client.password_error = PasswordHashInvalidError(request=None)
    code = "bad" if kind == "malformed_code" else "12345"
    password = "p" * 257 if kind == "long_password" else "bad-password"
    for attempt in range(5):
        with pytest.raises(ValueError, match="^invalid_(code|password)$"):
            await login_harness.service.complete(login_id, code, password)
        assert (login_id in login_harness.service.pending) is (attempt < 4)
    assert client.disconnects == 1
    assert not login_harness.service._expiry_tasks
    with pytest.raises(ValueError, match="login session expired"):
        await login_harness.service.complete(login_id, "12345")


async def test_expired_telegram_code_is_cancelled_immediately(login_harness) -> None:
    login_id = await login_harness.start()
    client = login_harness.clients[0]
    client.code_error = PhoneCodeExpiredError(request="PRIVATE PHONE CONTEXT")
    with pytest.raises(ValueError, match="^code_expired$"):
        await login_harness.service.complete(login_id, "12345")
    assert login_id not in login_harness.service.pending
    assert client.disconnects == 1


async def test_cancel_is_idempotent_and_clears_timer_without_credentials(login_harness) -> None:
    login_id = await login_harness.start()
    pending_repr = repr(login_harness.service.pending[login_id])
    assert "+8613800000000" not in pending_repr and "a" * 32 not in pending_repr
    assert "sent-request-code-hash" not in pending_repr
    assert await login_harness.service.cancel(login_id) is True
    assert await login_harness.service.cancel(login_id) is False
    assert login_harness.clients[0].disconnects == 1
    assert not login_harness.service._expiry_tasks


async def test_ttl_is_checked_before_code_submission(login_harness) -> None:
    login_id = await login_harness.start()
    login_harness.service.pending[login_id].created_at -= login_harness.service.login_ttl_seconds
    with pytest.raises(ValueError, match="login session expired"):
        await login_harness.service.complete(login_id, "12345")
    assert login_harness.clients[0].sign_ins == []
    assert login_harness.clients[0].disconnects == 1


async def test_ttl_disconnects_without_any_followup_requests(login_harness) -> None:
    login_harness.service.login_ttl_seconds = 0.03
    login_id = await login_harness.start()
    await asyncio.sleep(0.07)
    assert login_id not in login_harness.service.pending
    assert login_harness.clients[0].disconnects == 1
    assert not login_harness.service._expiry_tasks


async def test_close_cleans_all_sessions_and_prevents_reopening(login_harness) -> None:
    await login_harness.start()
    await login_harness.start(phone="+8613900000000")
    assert await login_harness.service.close() is None
    assert not login_harness.service.pending
    assert not login_harness.service._expiry_tasks
    assert all(client.disconnects == 1 for client in login_harness.clients)
    await login_harness.service.close()
    with pytest.raises(ValueError, match="^login_service_closed$"):
        await login_harness.start()
    assert len(login_harness.clients) == 2


async def test_two_concurrent_completions_only_submit_code_once(login_harness) -> None:
    login_id = await login_harness.start()
    client = login_harness.clients[0]
    client.sign_release = asyncio.Event()
    first = asyncio.create_task(login_harness.service.complete(login_id, "12345"))
    await client.sign_started.wait()
    second = asyncio.create_task(login_harness.service.complete(login_id, "12345"))
    await asyncio.sleep(0)
    assert len(client.sign_ins) == 1
    client.sign_release.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert results[0]["account_id"] == "123456789"
    assert isinstance(results[1], ValueError)
    assert str(results[1]) == "login session expired"
    assert len(await login_harness.service.pool.store.load()) == 1
    assert client.disconnects == 1


async def test_concurrent_starts_cannot_exceed_pending_limit(login_harness) -> None:
    login_harness.service.maximum_pending = 1
    client = LoginClient()
    client.send_release = asyncio.Event()
    login_harness.next_client = client
    first = asyncio.create_task(login_harness.start())
    await client.send_started.wait()
    second = asyncio.create_task(login_harness.start(phone="+8613900000000"))
    await asyncio.sleep(0)
    client.send_release.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert isinstance(results[0], str)
    assert isinstance(results[1], ValueError)
    assert str(results[1]) == "too_many_pending_logins"
    assert len(login_harness.clients) == 1
    assert len(login_harness.service.pending) == 1


async def test_close_during_start_does_not_leave_a_new_connection(login_harness) -> None:
    client = LoginClient()
    client.send_release = asyncio.Event()
    login_harness.next_client = client
    start = asyncio.create_task(login_harness.start())
    await client.send_started.wait()
    close = asyncio.create_task(login_harness.service.close())
    await asyncio.sleep(0)
    client.send_release.set()
    with pytest.raises(ValueError, match="^login_service_closed$"):
        await start
    await close
    assert client.disconnects == 1
    assert not login_harness.service.pending


async def test_cancelled_submission_releases_client(login_harness) -> None:
    login_id = await login_harness.start()
    client = login_harness.clients[0]
    client.sign_release = asyncio.Event()
    complete = asyncio.create_task(login_harness.service.complete(login_id, "12345"))
    await client.sign_started.wait()
    complete.cancel()
    with pytest.raises(asyncio.CancelledError):
        await complete
    assert client.disconnects == 1
    assert not login_harness.service.pending
    assert not login_harness.service._expiry_tasks


async def test_failed_code_request_disconnects_without_registering_pending(login_harness) -> None:
    client = LoginClient()
    client.send_error = OSError("network interrupted")
    login_harness.next_client = client
    with pytest.raises(OSError, match="network interrupted"):
        await login_harness.start()
    assert client.disconnects == 1
    assert not login_harness.service.pending
    assert not login_harness.service._expiry_tasks


async def test_pool_registration_failure_can_retry_without_reusing_code(
    login_harness, monkeypatch
) -> None:
    login_id = await login_harness.start()
    client = login_harness.clients[0]
    actual_add = login_harness.service.pool.add_account
    calls = 0

    async def flaky_add(config, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("temporary account registration failure")
        await actual_add(config, **kwargs)

    monkeypatch.setattr(login_harness.service.pool, "add_account", flaky_add)
    with pytest.raises(OSError, match="temporary account registration failure"):
        await login_harness.service.complete(login_id, "12345")
    assert login_harness.service.pending[login_id].authenticated
    await login_harness.service.complete(login_id)
    assert len(client.sign_ins) == 1
    assert calls == 2
