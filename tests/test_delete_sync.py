import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from telethon import events, utils
from telethon.tl import types
from telethon.tl.functions.channels import DeleteMessagesRequest
from test_admin_web import client_for, create_task, csrf_token, login
from test_admin_web import database as database
from test_reconciliation import AuditGateway

from relay.delete_sync import mirror_channel_delete
from relay.domain import (
    AuditStatus,
    BatchPhase,
    BatchStatus,
    MessageBatch,
    SourceMessage,
    TaskStatus,
)
from relay.models import RelayBatch, RelayDeleteMapping, RelayTask
from relay.queueing import BatchQueueRepository
from relay.reconciliation import RelayReconciler
from relay.scheduler import PersistentTaskScheduler, SchedulerResult
from relay.supervisor import RelaySupervisor, TaskRuntime
from relay.telegram_gateway import TelethonGateway

NOW = datetime.now(UTC)
SOURCE, TARGET = (utils.get_peer_id(types.PeerChannel(i)) for i in [123, 456])


async def make_route(db, epoch):
    async with db.session() as session:
        task = RelayTask(
            source_chat_id=SOURCE,
            target_chat_id=TARGET,
            source_title="source",
            target_title="target",
            start_message_id=3,
            normalized_start_message_id=3,
            delete_sync_enabled_at=epoch,
            status=TaskStatus.RUNNING,
        )
        session.add(task)
        await session.flush()
    return task


async def deliver(db, task, targets=(31, 32), when=NOW, phase=BatchPhase.LIVE):
    sources = [SourceMessage(SOURCE, i, when, text=str(i), grouped_id=4567) for i in [3, 4]]
    batch = MessageBatch(task.id, SOURCE, sources)
    async with db.session() as session:
        repo = BatchQueueRepository(session)
        row = await repo.enqueue(batch, phase)
        await repo.mark_sending(row)
        await repo.mark_success(
            row,
            list(targets),
            delivered_batch=batch,
            sent_to=task.target_chat_id,
            delete_epoch=task.delete_sync_enabled_at,
        )
    return row, sources


def make_supervisor(db, task, remove):
    svc = RelaySupervisor.__new__(RelaySupervisor)
    svc.database = db
    svc.processor = SimpleNamespace()
    svc.gateway = SimpleNamespace(delete_channel_messages=remove)
    svc._closing = False
    rt = TaskRuntime(task, [], {})
    svc.runtimes = {task.id: rt}
    svc.by_source = {SOURCE: [rt]}
    return svc


@pytest.mark.asyncio
async def test_scoped_album_delete_maps_only_one_and_tombstones_audits(database):
    task = await make_route(database, NOW - timedelta(days=1))
    row, sources = await deliver(database, task)
    remove = AsyncMock()
    svc = make_supervisor(database, task, remove)
    await svc.on_channel_delete(TARGET, [3])
    await svc.on_channel_delete(SOURCE, [True])
    await svc.on_channel_delete(SOURCE, [9999])
    await asyncio.gather(*(svc.on_channel_delete(SOURCE, [4, 4]) for _ in range(2)))
    remove.assert_awaited_once_with(TARGET, [32])
    survivor = SourceMessage(TARGET, 31, NOW, text="3", grouped_id=111)
    reconciler = RelayReconciler(database, AuditGateway(sources[:1], [survivor]))
    inline = await reconciler.audit_batch(row.id)
    manual = await reconciler.audit_task(task.id)
    assert inline.status is manual.status is AuditStatus.PASSED
    assert inline.metrics["intentionally_deleted_targets"] == 1
    assert manual.metrics["intentionally_deleted_targets"] == 1
    # Suppression applies only to the confirmed target, not its album sibling.
    missing = await RelayReconciler(database, AuditGateway(sources[:1], [])).audit_batch(row.id)
    assert any(
        issue.code == "TARGET_MESSAGES_MISSING"
        and "31" in issue.detail
        and "32" not in issue.detail
        for issue in missing.issues
    )
    async with database.session() as session:
        assert (
            await BatchQueueRepository(session).retry(task.id, row.id, confirmed_not_delivered=True)
            == 0
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["off", "past", "history", "duplicate", "unordered", "partial"])
async def test_no_mappings_for_ambiguous_or_historical_receipts(database, state):
    task = await make_route(database, None if state == "off" else NOW - timedelta(hours=1))
    await deliver(
        database,
        task,
        {"duplicate": (5, 5), "unordered": (32, 31), "partial": (32,)}.get(state, (31, 32)),
        NOW - timedelta(days=1) if state == "past" else NOW,
        BatchPhase.BACKFILL if state == "history" else BatchPhase.LIVE,
    )
    async with database.session() as session:
        assert not list(await session.scalars(select(RelayDeleteMapping)))


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["paused", "disabled", "new_epoch", "rebound", "inactive"])
async def test_existing_mapping_does_not_cross_authority_boundaries(database, state):
    task = await make_route(database, NOW - timedelta(days=1))
    await deliver(database, task)
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        if state == "paused":
            stored.paused = True
        if state == "disabled":
            stored.delete_sync_enabled_at = None
        if state == "new_epoch":
            stored.delete_sync_enabled_at = NOW
        if state == "rebound":
            stored.target_chat_id -= 1
    fn = AsyncMock()
    await mirror_channel_delete(database, task.id, SOURCE, [3, 4], fn, lambda: state != "inactive")
    fn.assert_not_awaited()


