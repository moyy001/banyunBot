from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import test_bot_commands as command_fixture
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.base import BaseSession
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    ForceReply,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from sqlalchemy import select
from test_bot_channel_bindings import BindingGateway, seed_pair
from test_bot_commands import create_task
from test_bot_reference import grant

from relay.bot_menu import BotMenuService
from relay.bot_ui import AddRelay, EditTextRule, build_router
from relay.bot_workflow import (
    FALLBACK_PROMPTS,
    METADATA_KEY,
    PICKER_PREFIXES,
    BotWorkflowGuard,
    buttons,
)
from relay.channel_catalog import ChannelCatalogService
from relay.content_policy import load_content_settings
from relay.fsm_storage import SqlAlchemyFsmStorage
from relay.models import RelayTask, TextRule

NOW = datetime.now(UTC)


class Session(BaseSession):
    def __init__(self):
        super().__init__()
        self.requests = []
        self.next_id = 100

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109
        self.requests.append(method)
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, (SendMessage, EditMessageText)):
            self.next_id += 1
            return Message(
                message_id=method.message_id
                if isinstance(method, EditMessageText)
                else self.next_id,
                chat=Chat(
                    id=method.chat_id, type="supergroup" if method.chat_id < 0 else "private"
                ),
                date=NOW,
                text=method.text,
                reply_markup=method.reply_markup
                if isinstance(method.reply_markup, InlineKeyboardMarkup)
                else None,
            )
        raise AssertionError(type(method).__name__)

    async def stream_content(self, url, **kwargs):
        raise AssertionError("No downloads during draft protection")
        yield b""


@pytest.fixture
async def environment(tmp_path):
    session = Session()
    bot = Bot("1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=session)
    dispatcher = Dispatcher(storage=MemoryStorage())
    menu = BotMenuService(tmp_path / "menu.json", bot=bot)
    bot.session.middleware(menu.middleware)
    guard = BotWorkflowGuard(menu)
    dispatcher.message.outer_middleware(guard.middleware)
    dispatcher.callback_query.outer_middleware(guard.middleware)
    guard.bind(bot)
    foreign = []
    submissions = []
    router = Router()

    @router.callback_query(F.data == "begin")
    async def begin(event, state: FSMContext):
        await state.set_state(EditTextRule.waiting_pattern)
        await state.set_data({"task_id": 19, "kind": "plain"})
        await event.message.answer(
            "请输入要匹配的文本。",
            reply_markup=buttons([("取消输入", "home:cancel")]),
        )

    @router.message(EditTextRule.waiting_pattern)
    async def pattern(event, state: FSMContext):
        await state.update_data(pattern=event.text)
        await state.set_state(EditTextRule.waiting_replacement)
        await event.answer("请输入替换文字。", reply_markup=buttons([("取消输入", "home:cancel")]))

    @router.message(EditTextRule.waiting_replacement)
    async def replacement(event, state: FSMContext):
        submissions.append({**await state.get_data(), "replacement": event.text})
        await state.clear()
        await event.answer("规则已保存。")

    @router.callback_query(F.data == "pick-mode")
    async def begin_picker(event, state: FSMContext):
        await state.set_state(AddRelay.choosing_mode)
        await state.set_data({"source": {"chat_id": -1001, "message_id": 7}})
        await event.message.answer(
            "选择搬运模式。",
            reply_markup=buttons(
                [("历史＋实时", "mode:history_and_live"), ("仅实时", "mode:live_only")],
                [("取消", "home:cancel")],
            ),
        )

    @router.callback_query(AddRelay.choosing_mode, F.data.startswith("mode:"))
    async def mode(event, state: FSMContext):
        await state.update_data(relay_mode=event.data.partition(":")[2])
        await state.set_state(AddRelay.choosing_pacing)
        await event.message.answer(
            "选择历史节奏。",
            reply_markup=buttons(
                [("固定5秒", "pacing:fixed5"), ("立即发送", "pacing:immediate")],
                [("取消", "home:cancel")],
            ),
        )

    @router.callback_query(AddRelay.choosing_pacing, F.data.startswith("pacing:"))
    async def pacing(event, state: FSMContext):
        await state.update_data(pacing=event.data.partition(":")[2])
        await state.set_state(AddRelay.choosing_target)
        await event.message.answer(
            "选择接收频道。",
            reply_markup=buttons(
                [("接收 B", "target:-202")],
                [("取消", "home:cancel")],
            ),
        )

    @router.callback_query(AddRelay.choosing_target, F.data.startswith("target:"))
    async def target(event, state: FSMContext):
        submissions.append({**await state.get_data(), "target": event.data})
        await state.clear()
        await event.message.answer("绑定已保存。")

    @router.callback_query(F.data == "home:cancel")
    async def cancel(event, state: FSMContext):
        await state.clear()
        await event.message.answer("已回到原页面。")

    @router.callback_query()
    @router.message()
    async def unrelated(event, state: FSMContext):
        foreign.append(event.data if isinstance(event, CallbackQuery) else event.text)
        await state.clear()
        message = event.message if isinstance(event, CallbackQuery) else event
        await message.answer("其他菜单已执行。")

    dispatcher.include_router(router)
    yield SimpleNamespace(
        bot=bot,
        session=session,
        dispatcher=dispatcher,
        guard=guard,
        menu=menu,
        foreign=foreign,
        submissions=submissions,
    )
    await dispatcher.storage.close()
    await bot.session.close()


async def state_for(env, chat=7, user=7):
    return env.dispatcher.fsm.get_context(bot=env.bot, chat_id=chat, user_id=user)


async def click(env, value, *, chat=7, user=7, message_id=10, markup=None):
    before = len(env.session.requests)
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=len(env.session.requests) + 1,
            callback_query=CallbackQuery(
                id="test",
                from_user=User(id=user, is_bot=False, first_name=f"用户{user}"),
                chat_instance=str(chat),
                data=value,
                message=Message(
                    message_id=message_id,
                    chat=Chat(id=chat, type="supergroup" if chat < 0 else "private"),
                    date=NOW,
                    text="菜单",
                    reply_markup=markup,
                ),
            ),
        ),
    )
    return env.session.requests[before:]


