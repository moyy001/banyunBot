from __future__ import annotations

from types import SimpleNamespace

import pytest
from aiogram import Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from test_bot_accounts import AccountPool, account
from test_bot_channel_bindings import (
    callbacks,
    click,
    page,
    seed_pair,
    stored_task,
)
from test_bot_channel_bindings import (
    environment as environment,
)
from test_bot_login import FakeLoginService

from relay.bot_login import BotLoginCoordinator
from relay.bot_ui import build_router
from relay.channel_bindings import create_catalog_binding
from relay.domain import HistoryPacingMode
from relay.locks import LockRegistry
from relay.pacing import pacing_from_live_task, pacing_from_task
from relay.supervisor import RelaySupervisor


@pytest.fixture
async def integrated(environment, tmp_path):
    env = environment
    supervisor = RelaySupervisor(
        env.database,
        env.gateway,
        processor=None,
        assembler=None,
        locks=LockRegistry(),
        max_task_concurrency=1,
        snapshot_root=tmp_path / "placement-snapshots",
    )
    login = FakeLoginService()
    login.pool = AccountPool()
    login.pool.accounts = []
    coordinator = BotLoginCoordinator(env.settings, login)
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(
        build_router(
            env.settings,
            env.database,
            env.gateway,
            supervisor,
            notifier=SimpleNamespace(),
            reconciler=SimpleNamespace(),
            account_login=login,
            bot_login=coordinator,
        )
    )
    original_dispatcher, env.dispatcher = env.dispatcher, dispatcher
    env.login, env.coordinator = login, coordinator
    try:
        yield env
    finally:
        env.dispatcher = original_dispatcher
        await coordinator.close()
        await dispatcher.storage.close()


async def independent_bindings(env):
    results = []
    for source_name, receiver_name in (
        ("@sourceA", "@receiverB"),
        ("@sourceC", "@receiverD"),
    ):
        source, receiver = await seed_pair(env, source_name, receiver_name)
        task_id = await create_catalog_binding(
            env.database, env.gateway, env.settings, source.id, receiver.id, 7
        )
        results.append((source, receiver, task_id))
    return results


@pytest.mark.parametrize("kind", ["source", "receiver"])
async def test_channel_binding_controls_open_real_mode_and_matching_card(integrated, kind):
    env = integrated
    bindings = await independent_bindings(env)
    for source, receiver, task_id in bindings:
        channel = source if kind == "source" else receiver
        other_id = next(other[2] for other in bindings if other[2] != task_id)
        output = page(await click(env, f"ch:view:{channel.id}"))
        actions = set(callbacks(output))
        assert {
            f"ref:mode:{task_id}",
            f"task:pacing:{task_id}",
            f"task:live_pacing:{task_id}",
        } <= actions
        assert not any(action.endswith(f":{other_id}") for action in actions if "pacing" in action)
        assert "搬运模式：" in output.text
        assert "历史频率：" in output.text and "实时频率：" in output.text

        output = page(await click(env, f"ref:mode:{task_id}"))
        assert f"任务 #{task_id} 搬运模式" in output.text
        assert {
            f"ref:modeset:{task_id}:history_and_live",
            f"ref:modeset:{task_id}:history_only",
            f"ref:modeset:{task_id}:live_only",
            f"ref:card:{task_id}",
        } <= set(callbacks(output))
        output = page(await click(env, f"ref:card:{task_id}"))
        assert f"独立频道绑定 #{task_id}" in output.text
        assert {f"task:pacing:{task_id}", f"task:live_pacing:{task_id}"} <= set(callbacks(output))
        assert source.title in output.text and receiver.title in output.text


@pytest.mark.parametrize("phase", ["history", "live"])
async def test_frequency_changed_from_channel_persists_only_that_independent_binding(
    integrated, phase
):
    env = integrated
    (_, receiver, task_id), (_, other_receiver, other_id) = await independent_bindings(env)
    before = await stored_task(env, other_id)
    untouched_history, untouched_live = pacing_from_task(before), pacing_from_live_task(before)
    prefix = "pacing" if phase == "history" else "live_pacing"
    output = page(await click(env, f"ch:view:{receiver.id}"))
    assert f"task:{prefix}:{task_id}" in callbacks(output)

    picker = page(await click(env, f"task:{prefix}:{task_id}"))
    assert f"task:{prefix}_set:{task_id}:fixed30" in callbacks(picker)
    output = page(await click(env, f"task:{prefix}_set:{task_id}:fixed30"))
    assert "频率已保存" in output.text and "当前：固定每批等待 30 秒" in output.text
    assert f"ref:card:{task_id}" in callbacks(output)
    task, other = await stored_task(env, task_id), await stored_task(env, other_id)
    changed = pacing_from_task(task) if phase == "history" else pacing_from_live_task(task)
    assert changed.mode is HistoryPacingMode.FIXED_INTERVAL and changed.fixed_delay_seconds == 30
    assert pacing_from_task(other) == untouched_history
    assert pacing_from_live_task(other) == untouched_live
    assert (task.source_chat_id, task.target_chat_id) == (-1001, -2001)
    assert (other.source_chat_id, other.target_chat_id) == (-1002, -2002)

    output = page(await click(env, f"ref:card:{task_id}"))
    label = "历史频率" if phase == "history" else "实时频率"
    assert f"{label}：固定每批等待 30 秒" in output.text
    other_page = page(await click(env, f"ch:view:{other_receiver.id}"))
    assert f"task:{prefix}:{other_id}" in callbacks(other_page)
    assert f"{label}：固定每批等待 30 秒" not in other_page.text


async def test_account_and_native_login_pages_keep_only_account_controls(integrated):
    env = integrated
    output = page(await click(env, "acct:list:0"))
    assert "尚未登录搬运账号" in output.text
    assert "ref:login" in callbacks(output)
    assert not any(
        "pacing" in action or action.startswith("ref:mode:") for action in callbacks(output)
    )

    env.login.pool.accounts = [account(10)]
    output = page(await click(env, "acct:view:10"))
    assert "测试账号 10" in output.text and "acct:list:0" in callbacks(output)
    assert not any(
        "pacing" in action or action.startswith("ref:mode:") for action in callbacks(output)
    )

    output = page(await click(env, "ref:login"))
    login_session = env.coordinator.sessions[7]
    assert login_session.phase == "phone" and "手机号" in output.text
    assert callbacks(output) == [f"acctlogin:{login_session.nonce}:cancel"]
    await click(env, callbacks(output)[0])
    assert not env.coordinator.sessions
