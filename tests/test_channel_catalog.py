from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telethon.errors import (
    ChannelPrivateError,
    FloodWaitError,
    InviteRequestSentError,
    UserAlreadyParticipantError,
)
from telethon.tl import types
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
from test_bot_commands import Database

from relay.account_pool import AccountStore, MultiAccountGateway
from relay.channel_catalog import ChannelCatalogService
from relay.contracts import ChatAccess, FloodWait, ResolvedChannel
from relay.domain import TaskStatus
from relay.models import Base, ChannelCatalogEntry, RelayTask
from relay.telegram_gateway import TelethonGateway


class CatalogGateway:
    def __init__(self):
        self.calls = []
        self.readable = True
        self.channel = ResolvedChannel(-1000011111, "测试频道", "catalog_test")

    async def resolve_channel(self, ref, *, join=True):
        self.calls.append((ref, join))
        return self.channel

    async def inspect_chat_access(self, chat_id):
        # A receiver can be registered before the owner promotes the account.
        return ChatAccess(chat_id, "测试频道", self.readable, False, False)


@pytest.fixture
async def catalog(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'catalog.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    database = Database(async_sessionmaker(engine, expire_on_commit=False))
    gateway = CatalogGateway()
    yield SimpleNamespace(
        service=ChannelCatalogService(database, gateway), db=database, gateway=gateway
    )
    await engine.dispose()


async def add_original_task(database, source, receiver):
    async with database.session() as session:
        session.add(
            RelayTask(
                source_chat_id=source,
                source_title=f"来源 {source}",
                target_chat_id=receiver,
                target_title=f"接收 {receiver}",
                start_message_id=1,
                normalized_start_message_id=1,
                status=TaskStatus.PAUSED,
                paused=True,
            )
        )


async def test_add_channel_joins_and_persists_without_creating_a_task(catalog):
    entry = await catalog.service.add("source", " @catalog_test ")
    assert catalog.gateway.calls == [("@catalog_test", True)]
    assert (entry.kind, entry.title, entry.username, entry.binding_count) == (
        "source",
        "测试频道",
        "catalog_test",
        0,
    )
    assert await catalog.service.get(entry.id) == entry
    async with catalog.db.session() as session:
        assert await session.scalar(select(func.count(RelayTask.id))) == 0


async def test_source_and_receiver_catalogs_are_distinct_and_idempotent(catalog):
    source = await catalog.service.add("source", "@catalog_test")
    same = await catalog.service.add("source", "https://t.me/catalog_test")
    receiver = await catalog.service.add("receiver", "@catalog_test")
    assert source.id == same.id
    assert source.id != receiver.id
    assert (await catalog.service.list("source")) == [source]
    assert (await catalog.service.list("receiver")) == [receiver]


async def test_existing_bindings_import_known_channels_once_without_joining(catalog):
    await add_original_task(catalog.db, -101, -202)
    await add_original_task(catalog.db, -303, -404)
    assert await catalog.service.seed_existing() == 4
    assert await catalog.service.seed_existing() == 0
    assert [entry.chat_id for entry in await catalog.service.list("source")] == [-101, -303]
    assert [entry.chat_id for entry in await catalog.service.list("receiver")] == [-202, -404]
    assert all(entry.binding_count == 1 for entry in await catalog.service.list("receiver"))
    assert catalog.gateway.calls == []


async def test_remove_bound_channel_preserves_original_task(catalog):
    await add_original_task(catalog.db, -101, -202)
    source = (await catalog.service.list("source"))[0]
    with pytest.raises(ValueError, match="先删除频道绑定"):
        await catalog.service.remove(source.id)
    assert await catalog.service.get(source.id) == source
    async with catalog.db.session() as session:
        assert await session.scalar(select(func.count(RelayTask.id))) == 1


async def test_remove_unbound_channel_only_removes_catalog_entry(catalog):
    source = await catalog.service.add("source", "@catalog_test")
    receiver = await catalog.service.add("receiver", "@catalog_test")
    assert await catalog.service.remove(source.id)
    assert not await catalog.service.remove(source.id)
    assert await catalog.service.get(receiver.id) == receiver


async def test_unreadable_channel_is_not_falsely_registered(catalog):
    catalog.gateway.readable = False
    with pytest.raises(ValueError, match="无法读取"):
        await catalog.service.add("source", "@catalog_test")
    async with catalog.db.session() as session:
        assert await session.scalar(select(func.count(ChannelCatalogEntry.id))) == 0


@pytest.mark.parametrize("kind", ["target", "", "source;drop"])
async def test_catalog_kind_is_validated_before_network(catalog, kind):
    with pytest.raises(ValueError, match="频道类型"):
        await catalog.service.add(kind, "@catalog_test")
    assert catalog.gateway.calls == []


async def test_catalog_pagination_is_stable_and_bounded(catalog):
    await add_original_task(catalog.db, -101, -202)
    await add_original_task(catalog.db, -303, -404)
    sources = await catalog.service.list("source")
    assert await catalog.service.list("source", 1, 1) == sources[1:]
    with pytest.raises(ValueError, match="分页"):
        await catalog.service.list("source", 0, 101)


def channel():
    return types.Channel(
        id=111,
        title="测试公开频道",
        photo=types.ChatPhotoEmpty(),
        date=datetime.now(UTC),
        broadcast=True,
        username="catalog_test",
        access_hash=123,
    )


class TelegramClientFake:
    def __init__(self, *, pending=False, private=False, already=False, existing_invite=False):
        self.calls = []
        self.entity_refs = []
        self.entity = channel()
        self.pending = pending
        self.private = private
        self.already = already
        self.existing_invite = existing_invite

    async def get_entity(self, ref):
        self.entity_refs.append(ref)
        return self.entity

    async def get_messages(self, entity, limit):
        if self.private:
            raise ChannelPrivateError(request=None)
        return []

    async def __call__(self, request):
        self.calls.append(request)
        if isinstance(request, CheckChatInviteRequest):
            return (
                types.ChatInviteAlready(self.entity) if self.existing_invite else SimpleNamespace()
            )
        if self.pending:
            raise InviteRequestSentError(request=None)
        if self.already:
            raise UserAlreadyParticipantError(request=None)
        return SimpleNamespace(chats=[self.entity])


def gateway(client):
    result = TelethonGateway.__new__(TelethonGateway)
    result.client = client
    return result


@pytest.mark.parametrize(
    "reference",
    [
        "@catalog_test",
        "catalog_test",
        "https://t.me/catalog_test",
        "t.me/catalog_test",
        "https://t.me/catalog_test/7",
        "https://telegram.me/catalog_test",
    ],
)
async def test_public_username_resolves_and_joins_real_sdk_request(reference):
    client = TelegramClientFake()
    result = await gateway(client).resolve_channel(reference)
    assert client.entity_refs == ["catalog_test"]
    assert isinstance(client.calls[0], JoinChannelRequest)
    assert result == ResolvedChannel(-1000000000111, "测试公开频道", "catalog_test")


@pytest.mark.parametrize(
    "reference",
    [
        "https://t.me/+test_invite",
        "https://t.me/joinchat/test_invite",
        "tg://join?invite=test_invite",
    ],
)
async def test_explicit_invite_checked_and_imported(reference):
    client = TelegramClientFake()
    result = await gateway(client).resolve_channel(reference)
    assert [type(request) for request in client.calls] == [
        CheckChatInviteRequest,
        ImportChatInviteRequest,
    ]
    assert result.chat_id == -1000000000111


async def test_already_joined_invite_does_not_import_again():
    client = TelegramClientFake(existing_invite=True)
    assert (await gateway(client).resolve_channel("https://t.me/+test_invite")).title
    assert len(client.calls) == 1


async def test_invite_approval_is_reported_as_waiting_and_not_success():
    client = TelegramClientFake(pending=True)
    with pytest.raises(ValueError, match="等待频道管理员审批"):
        await gateway(client).resolve_channel("https://t.me/+test_invite")


async def test_private_history_access_must_be_confirmed():
    client = TelegramClientFake(private=True)
    with pytest.raises(ValueError, match="无法访问该私有频道"):
        await gateway(client).resolve_channel("-1000000000111")


async def test_already_member_public_channel_is_successful():
    client = TelegramClientFake(already=True)
    assert (await gateway(client).resolve_channel("@catalog_test")).title


@pytest.mark.parametrize(
    "reference",
    [
        "https://evil.example/catalog_test",
        "https://t.me.evil.example/catalog_test",
        "https://u:p@t.me/catalog_test",
        "https://t.me/catalog_test/unexpected",
        "0",
        "",
    ],
)
async def test_invalid_or_spoofed_links_rejected_before_network(reference):
    client = TelegramClientFake()
    with pytest.raises(ValueError):
        await gateway(client).resolve_channel(reference)
    assert not client.calls and not client.entity_refs


@pytest.mark.parametrize("reference", ["111", "https://t.me/c/111", "https://t.me/c/111/7"])
async def test_private_and_bare_channel_ids_use_channel_peer(reference):
    client = TelegramClientFake()
    await gateway(client).resolve_channel(reference, join=False)
    assert isinstance(client.entity_refs[0], types.PeerChannel)
    assert client.entity_refs[0].channel_id == 111
    assert client.calls == []


async def test_user_account_cannot_be_registered_as_channel():
    client = TelegramClientFake()
    client.entity = types.User(id=12)
    with pytest.raises(ValueError, match="普通用户"):
        await gateway(client).resolve_channel("@catalog_test")
    assert client.calls == []


async def test_flood_wait_is_preserved_as_retryable_error():
    client = TelegramClientFake()

    async def blocked_entity(ref):
        raise FloodWaitError(request=None, capture=30)

    client.get_entity = blocked_entity
    with pytest.raises(FloodWait) as exc:
        await gateway(client).resolve_channel("@catalog_test")
    assert exc.value.seconds == 30


async def test_multi_account_uses_reader_to_resolve_and_join(tmp_path):
    client = TelegramClientFake()
    pool = MultiAccountGateway(gateway(client), AccountStore(tmp_path / "accounts.json"))
    assert (await pool.resolve_channel("@catalog_test")).title
    assert isinstance(client.calls[0], JoinChannelRequest)


async def test_missing_reader_has_actionable_bot_error(tmp_path):
    pool = MultiAccountGateway(None, AccountStore(tmp_path / "accounts.json"))
    with pytest.raises(ValueError, match="点击登录账号"):
        await pool.resolve_channel("@catalog_test")
