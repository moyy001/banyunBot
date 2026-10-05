from __future__ import annotations

from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher, Router
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, ReplyKeyboardMarkup, Update
from test_bot_login import ADMIN, CLIENT, NOW, RecordingSession, responses, send

from relay.bot_menu import BotMenuService, reference_keyboard
from relay.bot_menu_editor import BotMenuEdit, build_bot_menu_editor_router, button_id, sync_note


@pytest.fixture
async def env(tmp_path):
    session = RecordingSession()
    bot = Bot("1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=session)
    menu = BotMenuService(tmp_path / "menu.json", sync_interval=0)
    settings = SimpleNamespace(admin_user_ids=frozenset({7}))
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(build_bot_menu_editor_router(settings, menu))
    fallback = Router()

    @fallback.message()
    async def fallback_message(message, state):
        await state.clear()
        await message.answer("原功能继续处理")

    dispatcher.include_router(fallback)
    bot.session.middleware(menu.middleware)
    yield SimpleNamespace(
        bot=bot,
        dispatcher=dispatcher,
        session=session,
        menu=menu,
        settings=settings,
    )
    await dispatcher.storage.close()
    await bot.session.close()


async def click(env, action, key=None, *, user=ADMIN):
    before = len(env.session.requests)
    data = f"menuset:{action}" + (f":{button_id(key)}" if key else "")
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=103,
            callback_query=CallbackQuery(
                id="menu-query",
                from_user=user,
                chat_instance="private-chat",
                data=data,
                message=Message(
                    message_id=100, date=NOW, chat=Chat(id=user.id, type="private"), text="menu"
                ),
            ),
        ),
    )
    return env.session.requests[before:]


def markup(requests):
    return next(
        method.reply_markup
        for method in reversed(requests)
        if isinstance(method, (EditMessageText, SendMessage))
    )


async def test_bot_menu_editor_shows_registered_sections_and_is_not_added_to_catalogue(env):
    original = set(env.menu.buttons)
    requests = await click(env, "home")
    text = responses(requests)
    assert "网页共用同一份配置" in text
    labels = [button.text for row in markup(requests).inline_keyboard for button in row]
    assert "常驻功能键盘" in labels and "首页" in labels and "系统运维" in labels
    assert set(env.menu.buttons) == original and not env.menu.messages


async def test_section_list_has_pagination_and_stable_button_callback_ids(env):
    requests = await click(env, "section:reply:0")
    data = [button.callback_data for row in markup(requests).inline_keyboard for button in row]
    assert "menuset:section:reply:10" in data
    assert "menuset:button:" + button_id("reply:login") in data
    assert all(len(value.encode()) <= 64 for value in data)


async def test_rename_saves_real_shared_configuration_and_survives_restart(env):
    await click(env, "rename", "reply:login")
    requests = await send(env, "🟢 登录搬运账号")
    assert env.menu.buttons["reply:login"]["label"] == "🟢 登录搬运账号"
    assert env.menu.reply_action("🟢 登录搬运账号") == "login"
    assert "配置已保存" in responses(requests)
    loaded = BotMenuService(env.menu.path)
    assert loaded.buttons["reply:login"]["label"] == "🟢 登录搬运账号"
    state = env.dispatcher.fsm.get_context(bot=env.bot, user_id=7, chat_id=7)
    assert await state.get_state() is None


async def test_duplicate_name_is_rejected_and_edit_state_remains_for_retry(env):
    await click(env, "rename", "reply:login")
    requests = await send(env, "📩 接收频道")
    # Selecting an actual navigation button exits the editor and performs its original action.
    assert "原功能继续处理" in responses(requests)
    assert env.menu.buttons["reply:login"]["label"] == ""
    await click(env, "rename", "reply:login")
    env.menu.update([{**env.menu.buttons["reply:sources"], "label": "重复的名字"}])
    requests = await send(env, "重复的名字")
    assert "原功能继续处理" in responses(requests)
    assert env.menu.buttons["reply:login"]["label"] == ""
    await click(env, "rename", "home:add")
    requests = await send(env, "x" * 41)
    assert "最多 40" in responses(requests)
    state = env.dispatcher.fsm.get_context(bot=env.bot, user_id=7, chat_id=7)
    assert await state.get_state() == BotMenuEdit.label.state


async def test_toggle_changes_real_reply_keyboard_and_required_entry_cannot_hide(env):
    await click(env, "toggle", "reply:login")
    actual = env.menu.decorate_reply(reference_keyboard())
    assert all(button.text != "🟢 登录账号" for row in actual.keyboard for button in row)
    requests = await click(env, "toggle", "reply:receivers")
    assert env.menu.buttons["reply:receivers"]["enabled"]
    assert "不能隐藏" in responses(requests)


