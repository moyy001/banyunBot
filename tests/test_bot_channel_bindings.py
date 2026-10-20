from __future__ import annotations

from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_account_login import AuthenticatedGateway, LoginClient
from test_bot_commands import ADMIN, NOW, Database, RecordingSession

import relay.account_pool as account_pool
from relay.account_pool import AccountStore, MultiAccountGateway, WebAccountLoginService
from relay.admin_web import create_admin_app
from relay.authorization_models import TaskOwnership
from relay.bot_channels import BotChannelManager, ChannelInput, build_bot_channels_router
from relay.bot_login import BotLoginCoordinator
from relay.bot_menu import REPLY_BUTTONS
from relay.bot_ui import build_router
from relay.channel_bindings import create_catalog_binding
from relay.channel_catalog import ChannelCatalogService
from relay.config import Settings
from relay.contracts import ChatAccess, ResolvedChannel, ResolvedMessageLink
from relay.domain import (
    BatchPhase,
    BatchStatus,
    HistoryPacingMode,
    ItemStatus,
    MessageBatch,
    RelayMode,
    SourceMessage,
    TaskStatus,
)
from relay.locks import LockRegistry
from relay.models import (
    Base,
    ChannelCatalogEntry,
    NotificationSetting,
    ProcessingItem,
    RelayBatch,
    RelayTask,
)
from relay.pacing import IMMEDIATE_PACING, HistoryPacing, pacing_payload
from relay.queueing import BatchQueueRepository
from relay.supervisor import RelaySupervisor, RuntimeMode
from relay.task_settings import change_relay_mode
from relay.telegram_gateway import TelethonGateway


class BindingGateway:
    has_reader = True

    def __init__(self):
        self.channels = {
            "@sourceA": ResolvedChannel(-1001, "来源 A", "sourceA"),
            "@receiverB": ResolvedChannel(-2001, "接收 B", "receiverB"),
            "@sourceC": ResolvedChannel(-1002, "来源 C", "sourceC"),
            "@receiverD": ResolvedChannel(-2002, "接收 D", "receiverD"),
        }
        self.access = {}
        self.latest = {-1001: 100, -1002: 0}
        self.latest_sequence = []
        self.join_calls = []
        self.resolve_calls = []
        self.album_boundaries = {}

    async def account_is_premium(self):
        return False

    async def resolve_channel(self, reference, *, join):
        self.join_calls.append((reference, join))
        if reference not in self.channels:
            raise ValueError("频道地址无效")
        return self.channels[reference]

    async def inspect_chat_access(self, chat_id):
        readable, messages, media = self.access.get(chat_id, (True, True, True))
        title = next(
            (item.title for item in self.channels.values() if item.chat_id == chat_id), str(chat_id)
        )
        return ChatAccess(chat_id, title, readable, messages, media)

    async def latest_message_id(self, chat_id):
        if self.latest_sequence:
            return self.latest_sequence.pop(0)
        return self.latest.get(chat_id, 100)

    async def expand_album_boundary(self, chat_id, message_id):
        return self.album_boundaries.get((chat_id, message_id), (message_id, message_id))

    async def resolve_message_link(self, reference):
        self.resolve_calls.append(reference)
        if reference == "https://t.me/sourceA/42":
            return ResolvedMessageLink(-1001, "来源 A", 42, 900, 40, 44)
        if reference == "https://t.me/sourceC/2":
            return ResolvedMessageLink(-1002, "来源 C", 2, None, None)
        raise ValueError("起始链接无效")


@pytest.fixture
async def environment(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'channel-bindings.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    database = Database(async_sessionmaker(engine, expire_on_commit=False))
    gateway = BindingGateway()
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="test-token",
        DATABASE_URL="sqlite+aiosqlite://",
        ADMIN_USER_IDS="7",
        TELEGRAM_API_ID=123,
        TELEGRAM_API_HASH="a" * 32,
    )
    session = RecordingSession()
    bot = Bot("1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=session)
    dispatcher = Dispatcher(storage=MemoryStorage())
    manager = BotChannelManager(settings, database, gateway)
    dispatcher.include_router(build_bot_channels_router(manager))
    yield SimpleNamespace(
        database=database,
        gateway=gateway,
        settings=settings,
        manager=manager,
        bot=bot,
        dispatcher=dispatcher,
        session=session,
    )
    await dispatcher.storage.close()
    await session.close()
    await engine.dispose()


async def seed_pair(env, source="@sourceA", receiver="@receiverB"):
    catalog = ChannelCatalogService(env.database, env.gateway)
    return await catalog.add("source", source), await catalog.add("receiver", receiver)


async def stored_task(env, task_id):
    async with env.database.session() as session:
        return await session.get(RelayTask, task_id)


async def all_tasks(env):
    async with env.database.session() as session:
        return list(await session.scalars(select(RelayTask).order_by(RelayTask.id)))


async def click(env, data, *, user=ADMIN):
    before = len(env.session.requests)
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=901,
            callback_query=CallbackQuery(
                id="channel-query",
                from_user=user,
                chat_instance="channel-chat",
                data=data,
                message=Message(
                    message_id=90,
                    date=NOW,
                    chat=Chat(id=user.id, type="private"),
                    text="频道列表",
                ),
            ),
        ),
    )
    return env.session.requests[before:]


