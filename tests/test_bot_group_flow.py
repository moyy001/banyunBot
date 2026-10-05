from __future__ import annotations

from types import SimpleNamespace

import pytest
import test_bot_commands as command_fixture
from aiogram import Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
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
from test_bot_commands import ADMIN, NOW, create_task
from test_bot_reference import CLIENT, click, grant, message, policy

from relay.bot_menu import REPLY_ROWS
from relay.bot_ui import build_router
from relay.bot_workflow import METADATA_KEY
from relay.channel_bindings import create_catalog_binding
from relay.domain import NotificationMode, TaskStatus
from relay.models import ChannelCatalogEntry, DetectorRule, NotificationSetting, RelayTask, TextRule

GROUP = Chat(id=-500, type="supergroup", title="管理群")


class GroupGateway(BindingGateway):
    def __init__(self):
        super().__init__()
        self.access_calls = []

    async def inspect_chat_access(self, chat_id):
        self.access_calls.append(chat_id)
        return await super().inspect_chat_access(chat_id)


@pytest.fixture
async def environment(tmp_path, monkeypatch):
    async for env in command_fixture.environment.__wrapped__(tmp_path):
        env.gateway = GroupGateway()
        env.activations = []

        async def activate_task(task_id, active_environment=env):
            active_environment.activations.append(task_id)

        env.supervisor.activate_task = activate_task
        dispatcher = Dispatcher(storage=MemoryStorage())
        dispatcher.include_router(
            build_router(
                env.settings,
                env.database,
                env.gateway,
                env.supervisor,
                SimpleNamespace(),
                SimpleNamespace(),
            )
        )
        env.dispatcher = dispatcher
        original_request = env.session.make_request

        async def correct_destination(bot, method, timeout=None, requester=original_request):  # noqa: ASYNC109
            result = await requester(bot, method, timeout)
            if isinstance(result, Message):
                updates = {
                    "chat": GROUP
                    if method.chat_id == GROUP.id
                    else Chat(id=method.chat_id, type="private")
                }
                if isinstance(method, EditMessageText):
                    updates["message_id"] = method.message_id
                result = result.model_copy(update=updates)
            return result

        monkeypatch.setattr(env.session, "make_request", correct_destination)
        try:
            yield env
        finally:
            await dispatcher.storage.close()


def pages(requests):
    return [item for item in requests if isinstance(item, (EditMessageText, SendMessage))]


def callbacks(output):
    assert isinstance(output.reply_markup, InlineKeyboardMarkup)
    return {button.callback_data for row in output.reply_markup.inline_keyboard for button in row}


async def task_snapshot(env, task_id):
    async with env.database.session() as session:
        task = await session.get(RelayTask, task_id)
        return {column.key: getattr(task, column.key) for column in task.__mapper__.columns}


async def notification_snapshot(env, task_id):
    async with env.database.session() as session:
        setting = await session.get(NotificationSetting, task_id)
        return {column.key: getattr(setting, column.key) for column in setting.__mapper__.columns}


async def advanced_snapshot(env, task_id):
    async with env.database.session() as session:
        rows = []
        for model in (TextRule, DetectorRule):
            stored = await session.scalars(
                select(model).where(model.task_id == task_id).order_by(model.id)
            )
            rows.append(
                [
                    {column.key: getattr(item, column.key) for column in item.__mapper__.columns}
                    for item in stored
                ]
            )
    return {
        "task": await task_snapshot(env, task_id),
        "notifications": await notification_snapshot(env, task_id),
        "content": await policy(env, task_id),
        "rules": rows,
    }


async def click_in_group_topic(env, callback, *, user=ADMIN, thread_id=None):
    before = len(env.session.requests)
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=981,
            callback_query=CallbackQuery(
                id="group-topic-query",
                from_user=user,
                chat_instance="group-topic-chat",
                data=callback,
                message=Message(
                    message_id=181,
                    date=NOW,
                    chat=GROUP,
                    message_thread_id=thread_id,
                    text="群通知设置",
                ),
            ),
        ),
    )
    return env.session.requests[before:]


async def bindings(env):
    first_source, first_receiver = await seed_pair(env)
    second_source, second_receiver = await seed_pair(env, "@sourceC", "@receiverD")
    first_id = await create_catalog_binding(
        env.database, env.gateway, env.settings, first_source.id, first_receiver.id, ADMIN.id
    )
    second_id = await create_catalog_binding(
        env.database, env.gateway, env.settings, second_source.id, second_receiver.id, ADMIN.id
    )
    env.gateway.access_calls.clear()
    return first_id, second_id