async def test_up_down_changes_actual_layout_and_action_mapping(env):
    await click(env, "down", "reply:login")
    actual = env.menu.decorate_reply(reference_keyboard())
    assert [button.text for button in actual.keyboard[0]] == [
        "🔴 删除账号",
        "🟢 登录账号",
        "👤 个人中心",
    ]
    assert env.menu.reply_action("🟢 登录账号") == "login"
    await click(env, "up", "reply:login")
    actual = env.menu.decorate_reply(reference_keyboard())
    assert actual.keyboard[0][0].text == "🟢 登录账号"


async def test_up_down_handles_tied_positions_created_by_web_editor(env):
    env.menu.update([{**env.menu.buttons["reply:delete_account"], "row": 0, "order": 0}])
    before = [
        button.text
        for row in env.menu.decorate_reply(reference_keyboard()).keyboard
        for button in row
    ]
    # Tie sorting matches the rendered keyboard; moving changes distinct column values.
    await click(env, "down", "reply:delete_account")
    after = [
        button.text
        for row in env.menu.decorate_reply(reference_keyboard()).keyboard
        for button in row
    ]
    assert before != after
    assert (
        len(
            {
                (item["row"], item["order"])
                for key, item in env.menu.buttons.items()
                if key.startswith("reply:")
            }
        )
        == 13
    )


async def test_explicit_position_and_reset_button_default_are_real_updates(env):
    await click(env, "position", "reply:login")
    requests = await send(env, "0 1")
    assert "1 至 51" in responses(requests)
    await send(env, "6 2")
    item = env.menu.buttons["reply:login"]
    assert (item["row"], item["order"]) == (5, 1)
    await click(env, "default", "reply:login")
    item = env.menu.buttons["reply:login"]
    assert item["label"] == "" and item["enabled"]
    assert (item["row"], item["order"]) == (0, 0)


async def test_rename_input_preserves_web_changes_made_during_prompt(env):
    await click(env, "rename", "reply:login")
    env.menu.update([{**env.menu.buttons["reply:login"], "row": 7, "enabled": False}])
    await send(env, "登录我的账号")
    assert env.menu.buttons["reply:login"]["row"] == 7
    assert not env.menu.buttons["reply:login"]["enabled"]
    assert env.menu.buttons["reply:login"]["label"] == "登录我的账号"


async def test_restore_all_requires_confirmation_page_then_changes_real_config(env):
    env.menu.update([{**env.menu.buttons["reply:login"], "label": "changed", "row": 8}])
    requests = await click(env, "reset-confirm")
    assert "确认恢复全部" in responses(requests)
    assert env.menu.buttons["reply:login"]["label"] == "changed"
    await click(env, "reset")
    assert env.menu.buttons["reply:login"]["label"] == ""
    assert env.menu.buttons["reply:login"]["row"] == 0


async def test_preview_delivers_actual_latest_persistent_keyboard(env):
    env.menu.update([{**env.menu.buttons["reply:login"], "label": "我的登录"}])
    requests = await click(env, "preview")
    reply = next(
        method.reply_markup
        for method in requests
        if isinstance(method, SendMessage) and isinstance(method.reply_markup, ReplyKeyboardMarkup)
    )
    assert reply.keyboard[0][0].text == "我的登录"
    assert reply.is_persistent and reply.resize_keyboard


async def test_non_admin_cannot_mutate_bot_configuration(env):
    requests = await click(env, "toggle", "reply:login", user=CLIENT)
    assert env.menu.buttons["reply:login"]["enabled"]
    assert "仅管理员" in responses(requests)


async def test_bad_callback_does_not_mutate_and_returns_real_editor_home(env):
    before = {key: dict(value) for key, value in env.menu.buttons.items()}
    requests = await click(env, "button:not-real")
    assert "按钮已不存在" in responses(requests) and env.menu.buttons == before


async def test_limit_response_reports_wait_and_keeps_saved_setting(env, monkeypatch):
    calls = []

    async def synchronize(admin_ids):
        calls.append(admin_ids)
        return {"retry_after": 450, "failed": 0, "available": True}

    monkeypatch.setattr(env.menu, "synchronize", synchronize)
    requests = await click(env, "toggle", "reply:login")
    assert not env.menu.buttons["reply:login"]["enabled"]
    assert "450 秒后自动重试" in responses(requests)
    assert "配置已保存并同步" not in responses(requests)
    assert calls == [frozenset({7})]


@pytest.mark.parametrize("command", ["/start", "/cancel", "📩 接收频道"])
async def test_navigation_exits_editor_and_continues_original_action(env, command):
    await click(env, "rename", "home:add")
    requests = await send(env, command)
    assert "原功能继续处理" in responses(requests)
    state = env.dispatcher.fsm.get_context(bot=env.bot, user_id=7, chat_id=7)
    assert await state.get_state() is None


def test_sync_notes_do_not_claim_success_during_wait_or_failure():
    assert "自动重试" in sync_note({"retry_after": 60})
    assert "暂未同步" in sync_note({"failed": 2})
    assert "保存并同步" in sync_note({"failed": 0, "available": True})
