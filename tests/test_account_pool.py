from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from relay.account_pool import (
    AccountStore,
    MultiAccountGateway,
    TelegramAccountConfig,
    WebAccountLoginService,
)
from relay.contracts import ChatAccess
from relay.domain import MessageBatch, SourceMessage, TextEntity
from relay.telegram_gateway import TelethonGateway


class FakeClient:
    def __init__(self, premium: bool = False, restricted: bool = False) -> None:
        self.premium = premium
        self.restricted = restricted

    def is_connected(self) -> bool:
        return True

    async def get_me(self):
        return SimpleNamespace(
            premium=self.premium,
            restricted=self.restricted,
            deleted=False,
            restriction_reason=[],
        )


class FakeGateway:
    def __init__(
        self,
        name: str,
        *,
        premium: bool = False,
        access: dict[int, tuple[bool, bool, bool]] | None = None,
    ) -> None:
        self.name = name
        self.label = name
        self.client = FakeClient(premium)
        self.calls = 0
        self.access = access or {}

    async def account_is_premium(self) -> bool:
        return self.client.premium

    async def connect(self) -> None:
        return None

    async def send_batch(self, _target: int, _batch: MessageBatch) -> list[int]:
        self.calls += 1
        return [self.calls]

    async def inspect_chat_access(self, chat_id: int) -> ChatAccess:
        readable, messages, media = self.access.get(chat_id, (True, True, True))
        return ChatAccess(chat_id, str(chat_id), readable, messages, media)

    async def disconnect(self) -> None:
        return None


def config(account_id: str, *, premium_expires_at: str | None = None):
    return TelegramAccountConfig(
        account_id,
        f"account-{account_id}",
        123,
        "hash",
        "session",
        "***0000",
        premium_expires_at=premium_expires_at,
    )


@pytest.mark.asyncio
async def test_account_store_upsert_and_toggle(tmp_path) -> None:
    store = AccountStore(tmp_path / "accounts.json")
    await store.upsert(config("1", premium_expires_at="2027-01-01"))
    await store.upsert(config("1", premium_expires_at="2028-01-01"))
    assert len(await store.load()) == 1
    assert (await store.load())[0].premium_expires_at == "2028-01-01"
    assert await store.set_enabled("1", False) is True
    assert (await store.load())[0].enabled is False
    await store.set_rotation_enabled(False)
    await store.upsert(config("2"))
    assert await store.rotation_enabled() is False


@pytest.mark.asyncio
async def test_send_round_robin_and_premium_routing(tmp_path) -> None:
    primary = FakeGateway("primary")
    premium = FakeGateway("premium", premium=True)
    pool = MultiAccountGateway(primary, AccountStore(tmp_path / "accounts.json"))
    pool.gateways.append((config("2"), premium))
    plain = MessageBatch(1, -100, [SourceMessage(-100, 1, datetime.now(UTC), text="hello")])
    await pool.send_batch(-200, plain)
    await pool.send_batch(-200, plain)
    assert primary.calls == 1 and premium.calls == 1

    custom = MessageBatch(
        1,
        -100,
        [
            SourceMessage(
                -100,
                2,
                datetime.now(UTC),
                text="😀",
                entities=[TextEntity("MessageEntityCustomEmoji", 0, 2, {"document_id": 1})],
            )
        ],
    )
    await pool.send_batch(-200, custom)
    assert primary.calls == 1
    assert premium.calls == 2


@pytest.mark.asyncio
async def test_accounts_are_automatically_assigned_per_task_permissions(tmp_path) -> None:
    primary = FakeGateway(
        "primary",
        access={-100: (True, False, False), -200: (True, False, False)},
    )
    first = FakeGateway(
        "first",
        access={-100: (True, False, False), -200: (True, True, True)},
    )
    second = FakeGateway(
        "second",
        access={-100: (False, False, False), -200: (True, True, True)},
    )
    pool = MultiAccountGateway(primary, AccountStore(tmp_path / "accounts.json"))
    pool.gateways.extend([(config("1"), first), (config("2"), second)])

    assert pool.cached_route_assignment(-100, -200, task_id=0) is None
    assignment = await pool.route_assignment(-100, -200)
    assert pool.cached_route_assignment(-100, -200, task_id=0) is assignment
    assert pool.cached_route_assignment(-100, -200, task_id=1) is None
    states = {str(item["account_id"]): item for item in assignment.accounts}
    assert states["1"]["eligible"] is True
    assert states["2"]["eligible"] is False
    assert states["2"]["reason"] == "source_unreadable"
    assert states["primary"]["eligible"] is False

    batch = MessageBatch(1, -100, [SourceMessage(-100, 1, datetime.now(UTC), text="hello")])
    await pool.send_batch(-200, batch)
    assert first.calls == 1
    assert primary.calls == 0 and second.calls == 0


