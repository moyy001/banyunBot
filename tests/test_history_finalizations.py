from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from relay.domain import RelayMode, TaskPhase, TaskStatus
from relay.locks import LockRegistry
from relay.models import Base, HistoryFinalization, RelayTask
from relay.supervisor import RelaySupervisor, TaskRuntime
from relay.task_settings import change_relay_mode


class LocalDatabase:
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
async def database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'history-outbox.db'}")
    event.listen(
        engine.sync_engine,
        "connect",
        lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"),
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield LocalDatabase(async_sessionmaker(engine, expire_on_commit=False))
    await engine.dispose()


async def add_task(database, mode=RelayMode.HISTORY_ONLY, *, paused=False):
    async with database.session() as session:
        task = RelayTask(
            source_chat_id=-1001,
            source_title="来源",
            target_chat_id=-1002,
            target_title="接收",
            start_message_id=10,
            normalized_start_message_id=10,
            normalized_end_message_id=88,
            history_end_message_id=88,
            relay_mode=mode,
            paused=paused,
            status=TaskStatus.PAUSED if paused else TaskStatus.CATCHING_UP,
            phase=TaskPhase.DRAINING,
        )
        session.add(task)
        await session.flush()
        return task


class NoRelayGateway:
    has_reader = True

    def install_live_handler(self, handler):
        self.handler = handler

    async def latest_message_id(self, _chat):
        raise AssertionError("restoring readback must not replay source posts")


class Notifier:
    def __init__(self):
        self.completions = []

    async def history_complete(self, task_id, high_water):
        self.completions.append((task_id, high_water))


class Reconciler:
    def __init__(self, *, blocked_ends=(), failures=0):
        self.calls = []
        self.failures = failures
        self.entered = {end: asyncio.Event() for end in blocked_ends}
        self.release = {end: asyncio.Event() for end in blocked_ends}
        self.cancelled = []

    async def audit_task(self, task_id, _scope, *, end_message_id):
        self.calls.append((task_id, end_message_id))
        if end_message_id in self.entered:
            self.entered[end_message_id].set()
            try:
                await self.release[end_message_id].wait()
            except asyncio.CancelledError:
                self.cancelled.append(end_message_id)
                raise
        if self.failures:
            self.failures -= 1
            raise ConnectionError("readback unavailable")


def make_supervisor(database, reconciler, notifier=None, gateway=None):
    return RelaySupervisor(
        database,
        gateway or NoRelayGateway(),
        None,
        None,
        LockRegistry(),
        notifier=notifier,
        reconciler=reconciler,
        max_task_concurrency=1,
    )


async def wait_completed(database, key):
    async with asyncio.timeout(2):
        while True:
            async with database.session() as session:
                record = await session.get(HistoryFinalization, key)
            if record is not None and record.completed_at is not None:
                return record
            await asyncio.sleep(0.005)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [RelayMode.HISTORY_ONLY, RelayMode.HISTORY_AND_LIVE])
async def test_explicit_pending_history_is_restored_without_relaying_and_finishes_once(
    database, mode
):
    task = await add_task(database, mode)
    first_audit = Reconciler(blocked_ends=(88,))
    first_notifier = Notifier()
    first = make_supervisor(database, first_audit, first_notifier)
    if mode is RelayMode.HISTORY_ONLY:
        await first._finish_history_only(TaskRuntime(task, [], {}), 88)
    else:
        await first._enter_live_phase(task.id, 88)
    await asyncio.wait_for(first_audit.entered[88].wait(), timeout=1)
    async with database.session() as session:
        record = await session.get(HistoryFinalization, (task.id, 88))
        stored = await session.get(RelayTask, task.id)
        assert record is not None and record.completed_at is None
        assert stored.status is (
            TaskStatus.COMPLETED if mode is RelayMode.HISTORY_ONLY else TaskStatus.RUNNING
        )
    if mode is RelayMode.HISTORY_AND_LIVE:
        await first.pause_task(task.id)
    await first.stop()
    assert first_audit.cancelled == [88]
    async with database.session() as session:
        assert (await session.get(HistoryFinalization, (task.id, 88))).completed_at is None

    second_audit, second_notifier = Reconciler(), Notifier()
    second = make_supervisor(database, second_audit, second_notifier)
    try:
        await second.start()
        completed = await wait_completed(database, (task.id, 88))
        assert completed.attempt_count == 1
        assert second_audit.calls == [(task.id, 88)]
        assert second_notifier.completions == [(task.id, 88)]
        assert not second.runtimes
    finally:
        await second.stop()
    third_audit, third_notifier = Reconciler(), Notifier()
    third = make_supervisor(database, third_audit, third_notifier)
    try:
        await third.start()
        await asyncio.sleep(0.01)
        assert not third_audit.calls and not third_notifier.completions
        assert not third._finalizers and not third.runtimes
    finally:
        await third.stop()


