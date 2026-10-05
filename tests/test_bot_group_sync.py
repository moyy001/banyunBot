from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import EditMessageReplyMarkup, SendMessage
from aiogram.types import Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message

import relay.bot_menu as bot_menu
from relay.bot_menu import BotMenuService, reference_keyboard


def group_markup(service, *, admin=True):
    from relay.bot_group_menu import group_keyboard

    return group_keyboard(admin=admin, bot_menu=service)


def buttons(markup):
    return [(button.text, button.callback_data) for row in markup.inline_keyboard for button in row]


class RecordingBot:
    def __init__(self, service):
        self.service = service
        self.requests = []
        self.chat_types = {}
        self.next_message = 100
        self.retry_once = False

    async def transport(self, bot, method):
        self.requests.append(method)
        if self.retry_once and isinstance(method, EditMessageReplyMarkup):
            self.retry_once = False
            raise TelegramRetryAfter(method=method, message="rate limited", retry_after=5)
        if isinstance(method, SendMessage):
            self.next_message += 1
            message_id = self.next_message
        else:
            message_id = method.message_id
        return Message(
            message_id=message_id,
            date=datetime.now(UTC),
            chat=Chat(
                id=method.chat_id,
                type=self.chat_types.get(
                    method.chat_id, "private" if method.chat_id > 0 else "supergroup"
                ),
            ),
            text=getattr(method, "text", "group menu"),
            reply_markup=method.reply_markup
            if isinstance(method.reply_markup, InlineKeyboardMarkup)
            else None,
        )

    async def send_message(self, chat_id, text, *, reply_markup):
        return await self.service.middleware(
            self.transport, self, SendMessage(chat_id=chat_id, text=text, reply_markup=reply_markup)
        )

    async def edit_message_reply_markup(self, **values):
        return await self.service.middleware(self.transport, self, EditMessageReplyMarkup(**values))


def setup(tmp_path):
    service = BotMenuService(tmp_path / "group_menu.json", sync_interval=0)
    bot = RecordingBot(service)
    service.bot = bot
    return service, bot


@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
async def test_group_menu_tracks_without_registering_duplicate_inline_keys_or_private_data(
    tmp_path, chat_type
):
    service, bot = setup(tmp_path)
    bot.chat_types[-500] = chat_type
    before = deepcopy(service.buttons)
    markup = group_markup(service)
    body_marker = "body_with_sensitive_local_input_should_not_be_stored"
    result = await bot.send_message(-500, body_marker, reply_markup=markup)
    assert bot.requests[0].reply_markup == markup
    assert service.buttons == before
    tracked = service.messages[f"-500:{result.message_id}"]
    assert tracked["section"] == "reply_group" and tracked["group_admin"] is True
    assert tracked["task_id"] is None
    assert "actor_id" not in tracked and "text" not in tracked
    assert service.reply_chats == {}
    saved = service.path.read_text(encoding="utf-8")
    assert body_marker not in saved
    assert not any(key.startswith("ref:nav:") for key in service.buttons)


async def test_group_labels_visibility_and_order_follow_shared_reply_configuration(tmp_path):
    service, bot = setup(tmp_path)
    await bot.send_message(-500, "群菜单", reply_markup=group_markup(service))
    service.update(
        [
            {**service.buttons["reply:receivers"], "label": "我的接收频道"},
            {**service.buttons["reply:suffix"], "enabled": False},
            {**service.buttons["reply:guide"], "row": 0, "order": 0},
            {**service.buttons["reply:login"], "row": 8},
        ]
    )
    bot.requests.clear()
    result = await service.synchronize()
    assert result["updated"] == 1 and result["failed"] == 0
    edited = bot.requests[0].reply_markup
    pairs = buttons(edited)
    assert ("我的接收频道", "ref:nav:receivers") in pairs
    assert not any(callback == "ref:nav:suffix" for _, callback in pairs)
    assert edited.inline_keyboard[0][0].callback_data == "ref:nav:guide"
    assert edited == group_markup(service)
    assert not any(key.startswith("ref:nav:") for key in service.buttons)
    assert (await service.synchronize())["updated"] == 0
    assert len(bot.requests) == 1


