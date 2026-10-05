from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import EditMessageReplyMarkup, EditMessageText, SendMessage
from aiogram.types import Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message

import relay.bot_menu as bot_menu
from relay.bot_menu import BotMenuService, _key, default_markup, reference_keyboard


def callbacks(markup):
    return [(button.text, button.callback_data) for row in markup.inline_keyboard for button in row]


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["acctlogin:", "menuset:", "ch:", "acct:"])
async def test_temporary_controls_are_never_saved_or_renamed(tmp_path, prefix):
    service = BotMenuService(tmp_path / "temporary.json")
    before = deepcopy(service.buttons)
    markup = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="操作", callback_data=prefix + "nonce:action")]]
    )
    requests = []

    async def transport(bot, method):
        requests.append(method)
        return Message(
            message_id=99, date=datetime.now(UTC), chat=Chat(id=7, type="private"), text=method.text
        )

    await service.middleware(
        transport, None, SendMessage(chat_id=7, text="临时操作", reply_markup=markup)
    )
    assert requests[0].reply_markup == markup
    assert service.messages == {} and service.buttons == before


def test_button_changes_keep_action_binding_and_survive_restart(tmp_path):
    service = BotMenuService(tmp_path / "menu.json")
    values = deepcopy(service.payload()["buttons"])
    next(item for item in values if item["key"] == "home:add").update(label="新建搬运", row=8)
    next(item for item in values if item["key"] == "home:help").update(enabled=False)
    next(item for item in values if item["key"] == "home:tasks").update(enabled=False)
    service.update(values)
    restarted = BotMenuService(service.path)
    output = restarted.decorate(default_markup("home"), section="home")
    pairs = callbacks(output)
    assert ("新建搬运", "home:add") in pairs
    assert pairs[-1] == ("新建搬运", "home:add")
    assert all(callback != "home:help" for _, callback in pairs)
    assert any(callback == "home:tasks" for _, callback in pairs)
    assert callbacks(restarted.decorate(default_markup("task", 99, paused=True), section="task"))[
        5
    ] == ("▶️ 恢复", "task:resume_confirm:99")
    restarted.update(None, reset=True)
    assert callbacks(restarted.decorate(default_markup("home"), section="home")) == callbacks(
        default_markup("home")
    )
    assert restarted.buttons["home:add"]["row"] == 0


def test_unknown_button_and_invalid_partial_update_are_rejected_atomically(tmp_path):
    service = BotMenuService(tmp_path / "menu.json")
    original = deepcopy(service.buttons)
    with pytest.raises(ValueError):
        service.update(
            [{**service.buttons["home:add"], "label": "changed"}, {"key": "execute:arbitrary"}]
        )
    assert service.buttons == original
    assert _key("notify:digest:123:10") != _key("notify:digest:456:20")
    assert _key("notify:digest:123:10") == _key("notify:digest:456:10")


@pytest.mark.asyncio
async def test_old_and_new_menu_messages_get_latest_configuration(tmp_path):
    requests = []
    service = BotMenuService(tmp_path / "menu.json")

    async def transport(bot, method):
        requests.append(method)
        return Message(
            message_id=12,
            date=datetime.now(UTC),
            chat=Chat(id=123, type="private"),
            text="menu",
            reply_markup=method.reply_markup,
        )

    await service.middleware(
        transport, None, SendMessage(chat_id=123, text="menu", reply_markup=default_markup("home"))
    )
    assert service.payload()["tracked_messages"] == 1
    edited = {**service.buttons["home:add"], "label": "创建任务"}
    service.update([edited])

    class FakeBot:
        async def edit_message_reply_markup(self, **values):
            from aiogram.methods import EditMessageReplyMarkup

            return await service.middleware(transport, self, EditMessageReplyMarkup(**values))

    service.bot = FakeBot()
    result = await service.synchronize()
    assert result["updated"] == 1 and result["failed"] == 0
    assert ("创建任务", "home:add") in callbacks(requests[-1].reply_markup)
    await service.middleware(
        transport,
        service.bot,
        SendMessage(chat_id=123, text="new", reply_markup=default_markup("home")),
    )
    assert ("创建任务", "home:add") in callbacks(requests[-1].reply_markup)
    restarted = BotMenuService(service.path)
    assert restarted.payload()["tracked_messages"] == 1