async def send(env, text, *, user=ADMIN):
    before = len(env.session.requests)
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=902,
            message=Message(
                message_id=91,
                date=NOW,
                chat=Chat(id=user.id, type="private"),
                from_user=user,
                text=text,
            ),
        ),
    )
    return env.session.requests[before:]


def page(requests):
    return next(
        item for item in reversed(requests) if isinstance(item, (EditMessageText, SendMessage))
    )


def callbacks(output):
    return [button.callback_data for row in output.reply_markup.inline_keyboard for button in row]


async def test_create_catalog_live_binding_is_original_paused_task_with_owner(environment):
    source, receiver = await seed_pair(environment)
    task_id = await create_catalog_binding(
        environment.database,
        environment.gateway,
        environment.settings,
        source.id,
        receiver.id,
        7,
    )
    task = await stored_task(environment, task_id)
    assert (task.source_chat_id, task.target_chat_id) == (-1001, -2001)
    assert task.relay_mode is RelayMode.LIVE_ONLY
    assert task.start_message_id == task.normalized_start_message_id == 100
    assert task.history_end_message_id == task.normalized_end_message_id == 100
    assert task.paused and task.status is TaskStatus.PAUSED
    async with environment.database.session() as session:
        assert (await session.get(TaskOwnership, task_id)).user_id == 7
        notification = await session.scalar(
            select(NotificationSetting).where(NotificationSetting.task_id == task_id)
        )
        assert notification.private_user_id == 7


async def test_historical_catalog_binding_preserves_original_album_and_pacing(environment):
    source, receiver = await seed_pair(environment)
    environment.gateway.album_boundaries[(-1001, 100)] = (98, 102)
    task_id = await create_catalog_binding(
        environment.database,
        environment.gateway,
        environment.settings,
        source.id,
        receiver.id,
        7,
        start_link="https://t.me/sourceA/42",
    )
    task = await stored_task(environment, task_id)
    assert task.relay_mode is RelayMode.HISTORY_AND_LIVE
    assert task.start_message_id == 42 and task.normalized_start_message_id == 40
    assert task.history_end_message_id == 100 and task.normalized_end_message_id == 102
    assert task.history_speed_factor == 1.0 and task.history_min_delay_seconds == 0
    assert task.paused


async def test_empty_source_channel_can_have_valid_live_binding(environment):
    source, receiver = await seed_pair(environment, "@sourceC", "@receiverD")
    task_id = await create_catalog_binding(
        environment.database,
        environment.gateway,
        environment.settings,
        source.id,
        receiver.id,
        7,
    )
    task = await stored_task(environment, task_id)
    assert task.start_message_id == task.normalized_start_message_id == 1
    assert task.history_end_message_id == task.normalized_end_message_id == 0
    assert task.relay_mode is RelayMode.LIVE_ONLY


@pytest.mark.parametrize("second_highwater", [0, 5])
async def test_empty_live_binding_keeps_zero_creation_baseline_during_bootstrap(
    environment, second_highwater, tmp_path
):
    source, receiver = await seed_pair(environment, "@sourceC", "@receiverD")
    task_id = await create_catalog_binding(
        environment.database,
        environment.gateway,
        environment.settings,
        source.id,
        receiver.id,
        7,
    )
    environment.gateway.latest_sequence = [second_highwater, second_highwater]

    class CapturingSupervisor(RelaySupervisor):
        ranges = []

        def _activate_runtime(self, runtime):
            self.captured_runtime = runtime

        async def _enqueue_range(self, _runtime, start, end, phase):
            self.ranges.append((start, end, phase))

    supervisor = CapturingSupervisor(
        environment.database,
        environment.gateway,
        processor=None,
        assembler=None,
        locks=LockRegistry(),
        max_task_concurrency=1,
        snapshot_root=tmp_path / "snapshots",
    )
    # New bindings are paused until the user starts them. Exercise the real resume
    # transition before bootstrapping, so the paused-state guard remains effective.
    await supervisor.resume_task(task_id)
    runtime = supervisor.captured_runtime
    await supervisor._bootstrap(runtime)
    persisted = await stored_task(environment, task_id)
    assert runtime.mode is RuntimeMode.RUNNING
    assert persisted.latest_processed_message_id == 0
    assert persisted.high_water_message_id == second_highwater
    assert supervisor.ranges == ([(1, 5, BatchPhase.LIVE)] if second_highwater else [])