async def reply(env, text, prompt, *, user=ADMIN):
    before = len(env.session.requests)
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=980,
            message=Message(
                message_id=180,
                date=NOW,
                chat=GROUP,
                from_user=user,
                text=text,
                reply_to_message=Message(
                    message_id=100,
                    date=NOW,
                    chat=GROUP,
                    from_user=User(id=env.bot.id, is_bot=True, first_name="test"),
                    text=prompt.text,
                ),
            ),
        ),
    )
    return env.session.requests[before:]


def force_prompt(requests):
    return next(
        item
        for item in requests
        if isinstance(item, SendMessage) and isinstance(item.reply_markup, ForceReply)
    )


@pytest.mark.parametrize("kind,reference", [("source", "@sourceA"), ("receiver", "@receiverB")])
async def test_group_channel_added_result_keeps_permissions_and_next_steps_in_same_message(
    environment,
    kind,
    reference,
):
    prompt = force_prompt(await click(environment, f"ch:add:{kind}", chat_id=GROUP.id))
    output = pages(await reply(environment, reference, prompt))
    assert len(output) == 1
    result = output[0]
    assert "频道已添加" in result.text and "下一步" in result.text
    assert result.chat_id == GROUP.id
    async with environment.database.session() as db:
        saved = (await db.scalars(select(ChannelCatalogEntry))).one()
        identity = saved.id
    assert {f"ch:check:{identity}", f"ch:view:{identity}", "ref:menu"} <= callbacks(result)
    permissions = pages(await click(environment, f"ch:check:{identity}", chat_id=GROUP.id))[-1]
    next_action = f"ch:pick:{identity}:0" if kind == "receiver" else "ch:list:receiver:0"
    assert next_action in callbacks(permissions)
    next_page = pages(await click(environment, next_action, chat_id=GROUP.id))[-1]
    assert next_page.reply_markup
    if kind == "receiver":
        assert f"ch:add:source:{identity}" in callbacks(next_page)
    else:
        assert "ch:add:receiver" in callbacks(next_page)


async def test_group_start_and_button_menu_keep_all_persistent_actions(environment):
    expected = {f"ref:nav:{action}" for row in REPLY_ROWS for action in row}
    requests = await message(environment, "/start", chat_id=GROUP.id)
    menu = next(item for item in pages(requests) if "常驻按钮" in item.text)
    assert expected <= callbacks(menu)
    assert {"home:tasks", "home:config", "home:operations", "menuset:home"} <= callbacks(menu)
    assert menu.chat_id == GROUP.id
    requests = await click(environment, "ref:menu", chat_id=GROUP.id)
    assert expected <= callbacks(pages(requests)[-1])
    requests = await message(environment, "菜单", chat_id=GROUP.id)
    assert expected <= callbacks(pages(requests)[-1])
    profile = pages(await click(environment, "ref:nav:profile", chat_id=GROUP.id))[-1]
    assert "ref:authorization" in callbacks(profile)
    authorization = pages(await click(environment, "ref:authorization", chat_id=GROUP.id))[-1]
    assert "授权管理" in authorization.text and "ref:grantedit:0" in callbacks(authorization)


@pytest.mark.parametrize("action,kind", [("sources", "source"), ("receivers", "receiver")])
async def test_group_navigation_reads_real_shared_channel_catalog(environment, action, kind):
    source, receiver = await seed_pair(environment)
    requests = await click(environment, f"ref:nav:{action}", chat_id=GROUP.id)
    output = pages(requests)[-1]
    selected, excluded = (source, receiver) if kind == "source" else (receiver, source)
    assert f"ch:view:{selected.id}" in callbacks(output)
    assert f"ch:view:{excluded.id}" not in callbacks(output)
    assert f"ch:add:{kind}" in callbacks(output)
    assert any(
        selected.title in button.text
        for row in output.reply_markup.inline_keyboard
        for button in row
    )
    assert output.chat_id == GROUP.id


@pytest.mark.parametrize(
    "callback,expected",
    [("ref:nav:profile", "管理员"), ("home:config", "设置中心"), ("home:tasks", "任务详情")],
)
async def test_group_profile_and_original_admin_pages_are_operable(environment, callback, expected):
    task_id = await create_task(environment)
    before = await task_snapshot(environment, task_id)
    output = pages(await click(environment, callback, chat_id=GROUP.id))[-1]
    assert expected in output.text
    assert output.chat_id == GROUP.id
    assert isinstance(output.reply_markup, InlineKeyboardMarkup)
    assert await task_snapshot(environment, task_id) == before


