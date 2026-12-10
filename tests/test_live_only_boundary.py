from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from relay.batching import BatchAssembler
from relay.domain import (
    BatchPhase,
    BatchStatus,
    MessageBatch,
    RelayMode,
    SourceMessage,
    TaskStatus,
)
from relay.locks import LockRegistry
from relay.models import AuditLog, Base, RelayBatch, RelaySourceExclusion, RelayTask
from relay.queueing import BatchQueueRepository
from relay.supervisor import RelaySupervisor, RuntimeMode, TaskRuntime
from relay.task_settings import change_relay_mode

NOW = datetime(2026, 10, 3, 8, tzinfo=UTC)


class LocalDatabase:
    def __init__(self, factory: async_sessionmaker) -> None:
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
async def database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'boundary.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield LocalDatabase(async_sessionmaker(engine, expire_on_commit=False))
    await engine.dispose()


def source(message_id: int, grouped_id: int | None = None) -> SourceMessage:
    return SourceMessage(
        -1001,
        message_id,
        NOW + timedelta(seconds=message_id),
        text=f"boundary-test-{message_id}",
        grouped_id=grouped_id,
    )


class Gateway:
    has_reader = True

    def __init__(self, highwater: int = 135, messages=()) -> None:
        self.highwater = highwater
        self.messages = list(messages)
        self.ranges = []
        self.album_lookups = []

    async def latest_message_id(self, _chat_id: int) -> int:
        return self.highwater

    async def expand_album_boundary(self, _chat_id: int, message_id: int):
        return message_id, message_id

    async def fetch_album(self, _chat_id: int, grouped_id: int, _message_id: int):
        self.album_lookups.append(grouped_id)
        return [message for message in self.messages if message.grouped_id == grouped_id]

    async def iter_history(self, _chat_id: int, *, min_message_id: int, max_message_id: int):
        self.ranges.append((min_message_id, max_message_id))
        for message in self.messages:
            if min_message_id <= message.message_id <= max_message_id:
                yield message


async def add_task(database, *, mode=RelayMode.LIVE_ONLY, boundary=135, cursor=None, paused=False):
    async with database.session() as session:
        task = RelayTask(
            source_chat_id=-1001,
            source_title="boundary source",
            target_chat_id=-2001,
            target_title="boundary target",
            start_message_id=1,
            normalized_start_message_id=1,
            history_end_message_id=boundary,
            normalized_end_message_id=boundary,
            relay_mode=mode,
            latest_processed_message_id=cursor,
            delivery_cursor=cursor,
            paused=paused,
            status=TaskStatus.PAUSED if paused else TaskStatus.BACKFILLING,
        )
        session.add(task)
        await session.flush()
        return task


def supervisor_for(database, gateway, tmp_path):
    locks = LockRegistry()
    return RelaySupervisor(
        database,
        gateway,
        processor=None,
        assembler=BatchAssembler(gateway, None, locks, settle_ms=0, recheck_ms=0),
        locks=locks,
        max_task_concurrency=1,
        snapshot_root=tmp_path / "snapshots",
    )


def register(supervisor, task):
    runtime = TaskRuntime(task, [], {})
    supervisor.runtimes[task.id] = runtime
    supervisor.by_source[task.source_chat_id] = [runtime]
    return runtime


async def rows(database, task_id):
    async with database.session() as session:
        return list(
            await session.scalars(
                select(RelayBatch)
                .where(RelayBatch.task_id == task_id)
                .order_by(RelayBatch.source_first_message_id)
            )
        )


async def test_delayed_update_after_paused_mode_switch_cannot_recreate_old_queue(
    database, tmp_path
):
    gateway = Gateway()
    supervisor = supervisor_for(database, gateway, tmp_path)
    task = await add_task(database, mode=RelayMode.HISTORY_AND_LIVE, paused=True)
    async with database.session() as session:
        await BatchQueueRepository(session).enqueue(
            MessageBatch(task.id, task.source_chat_id, [source(135)]), BatchPhase.LIVE
        )

    await change_relay_mode(database, gateway, supervisor, task.id, RelayMode.LIVE_ONLY)
    async with database.session() as session:
        changed = await session.get(RelayTask, task.id)
        assert changed.paused and changed.normalized_end_message_id == 135
    register(supervisor, changed)
    # 134 had never been discovered when the mode switch skipped the existing 135 row.
    await supervisor.on_live_message(source(134))
    await supervisor.on_live_message(source(135))
    await supervisor.on_live_message(source(136))

    persisted = await rows(database, task.id)
    assert [(row.source_first_message_id, row.status) for row in persisted] == [
        (135, BatchStatus.SKIPPED),
        (136, BatchStatus.QUEUED),
    ]


