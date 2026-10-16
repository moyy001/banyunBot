from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, EditMessageText, GetMe, SendMessage, SendPhoto
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    PhotoSize,
    Update,
    User,
)
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from relay.admin_web import create_admin_app
from relay.bot_commands import COMMANDS, MENU_COMMAND_NAMES, command_help, command_menu
from relay.bot_ui import EditDetectorRule, EditTextRule, build_router
from relay.config import Settings
from relay.domain import TaskStatus
from relay.models import Base, DetectorRule, NotificationSetting, RelayTask, TextRule

ADMIN = User(id=7, is_bot=False, first_name="admin")
CHAT = Chat(id=7, type="private")
NOW = datetime.now(UTC)


class RecordingSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.requests = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109 - aiogram API
        self.requests.append(method)
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, GetMe):
            return User(id=1234567890, is_bot=True, first_name="test", username="test_bot")
        if isinstance(method, (SendMessage, EditMessageText, SendPhoto)):
            return Message(
                message_id=method.message_id if isinstance(method, EditMessageText) else 100,
                chat=Chat(
                    id=method.chat_id,
                    type="supergroup" if method.chat_id < 0 else "private",
                ),
                date=NOW,
                text=getattr(method, "text", None),
                reply_markup=method.reply_markup
                if isinstance(method.reply_markup, InlineKeyboardMarkup)
                else None,
            ).as_(bot)
        raise AssertionError(type(method).__name__)

    async def stream_content(self, url, **kwargs):
        raise AssertionError("commands must not download")
        yield b""


class Database:
    def __init__(self, factory):
        self.factory = factory

    @asynccontextmanager
    async def session(self):
        async with self.factory() as session:
            try:
                yield session
                await session.commit()
            except BaseException:
                await session.rollback()
                raise