async def test_group_binding_permissions_check_both_real_endpoints_without_mutation(environment):
    first, second = await bindings(environment)
    before = {task_id: await task_snapshot(environment, task_id) for task_id in (first, second)}
    environment.gateway.access[-2001] = (True, True, False)
    output = pages(await click(environment, f"ref:permissions:{first}", chat_id=GROUP.id))[-1]
    assert set(environment.gateway.access_calls) == {-1001, -2001}
    assert "来源 A → 接收 B" in output.text
    assert "接收缺少媒体权限" in output.text and "授予搬运账号媒体权限" in output.text
    assert {f"ref:permissions:{first}", f"ref:card:{first}"} <= callbacks(output)
    environment.gateway.access_calls.clear()
    output = pages(await click(environment, f"ref:permissions:{second}", chat_id=GROUP.id))[-1]
    assert set(environment.gateway.access_calls) == {-1002, -2002}
    assert "来源 C → 接收 D" in output.text and "权限检查通过" in output.text
    assert "来源 A" not in output.text
    for task_id in (first, second):
        assert await task_snapshot(environment, task_id) == before[task_id]
    assert environment.activations == []


async def test_group_authorized_customer_can_only_query_own_binding_and_permissions(environment):
    first, second = await bindings(environment)
    service = await grant(environment)
    await service.claim_owner(first, CLIENT.id)
    requests = await click(environment, "ref:nav:receivers", user=CLIENT, chat_id=GROUP.id)
    output = pages(requests)[-1]
    assert "接收 B" in output.text or any(
        "接收 B" in button.text for row in output.reply_markup.inline_keyboard for button in row
    )
    assert "接收 D" not in output.text
    assert f"ref:card:{second}" not in callbacks(output)
    environment.gateway.access_calls.clear()
    denied = await click(environment, f"ref:permissions:{second}", user=CLIENT, chat_id=GROUP.id)
    assert not pages(denied)
    assert any(isinstance(item, AnswerCallbackQuery) and item.show_alert for item in denied)
    assert environment.gateway.access_calls == []
    allowed = await click(environment, f"ref:permissions:{first}", user=CLIENT, chat_id=GROUP.id)
    assert "来源 A → 接收 B" in pages(allowed)[-1].text
    assert set(environment.gateway.access_calls) == {-1001, -2001}


@pytest.mark.parametrize("callback", ["ref:nav:missing", "ref:nav:sources:extra", "ref:nav:apply"])
async def test_group_invalid_navigation_is_denied_without_changing_task(environment, callback):
    first, second = await bindings(environment)
    before = {task_id: await task_snapshot(environment, task_id) for task_id in (first, second)}
    requests = await click(environment, callback, chat_id=GROUP.id)
    assert not pages(requests)
    assert any(
        isinstance(item, AnswerCallbackQuery) and item.show_alert and "菜单功能不存在" in item.text
        for item in requests
    )
    assert environment.gateway.access_calls == []
    for task_id in (first, second):
        assert await task_snapshot(environment, task_id) == before[task_id]


async def test_group_force_reply_mentions_actor_and_same_actor_saves_without_command(environment):
    first, second = await bindings(environment)
    actor = ADMIN.model_copy(update={"first_name": "管😀理", "last_name": "甲"})
    before_other = await policy(environment, second)
    requests = await click(environment, f"ref:input:suffix:{first}", user=actor, chat_id=GROUP.id)
    prompt = force_prompt(requests)
    assert prompt.reply_markup.force_reply and prompt.reply_markup.selective
    assert prompt.chat_id == GROUP.id
    assert len(prompt.entities) == 1
    mention = prompt.entities[0]
    assert mention.type == "text_mention" and mention.user.id == actor.id
    assert mention.offset == 0 and mention.length == len(actor.full_name.encode("utf-16-le")) // 2
    assert prompt.text.startswith(actor.full_name)
    output = await reply(environment, "群里输入自己的后缀", prompt, user=actor)
    assert any("设置已保存" in item.text for item in pages(output))
    assert (await policy(environment, first))["suffix_text"] == "群里输入自己的后缀"
    assert await policy(environment, second) == before_other
    state = environment.dispatcher.fsm.get_context(
        bot=environment.bot, chat_id=GROUP.id, user_id=actor.id
    )
    assert await state.get_state() is None