@pytest.mark.parametrize(
    ("chat_id", "access", "error"),
    [
        (-1001, (False, True, True), "来源频道读取权限"),
        (-2001, (True, False, True), "目标频道"),
        (-2001, (True, True, False), "目标频道"),
    ],
)
async def test_catalog_binding_revalidates_actual_channel_permissions(
    environment, chat_id, access, error
):
    source, receiver = await seed_pair(environment)
    environment.gateway.access[chat_id] = access
    with pytest.raises(ValueError, match=error):
        await create_catalog_binding(
            environment.database,
            environment.gateway,
            environment.settings,
            source.id,
            receiver.id,
            7,
        )
    assert await all_tasks(environment) == []


async def test_empty_source_still_checks_receiver_media_permissions(environment):
    source, receiver = await seed_pair(environment, "@sourceC", "@receiverD")
    environment.gateway.access[-2002] = (True, True, False)
    with pytest.raises(ValueError, match="接收频道的发帖和媒体权限"):
        await create_catalog_binding(
            environment.database,
            environment.gateway,
            environment.settings,
            source.id,
            receiver.id,
            7,
        )
    assert await all_tasks(environment) == []


async def test_catalog_bindings_preserve_a_to_b_and_c_to_d_independence(environment):
    first_source, first_receiver = await seed_pair(environment)
    second_source, second_receiver = await seed_pair(environment, "@sourceC", "@receiverD")
    for source, receiver in ((first_source, first_receiver), (second_source, second_receiver)):
        await create_catalog_binding(
            environment.database,
            environment.gateway,
            environment.settings,
            source.id,
            receiver.id,
            7,
        )
    assert [
        (task.source_chat_id, task.target_chat_id) for task in await all_tasks(environment)
    ] == [
        (-1001, -2001),
        (-1002, -2002),
    ]


async def test_duplicate_binding_does_not_replace_original_task(environment):
    source, receiver = await seed_pair(environment)
    args = (
        environment.database,
        environment.gateway,
        environment.settings,
        source.id,
        receiver.id,
        7,
    )
    original_id = await create_catalog_binding(*args)
    with pytest.raises(ValueError, match="已经存在"):
        await create_catalog_binding(*args)
    assert [task.id for task in await all_tasks(environment)] == [original_id]


@pytest.mark.parametrize("self_loop", [False, True])
async def test_catalog_binding_rejects_cycle_and_self_loop(environment, self_loop):
    source, receiver = await seed_pair(environment)
    if not self_loop:
        await create_catalog_binding(
            environment.database,
            environment.gateway,
            environment.settings,
            source.id,
            receiver.id,
            7,
        )
    catalog = ChannelCatalogService(environment.database, environment.gateway)
    reverse_source = await catalog.add("source", "@receiverB" if not self_loop else "@sourceA")
    reverse_receiver = await catalog.add("receiver", "@sourceA")
    with pytest.raises(ValueError, match="搬运循环"):
        await create_catalog_binding(
            environment.database,
            environment.gateway,
            environment.settings,
            reverse_source.id,
            reverse_receiver.id,
            7,
        )
    assert len(await all_tasks(environment)) == (0 if self_loop else 1)


async def test_wrong_source_start_link_cannot_create_binding(environment):
    source, receiver = await seed_pair(environment)
    with pytest.raises(ValueError, match="选中的来源频道"):
        await create_catalog_binding(
            environment.database,
            environment.gateway,
            environment.settings,
            source.id,
            receiver.id,
            7,
            start_link="https://t.me/sourceC/2",
        )


async def test_nonadministrator_cannot_create_catalog_binding(environment):
    source, receiver = await seed_pair(environment)
    with pytest.raises(ValueError, match="管理员"):
        await create_catalog_binding(
            environment.database,
            environment.gateway,
            environment.settings,
            source.id,
            receiver.id,
            99,
        )
    assert await all_tasks(environment) == []


