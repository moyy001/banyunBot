from __future__ import annotations

import pytest
from sqlalchemy import select
from test_bot_channel_bindings import page, seed_pair, stored_task
from test_bot_commands import ADMIN, NOW
from test_bot_group_flow import callbacks, task_snapshot
from test_bot_group_flow import environment as environment
from test_bot_reference import CLIENT, click, grant

from relay.authorization_models import TaskOwnership
from relay.channel_bindings import create_catalog_binding
from relay.domain import BatchPhase, BatchStatus, RelayMode, TaskStatus
from relay.models import ChannelCatalogEntry, RelayBatch, RelayTask
from relay.task_settings import change_relay_mode


async def paused_pairs(env):
    source, receiver = await seed_pair(env)
    task_id = await create_catalog_binding(
        env.database,
        env.gateway,
        env.settings,
        source.id,
        receiver.id,
        ADMIN.id,
        start_link="https://t.me/sourceA/42",
    )
    other_source, other_receiver = await seed_pair(env, "@sourceC", "@receiverD")
    other_id = await create_catalog_binding(
        env.database, env.gateway, env.settings, other_source.id, other_receiver.id, ADMIN.id
    )
    return receiver, task_id, other_id


@pytest.mark.parametrize("chat_id", [None, -500])
@pytest.mark.parametrize("mode", [RelayMode.HISTORY_AND_LIVE, RelayMode.HISTORY_ONLY])
async def test_changing_paused_binding_mode_keeps_stopped_and_other_binding_untouched(
    environment, chat_id, mode
):
    env = environment
    receiver, task_id, other_id = await paused_pairs(env)
    other_before = await task_snapshot(env, other_id)
    output = page(await click(env, f"ch:view:{receiver.id}", chat_id=chat_id))
    assert f"ref:mode:{task_id}" in callbacks(output)
    await click(env, f"ref:mode:{task_id}", chat_id=chat_id)
    output = page(await click(env, f"ref:modeset:{task_id}:{mode.value}", chat_id=chat_id))
    task = await stored_task(env, task_id)
    assert task.relay_mode is mode
    assert task.paused and task.status is TaskStatus.PAUSED
    assert not env.activations
    assert "暂停" in output.text and f"ref:confirm:resume:{task_id}" in callbacks(output)
    assert await task_snapshot(env, other_id) == other_before


@pytest.mark.parametrize("chat_id", [None, -500])
@pytest.mark.parametrize("user", [ADMIN, CLIENT])
async def test_live_only_requires_confirmation_and_cancel_does_not_move_cursor(
    environment, chat_id, user
):
    env = environment
    _, task_id, other_id = await paused_pairs(env)
    if user == CLIENT:
        await grant(env)
        async with env.database.session() as session:
            owner = await session.get(TaskOwnership, task_id)
            owner.user_id = CLIENT.id
    before = await task_snapshot(env, task_id)
    other_before = await task_snapshot(env, other_id)
    output = page(await click(env, f"ref:mode:{task_id}", chat_id=chat_id, user=user))
    assert "当前：历史 + 实时" in output.text
    output = page(await click(env, f"ref:modeset:{task_id}:live_only", chat_id=chat_id, user=user))
    assert "确认跳过" in output.text
    assert f"ref:modeconfirm:{task_id}:live_only" in callbacks(output)
    assert await task_snapshot(env, task_id) == before
    assert not env.activations
    await click(env, f"ref:mode:{task_id}", chat_id=chat_id, user=user)
    assert await task_snapshot(env, task_id) == before
    await click(env, f"ref:modeset:{task_id}:live_only", chat_id=chat_id, user=user)
    output = page(
        await click(env, f"ref:modeconfirm:{task_id}:live_only", chat_id=chat_id, user=user)
    )
    task = await stored_task(env, task_id)
    assert task.relay_mode is RelayMode.LIVE_ONLY
    assert task.delivery_cursor == 100 and task.latest_processed_message_id == 100
    assert task.paused and task.status is TaskStatus.PAUSED
    assert not env.activations
    assert "已保存搬运模式" in output.text and "暂停" in output.text
    assert await task_snapshot(env, other_id) == other_before