class RecordingMenuBot:
    """Exercise the real tracking middleware while recording requests locally."""

    def __init__(self, service):
        self.service = service
        self.requests = []
        self.next_message_id = 100
        self.retry_once = set()

    async def transport(self, bot, method):
        self.requests.append(method)
        retry_key = (type(method).__name__, method.chat_id)
        if retry_key in self.retry_once:
            self.retry_once.remove(retry_key)
            raise TelegramRetryAfter(method=method, message="Too Many Requests", retry_after=7)
        if isinstance(method, SendMessage):
            self.next_message_id += 1
            message_id = self.next_message_id
        else:
            message_id = method.message_id
        return Message(
            message_id=message_id,
            date=datetime.now(UTC),
            chat=Chat(id=method.chat_id, type="private"),
            text=getattr(method, "text", "menu"),
            reply_markup=(
                method.reply_markup
                if isinstance(method.reply_markup, bot_menu.InlineKeyboardMarkup)
                else None
            ),
        )

    async def send_message(self, chat_id, text, *, reply_markup):
        return await self.service.middleware(
            self.transport,
            self,
            SendMessage(chat_id=chat_id, text=text, reply_markup=reply_markup),
        )

    async def edit_message_reply_markup(self, **values):
        return await self.service.middleware(self.transport, self, EditMessageReplyMarkup(**values))

    async def edit_message_text(self, text, **values):
        return await self.service.middleware(
            self.transport, self, EditMessageText(text=text, **values)
        )


@pytest.mark.asyncio
async def test_unchanged_inline_menus_are_not_edited_on_periodic_sync(tmp_path):
    service = BotMenuService(tmp_path / "menu.json", sync_interval=0)
    bot = RecordingMenuBot(service)
    service.bot = bot
    await bot.send_message(123, "首页", reply_markup=default_markup("home"))
    bot.requests.clear()

    assert (await service.synchronize())["updated"] == 0
    assert bot.requests == []

    service.update([{**service.buttons["home:add"], "label": "新建搬运任务"}])
    result = await service.synchronize()
    assert result["updated"] == 1
    assert result["failed"] == 0
    assert len(bot.requests) == 1
    assert ("新建搬运任务", "home:add") in callbacks(bot.requests[0].reply_markup)

    assert (await service.synchronize())["updated"] == 0
    assert len(bot.requests) == 1


@pytest.mark.asyncio
async def test_startup_cooldown_preserves_admin_command_scope_for_later_retry(
    tmp_path, monkeypatch
):
    now = [1000.0]
    monkeypatch.setattr(bot_menu.time, "time", lambda: now[0])
    service = BotMenuService(tmp_path / "menu.json", sync_interval=0)
    service.retry_until = 1010.0
    commands = []

    class Bot:
        async def set_my_commands(self, menu, *, scope):
            commands.append((menu, scope.chat_id))

        async def set_chat_menu_button(self, **values):
            assert values["chat_id"] == 7

    service.bot = Bot()
    assert (await service.synchronize(frozenset({7})))["retry_after"] == 10
    assert commands == []
    now[0] = 1011.0
    assert (await service.synchronize())["commands"] is True
    assert commands[0][1] == 7


@pytest.mark.asyncio
async def test_rendered_text_and_buttons_update_only_when_each_changes(tmp_path):
    service = BotMenuService(tmp_path / "menu.json", sync_interval=0)
    bot = RecordingMenuBot(service)
    service.bot = bot
    current_text = ["任务 #9：已暂停"]

    async def render(section, task_id):
        assert (section, task_id) == ("settings", 9)
        return current_text[0], default_markup("settings", task_id)

    service.page_renderer = render
    await bot.send_message(123, current_text[0], reply_markup=default_markup("settings", 9))
    bot.requests.clear()

    assert (await service.synchronize())["updated"] == 0
    current_text[0] = "任务 #9：正在运行"
    assert (await service.synchronize())["updated"] == 1
    assert bot.requests[-1].text == current_text[0]
    assert (await service.synchronize())["updated"] == 0

    service.update([{**service.buttons["task:mode:{id}"], "label": "调整搬运模式"}])
    assert (await service.synchronize())["updated"] == 1
    assert ("调整搬运模式", "task:mode:9") in callbacks(bot.requests[-1].reply_markup)
    assert (await service.synchronize())["updated"] == 0
    assert len(bot.requests) == 2


@pytest.mark.asyncio
async def test_saved_inline_fingerprints_prevent_repeated_edits_after_restart(tmp_path):
    service = BotMenuService(tmp_path / "menu.json", sync_interval=0)
    bot = RecordingMenuBot(service)
    service.bot = bot

    async def render(section, task_id):
        return "最新任务状态", default_markup("settings", task_id)

    service.page_renderer = render
    await bot.send_message(123, "旧任务状态", reply_markup=default_markup("settings", 9))
    service.update([{**service.buttons["task:mode:{id}"], "label": "调整搬运模式"}])
    assert (await service.synchronize())["updated"] == 1

    saved = json.loads(service.path.read_text(encoding="utf-8"))
    saved_message = next(iter(saved["messages"].values()))
    assert saved_message["last_text_hash"]
    assert saved_message["last_markup_hash"]

    restarted = BotMenuService(service.path, sync_interval=0)
    restarted_bot = RecordingMenuBot(restarted)
    restarted.bot = restarted_bot
    restarted.page_renderer = render
    assert (await restarted.synchronize())["updated"] == 0
    assert restarted_bot.requests == []


