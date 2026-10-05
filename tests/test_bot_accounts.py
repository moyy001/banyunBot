from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_bot_commands import ADMIN, NOW, Database, RecordingSession

from relay.bot_accounts import BotAccountManager, build_bot_accounts_router
from relay.bot_ui import PageCapture
from relay.domain import TaskStatus
from relay.models import Base, RelayTask


def account(account_id, *, enabled=True, reader=False):
    return {
        "id": str(account_id),
        "label": f"测试账号 {account_id}",
        "enabled": enabled,
        "reader": reader,
        "phone_hint": "+8613800001234",
        "status": "online" if enabled else "disabled",
        "premium": True,
        "premium_expires_at": "2027-01-01",
        "checked_at": "2026-10-03T01:00:00+00:00",
        "api_hash": "PRIVATE-API-HASH",
        "string_session": "PRIVATE-SESSION",
    }


class AccountPool:
    def __init__(self):
        self.accounts = [account("primary", reader=True), account(10), account(20, enabled=False)]
        self.rotation_enabled = True
        self.enabled_calls = []
        self.rotation_calls = []
        self.assignment_calls = []
        self.failed_routes = set()
        self.operation_error = None

    async def public_accounts(self):
        if self.operation_error:
            raise self.operation_error
        return deepcopy(self.accounts)

    async def set_enabled(self, account_id, enabled):
        self.enabled_calls.append((account_id, enabled))
        item = next((item for item in self.accounts if item["id"] == account_id), None)
        if item is None or item["reader"]:
            return False
        item["enabled"] = enabled
        item["status"] = "online" if enabled else "disabled"
        return True

    async def set_rotation_enabled(self, enabled):
        self.rotation_calls.append(enabled)
        self.rotation_enabled = enabled

    async def route_assignment(self, source, target, *, task_id, force):
        self.assignment_calls.append((source, target, task_id, force))
        if task_id in self.failed_routes:
            raise OSError("PRIVATE-ACCOUNT-CONTEXT")
        return SimpleNamespace(
            accounts=[
                {
                    "account_id": "primary",
                    "label": "监听主号",
                    "eligible": True,
                    "reason": "",
                },
                {
                    "account_id": "10",
                    "label": "无权限账号",
                    "eligible": False,
                    "reason": "source_unreadable,target_media_forbidden",
                },
            ]
        )


