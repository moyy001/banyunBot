from __future__ import annotations

import asyncio
import gc
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import insert, select
from test_account_pool import FakeGateway, config
from test_stability_runtime import add_task
from test_stability_runtime import database as _database_fixture

from relay.account_pool import AccountStore, MultiAccountGateway
from relay.config import Settings
from relay.domain import (
    BatchPhase,
    BatchStatus,
    HistoryPacingMode,
    MediaRef,
    MessageBatch,
    RelayMode,
    SourceMessage,
    TaskStatus,
)
from relay.locks import LockRegistry
from relay.maintenance import MaintenanceService
from relay.models import RelayBatch, RelayTask
from relay.queueing import BatchQueueRepository
from relay.scheduler import PersistentTaskScheduler, SchedulerResult
from relay.snapshot_storage import snapshot_storage
from relay.startup import StartupChecker
from relay.supervisor import RelaySupervisor, TaskRuntime

database = _database_fixture


def settings(tmp_path):
    return Settings(
        _env_file=None,
        telegram_bot_token="123456:TEST_TOKEN",
        ADMIN_USER_IDS="1",
        database_url="sqlite+aiosqlite:///:memory:",
        temp_dir=tmp_path / "temp",
        backup_dir=tmp_path / "backup",
        logo_template_dir=tmp_path / "logos",
        media_snapshot_dir=tmp_path / "snapshots",
        health_file=tmp_path / "health",
    )


@pytest.mark.parametrize("secondary,readable", [(True, True), (False, True), (True, False)])
async def test_startup_uses_sender_routes_but_still_requires_readable_source(
    database, tmp_path, secondary, readable
):
    task = await add_task(database)
    primary = FakeGateway(
        "reader", access={-1001: (readable, False, False), -1002: (True, False, False)}
    )
    pool = MultiAccountGateway(primary, AccountStore(tmp_path / "accounts.json"))
    if secondary:
        pool.gateways.append((config("2"), FakeGateway("sender")))
    result = await StartupChecker(settings(tmp_path), database, pool).run()
    permission = next(item for item in result if item.name == "task_permissions")
    assert permission.ok is (secondary and readable)
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        assert (stored.status is TaskStatus.ERROR) is not permission.ok


async def test_unused_locks_are_collected():
    registry = LockRegistry()
    for key in range(1000):
        async with registry.album(1, key):
            pass
        async with registry.task(key):
            pass
    gc.collect()
    assert len(registry._album_locks) == len(registry._task_locks) == 0


async def test_lock_reclamation_never_bypasses_waiters_and_handles_cancellation():
    registry = LockRegistry()
    entered, release = asyncio.Event(), asyncio.Event()
    active = 0
    maximum = 0

    async def contender(first=False):
        nonlocal active, maximum
        async with registry.album(1, 99):
            active += 1
            maximum = max(maximum, active)
            if first:
                entered.set()
                await release.wait()
            else:
                await asyncio.sleep(0)
            active -= 1

    first = asyncio.create_task(contender(True))
    await entered.wait()
    waiting = [asyncio.create_task(contender()) for _ in range(10)]
    await asyncio.sleep(0)
    waiting[0].cancel()
    await asyncio.gather(waiting[0], return_exceptions=True)
    gc.collect()
    assert len(registry._album_locks) == 1
    release.set()
    later = asyncio.create_task(contender())
    await asyncio.gather(first, later, *waiting[1:])
    # A retained cancelled Task can retain its exception traceback and lock frame.
    waiting.clear()
    del first, later
    await asyncio.sleep(0)
    gc.collect()
    assert maximum == 1 and not registry._album_locks


async def test_cleanup_is_paged_and_checkpoints_even_text_only_batches(
    database, tmp_path, monkeypatch
):
    task = await add_task(database)
    old = datetime.now(UTC) - timedelta(days=8)
    async with database.session() as session:
        await session.execute(
            insert(RelayBatch),
            [
                {
                    "task_id": task.id,
                    "source_chat_id": task.source_chat_id,
                    "batch_key": f"message:{i}",
                    "source_first_message_id": i,
                    "source_last_message_id": i,
                    "source_time": old,
                    "member_message_ids": [i],
                    "payload": [],
                    "phase": BatchPhase.BACKFILL,
                    "status": BatchStatus.SUCCESS,
                    "operation_key": f"relay:1:message:{i}",
                    "completed_at": old,
                }
                for i in range(1, 231)
            ],
        )
    page_sizes = []

    def purge(rows, root):
        page_sizes.append(len(rows))
        return 0

    monkeypatch.setattr(MaintenanceService, "_purge_snapshot_files", staticmethod(purge))
    maintenance = MaintenanceService(database, settings(tmp_path))
    await maintenance._cycle()
    await maintenance._cycle()
    assert page_sizes == [200, 30]
    async with database.session() as session:
        rows = list(await session.scalars(select(RelayBatch)))
        assert all(row.snapshots_purged_at is not None for row in rows)