async def test_group_other_actor_reply_cannot_consume_pending_input(environment):
    first, second = await bindings(environment)
    service = await grant(environment)
    await service.claim_owner(second, CLIENT.id)
    requests = await click(environment, f"ref:input:suffix:{first}", chat_id=GROUP.id)
    prompt = force_prompt(requests)
    before = [await policy(environment, task_id) for task_id in (first, second)]
    await reply(environment, "别人的内容不得串入", prompt, user=CLIENT)
    assert [await policy(environment, task_id) for task_id in (first, second)] == before
    admin_state = environment.dispatcher.fsm.get_context(
        bot=environment.bot, chat_id=GROUP.id, user_id=ADMIN.id
    )
    client_state = environment.dispatcher.fsm.get_context(
        bot=environment.bot, chat_id=GROUP.id, user_id=CLIENT.id
    )
    assert await admin_state.get_state() == "ReferenceInput:content"
    assert (await admin_state.get_data())["task_id"] == first
    assert await client_state.get_state() is None
    await reply(environment, "本人回复可以保存", prompt)
    assert (await policy(environment, first))["suffix_text"] == "本人回复可以保存"
    assert await policy(environment, second) == before[1]


async def test_group_simultaneous_customer_and_admin_inputs_stay_on_independent_tasks(environment):
    first, second = await bindings(environment)
    service = await grant(environment)
    await service.claim_owner(second, CLIENT.id)
    admin_prompt = force_prompt(
        await click(environment, f"ref:input:suffix:{first}", chat_id=GROUP.id)
    )
    client_prompt = force_prompt(
        await click(environment, f"ref:input:suffix:{second}", user=CLIENT, chat_id=GROUP.id)
    )
    assert client_prompt.entities[0].user.id == CLIENT.id
    await reply(environment, "客户频道自己的内容", client_prompt, user=CLIENT)
    assert (await policy(environment, second))["suffix_text"] == "客户频道自己的内容"
    assert (await policy(environment, first))["suffix_text"] == ""
    await reply(environment, "管理员另一条绑定内容", admin_prompt)
    assert (await policy(environment, first))["suffix_text"] == "管理员另一条绑定内容"
    assert (await policy(environment, second))["suffix_text"] == "客户频道自己的内容"


async def test_group_cancel_button_ends_input_without_saving_later_reply(environment):
    first, _second = await bindings(environment)
    prompt = force_prompt(await click(environment, f"ref:input:suffix:{first}", chat_id=GROUP.id))
    state = environment.dispatcher.fsm.get_context(
        bot=environment.bot,
        chat_id=GROUP.id,
        user_id=ADMIN.id,
    )
    draft = await state.get_data()
    await click(environment, "ref:menu", chat_id=GROUP.id)
    assert await state.get_state() == "ReferenceInput:content"
    assert await state.get_data() == draft
    await click(environment, "workflow:cancel:" + draft[METADATA_KEY]["nonce"], chat_id=GROUP.id)
    await reply(environment, "取消之后不应保存", prompt)
    assert (await policy(environment, first))["suffix_text"] == ""


@pytest.mark.parametrize("mode", ["live", "history"])
async def test_group_binding_success_buttons_use_actual_created_task_id(environment, mode):
    await create_task(environment)
    source, receiver = await seed_pair(environment)
    requests = await click(environment, f"ch:{mode}:{receiver.id}:{source.id}", chat_id=GROUP.id)
    if mode == "history":
        requests = await reply(environment, "https://t.me/sourceA/42", force_prompt(requests))
    output = next(item for item in pages(requests) if "已创建" in item.text)
    async with environment.database.session() as session:
        created = await session.scalar(
            select(RelayTask).where(RelayTask.source_chat_id == source.chat_id)
        )
    assert created is not None and created.id != 1
    assert created.target_chat_id == receiver.chat_id
    assert created.paused and created.status is TaskStatus.PAUSED
    assert {
        f"ref:permissions:{created.id}",
        f"ref:confirm:resume:{created.id}",
        f"ref:card:{created.id}",
    } <= callbacks(output)
    assert output.chat_id == GROUP.id
    checked = pages(await click(environment, f"ref:permissions:{created.id}", chat_id=GROUP.id))[-1]
    assert f"绑定 #{created.id}" in checked.text and "权限检查通过" in checked.text


