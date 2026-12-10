from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from relay.account_pool import AccountStore, MultiAccountGateway
from relay.contracts import FloodWait
from relay.detectors import DetectionPipeline
from relay.domain import MessageBatch, RelayMode, SourceMessage, TaskStatus
from relay.locks import LockRegistry
from relay.models import Base, RelayTask
from relay.processing import BatchProcessor
from relay.rate_limit import AccountRateLimiter, DeliveryPaused, wait_or_stop
from relay.runtime_health import RuntimeHealth, guarded, read_health
from relay.supervisor import RelaySupervisor, RuntimeMode, TaskRuntime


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
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'stability.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield LocalDatabase(async_sessionmaker(engine, expire_on_commit=False))
    await engine.dispose()


async def add_task(database):
    async with database.session() as session:
        task = RelayTask(
            source_chat_id=-1001,
            target_chat_id=-1002,
            source_title="test source",
            target_title="test target",
            start_message_id=1,
            normalized_start_message_id=1,
            relay_mode=RelayMode.HISTORY_AND_LIVE,
            paused=False,
            status=TaskStatus.RUNNING,
        )
        session.add(task)
        await session.flush()
        return task


def test_health_distinguishes_waiting_account_and_stale_process(tmp_path):
    path = tmp_path / "healthy"
    now = datetime.now(UTC)
    path.write_text(
        json.dumps(
            {
                "live": True,
                "ready": False,
                "state": "waiting_account",
                "updated_at": now.isoformat(),
            }
        )
    )
    assert read_health(path, 180, now=now)["live"] is True
    assert read_health(path, 180, now=now)["ready"] is False
    assert read_health(path, 180, now=now + timedelta(seconds=181))["live"] is False


@pytest.mark.parametrize(
    "data", ["{", '{"updated_at":"invalid"}', '{"updated_at":"2026-10-16T00:00:00+00:00"}']
)
def test_health_invalid_data_does_not_raise(tmp_path, data):
    path = tmp_path / "health"
    path.write_text(data)
    value = read_health(path, 180)
    assert "live" in value and "ready" in value
    assert not value["live"]


async def test_waiting_account_heartbeat_keeps_publishing(tmp_path):
    reporter = RuntimeHealth(tmp_path / "healthy", interval=0.005)
    reporter.state = "waiting_account"
    reporter.start()
    try:
        first = reporter.snapshot()["updated_at"]
        await asyncio.sleep(0.025)
        value = read_health(reporter.path, 1)
        assert value["updated_at"] != first
        assert value["live"] and not value["ready"]
    finally:
        await reporter.close()
    assert not read_health(reporter.path, 1)["live"]


def test_failed_readiness_does_not_pretend_process_is_dead(tmp_path):
    reporter = RuntimeHealth(tmp_path / "healthy")
    reporter.state = "ready"
    reporter.readiness_checks["maintenance"] = lambda: False
    value = reporter.snapshot()
    assert value["live"] and not value["ready"] and value["state"] == "degraded"


async def test_health_detects_reader_disconnect_and_revocation_then_recovers(tmp_path):
    account = SimpleNamespace(deleted=False, restricted=False)
    client = SimpleNamespace(is_connected=lambda: True, get_me=AsyncMock(return_value=account))
    reader = SimpleNamespace(client=client)
    other_client = SimpleNamespace(get_me=AsyncMock(return_value=account))
    pool = MultiAccountGateway(reader, AccountStore(tmp_path / "accounts.json"))
    pool.gateways.append((None, SimpleNamespace(client=other_client)))
    reporter = RuntimeHealth(tmp_path / "healthy")
    reporter.state = "ready"
    reporter.readiness_checks["reader"] = lambda: pool.reader_ready

    await pool.check_reader_readiness()
    assert reporter.snapshot()["ready"] is True

    client.is_connected = lambda: False
    assert reporter.snapshot()["ready"] is False
    client.is_connected = lambda: True
    client.get_me.return_value = None
    await pool.check_reader_readiness()
    reporter.publish()
    degraded = read_health(reporter.path, 90)
    assert degraded["live"] and not degraded["ready"] and degraded["state"] == "degraded"
    assert degraded["readiness_checks"]["reader"] is False
    other_client.get_me.assert_not_awaited()

    client.get_me.return_value = account
    await pool.check_reader_readiness()
    assert reporter.snapshot()["ready"] is True


async def test_exited_critical_task_is_not_reported_live(tmp_path):
    reporter = RuntimeHealth(tmp_path / "healthy")
    completed = asyncio.create_task(asyncio.sleep(0))
    await completed
    reporter.components["bot_polling"] = completed
    assert not reporter.snapshot()["live"]


async def test_critical_component_exit_interrupts_reader_wait():
    waiting = asyncio.Event()
    completed = asyncio.create_task(asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="bot_polling"):
        await asyncio.wait_for(guarded(waiting.wait(), {"bot_polling": completed}), 0.5)
    assert completed.done()