@pytest.mark.parametrize("chat_id", [None, -500])
async def test_live_mode_confirmation_rechecks_client_authorization(environment, chat_id):
    env = environment
    _, task_id, other_id = await paused_pairs(env)
    service = await grant(env)
    async with env.database.session() as session:
        owner = await session.get(TaskOwnership, task_id)
        owner.user_id = CLIENT.id
    await click(env, f"ref:modeset:{task_id}:live_only", chat_id=chat_id, user=CLIENT)
    await service.save_grant({"user_id": CLIENT.id, "label": "测试客户", "enabled": False})
    before, other_before = await task_snapshot(env, task_id), await task_snapshot(env, other_id)
    await click(env, f"ref:modeconfirm:{task_id}:live_only", chat_id=chat_id, user=CLIENT)
    assert await task_snapshot(env, task_id) == before
    assert await task_snapshot(env, other_id) == other_before
    assert not env.activations


@pytest.mark.parametrize("chat_id", [None, -500])
async def test_delete_binding_result_keeps_receiver_channel_next_actions(environment, chat_id):
    env = environment
    receiver, task_id, other_id = await paused_pairs(env)
    other_before = await task_snapshot(env, other_id)
    output = page(await click(env, f"ref:confirm:delete:{task_id}", chat_id=chat_id))
    assert f"ref:apply:delete:{task_id}" in callbacks(output)
    output = page(await click(env, f"ref:apply:delete:{task_id}", chat_id=chat_id))
    assert "已删除" in output.text and "频道记录保留" in output.text
    assert {f"ch:view:{receiver.id}", f"ch:pick:{receiver.id}:0", "ref:menu"} <= callbacks(output)
    assert await stored_task(env, task_id) is None
    assert await task_snapshot(env, other_id) == other_before
    async with env.database.session() as session:
        assert await session.get(ChannelCatalogEntry, receiver.id) is not None
        assert (
            await session.scalar(select(RelayTask.id).where(RelayTask.id == other_id)) == other_id
        )
    output = page(await click(env, f"ch:view:{receiver.id}", chat_id=chat_id))
    assert "独立绑定：0 条" in output.text
    assert f"ch:pick:{receiver.id}:0" in callbacks(output)


@pytest.mark.parametrize("mode", list(RelayMode))
async def test_running_binding_mode_change_continues_only_this_binding(environment, mode):
    env = environment
    _, task_id, other_id = await paused_pairs(env)
    other_before = await task_snapshot(env, other_id)
    async with env.database.session() as session:
        task = await session.get(RelayTask, task_id)
        task.paused, task.status = False, TaskStatus.RUNNING
    await change_relay_mode(env.database, env.gateway, env.supervisor, task_id, mode)
    task = await stored_task(env, task_id)
    assert task.relay_mode is mode and not task.paused
    assert env.activations == [task_id]
    assert await task_snapshot(env, other_id) == other_before


async def test_confirmed_live_switch_skips_only_old_unsent_queue_and_remains_paused(environment):
    env = environment
    _, task_id, other_id = await paused_pairs(env)
    async with env.database.session() as session:
        ids = []
        for identity, message_id, status in (
            (task_id, 42, BatchStatus.SUCCESS),
            (task_id, 43, BatchStatus.QUEUED),
            (task_id, 101, BatchStatus.QUEUED),
            (other_id, 2, BatchStatus.QUEUED),
        ):
            row = RelayBatch(
                task_id=identity,
                source_chat_id=-1001 if identity == task_id else -1002,
                batch_key=f"message:{message_id}",
                source_first_message_id=message_id,
                source_last_message_id=message_id,
                source_time=NOW,
                member_message_ids=[message_id],
                payload=[],
                phase=BatchPhase.BACKFILL,
                status=status,
                operation_key=f"task:{identity}:message:{message_id}",
            )
            session.add(row)
            await session.flush()
            ids.append(row.id)
    await click(env, f"ref:modeset:{task_id}:live_only")
    async with env.database.session() as session:
        assert (await session.get(RelayBatch, ids[1])).status is BatchStatus.QUEUED
    await click(env, f"ref:modeconfirm:{task_id}:live_only")
    async with env.database.session() as session:
        rows = [await session.get(RelayBatch, identity) for identity in ids]
        assert [row.status for row in rows] == [
            BatchStatus.SUCCESS,
            BatchStatus.SKIPPED,
            BatchStatus.QUEUED,
            BatchStatus.QUEUED,
        ]
        assert rows[1].error_code == "MODE_SWITCH_LIVE_ONLY"
        assert rows[1].completed_at is not None
    task = await stored_task(env, task_id)
    assert task.paused and not env.activations