async def test_admin_group_role_comes_from_footer_even_when_login_buttons_hidden(tmp_path):
    service, bot = setup(tmp_path)
    service.update(
        [
            {**service.buttons["reply:login"], "enabled": False},
            {**service.buttons["reply:delete_account"], "enabled": False},
        ]
    )
    result = await bot.send_message(-500, "管理员菜单", reply_markup=group_markup(service))
    assert service.messages[f"-500:{result.message_id}"]["group_admin"] is True
    service.update([{**service.buttons["reply:login"], "enabled": True}])
    bot.requests.clear()
    assert (await service.synchronize())["updated"] == 1
    assert any(
        callback == "ref:nav:login" for _, callback in buttons(bot.requests[-1].reply_markup)
    )


async def test_customer_group_menu_never_gains_account_or_admin_footer_controls(tmp_path):
    service, bot = setup(tmp_path)
    result = await bot.send_message(
        -500, "客户菜单", reply_markup=group_markup(service, admin=False)
    )
    assert service.messages[f"-500:{result.message_id}"]["group_admin"] is False
    service.update(
        [
            {**service.buttons["reply:login"], "label": "登录搬运主号", "enabled": True},
            {**service.buttons["reply:delete_account"], "enabled": True},
            {**service.buttons["reply:profile"], "label": "我的资料"},
        ]
    )
    bot.requests.clear()
    assert (await service.synchronize())["updated"] == 1
    callbacks = [callback for _, callback in buttons(bot.requests[-1].reply_markup)]
    assert "ref:nav:login" not in callbacks and "ref:nav:delete_account" not in callbacks
    assert "home:config" not in callbacks and not any(
        callback.startswith("menuset:") for callback in callbacks
    )
    assert ("我的资料", "ref:nav:profile") in buttons(bot.requests[-1].reply_markup)


@pytest.mark.parametrize("hide_accounts", [True, False])
async def test_hidden_settings_and_menu_editor_do_not_downgrade_admin_group(
    tmp_path, hide_accounts
):
    service, bot = setup(tmp_path)
    # Earlier saved overrides can include the fixed editor footer. Preserve that
    # compatible state while exercising all optional administrator controls hidden.
    service.buttons["menuset:home"] = {
        **service.buttons["home:config"],
        "key": "menuset:home",
        "required": False,
        "default_label": "菜单按钮设置",
        "enabled": False,
    }
    service.update(
        [
            {**service.buttons["home:config"], "enabled": False},
            {**service.buttons["home:operations"], "enabled": False},
            {**service.buttons["reply:login"], "enabled": not hide_accounts},
            {**service.buttons["reply:delete_account"], "enabled": not hide_accounts},
        ]
    )
    markup = group_markup(service)
    callbacks = [callback for _, callback in buttons(markup)]
    assert "home:config" not in callbacks and "menuset:home" not in callbacks
    assert "home:tasks" in callbacks  # Required administrator navigation remains visible.
    result = await bot.send_message(-500, "管理员菜单", reply_markup=markup)
    assert service.messages[f"-500:{result.message_id}"]["group_admin"] is True
    service.update([{**service.buttons["reply:profile"], "label": "账户资料"}])
    bot.requests.clear()
    assert (await service.synchronize())["updated"] == 1
    updated = bot.requests[-1].reply_markup
    assert updated == group_markup(service, admin=True)
    assert "home:tasks" in [callback for _, callback in buttons(updated)]


async def test_private_keyboard_keeps_its_own_tracking_and_updates_with_same_shared_label(tmp_path):
    service, bot = setup(tmp_path)
    await bot.send_message(7, "私聊", reply_markup=reference_keyboard())
    await bot.send_message(-500, "群菜单", reply_markup=group_markup(service))
    assert "7" in service.reply_chats
    assert len(service.messages) == 1
    service.update([{**service.buttons["reply:receivers"], "label": "接收频道列表"}])
    bot.requests.clear()
    result = await service.synchronize()
    assert result["reply_updated"] == result["updated"] == 1
    private = next(method for method in bot.requests if method.chat_id == 7)
    group = next(method for method in bot.requests if method.chat_id == -500)
    assert "接收频道列表" in {
        button.text for row in private.reply_markup.keyboard for button in row
    }
    assert ("接收频道列表", "ref:nav:receivers") in buttons(group.reply_markup)
    assert group.reply_markup == group_markup(service)