@pytest.mark.asyncio
async def test_uncertain_delete_does_not_retry_or_hide_failure(database):
    task = await make_route(database, NOW - timedelta(days=1))
    row, sources = await deliver(database, task)
    fn = AsyncMock(side_effect=TimeoutError)
    svc = make_supervisor(database, task, fn)
    await svc.on_channel_delete(SOURCE, [3])
    await svc.on_channel_delete(SOURCE, [3])
    fn.assert_awaited_once_with(TARGET, [31])
    report = await RelayReconciler(database, AuditGateway(sources, [])).audit_batch(row.id)
    assert report.status is AuditStatus.FAILED
    assert report.metrics["intentionally_deleted_targets"] == 0
    async with database.session() as session:
        assert (await session.get(RelayBatch, row.id)).status == BatchStatus.SUCCESS
        assert (
            await BatchQueueRepository(session).retry(task.id, row.id, confirmed_not_delivered=True)
            == 0
        )


@pytest.mark.asyncio
async def test_raw_channel_only_adapter_and_scoped_rpc():
    client = AsyncMock()
    captured = []

    def listen(builder):
        return lambda callback: captured.append((builder, callback))

    client.on = listen
    gw = TelethonGateway.__new__(TelethonGateway)
    gw.client = client
    receive = AsyncMock()
    gw.install_delete_handler(receive)
    builder, handler = captured[0]
    assert isinstance(builder, events.Raw)
    await builder.resolve(client)
    assert not builder.filter(types.UpdateDeleteMessages([4], 1, 1))
    event = types.UpdateDeleteChannelMessages(123, [4], 1, 1)
    assert builder.filter(event)
    await handler(event)
    receive.assert_awaited_once_with(SOURCE, [4])
    for wrong in (types.InputPeerUser(456, 12345), types.InputPeerChannel(789, 12345)):
        client.get_input_entity.return_value = wrong
        with pytest.raises(ValueError, match="exact bound channel"):
            await gw.delete_channel_messages(TARGET, [32])
    client.assert_not_awaited()
    client.get_input_entity.return_value = types.InputPeerChannel(456, 12345)
    client.get_messages.return_value = [None]
    await gw.delete_channel_messages(TARGET, [32])
    req = client.await_args.args[0]
    assert (
        isinstance(req, DeleteMessagesRequest) and req.channel.channel_id == 456 and req.id == [32]
    )
    client.get_messages.return_value = [SimpleNamespace(id=32)]
    with pytest.raises(RuntimeError, match="not confirmed"):
        await gw.delete_channel_messages(TARGET, [32])


@pytest.mark.asyncio
async def test_admin_opt_in_persists_rejects_bad_types_and_stale_settings(database):
    task = await create_task(database)
    client = await client_for(database)
    base = f"/admin/api/management/tasks/{task.id}"
    try:
        await login(client)
        headers = {"X-Relay-CSRF": await csrf_token(client)}
        old = (await (await client.get(base)).json())["task"]
        assert old["sync_deletions"] is False
        for bad in ("false", 1, None):
            result = await client.post(
                base + "/settings", json={**old, "sync_deletions": bad}, headers=headers
            )
            assert result.status == 400
        result = await client.post(
            base + "/settings", json={**old, "sync_deletions": True}, headers=headers
        )
        assert result.status == 200
        updated = (await (await client.get(base)).json())["task"]
        assert updated["sync_deletions"] is True
        assert (await client.post(base + "/settings", json=old, headers=headers)).status == 409
        # Old clients omitting the new field do not silently revoke or renew the epoch.
        async with database.session() as session:
            epoch = (await session.get(RelayTask, task.id)).delete_sync_enabled_at
        del updated["sync_deletions"]
        assert (await client.post(base + "/settings", json=updated, headers=headers)).status == 200
        async with database.session() as session:
            assert (await session.get(RelayTask, task.id)).delete_sync_enabled_at == epoch
        updated = (await (await client.get(base)).json())["task"]
        result = await client.post(
            base + "/settings", json={**updated, "sync_deletions": False}, headers=headers
        )
        assert result.status == 200
        assert not (await (await client.get(base)).json())["task"]["sync_deletions"]
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("new_epoch", [False, True])
async def test_scheduler_uses_actual_send_epoch_and_never_historical_receipts(database, new_epoch):
    task = await make_route(database, NOW - timedelta(days=1))
    src = SourceMessage(SOURCE, 3, NOW, text="simulated")
    async with database.session() as session:
        await BatchQueueRepository(session).enqueue(
            MessageBatch(task.id, SOURCE, [src]), BatchPhase.LIVE
        )

    async def deliver_once(*_args, **_kwargs):
        if new_epoch:
            async with database.session() as session:
                stored = await session.get(RelayTask, task.id)
                stored.delete_sync_enabled_at = NOW - timedelta(hours=1)
        return [800]

    scheduler = PersistentTaskScheduler(database, SimpleNamespace(deliver=deliver_once))
    assert await scheduler.run_once(task.id, [], {}) is SchedulerResult.SENT
    fn = AsyncMock()
    svc = make_supervisor(database, task, fn)
    await svc.on_channel_delete(SOURCE, [3])
    if new_epoch:
        fn.assert_not_awaited()
    else:
        fn.assert_awaited_once_with(TARGET, [800])


@pytest.mark.asyncio
async def test_conflicting_source_across_batch_shapes_disarms_ambiguous_mapping(database):
    task = await make_route(database, NOW - timedelta(days=1))
    await deliver(database, task)
    single = MessageBatch(task.id, SOURCE, [SourceMessage(SOURCE, 3, NOW, text="single")])
    async with database.session() as session:
        repo = BatchQueueRepository(session)
        second = await repo.enqueue(single, BatchPhase.LIVE)
        await repo.mark_sending(second)
        await repo.mark_success(
            second,
            [33],
            delivered_batch=single,
            sent_to=TARGET,
            delete_epoch=task.delete_sync_enabled_at,
        )
    fn = AsyncMock()
    await make_supervisor(database, task, fn).on_channel_delete(SOURCE, [3])
    fn.assert_not_awaited()