@pytest.fixture
async def environment(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'commands.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    database = Database(async_sessionmaker(engine, expire_on_commit=False))
    session = RecordingSession()
    bot = Bot("1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=session)

    class Gateway:
        has_reader = False

        async def account_is_premium(self):
            return False

    class Supervisor:
        runtimes = {}
        notifier = None

        async def pause_task(self, task_id, **kwargs):
            async with database.session() as db:
                task = await db.get(RelayTask, task_id)
                task.paused, task.status = True, TaskStatus.PAUSED

        async def resume_task(self, task_id):
            async with database.session() as db:
                task = await db.get(RelayTask, task_id)
                task.paused, task.status = False, TaskStatus.BACKFILLING

    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="test-token",
        DATABASE_URL="sqlite+aiosqlite://",
        ADMIN_USER_IDS="7",
        ADMIN_WEB_ENABLED=True,
    )
    gateway, supervisor = Gateway(), Supervisor()
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(
        build_router(
            settings, database, gateway, supervisor, SimpleNamespace(bot=bot), SimpleNamespace()
        )
    )
    yield SimpleNamespace(
        database=database,
        bot=bot,
        dispatcher=dispatcher,
        session=session,
        settings=settings,
        gateway=gateway,
        supervisor=supervisor,
    )
    await dispatcher.storage.close()
    await bot.session.close()
    await engine.dispose()


async def send(env, text, user=ADMIN):
    update = Update(
        update_id=1, message=Message(message_id=1, date=NOW, chat=CHAT, from_user=user, text=text)
    )
    await env.dispatcher.feed_update(env.bot, update)
    return [method for method in env.session.requests if isinstance(method, SendMessage)][-1]


async def click(env, data, *, message_id=None):
    if message_id is None:
        state = env.dispatcher.fsm.get_context(bot=env.bot, chat_id=7, user_id=7)
        prompt = (await state.get_data()).get("_bot_workflow", {})
        message_id = prompt.get("message_id") or 100
    before = len(env.session.requests)
    update = Update(
        update_id=2,
        callback_query=CallbackQuery(
            id="query",
            from_user=ADMIN,
            chat_instance="chat",
            data=data,
            message=Message(message_id=message_id, date=NOW, chat=CHAT, text="menu"),
        ),
    )
    await env.dispatcher.feed_update(env.bot, update)
    return env.session.requests[before:]


async def create_task(env):
    async with env.database.session() as session:
        task = RelayTask(
            source_chat_id=-101,
            source_title="source",
            target_chat_id=-202,
            target_title="target",
            start_message_id=1,
            normalized_start_message_id=1,
            status=TaskStatus.RUNNING,
        )
        session.add(task)
        await session.flush()
        session.add(NotificationSetting(task_id=task.id, private_user_id=7))
        return task.id


@pytest.mark.parametrize("kind", ["text", "image"])
async def test_advanced_rule_deletion_refreshes_real_list_and_keeps_add_entry(environment, kind):
    task_id = await create_task(environment)
    async with environment.database.session() as db:
        task = await db.get(RelayTask, task_id)
        task.paused, task.status = True, TaskStatus.PAUSED
        rule = (
            TextRule(task_id=task_id, kind="plain", pattern="old", replacement="new", priority=10)
            if kind == "text"
            else DetectorRule(task_id=task_id, detector="qr", pattern="*")
        )
        db.add(rule)
        await db.flush()
        rule_id = rule.id
    requests = await click(environment, f"{kind}:delete:{task_id}:{rule_id}")
    output = next(item for item in requests if isinstance(item, EditMessageText))
    assert "已删除" in output.text and "暂无规则" in output.text
    actions = {
        button.callback_data for row in output.reply_markup.inline_keyboard for button in row
    }
    assert f"{kind}:delete:{task_id}:{rule_id}" not in actions
    next_action = f"text:add:{task_id}:plain" if kind == "text" else f"image:add:{task_id}:qr"
    assert {next_action, f"task:view:{task_id}"} <= actions
    async with environment.database.session() as db:
        assert await db.get(TextRule if kind == "text" else DetectorRule, rule_id) is None
    await click(environment, next_action)
    state = environment.dispatcher.fsm.get_context(bot=environment.bot, chat_id=7, user_id=7)
    assert (await state.get_data())["task_id"] == task_id
    assert await state.get_state() is not None


async def test_deleted_notification_config_cannot_report_saved_and_has_navigation(environment):
    task_id = await create_task(environment)
    await click(environment, f"notify:channel:{task_id}")
    async with environment.database.session() as db:
        await db.delete(await db.get(NotificationSetting, task_id))
    output = await send(environment, "-500")
    assert "本次没有保存" in output.text and "已保存" not in output.text
    actions = {
        button.callback_data for row in output.reply_markup.inline_keyboard for button in row
    }
    assert {"home:tasks", "ref:menu"} <= actions
    state = environment.dispatcher.fsm.get_context(bot=environment.bot, chat_id=7, user_id=7)
    assert await state.get_state() is None


@pytest.mark.parametrize("operation", ["retry_confirm", "skip_confirm"])
async def test_recovery_completion_replaces_confirmation_with_record_and_task_buttons(
    environment, operation
):
    task_id = await create_task(environment)
    environment.gateway.has_reader = True
    suffix = ":999" if operation == "skip_confirm" else ""
    requests = await click(environment, f"task:{operation}:{task_id}{suffix}")
    output = next(item for item in requests if isinstance(item, EditMessageText))
    actions = {
        button.callback_data for row in output.reply_markup.inline_keyboard for button in row
    }
    assert {f"task:logs:{task_id}", f"task:retry:{task_id}", f"task:view:{task_id}"} <= actions
    assert not any(":retry_confirm:" in value or ":skip_confirm:" in value for value in actions)
    requests = await click(environment, f"task:logs:{task_id}")
    assert any(isinstance(item, EditMessageText) and item.reply_markup for item in requests)


async def test_image_edit_buttons_save_disabled_rule_and_preserve_input(environment):
    task_id = await create_task(environment)
    async with environment.database.session() as session:
        task = await session.get(RelayTask, task_id)
        task.paused = True
        task.status = TaskStatus.PAUSED
    await click(environment, f"image:add:{task_id}:ocr_replace")
    await send(environment, "原文字水印")
    state = environment.dispatcher.fsm.get_context(bot=environment.bot, chat_id=7, user_id=7)
    assert await state.get_state() == EditDetectorRule.waiting_replacement.state
    await click(environment, "home:dashboard")
    assert await state.get_state() == EditDetectorRule.waiting_replacement.state
    output = await send(environment, "我的文字水印")
    assert "默认停用" in output.text
    async with environment.database.session() as session:
        rule = await session.scalar(select(DetectorRule).where(DetectorRule.task_id == task_id))
        assert rule.pattern == "原文字水印"
        assert rule.options == {"action": "replace_text", "replacement": "我的文字水印"}
        assert not rule.enabled
        rule_id = rule.id
    requests = await click(environment, f"image:toggle:{task_id}:{rule_id}")
    assert any(
        isinstance(item, AnswerCallbackQuery) and "API" in (item.text or "") for item in requests
    )
    await click(environment, f"image:preview:{task_id}:{rule_id}")
    assert await state.get_state() == EditDetectorRule.waiting_preview.state
    assert "百炼" in environment.session.requests[-2].text


async def test_erase_image_rule_saves_without_replacement(environment):
    task_id = await create_task(environment)
    async with environment.database.session() as session:
        task = await session.get(RelayTask, task_id)
        task.paused = True
    await click(environment, f"image:add:{task_id}:ocr_erase")
    await send(environment, "原文字水印")
    async with environment.database.session() as session:
        rule = await session.scalar(select(DetectorRule).where(DetectorRule.task_id == task_id))
        assert not rule.enabled and rule.options["action"] == "erase_text"


@pytest.mark.parametrize("download_failed", [False, True])
async def test_bot_photo_preview_returns_result_or_preserves_retry_without_enabling_rule(
    environment, monkeypatch, download_failed
):
    task_id = await create_task(environment)
    async with environment.database.session() as session:
        rule = DetectorRule(
            task_id=task_id,
            detector="ocr",
            pattern="旧字",
            enabled=False,
            options={"action": "replace_text", "replacement": "新字"},
        )
        session.add(rule)
        await session.flush()
        rule_id = rule.id
    process = AsyncMock(return_value={"image": b"edited-preview", "edited": True})
    environment.supervisor.processor = SimpleNamespace(image_api=SimpleNamespace(process=process))

    async def download(bot, source, *, destination):
        if download_failed:
            raise TimeoutError("private-download-detail")
        destination.write(b"original-preview")

    monkeypatch.setattr(Bot, "download", download)
    await click(environment, f"image:preview:{task_id}:{rule_id}")
    await environment.dispatcher.feed_update(
        environment.bot,
        Update(
            update_id=3,
            message=Message(
                message_id=4,
                date=NOW,
                chat=CHAT,
                from_user=ADMIN,
                photo=[
                    PhotoSize(
                        file_id="test-photo",
                        file_unique_id="test-unique",
                        width=640,
                        height=480,
                        file_size=1024,
                    )
                ],
            ),
        ),
    )
    state = environment.dispatcher.fsm.get_context(bot=environment.bot, chat_id=7, user_id=7)
    if download_failed:
        assert await state.get_state() == EditDetectorRule.waiting_preview.state
        assert process.await_count == 0
        output = [m for m in environment.session.requests if isinstance(m, EditMessageText)][-1]
        assert "暂时失败" in output.text and "private-download-detail" not in output.text
        assert output.reply_markup
    else:
        assert await state.get_state() is None
        assert process.call_args.args[0] == b"original-preview"
        assert process.call_args.kwargs == {"preview": True}
        output = [m for m in environment.session.requests if isinstance(m, SendPhoto)][-1]
        assert output.photo.data == b"edited-preview" and output.reply_markup
    async with environment.database.session() as session:
        assert not (await session.get(DetectorRule, rule_id)).enabled


async def test_bot_edit_reuses_rule_id_and_disables_it_until_reviewed(environment):
    task_id = await create_task(environment)
    async with environment.database.session() as session:
        (await session.get(RelayTask, task_id)).paused = True
        rule = DetectorRule(
            task_id=task_id,
            detector="ocr",
            pattern="旧字",
            enabled=True,
            options={"action": "replace_text", "replacement": "原替换"},
        )
        session.add(rule)
        await session.flush()
        rule_id = rule.id
    await click(environment, f"image:change:{task_id}:{rule_id}")
    await send(environment, "新的匹配")
    await send(environment, "新的替换")
    async with environment.database.session() as session:
        rows = (
            await session.scalars(select(DetectorRule).where(DetectorRule.task_id == task_id))
        ).all()
        assert len(rows) == 1 and rows[0].id == rule_id
        assert rows[0].pattern == "新的匹配" and rows[0].options["replacement"] == "新的替换"
        assert not rows[0].enabled


def test_all_registered_commands_have_help_and_valid_telegram_descriptions():
    menu = command_menu()
    assert len(menu) == 1
    assert [item.command for item in menu] == list(MENU_COMMAND_NAMES)
    assert [item.command for item in menu] == ["start"]
    assert all(1 <= len(item.description) <= 256 for item in menu)
    assert all(spec.usage in command_help(include_shortcuts=True) for spec in COMMANDS)
    assert "/mode [任务ID]" not in command_help()
    assert "设置中心 → 模式" in command_help()
    assert len(command_help(include_shortcuts=True).encode("utf-16-le")) < 7800


@pytest.mark.parametrize(
    "command", [spec.command for spec in COMMANDS if spec.command != "notify_here"]
)
async def test_each_command_routes_to_a_real_page_without_task_id(environment, command):
    output = await send(environment, "/" + command)
    assert output.text and output.reply_markup
    assert "没有这个命令" not in output.text


async def test_settings_command_opens_categories_not_home_and_task_arguments_work(environment):
    output = await send(environment, "/settings")
    callbacks = [b.callback_data for row in output.reply_markup.inline_keyboard for b in row]
    assert "pick:pacing:0" in callbacks and "pick:notify:0" in callbacks
    assert "home:overview" not in callbacks
    task_id = await create_task(environment)
    output = await send(environment, f"/settings {task_id}")
    assert f"任务 #{task_id} 设置中心" in output.text
    output = await send(environment, f"/notify {task_id}")
    assert "进度摘要" in output.text and "投递模式" in output.text
    output = await send(environment, "/history wrong")
    assert "/history 12" in output.text


async def test_commands_preserve_rule_input_and_explicit_cancel_discards_it(environment):
    task_id = await create_task(environment)
    refreshed = []

    async def activate_task(task_id):
        refreshed.append(task_id)

    environment.supervisor.activate_task = activate_task
    state = environment.dispatcher.fsm.get_context(bot=environment.bot, chat_id=7, user_id=7)
    await state.set_state(EditTextRule.waiting_replacement)
    await state.set_data({"task_id": task_id, "kind": "plain", "pattern": "old"})
    original = {"task_id": task_id, "kind": "plain", "pattern": "old"}
    output = await send(environment, "/help")
    assert "保持不变" in output.text
    assert await state.get_state() == EditTextRule.waiting_replacement.state
    assert {key: (await state.get_data())[key] for key in original} == original
    async with environment.database.session() as session:
        assert list(await session.scalars(select(TextRule))) == []
    output = await send(environment, "/unknown")
    assert "保持不变" in output.text
    assert await state.get_state() == EditTextRule.waiting_replacement.state
    assert {key: (await state.get_data())[key] for key in original} == original
    resume = next(
        item.callback_data
        for row in output.reply_markup.inline_keyboard
        for item in row
        if item.callback_data.startswith("workflow:resume:")
    )
    await click(environment, resume)
    assert await state.get_state() == EditTextRule.waiting_replacement.state
    await send(environment, "new")
    assert await state.get_state() is None
    async with environment.database.session() as session:
        rules = list(await session.scalars(select(TextRule)))
        assert [(rule.pattern, rule.replacement) for rule in rules] == [("old", "new")]
    assert refreshed == [task_id]
    await click(environment, f"text:add:{task_id}:plain")
    await send(environment, "second")
    assert await state.get_state() == EditTextRule.waiting_replacement.state
    await send(environment, "/cancel")
    assert await state.get_state() is None
    assert await state.get_data() == {}
    async with environment.database.session() as session:
        assert len(list(await session.scalars(select(TextRule)))) == 1
    output = await send(environment, "/help")
    assert "保持不变" not in output.text
    output = await send(environment, "/unknown")
    assert "没有这个命令" in output.text


async def test_check_health_and_protection_commands_use_project_state(environment):
    task_id = await create_task(environment)
    output = await send(environment, "/check")
    assert "数据库与任务表：连接和查询正常" in output.text
    assert "管理 Bot 身份验证：Bot API 验证成功" in output.text
    assert f"任务 #{task_id}：请先登录搬运账号" in output.text
    output = await send(environment, "/health")
    assert "等待登录搬运账号" in output.text
    assert "数据库：查询正常 · 任务 1 个" in output.text
    assert f"任务 #{task_id}：调度器未加载" in output.text
    output = await send(environment, f"/emoji {task_id}")
    assert "状态：已开启" in output.text and "尚未登录搬运账号" in output.text
    output = await send(environment, f"/rules {task_id}")
    assert "编辑和删除不同步" in output.text and "去重固定开启" in output.text
    output = await send(environment, "/commands")
    assert all(f"/{name}" in output.text for name in MENU_COMMAND_NAMES)


async def test_operations_functions_are_available_through_buttons(environment):
    await click(environment, "home:operations")
    edits = [m for m in environment.session.requests if isinstance(m, EditMessageText)]
    callbacks = {b.callback_data for row in edits[-1].reply_markup.inline_keyboard for b in row}
    assert {"ops:check", "ops:health", "ops:sync", "home:status", "home:settings"} <= callbacks
    await click(environment, "ops:check")
    edits = [m for m in environment.session.requests if isinstance(m, EditMessageText)]
    assert "数据库与任务表：连接和查询正常" in edits[-1].text
    await click(environment, "ops:health")
    edits = [m for m in environment.session.requests if isinstance(m, EditMessageText)]
    assert "等待登录搬运账号" in edits[-1].text
    await click(environment, "ops:sync")
    edits = [m for m in environment.session.requests if isinstance(m, EditMessageText)]
    assert "按钮与命令同步" in edits[-1].text


async def test_buttons_command_requests_real_synchronization_and_reports_result(environment):
    class Menu:
        page_renderer = None

        def __init__(self):
            self.calls = []

        async def synchronize(self, admin_ids=frozenset()):
            self.calls.append(admin_ids)
            return {"commands": True, "updated": 3, "failed": 1}

    menu = Menu()
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(
        build_router(
            environment.settings,
            environment.database,
            environment.gateway,
            environment.supervisor,
            SimpleNamespace(),
            SimpleNamespace(),
            menu,
        )
    )
    original = environment.dispatcher
    environment.dispatcher = dispatcher
    try:
        output = await send(environment, "/buttons")
        assert menu.calls[0] == frozenset({7})
        assert "命令菜单：已同步" in output.text
        assert "管理消息更新：3 条 · 失败 1 条" in output.text
    finally:
        environment.dispatcher = original
        await dispatcher.storage.close()


async def test_pause_resume_commands_require_confirmation_and_are_idempotent(environment):
    environment.gateway.has_reader = True
    task_id = await create_task(environment)
    await send(environment, f"/pause {task_id}")
    async with environment.database.session() as session:
        assert (await session.get(RelayTask, task_id)).paused is False
    await click(environment, f"task:pause_set:{task_id}")
    await click(environment, f"task:pause_set:{task_id}")
    async with environment.database.session() as session:
        assert (await session.get(RelayTask, task_id)).paused is True
    await send(environment, f"/resume {task_id}")
    await click(environment, f"task:resume_set:{task_id}")
    async with environment.database.session() as session:
        assert (await session.get(RelayTask, task_id)).paused is False


async def test_non_admin_cannot_use_new_commands(environment):
    outsider = User(id=99, is_bot=False, first_name="outsider")
    update = Update(
        update_id=3,
        message=Message(message_id=3, date=NOW, chat=CHAT, from_user=outsider, text="/settings"),
    )
    await environment.dispatcher.feed_update(environment.bot, update)
    outputs = [item for item in environment.session.requests if isinstance(item, SendMessage)]
    assert len(outputs) == 1
    assert "授权" in outputs[0].text
    actions = {
        button.callback_data for row in outputs[0].reply_markup.inline_keyboard for button in row
    }
    assert actions == {"ref:authorization", "ref:menu"}


async def test_bot_account_query_reads_status_and_omits_credentials(environment):
    class Pool:
        rotation_enabled = True

        async def public_accounts(self):
            return [
                {
                    "id": "environment-primary",
                    "label": "测试主账号",
                    "reader": True,
                    "status": "online",
                    "premium": True,
                    "api_hash": "must-not-appear",
                    "session": "must-not-appear",
                }
            ]

    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(
        build_router(
            environment.settings,
            environment.database,
            environment.gateway,
            environment.supervisor,
            SimpleNamespace(),
            SimpleNamespace(),
            account_login=SimpleNamespace(pool=Pool()),
        )
    )
    original = environment.dispatcher
    environment.dispatcher = dispatcher
    try:
        output = await send(environment, "/accounts")
        assert "测试主账号：在线 · 监听主号 · 会员" in output.text
        assert "must-not-appear" not in output.text
        await click(environment, "home:accounts")
        edits = [m for m in environment.session.requests if isinstance(m, EditMessageText)]
        assert "测试主账号：在线" in edits[-1].text
    finally:
        environment.dispatcher = original
        await dispatcher.storage.close()


async def test_web_and_bot_query_and_change_the_same_task(environment):
    environment.gateway.has_reader = True
    task_id = await create_task(environment)
    token = "integration-test-admin-token"
    client = TestClient(
        TestServer(
            create_admin_app(
                environment.database,
                environment.supervisor,
                SimpleNamespace(),
                environment.gateway,
                token=token,
                settings=environment.settings,
            )
        ),
        cookie_jar=CookieJar(unsafe=True),
    )
    await client.start_server()
    try:
        response = await client.post(
            "/admin/login", data={"token": token}, headers={"Accept": "application/json"}
        )
        assert response.status == 200
        headers = {"X-Relay-CSRF": (await response.json())["csrf"]}
        path = f"/admin/api/management/tasks/{task_id}"
        detail = await (await client.get(path)).json()
        notification = {**detail["notifications"], "history_digest_every": 20}
        assert (
            await client.post(path + "/notifications", json=notification, headers=headers)
        ).status == 200
        output = await send(environment, f"/notify {task_id}")
        assert "20" in output.text and "摘要" in output.text
        previous = notification["notify_live_delivered"]
        await click(environment, f"notify:toggle:{task_id}:notify_live_delivered")
        detail = await (await client.get(path)).json()
        assert detail["notifications"]["notify_live_delivered"] is (not previous)
        await click(environment, f"task:pause_set:{task_id}")
        detail = await (await client.get(path)).json()
        assert detail["task"]["paused"] is True
        assert (
            await client.post(f"/admin/api/tasks/{task_id}/resume", json={}, headers=headers)
        ).status == 200
        output = await send(environment, f"/task {task_id}")
        callbacks = {b.callback_data for row in output.reply_markup.inline_keyboard for b in row}
        assert f"task:pause_confirm:{task_id}" in callbacks
    finally:
        await client.close()
