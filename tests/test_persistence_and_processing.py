from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from relay.contracts import AmbiguousDeliveryError, FloodWait
from relay.detectors import DetectionPipeline
from relay.domain import ItemStatus, MessageBatch, SourceMessage, TaskStatus, TextEntity
from relay.models import Base, ProcessingItem, RelayTask
from relay.processing import BatchProcessor
from relay.repositories import ProcessingRepository, TaskRepository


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


class FakeGateway:
    def __init__(self, outcomes: list[object], *, premium: bool = True) -> None:
        self.outcomes = outcomes
        self.calls = 0
        self.premium = premium

    async def account_is_premium(self) -> bool:
        return self.premium

    async def send_batch(self, target_chat_id: int, batch: MessageBatch) -> list[int]:
        outcome = self.outcomes[self.calls]
        self.calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return list(outcome)

    async def read_media_bytes(self, message: SourceMessage) -> bytes:
        return b""


class FakeNotifier:
    def __init__(self) -> None:
        self.failures: list[str] = []

    async def detection(self, task_id, hits) -> None:
        return None

    async def album_anomaly(self, task_id, batch, detail) -> None:
        return None

    async def failure(self, task_id, batch, detail) -> None:
        self.failures.append(detail)


@pytest.fixture
async def database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield LocalDatabase(factory)
    await engine.dispose()


async def create_task(database: LocalDatabase) -> RelayTask:
    async with database.session() as session:
        task = RelayTask(
            source_chat_id=-1001,
            source_title="source",
            target_chat_id=-1002,
            target_title="target",
            start_message_id=1,
            normalized_start_message_id=1,
            status=TaskStatus.RUNNING,
        )
        session.add(task)
        await session.flush()
        return task


def message(message_id: int) -> SourceMessage:
    return SourceMessage(-1001, message_id, datetime.now(UTC), text="hello")


def processor_settings(max_attempts: int = 1):
    return SimpleNamespace(
        max_retry_attempts=max_attempts,
        retry_max_seconds=0.001,
        retry_base_seconds=0.001,
    )


@pytest.mark.asyncio
async def test_non_premium_account_is_blocked_before_custom_emoji_send(database) -> None:
    task = await create_task(database)
    gateway = FakeGateway([[901]], premium=False)
    notifier = FakeNotifier()
    custom = SourceMessage(
        -1001,
        1,
        datetime.now(UTC),
        text="😀",
        entities=[TextEntity("MessageEntityCustomEmoji", 0, 2, {"document_id": 123})],
    )
    processor = BatchProcessor(
        database,
        gateway,
        notifier,
        DetectionPipeline([]),
        processor_settings(),
    )

    result = await processor.process(task, MessageBatch(task.id, -1001, [custom]), [], {})

    assert result is False
    assert gateway.calls == 0
    assert any("Premium" in item for item in notifier.failures)


@pytest.mark.asyncio
async def test_floodwait_does_not_consume_retry_budget(database, monkeypatch) -> None:
    task = await create_task(database)
    gateway = FakeGateway([FloodWait(0), FloodWait(0), [901]])
    notifier = FakeNotifier()

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("relay.processing.asyncio.sleep", no_sleep)
    processor = BatchProcessor(
        database,
        gateway,
        notifier,
        DetectionPipeline([]),
        processor_settings(max_attempts=1),
    )
    result = await processor.process(task, MessageBatch(task.id, -1001, [message(1)]), [], {})
    assert result is True
    assert gateway.calls == 3
    async with database.session() as session:
        item = await session.scalar(select(ProcessingItem))
        assert item is not None
        assert item.status == ItemStatus.SUCCESS
        assert item.attempt_count == 1


@pytest.mark.asyncio
async def test_generic_errors_exhaust_and_stay_failed(database, monkeypatch) -> None:
    task = await create_task(database)
    gateway = FakeGateway([ValueError("invalid"), ValueError("still invalid")])
    notifier = FakeNotifier()

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("relay.processing.asyncio.sleep", no_sleep)
    processor = BatchProcessor(
        database,
        gateway,
        notifier,
        DetectionPipeline([]),
        processor_settings(max_attempts=2),
    )
    result = await processor.process(task, MessageBatch(task.id, -1001, [message(1)]), [], {})
    assert result is False
    assert gateway.calls == 2
    assert notifier.failures
    async with database.session() as session:
        item = await session.scalar(select(ProcessingItem))
        assert item is not None
        assert item.status == ItemStatus.FAILED
        assert item.retry_requested is False


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OSError("lost receipt"), TimeoutError("lost receipt")])
async def test_transport_error_never_retries_an_unconfirmed_send(database, error) -> None:
    task = await create_task(database)
    gateway = FakeGateway([error, [901]])
    notifier = FakeNotifier()
    processor = BatchProcessor(
        database, gateway, notifier, DetectionPipeline([]), processor_settings(max_attempts=5)
    )
    with pytest.raises(AmbiguousDeliveryError):
        await processor.deliver(task, MessageBatch(task.id, -1001, [message(1)]), [], {})
    assert gateway.calls == 1
    assert notifier.failures


@pytest.mark.asyncio
async def test_explicit_retry_and_safe_resume_cursor(database) -> None:
    task = await create_task(database)
    batch = MessageBatch(task.id, -1001, [message(20)])
    async with database.session() as session:
        repository = ProcessingRepository(session)
        assert await repository.reserve_batch(batch) == [20]
        await repository.mark_failed(
            batch,
            error_code="TEST",
            error_detail="failure",
            retry_after_seconds=None,
        )
        stored = await session.get(RelayTask, task.id)
        assert stored is not None
        stored.latest_processed_message_id = 100

    async with database.session() as session:
        loaded = await session.get(RelayTask, task.id)
        assert loaded is not None
        assert await TaskRepository(session).safe_resume_message_id(loaded) == 101
        assert await ProcessingRepository(session).reset_failed(task.id) == 1

    async with database.session() as session:
        loaded = await session.get(RelayTask, task.id)
        assert loaded is not None
        assert await TaskRepository(session).safe_resume_message_id(loaded) == 20


@pytest.mark.asyncio
async def test_stale_processing_is_recovered_for_safe_retry(database) -> None:
    task = await create_task(database)
    batch = MessageBatch(task.id, -1001, [message(9)])
    async with database.session() as session:
        repository = ProcessingRepository(session)
        await repository.reserve_batch(batch)
        await repository.mark_processing(batch)
        await session.execute(
            ProcessingItem.__table__.update().values(
                processing_started_at=datetime.now(UTC) - timedelta(hours=1)
            )
        )
    async with database.session() as session:
        recovered = await ProcessingRepository(session).recover_stale(
            datetime.now(UTC) - timedelta(minutes=15)
        )
        assert recovered == 1
    async with database.session() as session:
        item = await session.scalar(select(ProcessingItem))
        assert item is not None
        assert item.status == ItemStatus.FAILED
        assert item.retry_requested is True