async def send(env, text, *, chat=7, user=7):
    before = len(env.session.requests)
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=len(env.session.requests) + 1,
            message=Message(
                message_id=5,
                date=NOW,
                text=text,
                chat=Chat(id=chat, type="supergroup" if chat < 0 else "private"),
                from_user=User(id=user, is_bot=False, first_name=f"用户{user}"),
            ),
        ),
    )
    return env.session.requests[before:]


def page(requests):
    return [item for item in requests if isinstance(item, (SendMessage, EditMessageText))][-1]


def callback_values(output):
    return {item.callback_data for row in output.reply_markup.inline_keyboard for item in row}


async def test_mistouch_preserves_draft_and_never_runs_foreign_handler(environment):
    env = environment
    await click(env, "begin")
    await send(env, "原词")
    state = await state_for(env)
    before = await state.get_data()
    for navigation in ("home:settings", "task:delete:19", "begin", "ref:login", "menuset:home"):
        result = await click(env, navigation)
        assert "默认继续" in page(result).text
        assert await state.get_state() == EditTextRule.waiting_replacement.state
        assert await state.get_data() == before
    for navigation in ("/start", "/settings", "菜单", "🔎 来源频道"):
        await send(env, navigation)
        assert await state.get_data() == before
    assert not env.foreign
    await send(env, "新词")
    assert env.submissions[0]["pattern"] == "原词"
    assert env.submissions[0]["replacement"] == "新词"
    assert await state.get_state() is None


async def test_continue_restores_actual_current_prompt_and_picker_buttons(environment):
    env = environment
    await click(env, "pick-mode")
    state = await state_for(env)
    snapshot = (await state.get_data())[METADATA_KEY]
    blocked = page(await click(env, "home:overview"))
    resume = next(value for value in callback_values(blocked) if ":resume:" in value)
    restored = page(await click(env, resume))
    assert restored.text == "选择搬运模式。"
    assert {"mode:history_and_live", "mode:live_only"} <= callback_values(restored)
    new_snapshot = (await state.get_data())[METADATA_KEY]
    assert new_snapshot["nonce"] == snapshot["nonce"]
    await click(env, "mode:history_and_live", message_id=new_snapshot["message_id"])
    assert await state.get_state() == AddRelay.choosing_pacing.state
    pacing_snapshot = (await state.get_data())[METADATA_KEY]
    await click(env, "pacing:fixed5", message_id=pacing_snapshot["message_id"])
    target_snapshot = (await state.get_data())[METADATA_KEY]
    await click(env, "target:-202", message_id=target_snapshot["message_id"])
    assert env.submissions[0]["source"]["chat_id"] == -1001
    assert env.submissions[0]["pacing"] == "fixed5"
    assert env.submissions[0]["target"] == "target:-202"
    assert not env.foreign