@pytest.mark.parametrize("chat_id", [None, -500])
@pytest.mark.parametrize("user", [ADMIN, CLIENT])
async def test_binding_card_start_and_stop_return_same_current_binding(environment, chat_id, user):
    env = environment
    _, task_id, other_id = await paused_pairs(env)
    if user == CLIENT:
        await grant(env)
        async with env.database.session() as session:
            owner = await session.get(TaskOwnership, task_id)
            owner.user_id = CLIENT.id
    other_before = await task_snapshot(env, other_id)
    for operation, paused in (("resume", False), ("pause", True)):
        output = page(await click(env, f"ref:card:{task_id}", chat_id=chat_id, user=user))
        assert f"ref:confirm:{operation}:{task_id}" in callbacks(output)
        output = page(
            await click(env, f"ref:confirm:{operation}:{task_id}", chat_id=chat_id, user=user)
        )
        assert f"ref:apply:{operation}:{task_id}" in callbacks(output)
        output = page(
            await click(env, f"ref:apply:{operation}:{task_id}", chat_id=chat_id, user=user)
        )
        assert f"独立频道绑定 #{task_id}" in output.text
        assert (await stored_task(env, task_id)).paused is paused
        assert await task_snapshot(env, other_id) == other_before


@pytest.mark.parametrize("chat_id", [None, -500])
async def test_compatibility_task_mode_page_refreshes_saved_current_mode(environment, chat_id):
    env = environment
    _, task_id, other_id = await paused_pairs(env)
    other_before = await task_snapshot(env, other_id)
    output = page(await click(env, f"task:mode_set:{task_id}:history_only", chat_id=chat_id))
    assert "已保存" in output.text and "当前：仅历史" in output.text
    assert f"task:mode_set:{task_id}:history_and_live" in callbacks(output)
    assert (await stored_task(env, task_id)).paused
    assert not env.activations
    assert await task_snapshot(env, other_id) == other_before


@pytest.mark.parametrize("chat_id", [None, -500])
@pytest.mark.parametrize(
    "action",
    [
        "ref:modeset:{id}:history_only",
        "ref:modeconfirm:{id}:live_only",
        "task:mode_set:{id}:history_only",
        "task:mode_confirm:{id}:live_only",
    ],
)
async def test_mode_connection_failure_shows_actual_state_and_keeps_navigation(
    environment, chat_id, action
):
    env = environment
    _, task_id, other_id = await paused_pairs(env)
    async with env.database.session() as session:
        task = await session.get(RelayTask, task_id)
        task.paused, task.status = False, TaskStatus.RUNNING
    before = await task_snapshot(env, task_id)
    other_before = await task_snapshot(env, other_id)

    async def disconnected(chat_id):
        raise RuntimeError("temporary account disconnection")

    env.gateway.latest_message_id = disconnected
    output = page(await click(env, action.format(id=task_id), chat_id=chat_id))
    assert "修改未完成" in output.text and "已保存" not in output.text
    assert (
        f"ref:mode:{task_id}" if action.startswith("ref:") else f"task:settings:{task_id}"
    ) in callbacks(output)
    task = await stored_task(env, task_id)
    assert task.paused and task.status is TaskStatus.PAUSED
    assert task.relay_mode == before["relay_mode"]
    assert task.delivery_cursor == before["delivery_cursor"]
    assert task.latest_processed_message_id == before["latest_processed_message_id"]
    assert not env.activations
    assert await task_snapshot(env, other_id) == other_before
    output = page(await click(env, f"ref:card:{task_id}", chat_id=chat_id))
    assert "暂停" in output.text and f"ref:mode:{task_id}" in callbacks(output)