@pytest.mark.asyncio
async def test_rotation_can_be_disabled_per_pool(tmp_path) -> None:
    primary = FakeGateway("primary")
    second = FakeGateway("second")
    pool = MultiAccountGateway(primary, AccountStore(tmp_path / "accounts.json"))
    pool.gateways.append((config("2"), second))
    await pool.set_rotation_enabled(False)
    batch = MessageBatch(1, -100, [SourceMessage(-100, 1, datetime.now(UTC), text="hello")])
    await pool.send_batch(-200, batch)
    await pool.send_batch(-200, batch)
    assert primary.calls == 2
    assert second.calls == 0


@pytest.mark.asyncio
async def test_each_task_has_an_independent_rotation_cursor(tmp_path) -> None:
    primary = FakeGateway("primary")
    second = FakeGateway("second")
    pool = MultiAccountGateway(primary, AccountStore(tmp_path / "accounts.json"))
    pool.gateways.append((config("2"), second))
    first_task = MessageBatch(
        101,
        -100,
        [SourceMessage(-100, 1, datetime.now(UTC), text="task one")],
    )
    second_task = MessageBatch(
        202,
        -100,
        [SourceMessage(-100, 2, datetime.now(UTC), text="task two")],
    )

    await pool.send_batch(-200, first_task)
    await pool.send_batch(-200, second_task)
    assert primary.calls == 2
    assert second.calls == 0

    await pool.send_batch(-200, first_task)
    assert primary.calls == 2
    assert second.calls == 1


@pytest.mark.asyncio
async def test_account_health_exposes_restriction_and_expiry(tmp_path) -> None:
    primary = FakeGateway("primary")
    restricted = FakeGateway("restricted")
    restricted.client.restricted = True
    pool = MultiAccountGateway(primary, AccountStore(tmp_path / "accounts.json"))
    item = config("3", premium_expires_at="2027-02-03")
    await pool.store.upsert(item)
    pool.gateways.append((item, restricted))

    accounts = await pool.public_accounts()
    account = next(value for value in accounts if value["id"] == "3")
    assert account["status"] == "restricted"
    assert account["receive_restricted"] is True
    assert account["send_restricted"] is True
    assert account["premium_expires_at"] == "2027-02-03"


@pytest.mark.asyncio
async def test_web_login_rejects_invalid_credentials_before_connecting(tmp_path) -> None:
    pool = MultiAccountGateway(FakeGateway("primary"), AccountStore(tmp_path / "accounts.json"))
    service = WebAccountLoginService(pool)
    with pytest.raises(ValueError, match="invalid_api_hash"):
        await service.start(123, "not-a-hash", "+8613800000000", "account")
    with pytest.raises(ValueError, match="invalid_phone"):
        await service.start(123, "a" * 32, "13800000000", "account")


@pytest.mark.asyncio
async def test_first_web_account_becomes_reader_without_environment_primary(
    tmp_path, monkeypatch
) -> None:
    first = FakeGateway("first", premium=True)
    monkeypatch.setattr(
        TelethonGateway,
        "from_credentials",
        lambda *_args, **_kwargs: first,
    )
    pool = MultiAccountGateway(None, AccountStore(tmp_path / "accounts.json"))
    assert pool.has_reader is False
    assert await pool.public_accounts() == []

    await pool.add_account(config("9"))

    assert pool.has_reader is True
    await pool.wait_until_ready()
    account = (await pool.public_accounts())[0]
    assert account["id"] == "9"
    assert account["reader"] is True
    assert await pool.set_enabled("9", False) is False
