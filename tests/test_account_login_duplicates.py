from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from types import SimpleNamespace

import pytest

import relay.account_pool as account_pool
from relay.account_pool import (
    AccountStore,
    MultiAccountGateway,
    TelegramAccountConfig,
    WebAccountLoginService,
    phone_fingerprint,
)

PHONE = "+8613800138000"
OTHER_PHONE = "+8613900138000"
HASH = "a" * 32


class SDKClient:
    def __init__(self, session, harness):
        self.harness = harness
        self.session_value = session.value
        self.connected = False
        self.disconnects = 0
        self.sent_phones = []
        self.sign_ins = []
        self.me_reads = 0
        self.me = harness.saved_sessions.get(self.session_value)
        self.session = SimpleNamespace(save=lambda: f"authorized-{self.me.id}")

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False
        self.disconnects += 1

    def is_connected(self):
        return self.connected

    async def send_code_request(self, phone):
        self.sent_phones.append(phone)
        self.me = SimpleNamespace(
            id=self.harness.phone_ids.get(phone, 101), phone=phone[1:], first_name="new account"
        )
        return SimpleNamespace(phone_code_hash="test-only-code-hash")

    async def sign_in(self, **kwargs):
        self.sign_ins.append(kwargs)
        await asyncio.sleep(0)

    async def get_me(self):
        self.me_reads += 1
        return self.me


class ExistingClient:
    def __init__(self, account_id, phone):
        self.me = SimpleNamespace(id=account_id, phone=phone.lstrip("+"))
        self.me_reads = 0
        self.disconnects = 0

    async def get_me(self):
        self.me_reads += 1
        return self.me

    async def disconnect(self):
        self.disconnects += 1


class Gateway:
    def __init__(self, account_id, phone, label="existing account"):
        self.client = ExistingClient(account_id, phone)
        self.label = label

    async def connect(self):
        pass

    async def disconnect(self):
        await self.client.disconnect()

    def install_live_handler(self, callback):
        self.callback = callback


@pytest.fixture
async def env(tmp_path, monkeypatch):
    harness = SimpleNamespace(
        clients=[], phone_ids={PHONE: 101, OTHER_PHONE: 202}, saved_sessions={}, gateways=[]
    )
    monkeypatch.setattr(
        account_pool, "StringSession", lambda value="": SimpleNamespace(value=value)
    )

    def factory(session, *_args):
        client = SDKClient(session, harness)
        harness.clients.append(client)
        return client

    def gateway_factory(_api_id, _hash, session, *, label):
        identity = int(session.removeprefix("authorized-"))
        phone = next(number for number, user_id in harness.phone_ids.items() if user_id == identity)
        gateway = Gateway(identity, phone, label)
        harness.gateways.append(gateway)
        return gateway

    monkeypatch.setattr(account_pool, "TelegramClient", factory)
    monkeypatch.setattr(account_pool.TelethonGateway, "from_credentials", gateway_factory)
    harness.store = AccountStore(tmp_path / "accounts.json")
    harness.pool = MultiAccountGateway(None, harness.store)
    harness.service = WebAccountLoginService(harness.pool)
    yield harness
    await harness.service.close()


def saved(account_id="101", *, enabled=True, fingerprint="", session="legacy-session"):
    return TelegramAccountConfig(
        id=account_id,
        label="saved account",
        api_id=123,
        api_hash=HASH,
        string_session=session,
        phone_hint="***8000",
        enabled=enabled,
        phone_fingerprint=fingerprint,
    )


async def start(env, phone=PHONE, *, service=None):
    return await (service or env.service).start(123, HASH, phone, "")


@pytest.mark.parametrize("enabled", [True, False])
async def test_saved_full_phone_fingerprint_blocks_login_before_client_or_code(env, enabled):
    original = saved(enabled=enabled, fingerprint=phone_fingerprint(PHONE))
    await env.store.upsert(original)
    before = env.store.path.read_bytes()
    with pytest.raises(ValueError, match="^account_already_exists$"):
        await start(env)
    assert not env.clients and not env.service.pending
    assert env.store.path.read_bytes() == before
    assert (await env.store.load())[0] == original