async def test_old_picker_and_old_cancel_do_not_affect_new_step(environment):
    env = environment
    await click(env, "pick-mode")
    state = await state_for(env)
    old = (await state.get_data())[METADATA_KEY]
    await click(env, "mode:history_and_live", message_id=old["message_id"])
    current = await state.get_data()
    await click(env, "mode:live_only", message_id=old["message_id"])
    await click(env, "workflow:cancel:" + old["nonce"])
    await click(env, "home:cancel", message_id=old["message_id"])
    assert await state.get_data() == current
    assert await state.get_state() == AddRelay.choosing_pacing.state
    assert not env.foreign


@pytest.mark.parametrize("method", ["button", "command", "original"])
async def test_explicit_cancel_clears_state_and_draft(environment, method):
    env = environment
    await click(env, "begin")
    state = await state_for(env)
    saved = (await state.get_data())[METADATA_KEY]
    if method == "button":
        await click(env, "workflow:cancel:" + saved["nonce"])
    elif method == "command":
        await send(env, "/cancel@test_bot")
    else:
        await click(env, "home:cancel", message_id=saved["message_id"])
    assert await state.get_state() is None
    assert await state.get_data() == {}
    assert not env.guard.owns_message(7, saved["message_id"])
    assert not env.foreign


async def test_other_user_or_chat_cannot_cancel_or_submit_the_draft(environment):
    env = environment
    await click(env, "begin", chat=-500, user=7)
    state = await state_for(env, chat=-500, user=7)
    data = await state.get_data()
    nonce = data[METADATA_KEY]["nonce"]
    await click(env, "workflow:cancel:" + nonce, chat=-500, user=8)
    await click(env, "workflow:cancel:" + nonce, chat=-600, user=7)
    await send(env, "另一个用户的消息", chat=-500, user=8)
    assert await state.get_data() == data
    assert await state.get_state() == EditTextRule.waiting_pattern.state
    await send(env, "群内原词", chat=-500, user=7)
    result = await click(
        env, "workflow:resume:" + (await state.get_data())[METADATA_KEY]["nonce"], chat=-500, user=7
    )
    assert any(
        isinstance(item.reply_markup, ForceReply)
        for item in result
        if isinstance(item, SendMessage)
    )
    await send(env, "群内新词", chat=-500, user=7)
    assert env.submissions[0]["pattern"] == "群内原词"
    assert env.submissions[0]["replacement"] == "群内新词"


async def test_saved_bot_prompt_survives_guard_recreation_and_is_not_menu_tracked(environment):
    env = environment
    await click(env, "begin")
    state = await state_for(env)
    data = await state.get_data()
    raw = data[METADATA_KEY]
    assert "workflow:cancel:" in str(raw["markup"])
    assert not env.menu.messages
    restarted = BotWorkflowGuard(env.menu)
    restored = await restarted._prompt(state, await state.get_state())
    assert restored.text == "请输入要匹配的文本。"
    assert restored.nonce == raw["nonce"]
    assert restarted.owns_message(7, raw["message_id"])


@pytest.mark.parametrize("value", [*FALLBACK_PROMPTS, *PICKER_PREFIXES])
async def test_every_existing_state_blocks_unrelated_side_effects(environment, value):
    env = environment
    state = await state_for(env)
    await state.set_state(value)
    await state.set_data({"task_id": 19, "section": "suffix", "source": {"chat_id": -101}})
    await click(env, "task:delete:19")
    assert await state.get_state() == value
    assert (await state.get_data())["task_id"] == 19
    assert not env.foreign
    result = page(await click(env, "home:config"))
    resume = next(item for item in callback_values(result) if ":resume:" in item)
    restored = page(await click(env, resume))
    assert restored.text
    assert any(":cancel:" in item for item in callback_values(restored))