async def test_cleanup_failure_does_not_checkpoint(database, tmp_path, monkeypatch):
    task = await add_task(database)
    async with database.session() as session:
        row = await BatchQueueRepository(session).enqueue(
            MessageBatch(task.id, task.source_chat_id, [source(1)]), BatchPhase.BACKFILL
        )
        row.status = BatchStatus.SUCCESS
        row.completed_at = datetime.now(UTC) - timedelta(days=8)
        row_id = row.id

    def failed(*args):
        raise OSError("synthetic disk error")

    monkeypatch.setattr(MaintenanceService, "_purge_snapshot_files", staticmethod(failed))
    with pytest.raises(OSError):
        await MaintenanceService(database, settings(tmp_path))._cycle()
    async with database.session() as session:
        assert (await session.get(RelayBatch, row_id)).snapshots_purged_at is None


def source(number, media=False):
    return SourceMessage(
        -1001,
        number,
        datetime.now(UTC),
        text="fixture",
        media=MediaRef("telegram", "fixture", "application/octet-stream", 8) if media else None,
    )


async def test_scheduler_does_not_send_beyond_contiguous_prefetch_boundary(database):
    task = await add_task(database)
    async with database.session() as session:
        await BatchQueueRepository(session).enqueue(
            MessageBatch(task.id, task.source_chat_id, [source(100)]), BatchPhase.LIVE
        )
    processor = SimpleNamespace(deliver=AsyncMock(return_value=[999]), settings=None)
    scheduler = PersistentTaskScheduler(database, processor)
    assert await scheduler.run_once(task.id, [], {}, source_highwater=2) is SchedulerResult.IDLE
    processor.deliver.assert_not_awaited()


async def test_history_sends_before_full_download_and_waits_safely_for_capacity(database, tmp_path):
    task = await add_task(database)
    async with database.session() as session:
        task = await session.get(RelayTask, task.id)
        task.relay_mode = RelayMode.HISTORY_ONLY
        task.normalized_end_message_id = 2
        task.history_pacing_mode = HistoryPacingMode.IMMEDIATE

    class Gateway:
        async def latest_message_id(self, chat_id):
            return 2

        async def iter_history(self, chat_id, *, min_message_id, max_message_id):
            for i in range(min_message_id, max_message_id + 1):
                yield source(i, media=True)

        async def read_media_bytes(self, message):
            return b"12345678"

    sent = []

    async def deliver(task, batch, *args, **kwargs):
        sent.append(batch.first_message_id)
        return [100 + batch.first_message_id]

    root = tmp_path / "snapshots"
    processor = SimpleNamespace(deliver=deliver, settings=None)
    supervisor = RelaySupervisor(
        database,
        Gateway(),
        processor,
        None,
        LockRegistry(),
        max_task_concurrency=1,
        snapshot_root=root,
        max_media_bytes=8,
        max_task_snapshot_bytes=10,
        max_total_snapshot_bytes=100,
        min_free_disk_bytes=0,
        history_prefetch_batches=1,
    )
    runtime = TaskRuntime(task, [], {})
    supervisor._activate_runtime(runtime)
    try:
        for _ in range(200):
            async with database.session() as session:
                first = await session.scalar(
                    select(RelayBatch).where(RelayBatch.batch_key == "message:1")
                )
                success = first is not None and first.status is BatchStatus.SUCCESS
            if success and runtime.worker_error:
                break
            await asyncio.sleep(0.02)
        assert success and sent == [1]
        assert not runtime.stop_requested and not runtime.bootstrap.done()
        path = next((root / str(task.id) / "message-1").iterdir())
        assert path.read_bytes() == b"12345678"  # Retention was not silently shortened.
        # Simulate maintenance reaching the configured retention cutoff.
        assert await asyncio.to_thread(snapshot_storage(root).purge, path)
        await asyncio.wait_for(runtime.bootstrap, 4)
        await asyncio.wait_for(runtime.worker, 4)
        assert sent == [1, 2]
        async with database.session() as session:
            stored = await session.get(RelayTask, task.id)
            assert stored.status is TaskStatus.COMPLETED and stored.delivery_cursor == 2
    finally:
        await supervisor.stop()


