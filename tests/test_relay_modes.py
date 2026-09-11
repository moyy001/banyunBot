from contextlib import asynccontextmanager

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