async def test_worker_failure_is_bounded_and_persists_error(database):
    task = await add_task(database)
    supervisor = RelaySupervisor(database, None, None, None, LockRegistry(), max_task_concurrency=1)
    supervisor._worker_retry_delays = (0.001, 0.001, 0.001)
    runtime = TaskRuntime(task, [], {})
    runtime.mode = RuntimeMode.RUNNING
    supervisor.scheduler.run_once = AsyncMock(side_effect=RuntimeError("injected database failure"))
    await asyncio.wait_for(supervisor._worker(runtime), 1)
    assert runtime.worker_state == "failed" and runtime.worker_restarts == 3
    assert supervisor.scheduler.run_once.await_count == 4
    async with database.session() as session:
        row = await session.get(RelayTask, task.id)
        assert row.paused and row.status == TaskStatus.ERROR


async def test_worker_recovers_once_without_direct_gateway_send(database):
    task = await add_task(database)
    supervisor = RelaySupervisor(database, None, None, None, LockRegistry(), max_task_concurrency=1)
    supervisor._worker_retry_delays = (0.001, 0.001, 0.001)
    runtime = TaskRuntime(task, [], {})
    supervisor._worker_loop = AsyncMock(side_effect=[RuntimeError("injected"), None])
    await asyncio.wait_for(supervisor._worker(runtime), 1)
    assert runtime.worker_restarts == 1 and runtime.worker_state == "stopped"


async def test_two_shared_limit_waiters_can_pause_independently():
    limiter = AccountRateLimiter()
    await limiter.flood_wait(3600)
    stops = [asyncio.Event(), asyncio.Event()]
    jobs = [asyncio.create_task(limiter.wait(event)) for event in stops]
    await asyncio.sleep(0.01)
    for event in stops:
        event.set()
    result = await asyncio.wait_for(asyncio.gather(*jobs, return_exceptions=True), 0.5)
    assert all(isinstance(value, DeliveryPaused) for value in result)


async def test_cancel_long_retry_wait():
    stop = asyncio.Event()
    job = asyncio.create_task(wait_or_stop(3600, stop))
    await asyncio.sleep(0)
    stop.set()
    with pytest.raises(DeliveryPaused):
        await asyncio.wait_for(job, 0.5)


@pytest.mark.parametrize("error", [FloodWait(3600), ValueError("explicit retryable RPC failure")])
async def test_pause_flood_or_backoff_never_retries_send(database, monkeypatch, error):
    task = await add_task(database)
    attempted = asyncio.Event()

    async def send(*args):
        attempted.set()
        raise error

    gateway = SimpleNamespace(send_batch=AsyncMock(side_effect=send))
    settings = SimpleNamespace(
        max_retry_attempts=3,
        retry_base_seconds=300,
        retry_max_seconds=300,
        admin_user_ids=frozenset({1}),
    )
    monkeypatch.setattr(
        "relay.processing.reserve_delivery", AsyncMock(return_value=SimpleNamespace(allowed=True))
    )
    processor = BatchProcessor(database, gateway, None, DetectionPipeline([]), settings)
    batch = MessageBatch(
        task.id, -1001, [SourceMessage(-1001, 1, datetime.now(UTC), text="synthetic")]
    )
    stop = asyncio.Event()
    job = asyncio.create_task(processor._send_attempts(task, batch, batch, True, stop))
    await asyncio.wait_for(attempted.wait(), 0.5)
    stop.set()
    with pytest.raises(DeliveryPaused):
        await asyncio.wait_for(job, 0.5)
    assert gateway.send_batch.await_count == 1


async def test_pause_during_send_waits_for_known_receipt(database, monkeypatch):
    task = await add_task(database)
    entered, release, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def send(*args):
        entered.set()
        await release.wait()
        return [99]

    gateway = SimpleNamespace(send_batch=AsyncMock(side_effect=send))
    settings = SimpleNamespace(
        max_retry_attempts=3,
        retry_base_seconds=1,
        retry_max_seconds=2,
        admin_user_ids=frozenset({1}),
    )
    monkeypatch.setattr(
        "relay.processing.reserve_delivery", AsyncMock(return_value=SimpleNamespace(allowed=True))
    )
    processor = BatchProcessor(database, gateway, None, DetectionPipeline([]), settings)
    batch = MessageBatch(
        task.id, -1001, [SourceMessage(-1001, 1, datetime.now(UTC), text="synthetic")]
    )
    job = asyncio.create_task(processor._send_attempts(task, batch, batch, True, stop))
    await asyncio.wait_for(entered.wait(), 0.5)
    stop.set()
    await asyncio.sleep(0.01)
    assert not job.done()
    release.set()
    assert await asyncio.wait_for(job, 0.5) == [99]
    assert gateway.send_batch.await_count == 1