async def test_bot_channel_registration_fsm_joins_and_persists_same_directory(environment):
    output = page(await click(environment, "ch:add:source"))
    assert "请输入频道" in output.text and "ch:cancel:source" in callbacks(output)
    state = environment.dispatcher.fsm.get_context(bot=environment.bot, chat_id=7, user_id=7)
    assert await state.get_state() == ChannelInput.reference.state
    requests = await send(environment, "@sourceA")
    assert await state.get_state() is None
    items = await environment.manager.catalog.list("source")
    assert len(items) == 1 and items[0].chat_id == -1001
    assert environment.gateway.join_calls == [("@sourceA", True)]
    assert any(isinstance(item, SendMessage) and "频道已添加" in item.text for item in requests)


@pytest.mark.parametrize("kind,reference", [("source", "@sourceA"), ("receiver", "@receiverB")])
async def test_channel_added_result_has_next_actions_in_one_message(
    environment, monkeypatch, kind, reference
):
    async def unavailable_details(*_args):
        raise AssertionError(
            "A separate details request must not be required for the success result"
        )

    monkeypatch.setattr(environment.manager, "details", unavailable_details)
    await click(environment, f"ch:add:{kind}")
    requests = await send(environment, reference)
    messages = [item for item in requests if isinstance(item, SendMessage)]
    assert len(messages) == 1
    output = messages[0]
    assert "频道已添加" in output.text and "下一步" in output.text
    saved = (await environment.manager.catalog.list(kind))[0]
    assert f"ch:check:{saved.id}" in callbacks(output)
    assert f"ch:view:{saved.id}" in callbacks(output)
    assert "ref:menu" in callbacks(output)
    if kind == "receiver":
        assert "acct:list:0" in callbacks(output)
        assert "添加频道不会自动开始转发" in output.text
    else:
        assert "ch:add:receiver" in callbacks(output) and "ch:list:receiver:0" in callbacks(output)
        assert "管理员" not in output.text


@pytest.mark.parametrize("messages,media", [(False, False), (False, True), (True, False)])
async def test_receiver_permissions_have_real_retry_then_binding_path(environment, messages, media):
    source, receiver = await seed_pair(environment)
    environment.gateway.access[receiver.chat_id] = (True, messages, media)
    output = page(await click(environment, f"ch:check:{receiver.id}"))
    assert f"ch:check:{receiver.id}" in callbacks(output)
    assert "acct:list:0" in callbacks(output)
    assert f"ch:pick:{receiver.id}:0" not in callbacks(output)
    assert await all_tasks(environment) == []
    environment.gateway.access[receiver.chat_id] = (True, True, True)
    output = page(await click(environment, f"ch:check:{receiver.id}"))
    assert "权限检查通过" in output.text
    assert f"ch:pick:{receiver.id}:0" in callbacks(output)
    output = page(await click(environment, f"ch:pick:{receiver.id}:0"))
    assert f"ch:pair:{receiver.id}:{source.id}" in callbacks(output)
    await click(environment, f"ch:pair:{receiver.id}:{source.id}")
    output = page(await click(environment, f"ch:live:{receiver.id}:{source.id}"))
    task = (await all_tasks(environment))[0]
    assert task.paused
    assert f"ref:confirm:resume:{task.id}" in callbacks(output)
    assert f"ref:card:{task.id}" in callbacks(output)


async def test_bot_invalid_channel_keeps_input_and_cancel_prevents_later_creation(environment):
    await click(environment, "ch:add:source")
    output = page(await send(environment, "@unknown"))
    assert "添加未完成" in output.text
    state = environment.dispatcher.fsm.get_context(bot=environment.bot, chat_id=7, user_id=7)
    assert await state.get_state() == ChannelInput.reference.state
    await click(environment, "ch:cancel:source")
    assert await state.get_state() is None
    await send(environment, "@sourceA")
    assert await environment.manager.catalog.list("source") == []


async def test_bot_real_time_binding_creates_task_and_real_resume_action(environment):
    source, receiver = await seed_pair(environment)
    output = page(await click(environment, f"ch:pair:{receiver.id}:{source.id}"))
    assert "ch:live:" in " ".join(callbacks(output))
    assert "历史＋实时" in " ".join(
        button.text for row in output.reply_markup.inline_keyboard for button in row
    )
    output = page(await click(environment, f"ch:live:{receiver.id}:{source.id}"))
    task = (await all_tasks(environment))[0]
    assert task.relay_mode is RelayMode.LIVE_ONLY and task.paused
    assert f"ref:confirm:resume:{task.id}" in callbacks(output)
    assert f"ref:card:{task.id}" in callbacks(output)