async def test_mode_switch_stops_event_already_waiting_for_album_assembly(database, tmp_path):
    gateway = Gateway()
    supervisor = supervisor_for(database, gateway, tmp_path)
    task = await add_task(database, mode=RelayMode.HISTORY_AND_LIVE)
    runtime = register(supervisor, task)
    entered, release = asyncio.Event(), asyncio.Event()

    class DelayedAssembler:
        async def from_message(self, task_id, message):
            entered.set()
            await release.wait()
            return MessageBatch(task_id, message.chat_id, [message])

    supervisor.assembler = DelayedAssembler()
    pending = asyncio.create_task(supervisor.on_live_message(source(135)))
    await entered.wait()
    await supervisor.pause_task(task.id)
    await change_relay_mode(database, gateway, supervisor, task.id, RelayMode.LIVE_ONLY)
    release.set()
    await asyncio.wait_for(pending, timeout=1)
    assert runtime.stop_requested
    assert await rows(database, task.id) == []


@pytest.mark.parametrize("boundary", [0, 100])
async def test_live_creation_boundary_excludes_old_update_and_keeps_new_post(
    database, tmp_path, boundary
):
    gateway = Gateway(highwater=boundary + 1)
    supervisor = supervisor_for(database, gateway, tmp_path)
    task = await add_task(database, boundary=boundary)
    runtime = register(supervisor, task)
    if boundary:
        await supervisor.on_live_message(source(boundary))
    await supervisor.on_live_message(source(boundary + 1))
    await supervisor._bootstrap(runtime)
    persisted = await rows(database, task.id)
    assert [row.member_message_ids for row in persisted] == [[boundary + 1]]
    assert gateway.ranges == [(boundary + 1, boundary + 1)]
    assert runtime.mode is RuntimeMode.RUNNING


async def test_late_album_member_does_not_split_or_reintroduce_boundary_album(database, tmp_path):
    gateway = Gateway(
        highwater=105,
        messages=[source(number, 77) for number in range(100, 104)]
        + [source(104, 88), source(105, 88)],
    )
    supervisor = supervisor_for(database, gateway, tmp_path)
    task = await add_task(database, boundary=102)
    register(supervisor, task)
    # The event itself is newer, but it belongs to the album begun before the frozen boundary.
    await supervisor.on_live_message(source(103, 77))
    await supervisor.on_live_message(source(104, 88))
    await supervisor.on_live_message(source(105, 88))
    persisted = await rows(database, task.id)
    assert [row.member_message_ids for row in persisted] == [[104, 105]]
    assert persisted[0].grouped_id == 88


async def test_restart_repairs_stale_old_queue_but_preserves_delivery_and_uncertain_records(
    database, tmp_path
):
    gateway = Gateway(highwater=103)
    supervisor = supervisor_for(database, gateway, tmp_path)
    task = await add_task(database, boundary=100, cursor=100)
    async with database.session() as session:
        queue = BatchQueueRepository(session)
        old_success = await queue.enqueue(
            MessageBatch(task.id, -1001, [source(90)]), BatchPhase.LIVE
        )
        old_success.status = BatchStatus.SUCCESS
        old_success.target_message_ids = [900]
        old_ambiguous = await queue.enqueue(
            MessageBatch(task.id, -1001, [source(95)]), BatchPhase.LIVE
        )
        old_ambiguous.status = BatchStatus.AMBIGUOUS
        old_unsupported = await queue.enqueue(
            MessageBatch(task.id, -1001, [source(98)]), BatchPhase.LIVE
        )
        old_unsupported.status = BatchStatus.UNSUPPORTED
        old_album = await queue.enqueue(
            MessageBatch(task.id, -1001, [source(99, 77), source(100, 77), source(101, 77)]),
            BatchPhase.LIVE,
        )
        old_message = await queue.enqueue(
            MessageBatch(task.id, -1001, [source(100)]), BatchPhase.LIVE
        )
        new_post = await queue.enqueue(MessageBatch(task.id, -1001, [source(103)]), BatchPhase.LIVE)
        stored = await session.get(RelayTask, task.id)
        stored.blocked_batch_id = old_unsupported.id
        stored.failure_count = 2
    runtime = register(supervisor, task)
    await supervisor._bootstrap(runtime)
    persisted = {row.id: row for row in await rows(database, task.id)}
    assert persisted[old_message.id].status is BatchStatus.SKIPPED
    assert persisted[old_album.id].status is BatchStatus.SKIPPED
    assert persisted[old_unsupported.id].status is BatchStatus.SKIPPED
    assert persisted[old_message.id].error_code == "LIVE_ONLY_BOUNDARY"
    assert persisted[old_success.id].status is BatchStatus.SUCCESS
    assert persisted[old_success.id].target_message_ids == [900]
    assert persisted[old_ambiguous.id].status is BatchStatus.AMBIGUOUS
    assert persisted[new_post.id].status is BatchStatus.QUEUED
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        assert stored.blocked_batch_id is None and stored.failure_count == 1


