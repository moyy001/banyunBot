from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State
from aiogram.fsm.storage.base import StorageKey

import relay.fsm_storage as fsm_module
from relay.config import Settings
from relay.db import Database
from relay.fsm_storage import SqlAlchemyFsmStorage
from relay.models import Base, BotConversation

PRIVATE = StorageKey(bot_id=1, chat_id=7, user_id=7)
NOW = datetime(2026, 10, 3, tzinfo=UTC)


@pytest.fixture
async def database(tmp_path):
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="test-token",
        DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'fsm.db'}",
        ADMIN_USER_IDS="7",
    )
    database = Database(settings)
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield database
    finally:
        await database.close()


@pytest.fixture
def clock(monkeypatch):
    current = [NOW]
    monkeypatch.setattr(fsm_module, "_now", lambda: current[0])
    return current


@pytest.mark.parametrize(
    "other",
    [
        replace(PRIVATE, chat_id=-100),
        replace(PRIVATE, chat_id=-200),
        replace(PRIVATE, bot_id=2),
        replace(PRIVATE, user_id=8),
        replace(PRIVATE, thread_id=1),
        replace(PRIVATE, thread_id=2),
        replace(PRIVATE, business_connection_id="business"),
        replace(PRIVATE, destiny="other"),
        replace(PRIVATE, business_connection_id='a,:"b', destiny="c"),
    ],
)
async def test_complete_storage_key_isolates_state_and_draft(database, other):
    storage = SqlAlchemyFsmStorage(database)
    await storage.set_state(PRIVATE, "Flow:private")
    await storage.set_data(PRIVATE, {"draft": "private"})
    assert await storage.get_state(other) is None
    assert await storage.get_data(other) == {}
    await storage.set_state(other, "Flow:other")
    await storage.set_data(other, {"draft": "other"})
    assert await storage.get_state(PRIVATE) == "Flow:private"
    assert await storage.get_data(PRIVATE) == {"draft": "private"}
    assert await storage.get_state(other) == "Flow:other"
    assert await storage.get_data(other) == {"draft": "other"}


async def test_clear_only_removes_current_scope(database):
    storage = SqlAlchemyFsmStorage(database)
    group = replace(PRIVATE, chat_id=-100)
    for key in (PRIVATE, group):
        await storage.set_state(key, "Flow:step")
        await storage.set_data(key, {"chat": key.chat_id})
    await FSMContext(storage, PRIVATE).clear()
    assert await storage.get_state(PRIVATE) is None
    assert await storage.get_data(PRIVATE) == {}
    assert await storage.get_state(group) == "Flow:step"
    assert await storage.get_data(group) == {"chat": -100}


async def test_state_and_data_lifetimes_are_independent(database):
    storage = SqlAlchemyFsmStorage(database)
    await storage.set_state(PRIVATE, State("step", group_name="Flow"))
    await storage.set_data(PRIVATE, {"source": -100})
    await storage.set_state(PRIVATE, None)
    assert await storage.get_state(PRIVATE) is None
    assert await storage.get_data(PRIVATE) == {"source": -100}
    await storage.set_state(PRIVATE, "Flow:next")
    await storage.set_data(PRIVATE, {})
    assert await storage.get_state(PRIVATE) == "Flow:next"
    assert await storage.get_data(PRIVATE) == {}
    await storage.set_state(PRIVATE, None)
    async with database.session() as session:
        assert await session.get(BotConversation, PRIVATE.user_id) is None


async def test_recreated_storage_restores_all_scopes(database):
    keys = [PRIVATE, replace(PRIVATE, chat_id=-100), replace(PRIVATE, thread_id=5)]
    storage = SqlAlchemyFsmStorage(database)
    for index, key in enumerate(keys):
        await storage.set_state(key, f"Flow:step{index}")
        await storage.set_data(key, {"index": index})
    await storage.close()
    restored = SqlAlchemyFsmStorage(database)
    for index, key in enumerate(keys):
        assert await restored.get_state(key) == f"Flow:step{index}"
        assert await restored.get_data(key) == {"index": index}


async def test_concurrent_scope_writes_keep_every_group(database):
    storages = [SqlAlchemyFsmStorage(database), SqlAlchemyFsmStorage(database)]
    keys = [replace(PRIVATE, chat_id=-100 - index) for index in range(24)]

    async def save(index, key):
        storage = storages[index % 2]
        await storage.set_state(key, f"Flow:step{index}")
        await storage.set_data(key, {"index": index})

    await asyncio.gather(*(save(index, key) for index, key in enumerate(keys)))
    for index, key in enumerate(keys):
        assert await storages[0].get_state(key) == f"Flow:step{index}"
        assert await storages[1].get_data(key) == {"index": index}


async def test_concurrent_update_data_merges_under_owner_lock(database):
    storages = [SqlAlchemyFsmStorage(database), SqlAlchemyFsmStorage(database)]
    await storages[0].set_state(PRIVATE, "Flow:step")
    await asyncio.gather(
        *(storages[index % 2].update_data(PRIVATE, {f"part{index}": index}) for index in range(30))
    )
    assert await storages[0].get_data(PRIVATE) == {f"part{i}": i for i in range(30)}
    assert await storages[0].get_state(PRIVATE) == "Flow:step"