@pytest.mark.parametrize("thread_id", [None, 42])
async def test_group_notification_button_confirms_then_saves_current_group_and_topic(
    environment, thread_id
):
    first, second = await bindings(environment)
    before = await notification_snapshot(environment, first)
    before_other = await notification_snapshot(environment, second)
    before_task = await task_snapshot(environment, first)
    page = pages(
        await click_in_group_topic(environment, f"ref:notify:{first}", thread_id=thread_id)
    )[-1]
    assert f"ref:notifybind:{first}" in callbacks(page)
    assert await notification_snapshot(environment, first) == before
    confirmation = pages(
        await click_in_group_topic(environment, f"ref:notifybind:{first}", thread_id=thread_id)
    )[-1]
    assert "管理群" in confirmation.text
    assert {f"ref:notifybindok:{first}", f"ref:notify:{first}"} <= callbacks(confirmation)
    assert await notification_snapshot(environment, first) == before
    saved_page = pages(
        await click_in_group_topic(environment, f"ref:notifybindok:{first}", thread_id=thread_id)
    )[-1]
    saved = await notification_snapshot(environment, first)
    assert saved["channel_id"] == GROUP.id
    assert saved["message_thread_id"] == thread_id
    assert saved["mode"] is NotificationMode.BOTH
    assert saved["private_user_id"] == before["private_user_id"]
    assert "通知群：-500" in saved_page.text and "私聊与群" in saved_page.text
    assert await notification_snapshot(environment, second) == before_other
    assert await task_snapshot(environment, first) == before_task
    assert environment.activations == []


async def test_group_customer_can_bind_notifications_only_for_owned_task(environment):
    first, second = await bindings(environment)
    service = await grant(environment)
    await service.claim_owner(first, CLIENT.id)
    before_other = await notification_snapshot(environment, second)
    page = pages(
        await click_in_group_topic(environment, f"ref:notify:{first}", user=CLIENT, thread_id=99)
    )[-1]
    assert f"ref:notifybind:{first}" in callbacks(page)
    confirmation = pages(
        await click_in_group_topic(
            environment, f"ref:notifybind:{first}", user=CLIENT, thread_id=99
        )
    )[-1]
    assert f"ref:notifybindok:{first}" in callbacks(confirmation)
    await click_in_group_topic(environment, f"ref:notifybindok:{first}", user=CLIENT, thread_id=99)
    saved = await notification_snapshot(environment, first)
    assert (saved["channel_id"], saved["message_thread_id"], saved["mode"]) == (
        GROUP.id,
        99,
        NotificationMode.BOTH,
    )
    assert await notification_snapshot(environment, second) == before_other


@pytest.mark.parametrize("action", ["notify", "notifybind", "notifybindok"])
async def test_group_notification_buttons_deny_nonowner_before_any_save(environment, action):
    first, second = await bindings(environment)
    service = await grant(environment)
    await service.claim_owner(first, CLIENT.id)
    before = [await notification_snapshot(environment, task_id) for task_id in (first, second)]
    denied = await click_in_group_topic(
        environment, f"ref:{action}:{second}", user=CLIENT, thread_id=42
    )
    assert not pages(denied)
    assert any(isinstance(item, AnswerCallbackQuery) and item.show_alert for item in denied)
    assert [
        await notification_snapshot(environment, task_id) for task_id in (first, second)
    ] == before


async def test_group_notification_binding_cancel_returns_to_page_without_saving(environment):
    first, _second = await bindings(environment)
    async with environment.database.session() as session:
        setting = await session.get(NotificationSetting, first)
        setting.channel_id = -900
        setting.message_thread_id = 17
        setting.mode = NotificationMode.CHANNEL
    before = await notification_snapshot(environment, first)
    confirmation = pages(
        await click_in_group_topic(environment, f"ref:notifybind:{first}", thread_id=42)
    )[-1]
    assert f"ref:notify:{first}" in callbacks(confirmation)
    cancelled = pages(await click_in_group_topic(environment, f"ref:notify:{first}", thread_id=42))[
        -1
    ]
    assert "通知群：-900" in cancelled.text
    assert await notification_snapshot(environment, first) == before


