import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from relay.domain import RelayMode, TaskStatus
from relay.locks import LockRegistry
from relay.models import Base, RelayTask
from relay.supervisor import RelaySupervisor, RuntimeMode, TaskRuntime


class LocalDatabase:
    def __init__(self, session_factory: async_sessionmaker) -> None:
        self.session_factory = session_factory

    @asynccontextmanager
    async def session(self):
        async with self.session_factory() as session:
            try:
                yield session
                await session.commit()
            except BaseException:
                await session.rollback()
                raise


@pytest.fixture
async def database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'relay-mode.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield LocalDatabase(factory)
    await engine.dispose()


def task(mode: RelayMode, latest: int | None = None) -> RelayTask:
    return RelayTask(
        id=1,
        source_chat_id=-1001,
        source_title="source",
        target_chat_id=-1002,
        target_title="target",
        start_message_id=10,
        normalized_start_message_id=10,
        relay_mode=mode,
        latest_processed_message_id=latest,
        status=TaskStatus.BACKFILLING,
    )


def test_first_live_only_run_starts_after_current_high_water() -> None:
    assert RelaySupervisor._bootstrap_start(task(RelayMode.LIVE_ONLY), 10, 100) == (101, True)


def test_live_only_restart_catches_up_from_durable_cursor() -> None:
    assert RelaySupervisor._bootstrap_start(task(RelayMode.LIVE_ONLY, latest=100), 101, 120) == (
        101,
        False,
    )


@pytest.mark.parametrize("mode", [RelayMode.HISTORY_AND_LIVE, RelayMode.HISTORY_ONLY])
def test_history_modes_keep_link_based_safe_start(mode: RelayMode) -> None:
    assert RelaySupervisor._bootstrap_start(task(mode), 10, 100) == (10, False)