async def test_bot_history_input_uses_original_task_logic_and_clears_on_success(environment):
    source, receiver = await seed_pair(environment)
    await click(environment, f"ch:history:{receiver.id}:{source.id}")
    state = environment.dispatcher.fsm.get_context(bot=environment.bot, chat_id=7, user_id=7)
    assert await state.get_state() == ChannelInput.history_start.state
    output = page(await send(environment, "https://t.me/sourceA/42"))
    assert await state.get_state() is None
    task = (await all_tasks(environment))[0]
    assert task.relay_mode is RelayMode.HISTORY_AND_LIVE and task.normalized_start_message_id == 40
    assert f"ref:confirm:resume:{task.id}" in callbacks(output)


async def test_bot_catalog_pagination_and_source_picker_are_eight_entries(environment):
    async with environment.database.session() as session:
        for number in range(12):
            session.add(
                ChannelCatalogEntry(kind="source", chat_id=-3000 - number, title=f"来源 {number}")
            )
    receiver = await environment.manager.catalog.add("receiver", "@receiverB")
    output = page(await click(environment, "ch:list:source:0"))
    assert len([data for data in callbacks(output) if data.startswith("ch:view:")]) == 8
    assert "ch:list:source:8" in callbacks(output)
    output = page(await click(environment, f"ch:pick:{receiver.id}:8"))
    assert len([data for data in callbacks(output) if data.startswith("ch:pair:")]) == 4
    assert f"ch:pick:{receiver.id}:0" in callbacks(output)


async def test_channel_details_paginate_all_bindings_with_their_original_actions(environment):
    source, receiver = await seed_pair(environment)
    async with environment.database.session() as session:
        for number in range(12):
            session.add(
                RelayTask(
                    source_chat_id=-5000 - number,
                    source_title=f"来源 {number}",
                    target_chat_id=receiver.chat_id,
                    target_title=receiver.title,
                    start_message_id=1,
                    normalized_start_message_id=1,
                    status=TaskStatus.PAUSED,
                    paused=True,
                )
            )
    first = page(await click(environment, f"ch:view:{receiver.id}"))
    assert len({data for data in callbacks(first) if data.startswith("ref:card:")}) == 8
    assert f"ch:view:{receiver.id}:8" in callbacks(first)
    second = page(await click(environment, f"ch:view:{receiver.id}:8"))
    assert len({data for data in callbacks(second) if data.startswith("ref:card:")}) == 4
    assert f"ch:view:{receiver.id}:0" in callbacks(second)
    assert "ref:confirm:resume:12" in callbacks(second)
    assert "ref:text:12" in callbacks(second)
    assert "ref:confirm:delete:12" in callbacks(second)


async def test_combined_channel_creation_start_and_pause_use_original_supervisor(
    environment, tmp_path, monkeypatch
):
    env = environment
    supervisor = RelaySupervisor(
        env.database,
        env.gateway,
        processor=None,
        assembler=None,
        locks=LockRegistry(),
        max_task_concurrency=1,
        snapshot_root=tmp_path / "integration-snapshots",
    )
    activated = []
    monkeypatch.setattr(supervisor, "_activate_runtime", activated.append)
    coordinator = BotLoginCoordinator(env.settings, None)
    integrated = Dispatcher(storage=MemoryStorage())
    integrated.include_router(
        build_router(
            env.settings,
            env.database,
            env.gateway,
            supervisor,
            notifier=SimpleNamespace(),
            reconciler=SimpleNamespace(),
            bot_login=coordinator,
        )
    )
    original_dispatcher, env.dispatcher = env.dispatcher, integrated
    try:
        # Enter through the same persistent buttons as the reference video.
        output = page(await send(env, dict(REPLY_BUTTONS)["sources"]))
        assert "ch:add:source" in callbacks(output)
        await click(env, "ch:add:source")
        await send(env, "@sourceA")
        await send(env, dict(REPLY_BUTTONS)["receivers"])
        await click(env, "ch:add:receiver")
        output = page(await send(env, "@receiverB"))
        receiver = (await env.manager.catalog.list("receiver"))[0]
        source = (await env.manager.catalog.list("source"))[0]
        assert f"ch:check:{receiver.id}" in callbacks(output)
        output = page(await click(env, f"ch:check:{receiver.id}"))
        assert f"ch:pick:{receiver.id}:0" in callbacks(output)
        await click(env, f"ch:pick:{receiver.id}:0")
        await click(env, f"ch:pair:{receiver.id}:{source.id}")
        await click(env, f"ch:live:{receiver.id}:{source.id}")
        task = (await all_tasks(env))[0]
        assert task.paused and not activated
        output = page(await click(env, f"ref:confirm:resume:{task.id}"))
        assert f"ref:apply:resume:{task.id}" in callbacks(output)
        output = page(await click(env, f"ref:apply:resume:{task.id}"))
        assert "✅ 已开始搬运" in output.text
        assert f"ref:mode:{task.id}" in callbacks(output)
        assert f"task:live_pacing:{task.id}" in callbacks(output)
        task = await stored_task(env, task.id)
        assert not task.paused and task.status is TaskStatus.BACKFILLING
        assert len(activated) == 1 and activated[0].task.id == task.id
        await click(env, f"ref:confirm:pause:{task.id}")
        output = page(await click(env, f"ref:apply:pause:{task.id}"))
        assert "✅ 已暂停搬运" in output.text
        assert f"ref:mode:{task.id}" in callbacks(output)
        assert f"task:pacing:{task.id}" in callbacks(output)
        task = await stored_task(env, task.id)
        assert task.paused and task.status is TaskStatus.PAUSED
    finally:
        env.dispatcher = original_dispatcher
        await coordinator.close()
        await integrated.storage.close()