async def test_validation_error_and_group_force_reply_do_not_overwrite_prompt(environment):
    env = environment
    await click(env, "begin")
    state = await state_for(env)
    before = await state.get_data()

    async def plain_error(event, data):
        await event.answer("内容格式错误，请重新输入。")
        await event.answer("请回复输入。", reply_markup=ForceReply(force_reply=True))

    incoming = Message(
        message_id=7,
        date=NOW,
        chat=Chat(id=7, type="private"),
        from_user=User(id=7, is_bot=False, first_name="用户7"),
        text="格式错误",
    )
    incoming = incoming.as_(env.bot)
    await env.guard.middleware(plain_error, incoming, {"state": state})
    assert await state.get_data() == before
    error = next(
        request
        for request in reversed(env.session.requests)
        if isinstance(request, SendMessage) and "内容格式错误" in request.text
    )
    actions = callback_values(error)
    assert f"workflow:resume:{before[METADATA_KEY]['nonce']}" in actions
    cancel = f"workflow:cancel:{before[METADATA_KEY]['nonce']}"
    assert cancel in actions
    await click(env, cancel)
    assert await state.get_state() is None
    assert env.foreign == []


async def test_plain_data_messages_are_not_saved_as_prompt_payload(environment):
    env = environment
    await click(env, "begin")
    await send(env, "用户输入的原词")
    saved = (await (await state_for(env)).get_data())[METADATA_KEY]
    assert "用户输入的原词" not in str(saved)
    assert "请输入替换文字" in saved["text"]


async def test_without_active_state_navigation_is_unchanged(environment):
    await click(environment, "home:overview")
    await send(environment, "/settings")
    assert environment.foreign == ["home:overview", "/settings"]


@pytest.fixture
async def original_environment(tmp_path):
    async for env in command_fixture.environment.__wrapped__(tmp_path):
        dispatcher = Dispatcher(
            storage=SqlAlchemyFsmStorage(env.database),
            events_isolation=SimpleEventIsolation(),
        )

        async def activate_task(task_id):
            pass

        env.supervisor.activate_task = activate_task
        dispatcher.include_router(
            build_router(
                env.settings,
                env.database,
                env.gateway,
                env.supervisor,
                SimpleNamespace(bot=env.bot),
                SimpleNamespace(),
            )
        )
        env.dispatcher = dispatcher
        yield env
        await dispatcher.fsm.close()


@pytest.mark.parametrize(
    "section,submission",
    [
        ("blocked", "屏蔽词一\n屏蔽词二"),
        ("suffix", "联系我们 https://example.org"),
        ("text", "原广告 -> 新文案"),
    ],
)
async def test_original_content_flow_with_sql_draft_keeps_input_after_mistouch(
    original_environment,
    section,
    submission,
):
    env = original_environment
    task_id = await create_task(env)
    await click(env, f"ref:input:{section}:{task_id}")
    state = await state_for(env)
    current = await state.get_data()
    assert await state.get_state() == "ReferenceInput:content"
    await click(env, f"ref:confirm:delete:{task_id}")
    await click(env, "ref:nav:login")
    await send(env, "/start")
    assert await state.get_data() == current
    await send(env, submission)
    assert await state.get_state() is None
    async with env.database.session() as db:
        settings = await load_content_settings(db, task_id)
        if section == "blocked":
            assert settings["blocked_words"] == ["屏蔽词一", "屏蔽词二"]
        elif section == "suffix":
            assert settings["suffix_text"] == submission
        else:
            rule = await db.scalar(select(TextRule).where(TextRule.task_id == task_id))
            assert rule.pattern == "原广告" and rule.replacement == "新文案"


async def test_original_sql_flow_is_independent_in_private_and_two_groups(original_environment):
    env = original_environment
    task_id = await create_task(env)
    for chat, section in ((7, "suffix"), (-500, "blocked"), (-600, "text")):
        await click(env, f"ref:input:{section}:{task_id}", chat=chat)
    contexts = [await state_for(env, chat=chat) for chat in (7, -500, -600)]
    snapshots = [await item.get_data() for item in contexts]
    await click(env, "home:tasks", chat=-500)
    await send(env, "/start", chat=-600)
    assert [await item.get_data() for item in contexts] == snapshots
    await send(env, "/cancel", chat=-500)
    assert await contexts[1].get_state() is None
    assert await contexts[0].get_data() == snapshots[0]
    assert await contexts[2].get_data() == snapshots[2]
    await send(env, "原词 -> 新词", chat=-600)
    assert await contexts[2].get_state() is None
    assert await contexts[0].get_data() == snapshots[0]