async def test_multiaccount_creation_and_permission_checks_use_the_same_sender(database, tmp_path):
    from relay.contracts import ResolvedMessageLink
    from relay.task_permissions import check_task_permissions
    from relay.task_service import TaskApplicationService

    class Reader(FakeGateway):
        async def latest_message_id(self, chat_id):
            return 2

        async def expand_album_boundary(self, chat_id, number):
            return number, number

    reader = Reader("reader", access={-1002: (True, False, False)})
    pool = MultiAccountGateway(reader, AccountStore(tmp_path / "accounts.json"))
    pool.gateways.append((config("2"), FakeGateway("sender")))
    async with database.session() as session:
        service = TaskApplicationService(session, pool)
        draft = await service.prepare_draft(
            ResolvedMessageLink(-1001, "source", 1, None, None), -1002
        )
        task = await service.create(draft, 1)
        task_id = task.id
    assert (await check_task_permissions(database, pool, task_id))["passed"]
    # Removing the sender invalidates a cached route at the next explicit check.
    pool.gateways.pop()
    assert not (await check_task_permissions(database, pool, task_id))["passed"]


async def test_separate_partial_accounts_cannot_jointly_satisfy_a_sender(database, tmp_path):
    from relay.contracts import ResolvedMessageLink
    from relay.task_service import TaskApplicationService, TaskValidationError

    reader = FakeGateway("text only", access={-1002: (True, True, False)})
    sender = FakeGateway("media only", access={-1002: (True, False, True)})
    pool = MultiAccountGateway(reader, AccountStore(tmp_path / "accounts.json"))
    pool.gateways.append((config("2"), sender))
    async with database.session() as session:
        with pytest.raises(TaskValidationError, match="权限"):
            await TaskApplicationService(session, pool).prepare_draft(
                ResolvedMessageLink(-1001, "source", 1, None, None), -1002
            )


async def test_target_choices_include_secondary_senders(tmp_path):
    from relay.contracts import ChatAccess

    reader, sender = FakeGateway("reader"), FakeGateway("sender")
    reader.list_writable_targets = AsyncMock(return_value=[])
    sender.list_writable_targets = AsyncMock(
        return_value=[ChatAccess(-1002, "secondary target", True, True, True)]
    )
    pool = MultiAccountGateway(reader, AccountStore(tmp_path / "accounts.json"))
    pool.gateways.append((config("2"), sender))
    assert [target.chat_id for target in await pool.list_writable_targets()] == [-1002]


@pytest.mark.parametrize("paused", [True, False])
async def test_retry_preserves_pause_until_an_explicit_resume(database, paused):
    from test_admin_web import client_for, csrf_token, login

    task = await add_task(database)
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        stored.paused = paused
        stored.status = TaskStatus.PAUSED if paused else TaskStatus.RUNNING
        batch = await BatchQueueRepository(session).enqueue(
            MessageBatch(task.id, task.source_chat_id, [source(1)]), BatchPhase.LIVE
        )
        await BatchQueueRepository(session).mark_failed(batch, code="fixture", detail="fixture")
    client = await client_for(database)
    try:
        await login(client)
        headers = {"X-Relay-CSRF": await csrf_token(client)}
        response = await client.post(
            f"/admin/api/tasks/{task.id}/retry",
            json={"confirmed_not_delivered": True},
            headers=headers,
        )
        result = await response.json()
        assert response.status == 200 and result["retry_count"] == 1
        assert result["requires_resume"] is paused
        async with database.session() as session:
            assert (await session.get(RelayTask, task.id)).paused is paused
        if paused:
            response = await client.post(
                f"/admin/api/tasks/{task.id}/resume", json={}, headers=headers
            )
            assert response.status == 200
            async with database.session() as session:
                assert not (await session.get(RelayTask, task.id)).paused
    finally:
        await client.close()


async def test_blocked_task_filter_skips_newer_healthy_tasks(database):
    from test_admin_web import client_for, login

    blocked = await add_task(database)
    async with database.session() as session:
        healthy = RelayTask(
            source_chat_id=-1010,
            target_chat_id=-2020,
            source_title="new healthy source",
            target_title="new healthy target",
            start_message_id=1,
            normalized_start_message_id=1,
            status=TaskStatus.RUNNING,
            paused=False,
        )
        session.add(healthy)
        batch = await BatchQueueRepository(session).enqueue(
            MessageBatch(blocked.id, blocked.source_chat_id, [source(1)]), BatchPhase.LIVE
        )
        await BatchQueueRepository(session).mark_failed(batch, code="fixture", detail="fixture")
    client = await client_for(database)
    try:
        await login(client)
        response = await client.get("/admin/api/tasks?blocked=true&offset=0&limit=20")
        payload = await response.json()
        assert response.status == 200 and payload["total"] == 1
        assert [task["id"] for task in payload["items"]] == [blocked.id]
        assert (await client.get("/admin/api/tasks?blocked=invalid")).status == 400
    finally:
        await client.close()