async def test_restart_preserves_group_fingerprint_and_avoids_repeated_updates(tmp_path):
    service, bot = setup(tmp_path)
    await bot.send_message(-500, "群菜单", reply_markup=group_markup(service))
    service.update([{**service.buttons["reply:profile"], "label": "个人资料与授权"}])
    assert (await service.synchronize())["updated"] == 1
    restarted = BotMenuService(service.path, sync_interval=0)
    restarted_bot = RecordingBot(restarted)
    restarted.bot = restarted_bot
    assert (await restarted.synchronize())["updated"] == 0
    assert restarted_bot.requests == []
    assert next(iter(restarted.messages.values()))["group_admin"] is True


async def test_group_sync_preserves_existing_global_cooldown_until_it_expires(
    tmp_path, monkeypatch
):
    now = [1000.0]
    monkeypatch.setattr(bot_menu.time, "time", lambda: now[0])
    service, bot = setup(tmp_path)
    service.retry_until = 1010.0
    await bot.send_message(-500, "群菜单", reply_markup=group_markup(service))
    service.update([{**service.buttons["reply:profile"], "label": "我的额度"}])
    assert service.retry_until == 1010.0
    bot.requests.clear()
    assert (await service.synchronize())["retry_after"] == 10
    assert bot.requests == []
    restarted = BotMenuService(service.path, sync_interval=0)
    restarted_bot = RecordingBot(restarted)
    restarted.bot = restarted_bot
    assert restarted.retry_until == 1010.0
    now[0] = 1011.0
    assert (await restarted.synchronize())["updated"] == 1
    assert len(restarted_bot.requests) == 1


async def test_group_rate_limit_defers_and_resumes_pending_menu_once(tmp_path, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(bot_menu.time, "time", lambda: now[0])
    service, bot = setup(tmp_path)
    await bot.send_message(-500, "群菜单", reply_markup=group_markup(service))
    service.update([{**service.buttons["reply:receivers"], "label": "已绑定频道"}])
    bot.requests.clear()
    bot.retry_once = True
    first = await service.synchronize()
    assert first["retry_after"] == 6 and first["failed"] == first["updated"] == 0
    assert len(bot.requests) == 1
    assert (await service.synchronize())["updated"] == 0
    assert len(bot.requests) == 1
    now[0] = 1006.1
    assert (await service.synchronize())["updated"] == 1
    assert len(bot.requests) == 2
    assert (await service.synchronize())["updated"] == 0
    assert len(bot.requests) == 2


async def test_content_page_with_main_menu_footer_stays_owner_tracked_content(tmp_path):
    service, bot = setup(tmp_path)
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="修改后缀", callback_data="ref:input:suffix:9")],
            [InlineKeyboardButton(text="主菜单", callback_data="ref:menu")],
        ]
    )
    result = await bot.send_message(-500, "原有内容设置", reply_markup=markup)
    tracked = service.messages[f"-500:{result.message_id}"]
    assert tracked["section"] == "content_suffix" and tracked["task_id"] == 9
    assert "group_admin" not in tracked


def test_main_menu_navigation_cannot_be_hidden_even_for_older_saved_override(tmp_path):
    service, _ = setup(tmp_path)
    markup = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="主菜单", callback_data="ref:menu")]]
    )
    service.decorate(markup)
    service.update([{**service.buttons["ref:menu"], "enabled": False}])
    assert service.buttons["ref:menu"]["required"] and service.buttons["ref:menu"]["enabled"]
    saved = json.loads(service.path.read_text(encoding="utf-8"))
    saved["buttons"]["ref:menu"].update(required=False, enabled=False)
    service.path.write_text(json.dumps(saved), encoding="utf-8")
    restarted = BotMenuService(service.path)
    assert buttons(restarted.decorate(markup)) == [("主菜单", "ref:menu")]
    assert restarted.buttons["ref:menu"]["required"]