@pytest.mark.parametrize(
    "data", ["ch:add:source", "ch:list:source:0", "ch:live:1:2", "ch:remove:1"]
)
async def test_bot_catalog_actions_are_admin_only(environment, data):
    requests = await click(environment, data, user=User(id=99, is_bot=False, first_name="customer"))
    assert len(requests) == 1
    assert isinstance(requests[0], AnswerCallbackQuery) and requests[0].show_alert
    assert "仅管理员" in requests[0].text
    assert await all_tasks(environment) == [] and not environment.gateway.join_calls


async def test_bot_channel_record_cannot_be_removed_with_an_existing_binding(environment):
    source, receiver = await seed_pair(environment)
    await create_catalog_binding(
        environment.database,
        environment.gateway,
        environment.settings,
        source.id,
        receiver.id,
        7,
    )
    requests = await click(environment, f"ch:removeok:{receiver.id}")
    warning = next(item for item in requests if isinstance(item, AnswerCallbackQuery))
    assert warning.show_alert and "绑定" in warning.text
    assert await environment.manager.catalog.get(receiver.id) is not None


async def test_combined_real_router_routes_native_login_digits_2fa_and_account_list(
    environment, tmp_path, monkeypatch
):
    env = environment
    client = LoginClient()
    client.requires_password = True
    monkeypatch.setattr(account_pool, "TelegramClient", lambda *_args, **_kwargs: client)
    monkeypatch.setattr(
        TelethonGateway,
        "from_credentials",
        lambda *_args, **kwargs: AuthenticatedGateway(kwargs["label"]),
    )
    service = WebAccountLoginService(
        MultiAccountGateway(None, AccountStore(tmp_path / "logged-accounts.json"))
    )
    coordinator = BotLoginCoordinator(env.settings, service)
    supervisor = SimpleNamespace(runtimes={}, notifier=None)
    integrated = Dispatcher(storage=MemoryStorage())
    integrated.include_router(
        build_router(
            env.settings,
            env.database,
            env.gateway,
            supervisor,
            notifier=SimpleNamespace(),
            reconciler=SimpleNamespace(),
            account_login=service,
            bot_login=coordinator,
        )
    )
    original_dispatcher, env.dispatcher = env.dispatcher, integrated
    try:
        output = page(await send(env, dict(REPLY_BUTTONS)["login"]))
        assert "手机号" in output.text and coordinator.sessions[7].phase == "phone"
        await send(env, "8613800000000")
        session = coordinator.sessions[7]
        assert session.phase == "code" and client.sent_phones == ["+8613800000000"]
        for digit in "12345":
            await click(env, f"acctlogin:{session.nonce}:digit{digit}")
        await click(env, f"acctlogin:{session.nonce}:submit")
        assert session.phase == "password"
        output = page(await send(env, "user-two-factor-password"))
        assert "账号已登录" in output.text
        assert not coordinator.sessions and not service.pending
        assert client.sign_ins == [
            {
                "phone": "+8613800000000",
                "code": "12345",
                "phone_code_hash": "sent-request-code-hash",
            },
            {"password": "user-two-factor-password"},
        ]
        output = page(await click(env, "home:accounts"))
        assert "搬运测试号" in output.text
        assert "acct:view:123456789" in callbacks(output)
        output = page(await click(env, "ref:login"))
        assert "手机号" in output.text
        await send(env, "/cancel")
        assert not coordinator.sessions
    finally:
        env.dispatcher = original_dispatcher
        await coordinator.close()
        await service.close()
        await integrated.storage.close()