async def test_each_scope_expires_independently_and_row_tracks_latest(database, clock):
    storage = SqlAlchemyFsmStorage(database)
    group = replace(PRIVATE, chat_id=-100)
    await storage.set_state(PRIVATE, "Flow:private")
    await storage.set_data(PRIVATE, {"private": True})
    clock[0] += timedelta(hours=1)
    await storage.set_state(group, "Flow:group")
    await storage.set_data(group, {"group": True})
    async with database.session() as session:
        row = await session.get(BotConversation, PRIVATE.user_id)
        assert fsm_module._utc(row.expires_at) == NOW + timedelta(hours=3)
    clock[0] = NOW + timedelta(hours=2, minutes=1)
    assert await storage.get_state(PRIVATE) is None
    assert await storage.get_data(PRIVATE) == {}
    assert await storage.get_state(group) == "Flow:group"
    assert await storage.get_data(group) == {"group": True}
    clock[0] = NOW + timedelta(hours=3)
    assert await storage.get_state(group) is None
    async with database.session() as session:
        assert await session.get(BotConversation, PRIVATE.user_id) is None


async def test_reads_do_not_extend_expiry(database, clock):
    storage = SqlAlchemyFsmStorage(database)
    await storage.set_state(PRIVATE, "Flow:step")
    clock[0] += timedelta(hours=1, minutes=59)
    assert await storage.get_state(PRIVATE) == "Flow:step"
    assert await storage.get_data(PRIVATE) == {}
    clock[0] += timedelta(minutes=1)
    assert await storage.get_state(PRIVATE) is None


async def test_expired_draft_does_not_return_when_flow_restarts(database, clock):
    storage = SqlAlchemyFsmStorage(database)
    await storage.set_state(PRIVATE, "Flow:old")
    await storage.set_data(PRIVATE, {"old": True})
    clock[0] += timedelta(hours=3)
    await storage.set_state(PRIVATE, "Flow:new")
    assert await storage.get_state(PRIVATE) == "Flow:new"
    assert await storage.get_data(PRIVATE) == {}


async def seed_legacy(database, *, expires_at=NOW + timedelta(hours=2)):
    async with database.session() as session:
        session.add(
            BotConversation(
                admin_user_id=PRIVATE.user_id,
                state="OldFlow:step",
                payload={"source": -100},
                expires_at=expires_at,
            )
        )


async def test_old_private_draft_is_migrated_once_to_complete_key(database, clock):
    await seed_legacy(database)
    storage = SqlAlchemyFsmStorage(database)
    assert await storage.get_state(PRIVATE) == "OldFlow:step"
    assert await storage.get_data(PRIVATE) == {"source": -100}
    assert await storage.get_state(replace(PRIVATE, bot_id=2)) is None
    async with database.session() as session:
        row = await session.get(BotConversation, PRIVATE.user_id)
        assert row.payload["_fsm_storage"] == "scopes-v1"
        assert "legacy_private" not in row.payload


@pytest.mark.parametrize(
    "other",
    [
        replace(PRIVATE, chat_id=-100),
        replace(PRIVATE, thread_id=1),
        replace(PRIVATE, business_connection_id="business"),
        replace(PRIVATE, destiny="other"),
    ],
)
async def test_old_private_draft_never_leaks_to_other_context(database, clock, other):
    await seed_legacy(database)
    storage = SqlAlchemyFsmStorage(database)
    assert await storage.get_state(other) is None
    assert await storage.get_data(other) == {}
    assert await storage.get_state(PRIVATE) == "OldFlow:step"
    assert await storage.get_data(PRIVATE) == {"source": -100}


async def test_group_first_write_preserves_old_private_draft(database, clock):
    await seed_legacy(database)
    storage = SqlAlchemyFsmStorage(database)
    group = replace(PRIVATE, chat_id=-100)
    await storage.set_state(group, "GroupFlow:step")
    await storage.set_data(group, {"group": True})
    assert await storage.get_state(PRIVATE) == "OldFlow:step"
    assert await storage.get_data(PRIVATE) == {"source": -100}
    assert await storage.get_state(group) == "GroupFlow:step"
    assert await storage.get_data(group) == {"group": True}


async def test_expired_legacy_draft_is_not_migrated(database, clock):
    await seed_legacy(database, expires_at=NOW - timedelta(seconds=1))
    storage = SqlAlchemyFsmStorage(database)
    assert await storage.get_state(PRIVATE) is None
    assert await storage.get_data(PRIVATE) == {}
    async with database.session() as session:
        assert await session.get(BotConversation, PRIVATE.user_id) is None


async def test_canceling_legacy_private_draft_does_not_resurrect_it(database, clock):
    await seed_legacy(database)
    storage = SqlAlchemyFsmStorage(database)
    group = replace(PRIVATE, chat_id=-100)
    await storage.set_state(group, "GroupFlow:step")
    await FSMContext(storage, PRIVATE).clear()
    restored = SqlAlchemyFsmStorage(database)
    assert await restored.get_state(PRIVATE) is None
    assert await restored.get_data(PRIVATE) == {}
    assert await restored.get_state(group) == "GroupFlow:step"


async def test_scope_encoding_has_no_business_and_destiny_delimiter_collision(database):
    storage = SqlAlchemyFsmStorage(database)
    first = replace(PRIVATE, business_connection_id="a:b", destiny="c")
    second = replace(PRIVATE, business_connection_id="a", destiny="b:c")
    await storage.set_data(first, {"first": True})
    await storage.set_data(second, {"second": True})
    assert await storage.get_data(first) == {"first": True}
    assert await storage.get_data(second) == {"second": True}