@pytest.mark.parametrize("first_failure", [False, "error", "empty"])
async def test_old_target_draft_restores_live_choices_and_connection_retry_keeps_draft(
    environment,
    first_failure,
):
    env = environment

    class Targets:
        failure = first_failure

        async def list_writable_targets(self):
            if self.failure == "error":
                raise RuntimeError("connection-error-private-details")
            if self.failure == "empty":
                return []
            return [SimpleNamespace(title="接收 B", chat_id=-202)]

    gateway = Targets()
    env.guard.gateway = gateway
    state = await state_for(env)
    draft = {"source": {"chat_id": -1001, "message_id": 7}, "relay_mode": "history_and_live"}
    await state.set_state(AddRelay.choosing_target)
    await state.set_data(draft)
    blocked = page(await click(env, "home:settings"))
    resume = next(value for value in callback_values(blocked) if ":resume:" in value)
    resumed = page(await click(env, resume))
    assert "connection-error-private-details" not in resumed.text
    assert await state.get_state() == AddRelay.choosing_target.state
    for key, value in draft.items():
        assert (await state.get_data())[key] == value
    if first_failure:
        assert "target:-202" not in callback_values(resumed)
        assert resume in callback_values(resumed)
        gateway.failure = False
        resumed = page(await click(env, resume))
    assert "target:-202" in callback_values(resumed)
    saved = (await state.get_data())[METADATA_KEY]
    await click(env, "target:-202", message_id=saved["message_id"])
    assert env.submissions[0]["source"] == draft["source"]
    assert env.submissions[0]["target"] == "target:-202"
    assert not env.foreign


@pytest.fixture
async def original_binding_environment(original_environment):
    env = original_environment
    env.gateway = BindingGateway()
    dispatcher = Dispatcher(
        storage=SqlAlchemyFsmStorage(env.database),
        events_isolation=SimpleEventIsolation(),
    )
    dispatcher.include_router(
        build_router(
            env.settings,
            env.database,
            env.gateway,
            env.supervisor,
            SimpleNamespace(bot=env.bot),
            SimpleNamespace(),
        )
    )
    env.dispatcher = dispatcher
    yield env
    await dispatcher.fsm.close()


@pytest.mark.parametrize("stage", ["source", "mode"])
async def test_original_binding_pickers_resume_after_mistouch_and_create_only_one_task(
    original_binding_environment,
    stage,
):
    env = original_binding_environment
    source, receiver = await seed_pair(env)
    await click(env, f"ch:pick:{receiver.id}:0")
    state = await state_for(env)
    assert await state.get_state() == "ChannelInput:choosing_source"
    if stage == "mode":
        prompt = (await state.get_data())[METADATA_KEY]
        await click(env, f"ch:pair:{receiver.id}:{source.id}", message_id=prompt["message_id"])
        assert await state.get_state() == "ChannelInput:choosing_mode"
    draft = await state.get_data()
    prompt = draft[METADATA_KEY]
    blocked = page(await click(env, "home:config"))
    await click(env, f"ch:pair:{receiver.id}:98765")
    assert await state.get_data() == draft
    resume = next(value for value in callback_values(blocked) if ":resume:" in value)
    restored = page(await click(env, resume))
    original_callbacks = {
        button["callback_data"] for row in prompt["markup"]["inline_keyboard"] for button in row
    }
    assert original_callbacks <= callback_values(restored)
    if stage == "source":
        prompt = (await state.get_data())[METADATA_KEY]
        await click(env, f"ch:pair:{receiver.id}:{source.id}", message_id=prompt["message_id"])
    prompt = (await state.get_data())[METADATA_KEY]
    await click(env, f"ch:live:{receiver.id}:{source.id}", message_id=prompt["message_id"])
    assert await state.get_state() is None
    async with env.database.session() as db:
        tasks = list(await db.scalars(select(RelayTask)))
        assert len(tasks) == 1
        assert (tasks[0].source_chat_id, tasks[0].target_chat_id) == (-1001, -2001)
        assert tasks[0].paused
    await click(env, f"ch:live:{receiver.id}:{source.id}", message_id=prompt["message_id"])
    async with env.database.session() as db:
        assert len(list(await db.scalars(select(RelayTask)))) == 1