async def test_live_restart_catches_only_gap_after_durable_cursor(database, tmp_path):
    gateway = Gateway(highwater=125, messages=[source(number) for number in range(90, 126)])
    supervisor = supervisor_for(database, gateway, tmp_path)
    task = await add_task(database, boundary=100, cursor=120)
    runtime = register(supervisor, task)
    await supervisor._bootstrap(runtime)
    assert gateway.ranges == [(121, 125)]
    assert [row.source_first_message_id for row in await rows(database, task.id)] == list(
        range(121, 126)
    )


async def test_legacy_task_without_endpoint_freezes_and_persists_baseline_before_admitting_updates(
    database, tmp_path
):
    entered, release = asyncio.Event(), asyncio.Event()

    class AdvancingGateway(Gateway):
        async def latest_message_id(self, _chat_id):
            result = self.highwater
            self.highwater += 1
            if result == 100:
                entered.set()
                await release.wait()
            return result

    gateway = AdvancingGateway(highwater=100, messages=[source(100), source(101)])
    supervisor = supervisor_for(database, gateway, tmp_path)
    task = await add_task(database, boundary=None)
    runtime = register(supervisor, task)
    bootstrap = asyncio.create_task(supervisor._bootstrap(runtime))
    await entered.wait()
    # The first highwater read is in flight: 100 predates it, 101 arrives during bootstrap.
    await supervisor.on_live_message(source(100))
    await supervisor.on_live_message(source(101))
    assert await rows(database, task.id) == []
    release.set()
    await asyncio.wait_for(bootstrap, timeout=2)
    await supervisor.on_live_message(source(100))
    assert [row.member_message_ids for row in await rows(database, task.id)] == [[101]]
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        assert stored.normalized_end_message_id == 100


@pytest.mark.parametrize(
    ("mode", "expected_ids"),
    [(RelayMode.HISTORY_AND_LIVE, [90]), (RelayMode.HISTORY_ONLY, [])],
)
async def test_boundary_gate_does_not_change_other_modes(database, tmp_path, mode, expected_ids):
    gateway = Gateway()
    supervisor = supervisor_for(database, gateway, tmp_path)
    task = await add_task(database, mode=mode, boundary=100)
    register(supervisor, task)
    await supervisor.on_live_message(source(90))
    assert [row.source_first_message_id for row in await rows(database, task.id)] == expected_ids


async def test_initial_live_only_exclusion_is_durable_and_not_repeated_on_restart(
    database, tmp_path
):
    gateway = Gateway(highwater=135)
    supervisor = supervisor_for(database, gateway, tmp_path)
    task = await add_task(database, boundary=135)
    await supervisor._bootstrap(register(supervisor, task))
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        assert stored.latest_processed_message_id == 135
    await supervisor._bootstrap(register(supervisor, stored))
    async with database.session() as session:
        logs = list(
            await session.scalars(
                select(AuditLog).where(AuditLog.action == "relay.live_only_boundary")
            )
        )
        assert len(logs) == 1
        assert logs[0].after == {"excluded_start": 1, "excluded_end": 135}
        assert await session.get(RelaySourceExclusion, (task.id, 1, 135)) is not None


async def test_mode_exclusion_keeps_zero_cursor_valid(database, tmp_path):
    gateway = Gateway(highwater=135)
    supervisor = supervisor_for(database, gateway, tmp_path)
    task = await add_task(database, mode=RelayMode.HISTORY_AND_LIVE, cursor=0, paused=True)
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        stored.latest_processed_message_id = 99
    await change_relay_mode(database, gateway, supervisor, task.id, RelayMode.LIVE_ONLY)
    async with database.session() as session:
        log = await session.scalar(
            select(AuditLog).where(AuditLog.action == "relay.live_only_boundary")
        )
        assert log.after == {"excluded_start": 1, "excluded_end": 135}
        assert await session.get(RelaySourceExclusion, (task.id, 1, 135)) is not None


async def test_pause_resume_audit_events_only_record_real_state_transitions(database, tmp_path):
    gateway = Gateway()
    supervisor = supervisor_for(database, gateway, tmp_path)
    task = await add_task(database)
    await supervisor.pause_task(task.id, persist=False)
    await supervisor.pause_task(task.id)
    await supervisor.pause_task(task.id)

    async def no_activate(_task_id):
        return None

    supervisor.activate_task = no_activate
    await supervisor.resume_task(task.id)
    await supervisor.resume_task(task.id)
    async with database.session() as session:
        logs = list(await session.scalars(select(AuditLog).order_by(AuditLog.id)))
        assert [log.action for log in logs] == ["relay.task_paused", "relay.task_resumed"]
