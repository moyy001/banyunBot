from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
import test_bot_commands as command_fixture
from aiogram import Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
    ReplyKeyboardMarkup,
    Update,
    User,
)
from test_bot_commands import ADMIN, NOW, create_task

from relay.authorization import AuthorizationService
from relay.bot_commands import COMMANDS
from relay.bot_menu import REPLY_BUTTONS, REPLY_ROWS, BotMenuService, reference_keyboard
from relay.bot_reference import build_reference_router, item_signature
from relay.content_policy import load_content_settings, save_content_settings
from relay.contracts import ChatAccess, ResolvedMessageLink
from relay.domain import TaskStatus
from relay.models import RelayTask

CLIENT = User(id=99, is_bot=False, first_name="client")


@pytest.fixture(name="environment")
async def reference_environment(tmp_path):
    async for env in command_fixture.environment.__wrapped__(tmp_path):
        env.activations = []

        async def activate_task(task_id, active_environment=env):
            active_environment.activations.append(task_id)

        env.supervisor.activate_task = activate_task
        yield env


async def message(env, text, *, user=ADMIN, entities=None, chat_id=None):
    before = len(env.session.requests)
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=800,
            message=Message(
                message_id=80,
                date=NOW,
                chat=Chat(
                    id=chat_id if chat_id is not None else user.id,
                    type="supergroup" if chat_id is not None and chat_id < 0 else "private",
                ),
                from_user=user,
                text=text,
                entities=entities,
            ),
        ),
    )
    return env.session.requests[before:]


async def click(env, data, *, user=ADMIN, chat_id=None, message_id=None):
    if message_id is None:
        state = env.dispatcher.fsm.get_context(
            bot=env.bot, chat_id=chat_id if chat_id is not None else user.id, user_id=user.id
        )
        prompt = (await state.get_data()).get("_bot_workflow", {})
        message_id = prompt.get("message_id") or 81
    before = len(env.session.requests)
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=801,
            callback_query=CallbackQuery(
                id="reference-query",
                from_user=user,
                chat_instance="reference-chat",
                data=data,
                message=Message(
                    message_id=message_id,
                    date=NOW,
                    chat=Chat(
                        id=chat_id if chat_id is not None else user.id,
                        type="supergroup" if chat_id is not None and chat_id < 0 else "private",
                    ),
                    text="page",
                ),
            ),
        ),
    )
    return env.session.requests[before:]


def workflow_action(requests, action):
    return next(
        button.callback_data
        for item in requests
        if isinstance(item, (SendMessage, EditMessageText))
        and isinstance(item.reply_markup, InlineKeyboardMarkup)
        for row in item.reply_markup.inline_keyboard
        for button in row
        if (button.callback_data or "").startswith(f"workflow:{action}:")
    )


async def policy(env, task_id):
    async with env.database.session() as session:
        return await load_content_settings(session, task_id)


async def grant(env, user_id=99):
    service = AuthorizationService(env.database, {7})
    await service.save_grant(
        {
            "user_id": user_id,
            "label": "测试客户",
            "max_tasks": 3,
            "daily_post_limit": 100,
            "enabled": True,
        }
    )
    return service


@pytest.fixture
async def tracked_reference_environment(environment, tmp_path, monkeypatch):
    """Use real menu middleware and return the correct destination and edited message ID."""
    env = environment
    menu = BotMenuService(tmp_path / "tracked-reference.json", bot=env.bot, sync_interval=0)
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(
        build_reference_router(
            env.settings, env.database, env.gateway, env.supervisor, bot_menu=menu
        )
    )
    env.dispatcher = dispatcher
    env.menu = menu
    env.bot.session.middleware(menu.middleware)
    original_request = env.session.make_request

    async def correct_message_destination(bot, method, timeout=None):  # noqa: ASYNC109
        result = await original_request(bot, method, timeout)
        if isinstance(result, Message):
            updates = {
                "chat": Chat(
                    id=method.chat_id,
                    type="supergroup" if method.chat_id < 0 else "private",
                )
            }
            if isinstance(method, EditMessageText):
                updates["message_id"] = method.message_id
            result = result.model_copy(update=updates)
        return result

    monkeypatch.setattr(env.session, "make_request", correct_message_destination)
    yield env
    await dispatcher.storage.close()


async def test_start_sends_twelve_reference_buttons_in_video_layout(environment):
    requests = await message(environment, "/start")
    reply = next(
        item.reply_markup
        for item in requests
        if isinstance(item, SendMessage) and isinstance(item.reply_markup, ReplyKeyboardMarkup)
    )
    assert [button.text for row in reply.keyboard for button in row] == [
        dict(REPLY_BUTTONS)[key] for row in REPLY_ROWS for key in row
    ]
    assert reply.is_persistent and reply.resize_keyboard
    assert [len(row) for row in reply.keyboard] == [3, 3, 3, 3]
    assert [button.text for button in reply.keyboard[3]] == [
        "📝 后缀文案",
        "🗑 删@用户",
        "📖 使用教程",
    ]
    assert reply.keyboard[0][2].text == "👤 个人中心"