async def test_restart_reads_saved_fingerprint_without_plain_phone_or_public_exposure(env):
    login_id = await start(env)
    await env.service.complete(login_id, "12345")
    persisted = json.loads(env.store.path.read_text(encoding="utf-8"))["accounts"][0]
    assert persisted["phone_fingerprint"] == phone_fingerprint(PHONE)
    assert PHONE not in env.store.path.read_text(encoding="utf-8")
    assert PHONE[1:] not in env.store.path.read_text(encoding="utf-8")
    config = (await env.store.load())[0]
    assert config.phone_fingerprint not in repr(config)
    reloaded = AccountStore(env.store.path)
    service = WebAccountLoginService(MultiAccountGateway(None, reloaded))
    try:
        with pytest.raises(ValueError, match="^account_already_exists$"):
            await start(env, service=service)
        assert len(env.clients) == 1
        public = await service.pool.public_accounts()
        assert "phone_fingerprint" not in public[0]
    finally:
        await service.close()


async def test_same_phone_pending_rejects_retry_without_resending_or_extending_ttl(env):
    login_id = await start(env)
    pending = env.service.pending[login_id]
    created_at = pending.created_at
    with pytest.raises(ValueError, match="^phone_login_pending$"):
        await start(env)
    assert env.service.pending == {login_id: pending}
    assert pending.created_at == created_at and pending.client.connected
    assert len(env.clients) == 1 and env.clients[0].sent_phones == [PHONE]
    assert env.clients[0].disconnects == 0
    await env.service.complete(login_id, "12345")
    assert len(await env.store.load()) == 1


async def test_concurrent_same_phone_starts_send_only_one_code(env):
    results = await asyncio.gather(start(env), start(env), return_exceptions=True)
    assert sum(isinstance(result, str) for result in results) == 1
    failures = [result for result in results if isinstance(result, ValueError)]
    assert len(failures) == 1 and str(failures[0]) == "phone_login_pending"
    assert len(env.clients) == 1 and env.clients[0].sent_phones == [PHONE]


async def test_manual_cancel_allows_new_login_for_same_unsaved_phone(env):
    first = await start(env)
    await env.service.cancel(first)
    second = await start(env)
    assert first != second and len(env.clients) == 2
    assert env.clients[0].disconnects == 1 and env.clients[1].connected


async def test_expired_pending_does_not_block_new_code_request(env):
    first = await start(env)
    env.service.pending[first].created_at -= env.service.login_ttl_seconds
    second = await start(env)
    assert first not in env.service.pending and second in env.service.pending
    assert env.clients[0].disconnects == 1 and len(env.clients) == 2


@pytest.mark.parametrize("enabled", [True, False])
async def test_real_telegram_id_rejects_existing_saved_account_without_upsert(env, enabled):
    login_id = await start(env)
    original = saved(enabled=enabled)
    await env.store.upsert(original)
    before = env.store.path.read_bytes()
    with pytest.raises(ValueError, match="^account_already_exists$"):
        await env.service.complete(login_id, "12345")
    assert env.store.path.read_bytes() == before
    assert not env.service.pending and not env.service._expiry_tasks
    assert env.clients[0].disconnects == 1 and not env.gateways
    assert (await env.store.load())[0] == original


async def test_existing_live_account_is_not_replaced_or_disconnected(env):
    login_id = await start(env)
    original = saved(fingerprint=phone_fingerprint(PHONE))
    gateway = Gateway(101, PHONE)
    env.pool.primary = gateway
    env.pool.gateways = [(original, gateway)]
    with pytest.raises(ValueError, match="^account_already_exists$"):
        await env.service.complete(login_id, "12345")
    assert env.pool.primary is gateway and env.pool.gateways == [(original, gateway)]
    assert gateway.client.disconnects == 0 and env.clients[0].disconnects == 1
    assert not env.gateways and not env.store.path.exists()