@pytest.mark.asyncio
async def test_retry_after_stops_batch_persists_wait_and_resumes_pending_menus(
    tmp_path, monkeypatch
):
    now = [1000.25]
    monkeypatch.setattr(bot_menu.time, "time", lambda: now[0])
    service = BotMenuService(tmp_path / "menu.json", sync_interval=0)
    bot = RecordingMenuBot(service)
    service.bot = bot
    await bot.send_message(123, "首页", reply_markup=default_markup("home"))
    await bot.send_message(456, "首页", reply_markup=default_markup("home"))
    service.update([{**service.buttons["home:add"], "label": "新建搬运任务"}])
    bot.requests.clear()
    bot.retry_once.add(("EditMessageReplyMarkup", 123))

    result = await service.synchronize()
    assert result["updated"] == 0
    assert result["failed"] == 0
    assert result["retry_after"] == 8
    assert [method.chat_id for method in bot.requests] == [123]
    saved = json.loads(service.path.read_text(encoding="utf-8"))
    assert saved["retry_until"] == pytest.approx(1008.25)

    restarted = BotMenuService(service.path, sync_interval=0)
    restarted_bot = RecordingMenuBot(restarted)
    restarted.bot = restarted_bot
    now[0] = 1004.1
    waiting = await restarted.synchronize()
    assert waiting["retry_after"] == 5
    assert waiting["updated"] == waiting["failed"] == 0
    assert restarted_bot.requests == []

    now[0] = 1008.3
    resumed = await restarted.synchronize()
    assert resumed["updated"] == 2
    assert resumed["failed"] == resumed["retry_after"] == 0
    assert [method.chat_id for method in restarted_bot.requests] == [123, 456]
    assert (await restarted.synchronize())["updated"] == 0
    assert len(restarted_bot.requests) == 2


@pytest.mark.asyncio
async def test_reply_partial_success_retries_only_unsent_chats_after_restart(tmp_path, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(bot_menu.time, "time", lambda: now[0])
    service = BotMenuService(tmp_path / "menu.json", sync_interval=0)
    bot = RecordingMenuBot(service)
    service.bot = bot
    for chat_id in (123, 456, 789):
        await bot.send_message(chat_id, "首页", reply_markup=reference_keyboard())
    service.update([{**service.buttons["reply:suffix"], "label": "频道后缀文案"}])
    bot.requests.clear()
    bot.retry_once.add(("SendMessage", 456))

    result = await service.synchronize()
    assert result["reply_updated"] == 1
    assert result["failed"] == 0
    assert result["retry_after"] == 8
    assert service.reply_dirty
    assert [method.chat_id for method in bot.requests] == [123, 456]

    restarted = BotMenuService(service.path, sync_interval=0)
    restarted_bot = RecordingMenuBot(restarted)
    restarted.bot = restarted_bot
    assert restarted.reply_dirty
    assert (await restarted.synchronize())["reply_updated"] == 0
    assert restarted.reply_dirty
    assert restarted_bot.requests == []

    now[0] = 1008.1
    resumed = await restarted.synchronize()
    assert resumed["reply_updated"] == 2
    assert resumed["failed"] == resumed["retry_after"] == 0
    assert [method.chat_id for method in restarted_bot.requests] == [456, 789]
    assert all(
        "频道后缀文案" in {button.text for row in method.reply_markup.keyboard for button in row}
        for method in restarted_bot.requests
    )
    assert not restarted.reply_dirty
    assert (await restarted.synchronize())["reply_updated"] == 0
    assert len(restarted_bot.requests) == 2


@pytest.mark.asyncio
async def test_inline_only_changes_do_not_resend_unchanged_reply_keyboards(tmp_path):
    service = BotMenuService(tmp_path / "menu.json", sync_interval=0)
    bot = RecordingMenuBot(service)
    service.bot = bot
    await bot.send_message(123, "首页", reply_markup=reference_keyboard())
    bot.requests.clear()
    service.update([{**service.buttons["home:add"], "label": "新建搬运任务"}])

    result = await service.synchronize()
    assert result["reply_updated"] == 0
    assert bot.requests == []
    assert not service.reply_dirty