async def test_reference_content_buttons_save_exclusive_filter_and_link_policy(environment):
    task_id = await create_task(environment)
    await click(environment, f"ref:input:blocked:{task_id}")
    await message(environment, "广告\n推广")
    saved = await policy(environment, task_id)
    assert saved["blocked_words"] == ["广告", "推广"] and saved["filter_mode"] == "block"
    await click(environment, f"ref:input:trigger:{task_id}")
    await message(environment, "公告")
    saved = await policy(environment, task_id)
    assert saved["trigger_words"] == ["公告"] and saved["filter_mode"] == "trigger"
    assert saved["blocked_words"] == ["广告", "推广"]
    await click(environment, f"ref:links:{task_id}")
    assert (await policy(environment, task_id))["block_links"] is True
    await click(environment, f"ref:worddel:trigger:{task_id}:0:{item_signature('公告')}")
    assert (await policy(environment, task_id))["filter_mode"] == "off"


@pytest.mark.parametrize("chat_id", [None, -500])
@pytest.mark.parametrize(
    "section,text",
    [
        ("blocked", "屏蔽测试"),
        ("trigger", "触发测试"),
        ("lines", "广告 -> -"),
        ("text", "原词 -> 替换词"),
        ("suffix", "测试后缀"),
    ],
)
async def test_content_saved_result_is_one_operable_page(environment, chat_id, section, text):
    task_id = await create_task(environment)
    await click(environment, f"ref:input:{section}:{task_id}", chat_id=chat_id)
    requests = await message(environment, text, chat_id=chat_id)
    messages = [item for item in requests if isinstance(item, SendMessage)]
    assert len(messages) == 1
    output = messages[0]
    assert "设置已保存" in output.text
    actions = {
        button.callback_data for row in output.reply_markup.inline_keyboard for button in row
    }
    assert {f"ref:card:{task_id}", f"ref:input:{section}:{task_id}", "ref:menu"} <= actions
    state = environment.dispatcher.fsm.get_context(
        bot=environment.bot, chat_id=chat_id if chat_id is not None else ADMIN.id, user_id=ADMIN.id
    )
    assert await state.get_state() is None
    await click(environment, f"ref:input:{section}:{task_id}", chat_id=chat_id)
    assert await state.get_state() == "ReferenceInput:content"


async def test_saved_authorization_result_buttons_open_the_saved_grant(environment):
    await click(environment, "ref:grantedit:0")
    output = await message(environment, "99 客户甲 4 500 2027-12-31")
    result = next(item for item in output if isinstance(item, SendMessage))
    assert "授权已保存" in result.text
    actions = {
        button.callback_data for row in result.reply_markup.inline_keyboard for button in row
    }
    assert {"ref:grant:99", "ref:grantedit:0", "ref:authorization", "ref:menu"} <= actions
    requests = await click(environment, "ref:grant:99")
    page = next(item for item in requests if isinstance(item, EditMessageText))
    assert "客户甲" in page.text and "500" in page.text


async def test_suffix_preserves_utf16_link_and_custom_emoji_entities(environment):
    task_id = await create_task(environment)
    await click(environment, f"ref:input:suffix:{task_id}")
    await message(
        environment,
        "😀网站",
        entities=[
            MessageEntity(
                type="custom_emoji", offset=0, length=2, custom_emoji_id="9007199254740993"
            ),
            MessageEntity(type="text_link", offset=2, length=2, url="https://example.com"),
        ],
    )
    saved = await policy(environment, task_id)
    assert saved["suffix_enabled"] and saved["suffix_text"] == "😀网站"
    assert saved["suffix_entities"] == [
        {
            "kind": "MessageEntityCustomEmoji",
            "offset": 0,
            "length": 2,
            "data": {"document_id": 9007199254740993},
        },
        {
            "kind": "MessageEntityTextUrl",
            "offset": 2,
            "length": 2,
            "data": {"url": "https://example.com"},
        },
    ]
    await click(environment, f"ref:suffixdelete:{task_id}")
    assert (await policy(environment, task_id))["suffix_text"] == ""


async def test_line_rule_and_cancel_are_real_state_transitions(environment):
    task_id = await create_task(environment)
    await click(environment, f"ref:input:lines:{task_id}")
    await message(environment, "广告 -> -")
    assert (await policy(environment, task_id))["line_rules"] == [
        {"pattern": "广告", "replacement": "", "enabled": True}
    ]
    await click(environment, f"ref:input:suffix:{task_id}")
    await message(environment, "/cancel")
    await message(environment, "不会保存为后缀")
    assert (await policy(environment, task_id))["suffix_text"] == ""


async def test_authorized_user_only_lists_and_edits_own_tasks(environment):
    service = await grant(environment)
    task_id = await create_task(environment)
    await service.claim_owner(task_id, CLIENT.id)
    async with environment.database.session() as session:
        other = RelayTask(
            source_chat_id=-303,
            source_title="其他用户秘密来源",
            target_chat_id=-404,
            target_title="其他用户秘密目标",
            start_message_id=1,
            normalized_start_message_id=1,
            status=TaskStatus.RUNNING,
        )
        session.add(other)
        await session.flush()
        other_id = other.id
    requests = await message(environment, "/tasks", user=CLIENT)
    text = "\n".join(item.text for item in requests if isinstance(item, SendMessage))
    assert "其他用户秘密" not in text
    buttons = next(item.reply_markup for item in requests if isinstance(item, SendMessage))
    assert [button.callback_data for row in buttons.inline_keyboard for button in row][
        0
    ] == f"ref:card:{task_id}"
    denied = await click(environment, f"ref:input:suffix:{other_id}", user=CLIENT)
    assert any(isinstance(item, AnswerCallbackQuery) and "没有权限" in item.text for item in denied)
    assert not any(isinstance(item, EditMessageText) for item in denied)
    await click(environment, f"ref:input:suffix:{task_id}", user=CLIENT)
    await message(environment, "自己的后缀", user=CLIENT)
    assert (await policy(environment, task_id))["suffix_text"] == "自己的后缀"
    assert (await policy(environment, other_id))["suffix_text"] == ""
    await click(environment, f"task:pause_set:{other_id}", user=CLIENT)
    async with environment.database.session() as session:
        assert (await session.get(RelayTask, other_id)).paused is False