async def test_original_binding_permission_failure_keeps_selected_pair_for_retry(
    original_binding_environment,
):
    env = original_binding_environment
    source, receiver = await seed_pair(env)
    await click(env, f"ch:pick:{receiver.id}:0")
    state = await state_for(env)
    prompt = (await state.get_data())[METADATA_KEY]
    await click(env, f"ch:pair:{receiver.id}:{source.id}", message_id=prompt["message_id"])
    data = await state.get_data()
    prompt = data[METADATA_KEY]
    env.gateway.access[-2001] = (True, False, False)
    await click(env, f"ch:live:{receiver.id}:{source.id}", message_id=prompt["message_id"])
    assert await state.get_state() == "ChannelInput:choosing_mode"
    assert await state.get_data() == data
    async with env.database.session() as db:
        assert not list(await db.scalars(select(RelayTask)))
    env.gateway.access[-2001] = (True, True, True)
    await click(env, f"ch:live:{receiver.id}:{source.id}", message_id=prompt["message_id"])
    assert await state.get_state() is None
    async with env.database.session() as db:
        assert len(list(await db.scalars(select(RelayTask)))) == 1


async def test_missing_source_addition_returns_to_selected_receiver_with_real_workflow_guard(
    original_binding_environment,
):
    env = original_binding_environment
    catalog = ChannelCatalogService(env.database, env.gateway)
    receiver = await catalog.add("receiver", "@receiverB")
    await click(env, f"ch:pick:{receiver.id}:0")
    state = await state_for(env)
    prompt = (await state.get_data())[METADATA_KEY]
    await click(env, f"ch:add:source:{receiver.id}", message_id=prompt["message_id"])
    assert (await state.get_data())["return_receiver_id"] == receiver.id
    output = page(await send(env, "@sourceA"))
    assert "频道已添加" in output.text
    assert f"ch:pick:{receiver.id}:0" in callback_values(output)
    assert await state.get_state() is None
    await click(env, f"ch:pick:{receiver.id}:0")
    source = (await catalog.list("source"))[0]
    prompt = (await state.get_data())[METADATA_KEY]
    await click(env, f"ch:pair:{receiver.id}:{source.id}", message_id=prompt["message_id"])
    prompt = (await state.get_data())[METADATA_KEY]
    output = page(
        await click(env, f"ch:live:{receiver.id}:{source.id}", message_id=prompt["message_id"])
    )
    async with env.database.session() as db:
        task = (await db.scalars(select(RelayTask))).one()
        assert (task.source_chat_id, task.target_chat_id) == (-1001, -2001)
        assert task.paused
        assert f"ref:confirm:resume:{task.id}" in callback_values(output)


def record_lock_attempts(monkeypatch, dispatcher, queued_task_name):
    attempted = asyncio.Event()
    acquired = asyncio.Event()
    isolation = dispatcher.fsm.events_isolation
    original_lock = isolation.lock

    @asynccontextmanager
    async def observed_lock(key):
        queued = asyncio.current_task().get_name() == queued_task_name
        if queued:
            attempted.set()
        async with original_lock(key=key):
            if queued:
                acquired.set()
            yield

    monkeypatch.setattr(isolation, "lock", observed_lock)
    return attempted, acquired


async def test_concurrent_valid_sql_text_inputs_advance_in_order_without_overwriting_pattern(
    original_environment,
    monkeypatch,
):
    env = original_environment
    task_id = await create_task(env)
    await click(env, f"text:add:{task_id}:plain")
    entered, release = asyncio.Event(), asyncio.Event()
    attempted, acquired = record_lock_attempts(monkeypatch, env.dispatcher, "queued-replacement")
    storage = env.dispatcher.storage
    original_update = storage.update_data

    async def pause_first_pattern(key, data):
        if data.get("pattern") == "并发原词":
            entered.set()
            await release.wait()
        return await original_update(key=key, data=data)

    monkeypatch.setattr(storage, "update_data", pause_first_pattern)
    first = asyncio.create_task(send(env, "并发原词"), name="first-pattern")
    second = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        second = asyncio.create_task(send(env, "并发替换词"), name="queued-replacement")
        await asyncio.wait_for(attempted.wait(), timeout=5)
        assert not acquired.is_set() and not second.done()
    finally:
        release.set()
        await asyncio.gather(first, *([second] if second is not None else []))
    assert acquired.is_set()
    assert await (await state_for(env)).get_state() is None
    async with env.database.session() as db:
        rules = list(await db.scalars(select(TextRule).where(TextRule.task_id == task_id)))
        assert len(rules) == 1
        assert (rules[0].pattern, rules[0].replacement) == ("并发原词", "并发替换词")