async def test_live_account_full_phone_blocks_before_code_even_without_store_entry(env):
    config = saved(fingerprint=phone_fingerprint(PHONE))
    gateway = Gateway(101, PHONE)
    env.pool.primary = gateway
    env.pool.gateways = [(config, gateway)]
    with pytest.raises(ValueError, match="^account_already_exists$"):
        await start(env)
    assert not env.clients and gateway.client.me_reads == 0
    assert gateway.client.disconnects == 0 and not env.store.path.exists()


async def test_environment_primary_full_phone_blocks_before_code_without_disconnect(env):
    primary = Gateway(101, PHONE, "primary")
    env.pool.primary = env.pool.environment_primary = primary
    env.pool.gateways = [(None, primary)]
    with pytest.raises(ValueError, match="^account_already_exists$"):
        await start(env)
    assert primary.client.me_reads == 1 and primary.client.disconnects == 0
    assert not env.clients and not env.service.pending


async def test_environment_primary_real_id_blocks_completion_and_preserves_reader(env):
    login_id = await start(env)
    primary = Gateway(101, OTHER_PHONE, "primary")
    env.pool.primary = env.pool.environment_primary = primary
    env.pool.gateways = [(None, primary)]
    with pytest.raises(ValueError, match="^account_already_exists$"):
        await env.service.complete(login_id, "12345")
    assert env.pool.primary is primary and env.pool.gateways == [(None, primary)]
    assert primary.client.disconnects == 0 and not env.gateways
    assert env.clients[0].disconnects == 1 and not env.service.pending


async def test_external_primary_cannot_be_verified_does_not_allow_unchecked_login(env, monkeypatch):
    primary = Gateway(101, PHONE, "primary")
    env.pool.primary = env.pool.environment_primary = primary
    env.pool.gateways = [(None, primary)]

    async def unavailable():
        raise OSError("PRIVATE EXISTING ACCOUNT DETAILS")

    monkeypatch.setattr(primary.client, "get_me", unavailable)
    with pytest.raises(ValueError, match="^account_verification_unavailable$") as exc:
        await start(env)
    assert "PRIVATE" not in str(exc.value)
    assert not env.clients and primary.client.disconnects == 0


async def test_external_primary_verification_failure_at_complete_cannot_replace_it(
    env, monkeypatch
):
    login_id = await start(env)
    primary = Gateway(101, OTHER_PHONE, "primary")
    env.pool.primary = env.pool.environment_primary = primary
    env.pool.gateways = [(None, primary)]

    async def unavailable():
        raise OSError("PRIVATE EXISTING ACCOUNT DETAILS")

    monkeypatch.setattr(primary.client, "get_me", unavailable)
    with pytest.raises(ValueError, match="^account_verification_unavailable$"):
        await env.service.complete(login_id, "12345")
    assert env.pool.primary is primary and primary.client.disconnects == 0
    assert not env.gateways and not env.store.path.exists()
    assert login_id in env.service.pending


async def test_two_different_numbers_with_same_last_four_digits_both_login_normally(env):
    first = await start(env)
    await env.service.complete(first, "12345")
    second = await start(env, OTHER_PHONE)
    await env.service.complete(second, "54321")
    stored = await env.store.load()
    assert {account.id for account in stored} == {"101", "202"}
    assert {account.phone_hint for account in stored} == {"***8000"}
    assert len({account.phone_fingerprint for account in stored}) == 2
    assert len(env.gateways) == 2 and env.gateways[0].client.disconnects == 0