async def test_grant_management_is_admin_only_and_saves_limits(environment):
    denied = await click(environment, "ref:grantedit:0", user=CLIENT)
    assert any(isinstance(item, AnswerCallbackQuery) and "管理员" in item.text for item in denied)
    await click(environment, "ref:grantedit:0")
    await message(environment, "99 客户甲 4 500 2026-12-31")
    saved = await AuthorizationService(environment.database, {7}).get_grant(99)
    assert saved["max_tasks"] == 4 and saved["daily_post_limit"] == 500
    assert saved["active"]


def test_persistent_names_keep_stable_actions_and_reject_ambiguous_labels(tmp_path):
    menu = BotMenuService(tmp_path / "reference-menu.json")
    menu.update([{**menu.buttons["reply:suffix"], "label": "自定义广告尾巴", "row": 0, "order": 0}])
    assert menu.reply_action("自定义广告尾巴") == "suffix"
    assert menu.reply_action("📝 后缀文案") == "suffix"
    output = menu.decorate_reply(reference_keyboard())
    assert "自定义广告尾巴" in [button.text for button in output.keyboard[0]]
    before = deepcopy(menu.buttons)
    with pytest.raises(ValueError, match="重复"):
        menu.update([{**menu.buttons["reply:links"], "label": "自定义广告尾巴"}])
    assert menu.buttons == before
    restored = BotMenuService(menu.path)
    assert restored.reply_action("自定义广告尾巴") == "suffix"


async def test_reply_sync_sends_new_keyboard_once_and_does_not_edit_old_message(tmp_path):
    menu = BotMenuService(tmp_path / "sync-menu.json")
    requests = []

    async def transport(bot, method):
        requests.append(method)
        return Message(
            message_id=12, date=datetime.now(UTC), chat=Chat(id=7, type="private"), text=method.text
        )

    await menu.middleware(
        transport, None, SendMessage(chat_id=7, text="功能菜单", reply_markup=reference_keyboard())
    )

    class FakeBot:
        async def send_message(self, chat_id, text, **values):
            return await menu.middleware(
                transport, self, SendMessage(chat_id=chat_id, text=text, **values)
            )

    menu.bot = FakeBot()
    menu.update([{**menu.buttons["reply:suffix"], "label": "尾部文案"}])
    assert (await menu.synchronize())["reply_updated"] == 1
    assert (await menu.synchronize())["reply_updated"] == 0
    assert isinstance(requests[-1].reply_markup, ReplyKeyboardMarkup)
    assert "尾部文案" in [
        button.text for row in requests[-1].reply_markup.keyboard for button in row
    ]


async def test_owned_creation_uses_grant_quota_and_never_lists_global_channels(environment):
    service = await grant(environment)
    await service.save_grant(
        {"user_id": 99, "label": "限额客户", "max_tasks": 1, "daily_post_limit": 100}
    )
    environment.gateway.has_reader = True

    async def resolve(link):
        return ResolvedMessageLink(-301, "自己提供的来源", 1, None, None)

    async def access(chat_id):
        return ChatAccess(chat_id, "自己提供的接收频道", True, True, True)

    async def latest(chat_id):
        return 10

    async def boundary(chat_id, message_id):
        return message_id, message_id

    environment.gateway.resolve_message_link = resolve
    environment.gateway.inspect_chat_access = access
    environment.gateway.latest_message_id = latest
    environment.gateway.expand_album_boundary = boundary
    await message(environment, "/add", user=CLIENT)
    await message(environment, "https://t.me/source/1", user=CLIENT)
    await click(environment, "ref:createmode:history_and_live", user=CLIENT)
    await message(environment, "-401", user=CLIENT)
    tasks = await service.list_owned_tasks(99)
    assert len(tasks) == 1 and tasks[0].source_chat_id == -301 and tasks[0].target_chat_id == -401
    await message(environment, "/add", user=CLIENT)
    await message(environment, "https://t.me/source/1", user=CLIENT)
    await click(environment, "ref:createmode:history_and_live", user=CLIENT)
    output = await message(environment, "-402", user=CLIENT)
    assert any(isinstance(item, SendMessage) and "授权上限" in item.text for item in output)
    assert len(await service.list_owned_tasks(99)) == 1