async def no_account_fixture(env, tmp_path):
    source, receiver = await seed_pair(env)
    task_id = await create_catalog_binding(
        env.database, env.gateway, env.settings, source.id, receiver.id, 7
    )
    async with env.database.session() as session:
        session.add(
            ProcessingItem(
                task_id=task_id,
                source_chat_id=source.chat_id,
                source_message_id=81,
                status=ItemStatus.FAILED,
                attempt_count=3,
                retry_requested=False,
                error_code="KNOWN_NOT_DELIVERED",
            )
        )
        row = await BatchQueueRepository(session).enqueue(
            MessageBatch(
                task_id,
                source.chat_id,
                [SourceMessage(source.chat_id, 81, NOW, text="preserved failed post")],
            ),
            BatchPhase.LIVE,
        )
        row.status, row.attempt_count, row.error_code = BatchStatus.FAILED, 3, "KNOWN_NOT_DELIVERED"
        task = await session.get(RelayTask, task_id)
        task.blocked_batch_id = row.id
        task.failure_count = 1
    env.gateway.has_reader = False
    supervisor = RelaySupervisor(
        env.database,
        env.gateway,
        processor=None,
        assembler=None,
        locks=LockRegistry(),
        max_task_concurrency=1,
        snapshot_root=tmp_path / "no-account-snapshots",
    )
    return task_id, supervisor


async def assert_no_account_state_unchanged(env, task_id):
    async with env.database.session() as session:
        task = await session.get(RelayTask, task_id)
        legacy = await session.scalar(
            select(ProcessingItem).where(ProcessingItem.task_id == task_id)
        )
        row = await session.scalar(select(RelayBatch).where(RelayBatch.task_id == task_id))
        assert task.paused and task.status is TaskStatus.PAUSED
        assert task.relay_mode is RelayMode.LIVE_ONLY
        assert task.history_pacing_mode is HistoryPacingMode.SOURCE_INTERVAL
        assert task.failure_count == 1 and task.blocked_batch_id == row.id
        assert legacy.status is ItemStatus.FAILED and legacy.attempt_count == 3
        assert legacy.retry_requested is False
        assert row.status is BatchStatus.FAILED and row.attempt_count == 3
        assert row.error_code == "KNOWN_NOT_DELIVERED"


async def test_shared_resume_and_mode_guard_preserve_task_and_queue_without_account(
    environment, tmp_path
):
    env = environment
    task_id, supervisor = await no_account_fixture(env, tmp_path)
    with pytest.raises(ValueError, match="请先登录搬运账号"):
        await supervisor.resume_task(task_id)
    with pytest.raises(ValueError, match="请先登录搬运账号"):
        await change_relay_mode(
            env.database, env.gateway, supervisor, task_id, RelayMode.HISTORY_AND_LIVE
        )
    await assert_no_account_state_unchanged(env, task_id)
    await supervisor.pause_task(task_id)
    await assert_no_account_state_unchanged(env, task_id)


@pytest.mark.parametrize(
    "action",
    [
        "task:resume_set:{id}",
        "task:pause:{id}",
        "task:retry_all:{id}",
        "task:retry_confirm:{id}",
        "ref:apply:resume:{id}",
        "ref:modeset:{id}:history_and_live",
        "task:mode_set:{id}:history_only",
        "task:mode_confirm:{id}:live_only",
    ],
)
async def test_combined_bot_guards_implicit_resume_before_any_mutation(
    environment, tmp_path, action
):
    env = environment
    task_id, supervisor = await no_account_fixture(env, tmp_path)
    integrated = Dispatcher(storage=MemoryStorage())
    integrated.include_router(
        build_router(
            env.settings,
            env.database,
            env.gateway,
            supervisor,
            notifier=SimpleNamespace(),
            reconciler=SimpleNamespace(),
        )
    )
    original_dispatcher, env.dispatcher = env.dispatcher, integrated
    try:
        output = page(await click(env, action.format(id=task_id)))
        assert "请先登录搬运账号" in output.text
        assert "ref:login" in callbacks(output)
        await assert_no_account_state_unchanged(env, task_id)
        assert not supervisor.runtimes
        # Query and pause remain usable when the last account has been removed.
        output = page(await click(env, f"task:view:{task_id}"))
        assert str(task_id) in output.text
        await click(env, f"task:pause_set:{task_id}")
        await assert_no_account_state_unchanged(env, task_id)
    finally:
        env.dispatcher = original_dispatcher
        await integrated.storage.close()