@pytest.mark.asyncio
async def test_old_completed_task_without_registered_work_is_not_backfilled(database):
    task = await add_task(database, paused=True)
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        stored.status = TaskStatus.COMPLETED
    audit, notifier = Reconciler(), Notifier()
    supervisor = make_supervisor(database, audit, notifier)
    try:
        await supervisor.start()
        await asyncio.sleep(0.01)
        assert not audit.calls and not notifier.completions
        assert not supervisor._finalizers and not supervisor.runtimes
        async with database.session() as session:
            assert await session.scalar(select(func.count()).select_from(HistoryFinalization)) == 0
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [RelayMode.HISTORY_ONLY, RelayMode.HISTORY_AND_LIVE])
async def test_status_transition_rolls_back_when_persisting_readback_fails(database, mode):
    task = await add_task(database, mode)
    supervisor = make_supervisor(database, Reconciler())

    async def fail_registration(*_args):
        raise RuntimeError("outbox cannot be saved")

    supervisor._register_history_finalization = fail_registration
    with pytest.raises(RuntimeError, match="outbox cannot be saved"):
        if mode is RelayMode.HISTORY_ONLY:
            await supervisor._finish_history_only(TaskRuntime(task, [], {}), 88)
        else:
            await supervisor._enter_live_phase(task.id, 88)
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        assert stored.status is TaskStatus.CATCHING_UP and not stored.paused
        assert stored.phase is TaskPhase.DRAINING
        assert await session.scalar(select(func.count()).select_from(HistoryFinalization)) == 0
    assert not supervisor._finalizers


@pytest.mark.asyncio
async def test_completed_end_is_not_repeated_on_another_history_to_live_transition(database):
    task = await add_task(database, RelayMode.HISTORY_AND_LIVE)
    audit, notifier = Reconciler(), Notifier()
    supervisor = make_supervisor(database, audit, notifier)
    try:
        await supervisor._enter_live_phase(task.id, 88)
        completed = await wait_completed(database, (task.id, 88))
        await supervisor._enter_live_phase(task.id, 88)
        await asyncio.sleep(0.02)
        assert audit.calls == [(task.id, 88)] and notifier.completions == [(task.id, 88)]
        async with database.session() as session:
            record = await session.get(HistoryFinalization, (task.id, 88))
            assert record.completed_at == completed.completed_at and record.attempt_count == 1
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
async def test_finishing_one_end_does_not_clear_a_newer_pending_range(database):
    task = await add_task(database, RelayMode.HISTORY_AND_LIVE)
    audit = Reconciler(blocked_ends=(88, 100))
    supervisor = make_supervisor(database, audit)
    try:
        await supervisor._enter_live_phase(task.id, 88)
        await asyncio.wait_for(audit.entered[88].wait(), timeout=1)
        await supervisor._enter_live_phase(task.id, 100)
        await asyncio.wait_for(audit.entered[100].wait(), timeout=1)
        audit.release[88].set()
        await wait_completed(database, (task.id, 88))
        async with database.session() as session:
            newer = await session.get(HistoryFinalization, (task.id, 100))
            assert newer.completed_at is None and newer.cancelled_at is None
        audit.release[100].set()
        await wait_completed(database, (task.id, 100))
        assert audit.calls.count((task.id, 88)) == audit.calls.count((task.id, 100)) == 1
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
async def test_readback_retries_in_background_and_does_not_repeat_completion_notice(database):
    task = await add_task(database, RelayMode.HISTORY_AND_LIVE)
    audit, notifier = Reconciler(failures=1), Notifier()
    supervisor = make_supervisor(database, audit, notifier)
    supervisor._finalization_retry_seconds = 0.05
    try:
        await supervisor._enter_live_phase(task.id, 88)
        async with asyncio.timeout(1):
            while True:
                async with database.session() as session:
                    pending = await session.get(HistoryFinalization, (task.id, 88))
                if pending is not None and pending.attempt_count == 1:
                    break
                await asyncio.sleep(0.005)
        assert pending.completed_at is None and pending.next_attempt_at is not None
        assert pending.last_error == "ConnectionError"
        completed = await wait_completed(database, (task.id, 88))
        assert completed.attempt_count == 2 and completed.last_error is None
        assert notifier.completions == [(task.id, 88)]
        assert audit.calls == [(task.id, 88), (task.id, 88)]
        async with database.session() as session:
            stored = await session.get(RelayTask, task.id)
            assert stored.status is TaskStatus.RUNNING and not stored.paused
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
async def test_switching_live_only_cancels_old_pending_readback_and_preserves_completed(database):
    task = await add_task(database, RelayMode.HISTORY_AND_LIVE, paused=True)
    async with database.session() as session:
        session.add(HistoryFinalization(task_id=task.id, end_message_id=88))
        session.add(
            HistoryFinalization(task_id=task.id, end_message_id=77, completed_at=datetime.now(UTC))
        )
    audit = Reconciler(blocked_ends=(88,))
    supervisor = make_supervisor(database, audit)
    supervisor._schedule_history_finalization(task.id, 88)
    await asyncio.wait_for(audit.entered[88].wait(), timeout=1)

    class ModeGateway(NoRelayGateway):
        async def latest_message_id(self, _chat):
            return 135

        async def expand_album_boundary(self, _chat, message_id):
            return message_id, message_id

    try:
        await change_relay_mode(database, ModeGateway(), supervisor, task.id, RelayMode.LIVE_ONLY)
        async with database.session() as session:
            old = await session.get(HistoryFinalization, (task.id, 88))
            completed = await session.get(HistoryFinalization, (task.id, 77))
            stored = await session.get(RelayTask, task.id)
            assert old.cancelled_at is not None and old.completed_at is None
            assert completed.completed_at is not None and completed.cancelled_at is None
            assert stored.relay_mode is RelayMode.LIVE_ONLY and stored.paused
        assert audit.cancelled == [88] and not supervisor._finalizers
    finally:
        await supervisor.stop()
    next_audit = Reconciler()
    restarted = make_supervisor(database, next_audit)
    try:
        await restarted.start()
        await asyncio.sleep(0.01)
        assert not next_audit.calls and not restarted._finalizers
    finally:
        await restarted.stop()