async def test_concurrent_sql_picker_clicks_cannot_replace_pair_after_step_advances(
    original_binding_environment,
    monkeypatch,
):
    env = original_binding_environment
    source, receiver = await seed_pair(env)
    alternative, _ = await seed_pair(env, "@sourceC", "@receiverD")
    await click(env, f"ch:pick:{receiver.id}:0")
    state = await state_for(env)
    prompt = (await state.get_data())[METADATA_KEY]
    entered, release = asyncio.Event(), asyncio.Event()
    attempted, acquired = record_lock_attempts(monkeypatch, env.dispatcher, "queued-source-picker")
    original_get = ChannelCatalogService.get

    async def pause_first_pair(service, identity):
        if asyncio.current_task().get_name() == "first-source-picker" and identity == source.id:
            entered.set()
            await release.wait()
        return await original_get(service, identity)

    monkeypatch.setattr(ChannelCatalogService, "get", pause_first_pair)
    first = asyncio.create_task(
        click(
            env,
            f"ch:pair:{receiver.id}:{source.id}",
            message_id=prompt["message_id"],
        ),
        name="first-source-picker",
    )
    second = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        second = asyncio.create_task(
            click(
                env,
                f"ch:pair:{receiver.id}:{alternative.id}",
                message_id=prompt["message_id"],
            ),
            name="queued-source-picker",
        )
        await asyncio.wait_for(attempted.wait(), timeout=5)
        assert not acquired.is_set() and not second.done()
    finally:
        release.set()
        await asyncio.gather(first, *([second] if second is not None else []))
    current = await state.get_data()
    assert await state.get_state() == "ChannelInput:choosing_mode"
    assert (current["source_id"], current["receiver_id"]) == (source.id, receiver.id)
    assert acquired.is_set()
    async with env.database.session() as db:
        assert not list(await db.scalars(select(RelayTask)))


@pytest.mark.parametrize("independent_chat,independent_user", [(-500, 7), (99, 99)])
async def test_sql_event_lock_does_not_block_other_chat_or_user(
    original_environment,
    monkeypatch,
    independent_chat,
    independent_user,
):
    env = original_environment
    first_task = await create_task(env)
    async with env.database.session() as db:
        first = await db.get(RelayTask, first_task)
        first.target_chat_id = -303
    other_task = await create_task(env)
    if independent_user == 99:
        service = await grant(env)
        await service.claim_owner(other_task, independent_user)
    await click(env, f"text:add:{first_task}:plain")
    await click(env, f"ref:input:suffix:{other_task}", chat=independent_chat, user=independent_user)
    entered, release = asyncio.Event(), asyncio.Event()
    attempted, acquired = record_lock_attempts(monkeypatch, env.dispatcher, "independent-input")
    original_update = env.dispatcher.storage.update_data

    async def pause_private_pattern(key, data):
        if data.get("pattern") == "私聊原词":
            entered.set()
            await release.wait()
        return await original_update(key=key, data=data)

    monkeypatch.setattr(env.dispatcher.storage, "update_data", pause_private_pattern)
    first = asyncio.create_task(send(env, "私聊原词"), name="blocked-private-input")
    second = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        second = asyncio.create_task(
            send(
                env,
                "独立会话后缀",
                chat=independent_chat,
                user=independent_user,
            ),
            name="independent-input",
        )
        await asyncio.wait_for(attempted.wait(), timeout=5)
        await asyncio.wait_for(second, timeout=5)
        assert acquired.is_set() and not first.done()
        assert await (await state_for(env)).get_state() == "EditTextRule:waiting_pattern"
        async with env.database.session() as db:
            assert (await load_content_settings(db, other_task))["suffix_text"] == "独立会话后缀"
    finally:
        release.set()
        await asyncio.gather(first, *([second] if second is not None else []))
    await send(env, "私聊替换词")
    async with env.database.session() as db:
        rule = await db.scalar(select(TextRule).where(TextRule.task_id == first_task))
        assert (rule.pattern, rule.replacement) == ("私聊原词", "私聊替换词")