async def test_web_guards_resume_retry_and_mode_before_mutations(environment, tmp_path):
    env = environment
    task_id, supervisor = await no_account_fixture(env, tmp_path)
    app = create_admin_app(
        env.database,
        supervisor,
        SimpleNamespace(),
        env.gateway,
        token="isolated-no-account-integration-token",
        settings=env.settings,
    )
    client = TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True))
    await client.start_server()
    try:
        login = await client.post(
            "/admin/login",
            data={"token": "isolated-no-account-integration-token"},
            headers={"Accept": "application/json"},
        )
        headers = {"X-Relay-CSRF": (await login.json())["csrf"]}
        for action in ("resume", "retry"):
            response = await client.post(
                f"/admin/api/tasks/{task_id}/{action}",
                json={"confirmed_not_delivered": True},
                headers=headers,
            )
            assert response.status == 400
            assert "请先登录搬运账号" in (await response.json())["error"]
            await assert_no_account_state_unchanged(env, task_id)
        response = await client.post(
            f"/admin/api/management/tasks/{task_id}/settings",
            json={
                "mode": "history_and_live",
                "revision": 1,
                "history": pacing_payload(
                    HistoryPacing(mode=HistoryPacingMode.FIXED_INTERVAL, fixed_delay_seconds=9)
                ),
                "live": pacing_payload(IMMEDIATE_PACING),
            },
            headers=headers,
        )
        assert response.status == 400
        assert "请先登录搬运账号" in (await response.json())["error"]
        await assert_no_account_state_unchanged(env, task_id)
        assert (await client.get(f"/admin/api/management/tasks/{task_id}")).status == 200
        assert (
            await client.post(f"/admin/api/tasks/{task_id}/pause", json={}, headers=headers)
        ).status == 200
        await assert_no_account_state_unchanged(env, task_id)
    finally:
        await client.close()


async def test_activate_does_not_start_or_change_waiting_task_without_account(
    environment, tmp_path
):
    env = environment
    task_id, supervisor = await no_account_fixture(env, tmp_path)
    async with env.database.session() as session:
        task = await session.get(RelayTask, task_id)
        task.paused, task.status = False, TaskStatus.RUNNING
    await supervisor.activate_task(task_id)
    task = await stored_task(env, task_id)
    assert task.paused is False and task.status is TaskStatus.RUNNING
    assert task.relay_mode is RelayMode.LIVE_ONLY and task.failure_count == 1
    assert not supervisor.runtimes and not supervisor.by_source


async def test_active_task_content_can_save_while_waiting_for_account_without_runtime(
    environment, tmp_path
):
    env = environment
    task_id, supervisor = await no_account_fixture(env, tmp_path)
    async with env.database.session() as session:
        task = await session.get(RelayTask, task_id)
        task.paused, task.status = False, TaskStatus.RUNNING
    app = create_admin_app(
        env.database,
        supervisor,
        SimpleNamespace(),
        env.gateway,
        token="isolated-static-content-integration-token",
        settings=env.settings,
    )
    client = TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True))
    await client.start_server()
    try:
        login = await client.post(
            "/admin/login",
            data={"token": "isolated-static-content-integration-token"},
            headers={"Accept": "application/json"},
        )
        headers = {"X-Relay-CSRF": (await login.json())["csrf"]}
        response = await client.post(
            f"/admin/api/tasks/{task_id}/content",
            json={"filter_mode": "block", "blocked_words": ["等待登录也能保存"]},
            headers=headers,
        )
        assert response.status == 200
        response = await client.get(f"/admin/api/tasks/{task_id}/content")
        assert response.status == 200
        data = await response.json()
        assert data["settings"]["filter_mode"] == "block"
        assert data["settings"]["blocked_words"] == ["等待登录也能保存"]
        # The original text-rule endpoint refreshes active tasks through activate_task.
        response = await client.post(
            f"/admin/api/management/tasks/{task_id}/text-rules",
            json={"kind": "plain", "pattern": "原词", "replacement": "新词"},
            headers=headers,
        )
        assert response.status == 200
        response = await client.get(f"/admin/api/management/tasks/{task_id}")
        assert response.status == 200
        rules = (await response.json())["texts"]
        assert [(rule["pattern"], rule["replacement"]) for rule in rules] == [("原词", "新词")]
        task = await stored_task(env, task_id)
        assert task.paused is False and task.status is TaskStatus.RUNNING
        assert task.failure_count == 1
        assert not supervisor.runtimes and not supervisor.by_source
    finally:
        await client.close()