@pytest.mark.parametrize("action", ["notifybind", "notifybindok"])
async def test_private_chat_notification_bind_requires_opening_task_inside_group(
    environment, action
):
    first, _second = await bindings(environment)
    before = await notification_snapshot(environment, first)
    page = pages(await click(environment, f"ref:notify:{first}"))[-1]
    assert f"ref:notifybind:{first}" not in callbacks(page)
    denied = await click(environment, f"ref:{action}:{first}")
    assert not pages(denied)
    assert any(
        isinstance(item, AnswerCallbackQuery) and item.show_alert and "请在通知群内" in item.text
        for item in denied
    )
    assert await notification_snapshot(environment, first) == before


@pytest.mark.parametrize(
    "callback,expected_state,late_reply",
    [
        ("text:add:{task_id}:plain", "EditTextRule:waiting_pattern", "新匹配词"),
        ("text:test:{task_id}", "EditTextRule:waiting_test_text", "测试文字"),
        ("image:add:{task_id}:qr", "EditDetectorRule:waiting_pattern", "*"),
        ("image:add:{task_id}:ocr", "EditDetectorRule:waiting_pattern", "待检测域名"),
        ("notify:channel:{task_id}", "EditNotification:waiting_channel", "-1009876543210"),
        ("task:pacing_custom:{task_id}", "EditHistoryPacing:waiting_custom", "fixed 77"),
        ("task:live_pacing_custom:{task_id}", "EditLivePacing:waiting_custom", "random 10 90"),
    ],
)
async def test_group_advanced_input_button_cancel_prevents_late_reply_from_saving(
    environment, callback, expected_state, late_reply
):
    first, second = await bindings(environment)
    before = [await advanced_snapshot(environment, task_id) for task_id in (first, second)]
    state = environment.dispatcher.fsm.get_context(
        bot=environment.bot, chat_id=GROUP.id, user_id=ADMIN.id
    )
    requests = await click(environment, callback.format(task_id=first), chat_id=GROUP.id)
    page = next(
        item for item in pages(requests) if isinstance(item.reply_markup, InlineKeyboardMarkup)
    )
    assert "home:cancel" in callbacks(page)
    prompt = force_prompt(requests)
    assert prompt.reply_markup.selective and prompt.entities[0].user.id == ADMIN.id
    assert await state.get_state() == expected_state
    assert (await state.get_data())["task_id"] == first
    cancelled = await click(environment, "home:cancel", chat_id=GROUP.id)
    assert pages(cancelled)[-1].chat_id == GROUP.id
    assert await state.get_state() is None and await state.get_data() == {}
    late_requests = await reply(environment, late_reply, prompt)
    assert not any(
        "已保存" in item.text or "测试结果" in item.text for item in pages(late_requests)
    )
    assert [await advanced_snapshot(environment, task_id) for task_id in (first, second)] == before
    assert environment.activations == []


async def test_group_text_replacement_second_step_button_cancel_does_not_create_rule(environment):
    first, second = await bindings(environment)
    before = [await advanced_snapshot(environment, task_id) for task_id in (first, second)]
    first_prompt = force_prompt(
        await click(environment, f"text:add:{first}:plain", chat_id=GROUP.id)
    )
    requests = await reply(environment, "原匹配关键词", first_prompt)
    replacement_page = next(
        item for item in pages(requests) if isinstance(item.reply_markup, InlineKeyboardMarkup)
    )
    assert "替换后的文字" in replacement_page.text and "home:cancel" in callbacks(replacement_page)
    replacement_prompt = force_prompt(requests)
    state = environment.dispatcher.fsm.get_context(
        bot=environment.bot, chat_id=GROUP.id, user_id=ADMIN.id
    )
    assert await state.get_state() == "EditTextRule:waiting_replacement"
    assert (await state.get_data())["pattern"] == "原匹配关键词"
    current = (await state.get_data())[METADATA_KEY]
    await environment.dispatcher.feed_update(
        environment.bot,
        Update(
            update_id=982,
            callback_query=CallbackQuery(
                id="replacement-cancel-query",
                from_user=ADMIN,
                chat_instance="current-replacement-prompt",
                data="home:cancel",
                message=Message(
                    message_id=current["message_id"],
                    date=NOW,
                    chat=GROUP,
                    text=current["text"],
                    reply_markup=InlineKeyboardMarkup.model_validate(current["markup"]),
                ),
            ),
        ),
    )
    assert await state.get_state() is None and await state.get_data() == {}
    await reply(environment, "不会被保存的替换内容", replacement_prompt)
    assert [await advanced_snapshot(environment, task_id) for task_id in (first, second)] == before
    assert environment.activations == []