async def test_concurrent_sessions_returning_same_telegram_id_register_only_once(env):
    env.phone_ids[OTHER_PHONE] = 101
    first, second = await asyncio.gather(start(env), start(env, OTHER_PHONE))
    results = await asyncio.gather(
        env.service.complete(first, "12345"),
        env.service.complete(second, "54321"),
        return_exceptions=True,
    )
    assert sum(isinstance(result, dict) for result in results) == 1
    failures = [result for result in results if isinstance(result, ValueError)]
    assert len(failures) == 1 and str(failures[0]) == "account_already_exists"
    assert len(await env.store.load()) == 1 and len(env.gateways) == 1
    assert env.gateways[0].client.disconnects == 0
    assert not env.service.pending and all(client.disconnects == 1 for client in env.clients)


async def test_two_service_adapters_share_registration_lock_for_same_account(env):
    env.phone_ids[OTHER_PHONE] = 101
    other_service = WebAccountLoginService(env.pool)
    try:
        first = await start(env)
        second = await start(env, OTHER_PHONE, service=other_service)
        results = await asyncio.gather(
            env.service.complete(first, "12345"),
            other_service.complete(second, "54321"),
            return_exceptions=True,
        )
        assert sum(isinstance(result, dict) for result in results) == 1
        assert [str(result) for result in results if isinstance(result, ValueError)] == [
            "account_already_exists"
        ]
        assert len(await env.store.load()) == 1 and len(env.gateways) == 1
        assert env.gateways[0].client.disconnects == 0
    finally:
        await other_service.close()


async def test_legacy_active_account_phone_is_verified_read_only(env):
    config = saved()
    gateway = Gateway(101, PHONE)
    await env.store.upsert(config)
    env.pool.primary = gateway
    env.pool.gateways = [(config, gateway)]
    with pytest.raises(ValueError, match="^account_already_exists$"):
        await start(env)
    assert gateway.client.me_reads == 1 and gateway.client.disconnects == 0
    assert not env.clients and not env.service.pending


async def test_legacy_disabled_account_phone_uses_its_authorized_session_without_code(env):
    config = saved(enabled=False)
    await env.store.upsert(config)
    env.saved_sessions[config.string_session] = SimpleNamespace(id=101, phone=PHONE[1:])
    before = env.store.path.read_bytes()
    with pytest.raises(ValueError, match="^account_already_exists$"):
        await start(env)
    assert len(env.clients) == 1
    assert env.clients[0].sent_phones == [] and env.clients[0].sign_ins == []
    assert env.clients[0].me_reads == 1 and env.clients[0].disconnects == 1
    assert env.store.path.read_bytes() == before and not env.service.pending


async def test_legacy_masked_tail_cannot_block_a_different_number(env):
    config = saved(enabled=False)
    await env.store.upsert(config)
    env.saved_sessions[config.string_session] = SimpleNamespace(id=101, phone=PHONE[1:])
    login_id = await start(env, OTHER_PHONE)
    await env.service.complete(login_id, "12345")
    assert {config.id for config in await env.store.load()} == {"101", "202"}
    assert env.clients[0].sent_phones == [] and env.clients[1].sent_phones == [OTHER_PHONE]


async def test_legacy_storage_without_new_optional_field_is_backward_compatible(env):
    payload = asdict(saved())
    del payload["phone_fingerprint"]
    env.store.path.write_text(json.dumps({"accounts": [payload]}), encoding="utf-8")
    loaded = await env.store.load()
    assert loaded[0].id == "101" and loaded[0].phone_fingerprint == ""


def test_full_number_fingerprint_is_canonical_and_not_tail_only():
    assert phone_fingerprint(PHONE) == phone_fingerprint(PHONE[1:])
    assert phone_fingerprint(PHONE) == phone_fingerprint("+86 (138) 0013-8000")
    assert phone_fingerprint(PHONE) != phone_fingerprint(OTHER_PHONE)
    assert phone_fingerprint("***8000") == "" and phone_fingerprint("") == ""