async def test_large_word_list_is_paged_and_stale_deletion_cannot_remove_other_word(environment):
    from relay.content_policy import save_content_settings

    task_id = await create_task(environment)
    async with environment.database.session() as session:
        await save_content_settings(
            session, task_id, {"blocked_words": [f"word{index}" for index in range(30)]}
        )
    outputs = await click(environment, f"ref:content:blocked:{task_id}")
    page = next(item for item in outputs if isinstance(item, EditMessageText))
    delete_actions = [
        button.callback_data
        for row in page.reply_markup.inline_keyboard
        for button in row
        if (button.callback_data or "").startswith("ref:worddel:")
    ]
    assert len(delete_actions) == 10
    async with environment.database.session() as session:
        await save_content_settings(
            session, task_id, {"blocked_words": [f"word{index}" for index in range(1, 30)]}
        )
    denied = await click(environment, delete_actions[0])
    assert any(isinstance(item, AnswerCallbackQuery) and "已变化" in item.text for item in denied)
    assert (await policy(environment, task_id))["blocked_words"][0] == "word1"


@pytest.mark.parametrize("page", ["mode", "notify"])
async def test_navigation_to_task_settings_preserves_unfinished_suffix_input(environment, page):
    task_id = await create_task(environment)
    await click(environment, f"ref:input:suffix:{task_id}")
    state = environment.dispatcher.fsm.get_context(bot=environment.bot, chat_id=7, user_id=7)
    assert await state.get_state() is not None
    before = await state.get_data()
    outputs = await click(environment, f"ref:{page}:{task_id}")
    assert await state.get_data() == before
    assert await state.get_state() == "ReferenceInput:content"
    assert (await policy(environment, task_id))["suffix_text"] == ""
    await click(environment, workflow_action(outputs, "resume"))
    assert await state.get_state() == "ReferenceInput:content"
    await message(environment, "继续填写的后缀")
    assert await state.get_state() is None
    assert (await policy(environment, task_id))["suffix_text"] == "继续填写的后缀"
    outputs = await click(environment, f"ref:{page}:{task_id}")
    assert any(isinstance(item, EditMessageText) for item in outputs)


@pytest.mark.parametrize("command", [item.command for item in COMMANDS])
async def test_all_original_admin_commands_preserve_input_until_explicit_cancel(
    environment, command
):
    task_id = await create_task(environment)
    await click(environment, f"ref:input:suffix:{task_id}")
    state = environment.dispatcher.fsm.get_context(bot=environment.bot, chat_id=7, user_id=7)
    before = await state.get_data()
    outputs = await message(environment, "/" + command)
    if command == "cancel":
        assert await state.get_state() is None
        assert await state.get_data() == {}
    else:
        assert await state.get_state() == "ReferenceInput:content"
        assert await state.get_data() == before
        assert (await policy(environment, task_id))["suffix_text"] == ""
        await click(environment, workflow_action(outputs, "cancel"))
    assert await state.get_state() is None
    assert await state.get_data() == {}
    assert (await policy(environment, task_id))["suffix_text"] == ""
    outputs = await message(environment, "/" + command)
    assert any(isinstance(item, SendMessage) and item.text for item in outputs)
    assert not any("保持不变" in item.text for item in outputs if isinstance(item, SendMessage))


@pytest.mark.parametrize(
    "action",
    [
        "view",
        "refresh",
        "settings",
        "mode",
        "pacing",
        "live_pacing",
        "text",
        "image",
        "notify",
        "rules",
        "custom_emoji",
        "logs",
        "retry",
        "delete_confirm",
        "pause_confirm",
    ],
)
async def test_original_task_navigation_preserves_input_even_without_menu_service(
    environment, action
):
    task_id = await create_task(environment)
    await click(environment, f"ref:input:suffix:{task_id}")
    state = environment.dispatcher.fsm.get_context(bot=environment.bot, chat_id=7, user_id=7)
    before = await state.get_data()
    outputs = await click(environment, f"task:{action}:{task_id}")
    assert await state.get_state() == "ReferenceInput:content"
    assert await state.get_data() == before
    assert (await policy(environment, task_id))["suffix_text"] == ""
    await click(environment, workflow_action(outputs, "cancel"))
    assert await state.get_state() is None
    assert await state.get_data() == {}
    await message(environment, "普通聊天不应存成旧后缀")
    assert (await policy(environment, task_id))["suffix_text"] == ""
    outputs = await click(environment, f"task:{action}:{task_id}")
    assert any(isinstance(item, (EditMessageText, AnswerCallbackQuery)) for item in outputs)
    assert not any("保持不变" in item.text for item in outputs if isinstance(item, SendMessage))


async def test_receiver_directory_groups_catalog_but_keeps_binding_actions_independent(environment):
    first_id = await create_task(environment)
    async with environment.database.session() as session:
        second = RelayTask(
            source_chat_id=-303,
            source_title="第二个来源",
            target_chat_id=-202,
            target_title="target",
            start_message_id=1,
            normalized_start_message_id=1,
            status=TaskStatus.RUNNING,
        )
        session.add(second)
        await session.flush()
        second_id = second.id
    outputs = await message(environment, "📩 接收频道")
    page = next(item for item in outputs if isinstance(item, SendMessage))
    rows = page.reply_markup.inline_keyboard
    entry = rows[0][0].callback_data
    assert entry.startswith("ch:view:")
    assert "2 条绑定" in rows[0][0].text
    details = await click(environment, entry)
    page = next(item for item in details if isinstance(item, EditMessageText))
    actions = [item.callback_data for row in page.reply_markup.inline_keyboard for item in row]
    assert f"ref:card:{first_id}" in actions and f"ref:card:{second_id}" in actions
    assert f"ref:confirm:pause:{first_id}" in actions
    assert f"ref:confirm:pause:{second_id}" in actions
    assert any(item.startswith("ch:pick:") for item in actions)


