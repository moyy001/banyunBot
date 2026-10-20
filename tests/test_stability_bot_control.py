from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import test_bot_commands as command_fixture
from aiogram.methods import AnswerCallbackQuery, EditMessageText
from test_bot_commands import create_task
from test_bot_reference import CLIENT, click

from relay.domain import RelayMode, TaskStatus
from relay.locks import LockRegistry
from relay.models import RelayTask
from relay.supervisor import RelaySupervisor
from relay.task_configuration import ConfigurationConflict, apply_task_configuration


@pytest.fixture
async def environment(tmp_path):
    async for env in command_fixture.environment.__wrapped__(tmp_path):
        env.gateway.has_reader = True
        real = RelaySupervisor(
            env.database,
            env.gateway,
            processor=None,
            assembler=None,
            locks=LockRegistry(),
            max_task_concurrency=1,
            snapshot_root=tmp_path / "snapshots",
        )
        # The real dispatcher retains its existing supervisor fixture. Route its
        # public controls through the real DB/version implementation, without
        # installing a worker or making any Telegram call in these UI tests.
        env.supervisor.pause_task = AsyncMock(wraps=real.pause_task)
        env.supervisor.resume_task = AsyncMock(wraps=real.resume_task)
        real.activate_task = AsyncMock()
        env.real_supervisor = real
        yield env


async def task_state(env, task_id):
    async with env.database.session() as session:
        task = await session.get(RelayTask, task_id)
        return SimpleNamespace(
            paused=task.paused,
            status=task.status,
            version=task.version,
            relay_mode=task.relay_mode,
        )


async def independent_tasks(env):
    task_id = await create_task(env)
    async with env.database.session() as session:
        other = RelayTask(
            source_chat_id=-303,
            source_title="other source",
            target_chat_id=-404,
            target_title="other target",
            start_message_id=1,
            normalized_start_message_id=1,
            status=TaskStatus.RUNNING,
        )
        session.add(other)
        await session.flush()
        return task_id, other.id


@pytest.mark.parametrize("chat_id", [None, -500])
@pytest.mark.parametrize("desired_pause", [True, False])
async def test_explicit_same_state_button_reaches_control_fence(
    environment, chat_id, desired_pause
):
    env = environment
    task_id, other_id = await independent_tasks(env)
    async with env.database.session() as session:
        task = await session.get(RelayTask, task_id)
        task.paused = desired_pause
        task.status = TaskStatus.PAUSED if desired_pause else TaskStatus.RUNNING
    before, other_before = await task_state(env, task_id), await task_state(env, other_id)
    action = "pause" if desired_pause else "resume"

    methods = await click(env, f"task:{action}_set:{task_id}", chat_id=chat_id)

    control = env.supervisor.pause_task if desired_pause else env.supervisor.resume_task
    control.assert_awaited_once_with(task_id)
    after, other_after = await task_state(env, task_id), await task_state(env, other_id)
    assert after.paused is desired_pause
    assert after.version == before.version + 1
    assert vars(other_after) == vars(other_before)
    assert any(
        isinstance(method, AnswerCallbackQuery)
        and method.text == ("任务已暂停" if desired_pause else "任务已恢复")
        for method in methods
    )


@pytest.mark.parametrize("chat_id", [None, -500])
async def test_explicit_pause_during_mode_preparation_blocks_older_save(environment, chat_id):
    env = environment
    task_id, other_id = await independent_tasks(env)
    before, other_before = await task_state(env, task_id), await task_state(env, other_id)
    entered, release = asyncio.Event(), asyncio.Event()

    async def latest_message_id(source_id):
        assert source_id == -101
        entered.set()
        await release.wait()
        return 100

    env.gateway.latest_message_id = latest_message_id
    env.gateway.expand_album_boundary = AsyncMock(return_value=(100, 100))
    pending = asyncio.create_task(
        apply_task_configuration(
            env.database,
            env.gateway,
            env.real_supervisor,
            task_id,
            mode=RelayMode.LIVE_ONLY,
            expected_revision=before.version,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        temporary = await task_state(env, task_id)
        assert temporary.paused and temporary.version == before.version
        await click(env, f"task:pause_set:{task_id}", chat_id=chat_id)
        release.set()
        with pytest.raises(ConfigurationConflict):
            await asyncio.wait_for(pending, timeout=3)
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)

    env.supervisor.pause_task.assert_awaited_once_with(task_id)
    after, other_after = await task_state(env, task_id), await task_state(env, other_id)
    assert after.paused and after.status is TaskStatus.PAUSED
    assert after.version == before.version + 1
    assert after.relay_mode is before.relay_mode
    assert vars(other_after) == vars(other_before)
    env.real_supervisor.activate_task.assert_not_awaited()


@pytest.mark.parametrize("chat_id", [None, -500])
async def test_explicit_resume_without_reader_keeps_state_and_control_version(environment, chat_id):
    env = environment
    task_id = await create_task(env)
    env.gateway.has_reader = False
    async with env.database.session() as session:
        task = await session.get(RelayTask, task_id)
        task.paused, task.status = True, TaskStatus.PAUSED
    before = await task_state(env, task_id)

    methods = await click(env, f"task:resume_set:{task_id}", chat_id=chat_id)

    env.supervisor.pause_task.assert_not_awaited()
    env.supervisor.resume_task.assert_not_awaited()
    assert vars(await task_state(env, task_id)) == vars(before)
    assert any(
        isinstance(method, EditMessageText) and "请先登录搬运账号" in method.text
        for method in methods
    )


@pytest.mark.parametrize("action", ["pause", "resume"])
async def test_explicit_control_missing_task_does_not_reach_supervisor(environment, action):
    env = environment

    methods = await click(env, f"task:{action}_set:9999")

    env.supervisor.pause_task.assert_not_awaited()
    env.supervisor.resume_task.assert_not_awaited()
    assert any(
        isinstance(method, AnswerCallbackQuery)
        and method.text == "任务不存在"
        and method.show_alert
        for method in methods
    )


@pytest.mark.parametrize("chat_id", [None, -500])
@pytest.mark.parametrize("action", ["pause", "resume"])
async def test_non_admin_explicit_control_keeps_task_unchanged(environment, chat_id, action):
    env = environment
    task_id = await create_task(env)
    before = await task_state(env, task_id)

    await click(env, f"task:{action}_set:{task_id}", user=CLIENT, chat_id=chat_id)

    env.supervisor.pause_task.assert_not_awaited()
    env.supervisor.resume_task.assert_not_awaited()
    assert vars(await task_state(env, task_id)) == vars(before)