@pytest.mark.asyncio
async def test_deleted_task_cascades_outbox_and_late_finish_cannot_recreate_it(database):
    task = await add_task(database, RelayMode.HISTORY_AND_LIVE)
    audit = Reconciler(blocked_ends=(88,))
    supervisor = make_supervisor(database, audit)
    try:
        await supervisor._enter_live_phase(task.id, 88)
        await asyncio.wait_for(audit.entered[88].wait(), timeout=1)
        async with database.session() as session:
            await session.execute(delete(RelayTask).where(RelayTask.id == task.id))
        job = supervisor._finalizers[(task.id, 88)]
        audit.release[88].set()
        await asyncio.wait_for(job, timeout=1)
        async with database.session() as session:
            assert await session.get(HistoryFinalization, (task.id, 88)) is None
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
async def test_stale_result_cannot_complete_a_recreated_generation_or_strand_its_job(database):
    task = await add_task(database, RelayMode.HISTORY_AND_LIVE)
    entered, first_release, second_entered, second_release = (asyncio.Event() for _ in range(4))

    class GenerationsAudit(Reconciler):
        async def audit_task(self, task_id, _scope, *, end_message_id):
            self.calls.append((task_id, end_message_id))
            if len(self.calls) == 1:
                entered.set()
                await first_release.wait()
            else:
                second_entered.set()
                await second_release.wait()

    audit = GenerationsAudit()
    supervisor = make_supervisor(database, audit)
    try:
        await supervisor._enter_live_phase(task.id, 88)
        await asyncio.wait_for(entered.wait(), timeout=1)
        async with database.session() as session:
            record = await session.get(HistoryFinalization, (task.id, 88))
            record.cancelled_at = datetime.now(UTC)
        await supervisor._enter_live_phase(task.id, 88)
        first_release.set()
        await asyncio.wait_for(second_entered.wait(), timeout=1)
        async with database.session() as session:
            record = await session.get(HistoryFinalization, (task.id, 88))
            assert record.generation == 2 and record.completed_at is None
            assert record.attempt_count == 0
        second_release.set()
        record = await wait_completed(database, (task.id, 88))
        assert record.generation == 2 and record.attempt_count == 1
        assert len(audit.calls) == 2
    finally:
        await supervisor.stop()