@pytest.fixture
async def environment(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'bot-accounts.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    database = Database(async_sessionmaker(engine, expire_on_commit=False))
    pool = AccountPool()
    settings = SimpleNamespace(admin_user_ids={7})
    manager = BotAccountManager(settings, database, SimpleNamespace(pool=pool))
    session = RecordingSession()
    bot = Bot("1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=session)
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(build_bot_accounts_router(manager))
    yield SimpleNamespace(
        pool=pool,
        manager=manager,
        database=database,
        bot=bot,
        dispatcher=dispatcher,
        session=session,
    )
    await dispatcher.storage.close()
    await session.close()
    await engine.dispose()


async def click(env, data, *, user=ADMIN):
    before = len(env.session.requests)
    await env.dispatcher.feed_update(
        env.bot,
        Update(
            update_id=800,
            callback_query=CallbackQuery(
                id="accounts-query",
                from_user=user,
                chat_instance="accounts-chat",
                data=data,
                message=Message(
                    message_id=50, date=NOW, chat=Chat(id=7, type="private"), text="账号管理"
                ),
            ),
        ),
    )
    return env.session.requests[before:]


def page(requests):
    return next(item for item in reversed(requests) if isinstance(item, EditMessageText))


def callbacks(output):
    return [button.callback_data for row in output.reply_markup.inline_keyboard for button in row]


async def make_tasks(env, count):
    async with env.database.session() as session:
        for number in range(count):
            session.add(
                RelayTask(
                    source_chat_id=-10000 - number,
                    source_title=f"来源 {number}",
                    target_chat_id=-20000 - number,
                    target_title=f"接收 {number}",
                    start_message_id=1,
                    normalized_start_message_id=1,
                    status=TaskStatus.PAUSED,
                    paused=True,
                )
            )


async def test_account_list_is_bot_native_and_capture_rendering_is_supported(environment):
    requests = await click(environment, "acct:list:0")
    output = page(requests)
    assert "搬运账号管理" in output.text
    assert "acct:view:primary" in callbacks(output)
    assert "acct:view:10" in callbacks(output)
    assert "ref:login" in callbacks(output)
    assert "acct:rotation:0:confirm" in callbacks(output)
    assert "acct:assignments:0" in callbacks(output)
    assert "网页" not in output.text and "http://127" not in output.text
    capture = PageCapture()
    await environment.manager.show(capture)
    assert capture.text == output.text and capture.markup == output.reply_markup


async def test_account_list_paginates_eight_accounts(environment):
    environment.pool.accounts = [account(number) for number in range(1, 20)]
    first = page(await click(environment, "acct:list:0"))
    assert [data for data in callbacks(first) if data.startswith("acct:view:")] == [
        f"acct:view:{number}" for number in range(1, 9)
    ]
    assert "acct:list:8" in callbacks(first)
    second = page(await click(environment, "acct:list:8"))
    assert [data for data in callbacks(second) if data.startswith("acct:view:")] == [
        f"acct:view:{number}" for number in range(9, 17)
    ]
    assert "acct:list:0" in callbacks(second) and "acct:list:16" in callbacks(second)
    last = page(await click(environment, "acct:list:999999"))
    assert "第 3 页" in last.text
    assert [data for data in callbacks(last) if data.startswith("acct:view:")] == [
        "acct:view:17",
        "acct:view:18",
        "acct:view:19",
    ]


async def test_account_details_mask_phone_and_preserve_original_delete_flow(environment):
    output = page(await click(environment, "acct:view:10"))
    assert "***1234" in output.text and "+8613800001234" not in output.text
    assert "在线" in output.text and "会员" in output.text and "2027-01-01" in output.text
    assert "PRIVATE-API-HASH" not in output.text and "PRIVATE-SESSION" not in output.text
    assert "ref:accountpreview:10" in callbacks(output)
    assert "acct:enabled:10:1:0:ask" in callbacks(output)


async def test_environment_primary_is_visible_without_fake_mutation_buttons(environment):
    output = page(await click(environment, "acct:view:primary"))
    assert "部署配置" in output.text and "监听主号" in output.text
    assert not any(data.startswith("acct:enabled:") for data in callbacks(output))
    assert not any(data.startswith("ref:accountpreview:") for data in callbacks(output))


async def test_enable_and_disable_require_confirmation_and_call_shared_pool(environment):
    confirm = page(await click(environment, "acct:enabled:10:1:0:ask"))
    assert "确认停用" in confirm.text
    assert not environment.pool.enabled_calls
    assert "acct:enabled:10:1:0:apply" in callbacks(confirm)
    await click(environment, "acct:enabled:10:1:0:apply")
    assert environment.pool.enabled_calls == [("10", False)]
    assert (
        next(item for item in environment.pool.accounts if item["id"] == "10")["enabled"] is False
    )
    await click(environment, "acct:enabled:20:0:1:ask")
    await click(environment, "acct:enabled:20:0:1:apply")
    assert environment.pool.enabled_calls[-1] == ("20", True)


async def test_old_enable_confirmation_cannot_reverse_a_newer_state(environment):
    await click(environment, "acct:enabled:10:1:0:ask")
    environment.pool.accounts[1]["enabled"] = False
    requests = await click(environment, "acct:enabled:10:1:0:apply")
    assert not environment.pool.enabled_calls
    warning = next(item for item in requests if isinstance(item, AnswerCallbackQuery))
    assert warning.show_alert and "状态已改变" in warning.text


@pytest.mark.parametrize("account_id", ["primary", "10"])
async def test_reader_cannot_be_disabled_and_reason_is_clear(environment, account_id):
    for item in environment.pool.accounts:
        if item["id"] == account_id:
            item["reader"] = True
    requests = await click(environment, f"acct:enabled:{account_id}:1:0:apply")
    assert not environment.pool.enabled_calls
    warning = next(item for item in requests if isinstance(item, AnswerCallbackQuery))
    assert warning.show_alert and "监听主号不能直接停用" in warning.text


async def test_rotation_is_confirmed_and_persisted_by_pool(environment):
    output = page(await click(environment, "acct:rotation:0:confirm"))
    assert "确认关闭" in output.text
    assert not environment.pool.rotation_calls
    assert "acct:rotation:1:0:apply" in callbacks(output)
    await click(environment, "acct:rotation:1:0:apply")
    assert environment.pool.rotation_calls == [False]
    assert environment.pool.rotation_enabled is False
    output = page(await click(environment, "acct:rotation:1:confirm"))
    assert "acct:rotation:0:1:apply" in callbacks(output)
    await click(environment, "acct:rotation:0:1:apply")
    assert environment.pool.rotation_calls == [False, True]


async def test_old_rotation_confirmation_cannot_reverse_a_newer_state(environment):
    await click(environment, "acct:rotation:0:confirm")
    environment.pool.rotation_enabled = False
    requests = await click(environment, "acct:rotation:1:0:apply")
    assert not environment.pool.rotation_calls
    assert any(
        isinstance(item, AnswerCallbackQuery) and "轮询状态已改变" in item.text for item in requests
    )


async def test_assignment_pages_use_independent_pairs_and_force_refresh(environment):
    await make_tasks(environment, 12)
    first = page(await click(environment, "acct:assignments:0"))
    assert len(environment.pool.assignment_calls) == 10
    assert environment.pool.assignment_calls == [
        (-10000 - number, -20000 - number, number + 1, False) for number in range(10)
    ]
    assert "A → B、C → D" in first.text
    assert "可用账号：监听主号" in first.text
    assert "无法读取来源" in first.text and "不能发送媒体" in first.text
    assert "acct:assignments:10" in callbacks(first)
    assert "acct:assignrefresh:0" in callbacks(first)
    await click(environment, "acct:assignrefresh:10")
    assert environment.pool.assignment_calls[10:] == [
        (-10010, -20010, 11, True),
        (-10011, -20011, 12, True),
    ]


async def test_assignment_failure_does_not_expose_credentials_or_hide_other_results(environment):
    await make_tasks(environment, 2)
    environment.pool.failed_routes = {1}
    output = page(await click(environment, "acct:assignrefresh:0"))
    assert "检测失败或超时" in output.text and "可用账号：监听主号" in output.text
    assert "PRIVATE-ACCOUNT-CONTEXT" not in output.text


async def test_empty_account_and_task_lists_have_real_bot_actions(environment):
    environment.pool.accounts = []
    output = page(await click(environment, "acct:list:0"))
    assert "Bot 内完成" in output.text and "ref:login" in callbacks(output)
    output = page(await click(environment, "acct:assignments:0"))
    assert "没有搬运任务" in output.text and "home:add" in callbacks(output)


@pytest.mark.parametrize(
    "data",
    [
        "acct:list:0",
        "acct:view:10",
        "acct:enabled:10:1:0:ask",
        "acct:enabled:10:1:0:apply",
        "acct:rotation:0:confirm",
        "acct:rotation:1:0:apply",
        "acct:assignrefresh:0",
    ],
)
async def test_all_account_operations_are_admin_only(environment, data):
    requests = await click(environment, data, user=User(id=99, is_bot=False, first_name="customer"))
    assert len(requests) == 1
    assert isinstance(requests[0], AnswerCallbackQuery)
    assert requests[0].show_alert and "仅管理员" in requests[0].text
    assert not environment.pool.enabled_calls
    assert not environment.pool.rotation_calls
    assert not environment.pool.assignment_calls


@pytest.mark.parametrize(
    "data",
    [
        "acct:list:-1",
        "acct:view:../private",
        "acct:enabled:10:yes:0:apply",
        "acct:enabled:10:1:1:apply",
        "acct:rotation:2:confirm",
        "acct:rotation:1:2:apply",
        "acct:rotation:1:0:bad",
        "acct:unknown:0",
    ],
)
async def test_malformed_callbacks_do_not_mutate_accounts(environment, data):
    requests = await click(environment, data)
    assert any(isinstance(item, AnswerCallbackQuery) and item.show_alert for item in requests)
    assert not environment.pool.enabled_calls and not environment.pool.rotation_calls


async def test_direct_message_entry_checks_permission(environment):
    private_message = Message(
        message_id=2,
        date=NOW,
        chat=Chat(id=99, type="private"),
        from_user=User(id=99, is_bot=False, first_name="customer"),
        text="搬运账号",
    ).as_(environment.bot)
    await environment.manager.show(private_message)
    sent = next(item for item in environment.session.requests if isinstance(item, SendMessage))
    assert "仅管理员" in sent.text


async def test_unknown_account_and_service_failure_show_safe_explanations(environment):
    output = page(await click(environment, "acct:view:999"))
    assert "账号不存在" in output.text
    environment.pool.operation_error = OSError("PRIVATE-API-HASH")
    output = page(await click(environment, "acct:list:0"))
    assert "读取失败或超时" in output.text and "PRIVATE-API-HASH" not in output.text
    requests = await click(environment, "acct:view:10")
    assert any(
        isinstance(item, AnswerCallbackQuery) and "操作未完成" in item.text for item in requests
    )