@pytest.mark.asyncio
async def test_gap_discovery_wakes_idle_worker_without_waiting_scan_interval(database) -> None:
    from relay.domain import TaskPhase
    from relay.scheduler import SchedulerResult

    supervisor = RelaySupervisor(
        database,
        None,
        None,
        None,
        LockRegistry(),
        max_task_concurrency=1,
        gap_scan_interval_seconds=30,
    )
    runtime = TaskRuntime(task(RelayMode.LIVE_ONLY), [], {})
    runtime.mode = RuntimeMode.RUNNING
    calls = 0

    async def schedule(*args, stop_event=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            return SchedulerResult.IDLE
        runtime.stop_requested = True
        return SchedulerResult.SENT

    async def phase(*args):
        return TaskPhase.LIVE

    async def discover(*args):
        # The real discovery persists a new batch then signals the same worker.
        runtime.wake_event.set()

    supervisor.scheduler.run_once = schedule
    supervisor._phase = phase
    supervisor._discover_gap = discover
    await asyncio.wait_for(supervisor._worker(runtime), timeout=1)
    assert calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("result_name", ["idle", "waiting", "blocked"])
async def test_concurrent_wake_during_scheduling_is_not_lost(database, result_name) -> None:
    from relay.domain import TaskPhase
    from relay.scheduler import SchedulerResult

    supervisor = RelaySupervisor(
        database,
        None,
        None,
        None,
        LockRegistry(),
        max_task_concurrency=1,
        gap_scan_interval_seconds=30,
    )
    runtime = TaskRuntime(task(RelayMode.LIVE_ONLY), [], {})
    runtime.mode = RuntimeMode.RUNNING
    calls = 0

    async def schedule(*args, stop_event=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            runtime.wake_event.set()
            return SchedulerResult(result_name)
        runtime.stop_requested = True
        return SchedulerResult.SENT

    async def phase(*args):
        return TaskPhase.LIVE

    async def discover(*args):
        pass

    supervisor.scheduler.run_once = schedule
    supervisor._phase = phase
    supervisor._discover_gap = discover
    await asyncio.wait_for(supervisor._worker(runtime), timeout=0.5)
    assert calls == 2


@pytest.mark.asyncio
async def test_history_only_completion_stops_runtime_and_persists_completed(database) -> None:
    async with database.session() as session:
        stored = task(RelayMode.HISTORY_ONLY)
        stored.id = None
        session.add(stored)
        await session.flush()
        task_id = stored.id

    supervisor = RelaySupervisor(
        database,
        gateway=None,
        processor=None,
        assembler=None,
        locks=LockRegistry(),
        max_task_concurrency=1,
    )
    runtime = TaskRuntime(stored, [], {})
    supervisor.runtimes[task_id] = runtime
    supervisor.by_source[stored.source_chat_id] = [runtime]

    await supervisor._finish_history_only(runtime, 88)

    assert runtime.mode is RuntimeMode.STOPPED
    assert task_id not in supervisor.runtimes
    assert runtime not in supervisor.by_source[stored.source_chat_id]
    async with database.session() as session:
        completed = await session.get(RelayTask, task_id)
        assert completed is not None
        assert completed.status is TaskStatus.COMPLETED
        assert completed.paused is True
        assert completed.latest_processed_message_id == 88


@pytest.mark.asyncio
async def test_pause_waits_for_inflight_send_and_stops_blocked_worker(database) -> None:
    stored = task(RelayMode.HISTORY_AND_LIVE)
    supervisor = RelaySupervisor(
        database,
        gateway=None,
        processor=None,
        assembler=None,
        locks=LockRegistry(),
        max_task_concurrency=1,
    )
    runtime = TaskRuntime(stored, [], {})
    runtime.mode = RuntimeMode.RUNNING
    entered, release = asyncio.Event(), asyncio.Event()

    async def send(*args, stop_event=None):
        from relay.scheduler import SchedulerResult

        entered.set()
        await release.wait()
        return SchedulerResult.BLOCKED

    supervisor.scheduler = SimpleNamespace(run_once=send)
    supervisor.runtimes[stored.id] = runtime
    supervisor.by_source[stored.source_chat_id] = [runtime]
    runtime.worker = asyncio.create_task(supervisor._worker(runtime))
    await asyncio.wait_for(entered.wait(), timeout=2)
    pause = asyncio.create_task(supervisor.pause_task(stored.id, persist=False))
    await asyncio.sleep(0)
    assert not pause.done()
    release.set()
    await asyncio.wait_for(pause, timeout=1)
    assert runtime.worker.done() and runtime.stop_requested
    assert stored.id not in supervisor.runtimes


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [RelayMode.HISTORY_AND_LIVE, RelayMode.LIVE_ONLY])
async def test_history_readback_does_not_stall_live_delivery(database, mode):
    from relay.domain import TaskPhase
    from relay.scheduler import SchedulerResult

    stored = task(mode)
    stored.normalized_end_message_id = 88
    async with database.session() as session:
        session.add(stored)
    supervisor = RelaySupervisor(
        database,
        None,
        None,
        None,
        LockRegistry(),
        notifier=SimpleNamespace(),
        max_task_concurrency=1,
    )
    runtime = TaskRuntime(stored, [], {})
    runtime.mode = RuntimeMode.RUNNING
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def schedule(*args, stop_event=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            return SchedulerResult.IDLE
        runtime.stop_requested = True
        return SchedulerResult.SENT

    async def phase(*args):
        return TaskPhase.DRAINING

    async def notify(*args):
        pass

    async def slow_audit(*args):
        entered.set()
        await release.wait()

    async def discover(*args):
        if mode is RelayMode.HISTORY_AND_LIVE:
            await entered.wait()
        runtime.wake_event.set()

    supervisor.scheduler.run_once = schedule
    supervisor._phase = phase
    supervisor._notify_history_complete = notify
    supervisor._audit_history_complete = slow_audit
    supervisor._discover_gap = discover
    try:
        await asyncio.wait_for(supervisor._worker(runtime), timeout=1)
        assert calls == 2 and not release.is_set()
        assert entered.is_set() is (mode is RelayMode.HISTORY_AND_LIVE)
    finally:
        release.set()
        await supervisor.stop()