async def test_binding_details_and_synchronization_preserve_independent_scope(
    environment, tmp_path
):
    from relay.bot_menu import _context
    from relay.bot_reference import ReferenceInput, build_reference_router

    service = await grant(environment)
    task_id = await create_task(environment)
    await service.claim_owner(task_id, CLIENT.id)
    async with environment.database.session() as session:
        other = RelayTask(
            source_chat_id=-303,
            source_title="其他来源",
            target_chat_id=-202,
            target_title="target",
            start_message_id=1,
            normalized_start_message_id=1,
            status=TaskStatus.RUNNING,
        )
        session.add(other)
        await session.flush()
        other_id = other.id
    await click(environment, f"ref:input:text:{task_id}", user=CLIENT)
    await message(environment, "原词 to 自己的文案", user=CLIENT)
    before = await policy(environment, task_id)
    outputs = await click(environment, f"ref:binding:{task_id}", user=CLIENT)
    page = next(item for item in outputs if isinstance(item, EditMessageText))
    assert "来源：source" in page.text and "来源 ID：-101" in page.text
    assert "接收：target" in page.text and "接收 ID：-202" in page.text
    assert "绑定已存在" in page.text
    assert _context(page.reply_markup) == ("content_binding", task_id)
    assert page.reply_markup.inline_keyboard[0][0].callback_data == "ref:add"
    assert page.reply_markup.inline_keyboard[1][0].callback_data == f"ref:card:{task_id}"
    denied = await click(environment, f"ref:binding:{other_id}", user=CLIENT)
    assert any(isinstance(item, AnswerCallbackQuery) and "没有权限" in item.text for item in denied)
    assert not any(isinstance(item, EditMessageText) for item in denied)

    admin_page = await click(environment, f"ref:binding:{task_id}")
    assert (
        next(item for item in admin_page if isinstance(item, EditMessageText))
        .reply_markup.inline_keyboard[0][0]
        .callback_data
        == "home:add"
    )
    environment.gateway.has_reader = True
    await click(environment, "ref:add", user=CLIENT)
    state = environment.dispatcher.fsm.get_context(bot=environment.bot, chat_id=99, user_id=99)
    assert await state.get_state() == ReferenceInput.source.state
    async with environment.database.session() as session:
        own = await session.get(RelayTask, task_id)
        other = await session.get(RelayTask, other_id)
        assert (own.source_chat_id, own.target_chat_id) == (-101, -202)
        assert (other.source_chat_id, other.target_chat_id) == (-303, -202)
    assert await policy(environment, task_id) == before
    blocked = await click(environment, f"ref:text:{task_id}", user=CLIENT)
    assert await state.get_state() == ReferenceInput.source.state
    assert not any(isinstance(item, EditMessageText) for item in blocked)
    await click(environment, workflow_action(blocked, "cancel"), user=CLIENT)
    assert await state.get_state() is None
    rules = await click(environment, f"ref:text:{task_id}", user=CLIENT)
    assert "自己的文案" in next(item.text for item in rules if isinstance(item, EditMessageText))

    menu = BotMenuService(tmp_path / "binding-sync.json")
    build_reference_router(
        environment.settings,
        environment.database,
        environment.gateway,
        environment.supervisor,
        bot_menu=menu,
    )
    sync_requests = []

    class FakeBot:
        async def edit_message_text(self, text, **values):
            sync_requests.append((text, values))

    menu.bot = FakeBot()
    menu.messages["-500:80"] = {
        "chat_id": -500,
        "message_id": 80,
        "actor_id": CLIENT.id,
        "section": "content_binding",
        "task_id": task_id,
        "markup": page.reply_markup.model_dump(mode="json", exclude_none=True),
    }
    assert (await menu.synchronize(task_id=task_id))["updated"] == 1
    assert sync_requests[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data == "ref:add"
    await service.save_grant({**await service.get_grant(CLIENT.id), "enabled": False})
    denied = await click(environment, f"ref:binding:{task_id}", user=CLIENT)
    assert any(isinstance(item, AnswerCallbackQuery) and "停用" in item.text for item in denied)
    assert (await menu.synchronize(task_id=task_id))["updated"] == 1
    assert "无法查看这条绑定" in sync_requests[-1][0]
    assert sync_requests[-1][1]["reply_markup"] is None


async def test_profile_and_guide_query_real_identity_and_preserve_original_help(environment):
    outputs = await message(environment, "👤 个人中心")
    assert any(
        isinstance(item, SendMessage) and "Telegram ID：7" in item.text and "豁免" in item.text
        for item in outputs
    )
    await grant(environment)
    outputs = await message(environment, "👤 个人中心", user=CLIENT)
    assert any(
        isinstance(item, SendMessage) and "Telegram ID：99" in item.text and "100" in item.text
        for item in outputs
    )
    outputs = await message(environment, "📖 使用教程")
    page = next(item for item in outputs if isinstance(item, SendMessage))
    assert "12 个常驻" in page.text
    assert "home:help" in {
        button.callback_data for row in page.reply_markup.inline_keyboard for button in row
    }


async def test_mentions_toggle_and_text_save_return_to_detail_list(environment):
    task_id = await create_task(environment)
    await click(environment, f"ref:mentions:{task_id}")
    assert (await policy(environment, task_id))["remove_mentions"] is True
    await click(environment, f"ref:input:text:{task_id}")
    outputs = await message(environment, "欢迎爆料 to 欢迎联系")
    pages = [item for item in outputs if isinstance(item, SendMessage)]
    assert "替换词列表" in pages[-1].text
    assert [button.text for button in pages[-1].reply_markup.inline_keyboard[0]] == [
        "欢迎联系",
        "❌ 删除",
    ]
    assert any(
        button.callback_data == f"task:text:{task_id}"
        for row in pages[-1].reply_markup.inline_keyboard
        for button in row
    )
    await click(environment, f"ref:input:suffix:{task_id}")
    outputs = await message(environment, "自己的广告后缀")
    pages = [item for item in outputs if isinstance(item, SendMessage)]
    assert "当前文案" in pages[-1].text and "自己的广告后缀" in pages[-1].text


async def test_html_suffix_parses_entities_and_errors_leave_input_for_retry(environment):
    task_id = await create_task(environment)
    await click(environment, f"ref:input:suffix:{task_id}")
    outputs = await message(environment, "<b>未关闭")
    assert any(isinstance(item, SendMessage) and "保存失败" in item.text for item in outputs)
    state = environment.dispatcher.fsm.get_context(bot=environment.bot, chat_id=7, user_id=7)
    assert await state.get_state() is not None
    assert (await policy(environment, task_id))["suffix_text"] == ""
    await message(environment, '<b>关注</b> <a href="https://example.com">网站</a>')
    saved = await policy(environment, task_id)
    assert saved["suffix_text"] == "关注 网站"
    assert {item["kind"] for item in saved["suffix_entities"]} == {
        "MessageEntityBold",
        "MessageEntityTextUrl",
    }
    assert next(
        item for item in saved["suffix_entities"] if item["kind"] == "MessageEntityTextUrl"
    )["data"] == {"url": "https://example.com"}
    assert await state.get_state() is None


async def test_original_creation_callbacks_keep_source_and_pacing_draft(environment):
    from relay.bot_ui import AddRelay

    environment.gateway.has_reader = True

    async def resolve(link):
        return ResolvedMessageLink(-701, "原创建流程来源", 1, None, None)

    async def access(chat_id):
        return ChatAccess(chat_id, "原创建流程目标", True, True, True)

    async def targets():
        return [await access(-702)]

    async def latest(chat_id):
        return 10

    async def boundary(chat_id, message_id):
        return message_id, message_id

    environment.gateway.resolve_message_link = resolve
    environment.gateway.inspect_chat_access = access
    environment.gateway.list_writable_targets = targets
    environment.gateway.latest_message_id = latest
    environment.gateway.expand_album_boundary = boundary
    state = environment.dispatcher.fsm.get_context(bot=environment.bot, chat_id=7, user_id=7)
    await message(environment, "/add")
    await message(environment, "https://t.me/source/1")
    assert await state.get_state() == AddRelay.choosing_mode.state
    await click(environment, "mode:history_and_live")
    assert await state.get_state() == AddRelay.choosing_pacing.state
    assert (await state.get_data())["source"]["chat_id"] == -701
    await click(environment, "pacing:fixed5")
    assert await state.get_state() == AddRelay.choosing_live_pacing.state
    await click(environment, "live_pacing:immediate")
    assert await state.get_state() == AddRelay.choosing_target.state
    await click(environment, "target:-702")
    assert await state.get_state() is None
    async with environment.database.session() as session:
        from sqlalchemy import select

        tasks = list(await session.scalars(select(RelayTask)))
        assert len(tasks) == 1
        assert (tasks[0].source_chat_id, tasks[0].target_chat_id) == (-701, -702)
        assert tasks[0].history_fixed_delay_seconds == 5


def legacy_reply_buttons():
    values = {}
    for index, (action, label) in enumerate(REPLY_BUTTONS[:10]):
        values[f"reply:{action}"] = {
            "key": f"reply:{action}",
            "label": "",
            "default_label": label,
            "enabled": True,
            "row": index // 3,
            "order": index % 3,
            "default_row": index // 3,
            "default_order": index % 3,
            "custom_order": False,
            "required": False,
            "section": "reply",
        }
    return values


def test_old_default_reply_layout_migrates_without_overwriting_custom_buttons(tmp_path):
    path = tmp_path / "legacy-menu.json"
    values = legacy_reply_buttons()
    path.write_text(json.dumps({"buttons": values}), encoding="utf-8")
    menu = BotMenuService(path)
    output = menu.decorate_reply(reference_keyboard())
    assert [len(row) for row in output.keyboard] == [3, 3, 3, 3]
    assert output.keyboard[0][2].text == "👤 个人中心"
    assert menu.buttons["reply:authorization"]["enabled"] is False

    values["reply:sources"].update(
        label="自己设置的来源入口", enabled=False, row=7, order=2, custom_order=True
    )
    path.write_text(json.dumps({"buttons": values}), encoding="utf-8")
    customized = BotMenuService(path)
    item = customized.buttons["reply:sources"]
    assert item["label"] == "自己设置的来源入口" and item["enabled"] is False
    assert (item["row"], item["order"]) == (7, 2)


@pytest.mark.parametrize("admin", [True, False])
@pytest.mark.parametrize("customized", [True, False])
async def test_registered_legacy_reply_keyboard_syncs_new_defaults_once(
    tmp_path, admin, customized
):
    path = tmp_path / "registered-legacy.json"
    values = legacy_reply_buttons()
    if customized:
        values["reply:sources"].update(label="我的来源入口", row=7, order=2, custom_order=True)
        values["reply:links"]["enabled"] = False
    entries = [
        {"text": label}
        for action, label in REPLY_BUTTONS[:10]
        if admin or action not in {"login", "delete_account"}
    ]
    old_markup = {"keyboard": [entries[index : index + 3] for index in range(0, len(entries), 3)]}
    path.write_text(
        json.dumps(
            {
                "buttons": values,
                "reply_chats": {"7": {"chat_id": 7, "markup": old_markup}},
            }
        ),
        encoding="utf-8",
    )
    menu = BotMenuService(path)
    assert menu.reply_dirty is True
    requests = []

    async def transport(bot, method):
        requests.append(method)
        return Message(message_id=13, date=NOW, chat=Chat(id=7, type="private"), text=method.text)

    class FakeBot:
        async def send_message(self, chat_id, text, **values):
            return await menu.middleware(
                transport, self, SendMessage(chat_id=chat_id, text=text, **values)
            )

    menu.bot = FakeBot()
    assert (await menu.synchronize())["reply_updated"] == 1
    keyboard = requests[0].reply_markup.keyboard
    labels = {button.text for row in keyboard for button in row}
    assert {"👤 个人中心", "🗑 删@用户", "📖 使用教程"}.issubset(labels)
    assert "🔐 授权管理" not in labels
    assert ("🟢 登录账号" in labels) is admin
    assert ("🔴 删除账号" in labels) is admin
    if customized:
        assert keyboard[-1][0].text == "我的来源入口"
        assert "🔗 屏蔽链接" not in labels
        assert menu.buttons["reply:sources"]["row"] == 7
        assert menu.buttons["reply:links"]["enabled"] is False
    else:
        assert [len(row) for row in keyboard] == ([3, 3, 3, 3] if admin else [1, 3, 3, 3])
    assert (await menu.synchronize())["reply_updated"] == 0
    restored = BotMenuService(path, bot=menu.bot)
    assert restored.reply_dirty is False
    assert (await restored.synchronize())["reply_updated"] == 0
    assert len(requests) == 1


@pytest.mark.parametrize("customized", [True, False])
def test_registered_current_reply_layout_does_not_trigger_sync_on_restart(tmp_path, customized):
    menu = BotMenuService(tmp_path / "current-reply.json")
    if customized:
        menu.update(
            [
                {**menu.buttons["reply:suffix"], "label": "尾部签名", "row": 6, "order": 1},
                {**menu.buttons["reply:links"], "enabled": False},
                {**menu.buttons["reply:authorization"], "enabled": True},
            ]
        )
    menu.reply_chats["7"] = {
        "chat_id": 7,
        "markup": reference_keyboard().model_dump(mode="json", exclude_none=True),
    }
    menu._save()
    restored = BotMenuService(menu.path)
    assert restored.reply_dirty is False
    assert restored.decorate_reply(reference_keyboard()) == menu.decorate_reply(
        reference_keyboard()
    )


def test_explicitly_enabled_authorization_key_survives_restart_and_reset_hides_default(tmp_path):
    menu = BotMenuService(tmp_path / "enable-authorization.json")
    menu.update([{**menu.buttons["reply:authorization"], "enabled": True}])
    restored = BotMenuService(menu.path)
    assert restored.buttons["reply:authorization"]["enabled"] is True
    output = restored.decorate_reply(reference_keyboard())
    assert output.keyboard[-1][0].text == "🔐 授权管理"
    assert restored.reply_action("🔐 授权管理") == "authorization"
    restored.update(None, reset=True)
    assert restored.buttons["reply:authorization"]["enabled"] is False
    assert len(restored.decorate_reply(reference_keyboard()).keyboard) == 4


REFERENCE_CONTENT_SECTIONS = (
    "binding",
    "suffix",
    "lines",
    "links",
    "mentions",
    "blocked",
    "trigger",
)


@pytest.mark.parametrize("section", REFERENCE_CONTENT_SECTIONS)
@pytest.mark.parametrize("change", ["disabled", "expired", "transferred"])
async def test_reference_sync_rechecks_real_owner_before_rendering_private_content(
    environment, tmp_path, section, change
):
    authorizer = await grant(environment)
    task_id = await create_task(environment)
    await authorizer.claim_owner(task_id, CLIENT.id)
    async with environment.database.session() as session:
        task = await session.get(RelayTask, task_id)
        task.source_title = "客户秘密来源"
        task.target_title = "客户秘密目标"
        await save_content_settings(
            session,
            task_id,
            {
                "suffix_text": "客户私有后缀",
                "suffix_enabled": True,
                "line_rules": [{"pattern": "私有删行词", "replacement": "", "enabled": True}],
                "blocked_words": ["私有屏蔽词"],
                "trigger_words": ["私有触发词"],
            },
        )
    menu = BotMenuService(tmp_path / "owner-renderer.json", sync_interval=0)
    build_reference_router(
        environment.settings,
        environment.database,
        environment.gateway,
        environment.supervisor,
        bot_menu=menu,
    )
    requests_before = len(environment.session.requests)
    text, buttons = await menu.reference_renderer(section, task_id, actor_id=CLIENT.id)
    assert "客户秘密来源" in text and "客户秘密目标" in text
    assert buttons is not None
    assert len(environment.session.requests) == requests_before

    if change == "transferred":
        await grant(environment, user_id=100)
        await authorizer.claim_owner(task_id, 100)
    else:
        saved_grant = await authorizer.get_grant(CLIENT.id)
        patch = (
            {"enabled": False}
            if change == "disabled"
            else {"expires_at": (datetime.now(UTC) - timedelta(days=1)).isoformat()}
        )
        await authorizer.save_grant({**saved_grant, **patch})
    denied_text, denied_buttons = await menu.reference_renderer(
        section, task_id, actor_id=CLIENT.id
    )
    assert "无法查看这条绑定" in denied_text
    assert all(word not in denied_text for word in ("客户秘密", "私有", "-101", "-202"))
    assert denied_buttons is None

    admin_text, admin_buttons = await menu.reference_renderer(section, task_id, actor_id=ADMIN.id)
    assert "客户秘密来源" in admin_text and admin_buttons is not None
    assert len(environment.session.requests) == requests_before


@pytest.mark.parametrize("section", REFERENCE_CONTENT_SECTIONS)
@pytest.mark.parametrize("actor_id", [None, 0, -500])
async def test_reference_sync_without_a_real_actor_does_not_render_private_content(
    environment, tmp_path, section, actor_id
):
    task_id = await create_task(environment)
    menu = BotMenuService(tmp_path / "unknown-renderer.json", sync_interval=0)
    build_reference_router(
        environment.settings,
        environment.database,
        environment.gateway,
        environment.supervisor,
        bot_menu=menu,
    )
    text, buttons = await menu.reference_renderer(section, task_id, actor_id=actor_id)
    assert "无法确认操作用户" in text
    assert "source" not in text and "target" not in text
    assert buttons is None
    assert environment.session.requests == []


@pytest.mark.parametrize("section", REFERENCE_CONTENT_SECTIONS)
async def test_group_content_edit_tracks_true_actor_and_denies_refresh_after_revocation(
    tracked_reference_environment, section
):
    env = tracked_reference_environment
    authorizer = await grant(env)
    task_id = await create_task(env)
    await authorizer.claim_owner(task_id, CLIENT.id)
    callback = (
        f"ref:binding:{task_id}" if section == "binding" else f"ref:content:{section}:{task_id}"
    )
    outputs = await click(env, callback, user=CLIENT, chat_id=-500)
    assert any(isinstance(item, EditMessageText) and "source" in item.text for item in outputs)
    tracked = env.menu.messages["-500:81"]
    assert tracked["actor_id"] == CLIENT.id
    assert tracked["section"] == f"content_{section}"
    saved = json.loads(env.menu.path.read_text(encoding="utf-8"))
    assert saved["messages"]["-500:81"]["actor_id"] == CLIENT.id

    before = len(env.session.requests)
    assert (await env.menu.synchronize(task_id=task_id))["updated"] == 0
    assert len(env.session.requests) == before
    await authorizer.save_grant({**await authorizer.get_grant(CLIENT.id), "enabled": False})
    result = await env.menu.synchronize(task_id=task_id)
    assert result["updated"] == 1 and result["failed"] == 0
    denial = env.session.requests[-1]
    assert isinstance(denial, EditMessageText)
    assert "无法查看这条绑定" in denial.text and "source" not in denial.text
    assert denial.reply_markup is None


async def test_group_content_answer_tracks_returned_message_actor(tracked_reference_environment):
    env = tracked_reference_environment
    authorizer = await grant(env)
    task_id = await create_task(env)
    await authorizer.claim_owner(task_id, CLIENT.id)
    await click(env, f"ref:input:suffix:{task_id}", user=CLIENT, chat_id=-500)
    outputs = await message(env, "群内自己的后缀", user=CLIENT, chat_id=-500)
    page = [item for item in outputs if isinstance(item, SendMessage)][-1]
    assert "当前文案" in page.text and "群内自己的后缀" in page.text
    tracked = env.menu.messages["-500:100"]
    assert tracked["actor_id"] == CLIENT.id
    assert tracked["section"] == "content_suffix"
    saved = json.loads(env.menu.path.read_text(encoding="utf-8"))
    assert saved["messages"]["-500:100"]["actor_id"] == CLIENT.id


async def test_login_button_does_not_redirect_to_web_when_login_service_unavailable(environment):
    environment.settings.admin_web_public_url = "https://relay.example.com/admin/"
    outputs = await message(environment, "🟢 登录账号")
    page = next(item for item in outputs if isinstance(item, SendMessage))
    assert "登录服务尚未准备好" in page.text
    assert "https://" not in page.text
    actions = {button.callback_data for row in page.reply_markup.inline_keyboard for button in row}
    assert {"ref:login", "acct:list:0", "ref:menu"} <= actions
    assert all(button.url is None for row in page.reply_markup.inline_keyboard for button in row)
