from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from relay.contracts import AmbiguousDeliveryError, ChatAccess, ResolvedMessageLink
from relay.detectors import DetectionPipeline
from relay.domain import (
    BatchPhase,
    BatchStatus,
    HistoryPacingMode,
    MediaRef,
    MessageBatch,
    RelayMode,
    RuleKind,
    SourceMessage,
    TaskPhase,
    TaskStatus,
    TextEntity,
)
from relay.models import Base, RelayBatch, RelayTask
from relay.processing import BatchProcessor
from relay.queueing import BatchQueueRepository, materialize_batch
from relay.rate_limit import AccountRateLimiter
from relay.rules import ReplacementRule, apply_replacements_with_entities
from relay.scheduler import PersistentTaskScheduler
from relay.task_service import TaskApplicationService

NOW = datetime(2026, 8, 30, 12, 0, tzinfo=UTC)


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
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'queue.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield LocalDatabase(factory)
    await engine.dispose()


def source(message_id: int, *, grouped_id: int | None = None, supported: bool = True):
    return SourceMessage(
        -1001,
        message_id,
        NOW + timedelta(seconds=message_id),
        text=f"message-{message_id}",
        grouped_id=grouped_id,
        supported=supported,
        unsupported_reason=None if supported else "poll is unsupported",
    )


async def add_task(database: LocalDatabase, *, task_id: int | None = None) -> RelayTask:
    async with database.session() as session:
        task = RelayTask(
            id=task_id,
            source_chat_id=-1001 - (task_id or 0),
            source_title="source",
            target_chat_id=-2001 - (task_id or 0),
            target_title="target",
            start_message_id=1,
            normalized_start_message_id=1,
            history_end_message_id=50,
            normalized_end_message_id=50,
            phase=TaskPhase.BACKFILL,
            status=TaskStatus.BACKFILLING,
        )
        session.add(task)
        await session.flush()
        return task


@pytest.mark.asyncio
async def test_media_size_limit_blocks_before_download(tmp_path) -> None:
    class Gateway:
        called = False

        async def download_media_to(self, message, destination, max_bytes):
            self.called = True
            return 0

    gateway = Gateway()
    message = SourceMessage(
        -1001,
        1,
        NOW,
        media=MediaRef("telegram", object(), "video/mp4", 101, []),
    )
    with pytest.raises(ValueError, match="MAX_MEDIA_BYTES"):
        await materialize_batch(
            gateway,
            MessageBatch(1, -1001, [message]),
            tmp_path,
            max_media_bytes=100,
            max_task_snapshot_bytes=1000,
        )
    assert gateway.called is False


@pytest.mark.asyncio
async def test_unified_queue_orders_backfill_before_already_persisted_live(database) -> None:
    task = await add_task(database)
    async with database.session() as session:
        queue = BatchQueueRepository(session)
        live = await queue.enqueue(
            MessageBatch(task.id, task.source_chat_id, [source(100)]), BatchPhase.LIVE
        )
        album = await queue.enqueue(
            MessageBatch(
                task.id,
                task.source_chat_id,
                [source(2, grouped_id=77), source(1, grouped_id=77)],
            ),
            BatchPhase.BACKFILL,
        )
        assert live.source_first_message_id == 100
        assert album.member_message_ids == [1, 2]

    async with database.session() as session:
        head = await BatchQueueRepository(session).head(task.id)
        assert head is not None
        assert head.batch_key == "album:77"
        assert head.member_message_ids == [1, 2]


@pytest.mark.asyncio
async def test_discovered_highwater_and_delivery_cursor_are_independent(database) -> None:
    task = await add_task(database)
    async with database.session() as session:
        queue = BatchQueueRepository(session)
        await queue.enqueue(
            MessageBatch(task.id, task.source_chat_id, [source(100)]), BatchPhase.LIVE
        )
        await queue.enqueue(
            MessageBatch(task.id, task.source_chat_id, [source(1)]), BatchPhase.BACKFILL
        )
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        assert stored is not None
        assert stored.discovered_highwater == 100
        assert stored.delivery_cursor is None
        head = await BatchQueueRepository(session).head(task.id)
        assert head is not None
        await BatchQueueRepository(session).mark_sending(head)
        await BatchQueueRepository(session).mark_success(head, [9001])
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        assert stored is not None
        assert stored.discovered_highwater == 100
        assert stored.delivery_cursor == 1


@pytest.mark.asyncio
async def test_failed_head_blocks_later_batches_until_retry_or_explicit_skip(database) -> None:
    task = await add_task(database)
    async with database.session() as session:
        queue = BatchQueueRepository(session)
        first = await queue.enqueue(
            MessageBatch(task.id, task.source_chat_id, [source(1)]), BatchPhase.BACKFILL
        )
        await queue.enqueue(
            MessageBatch(task.id, task.source_chat_id, [source(2)]), BatchPhase.BACKFILL
        )
        await queue.mark_sending(first)
        await queue.mark_failed(first, code="TEST", detail="final failure")
    async with database.session() as session:
        queue = BatchQueueRepository(session)
        head = await queue.head(task.id)
        assert head is not None and head.id == first.id
        assert head.status is BatchStatus.FAILED
        assert await queue.retry(task.id, first.id) == 1
    async with database.session() as session:
        queue = BatchQueueRepository(session)
        head = await queue.head(task.id)
        assert head is not None and head.status is BatchStatus.QUEUED
        await queue.mark_failed(head, code="TEST", detail="again")
        assert await queue.skip(task.id, head.id) is True
    async with database.session() as session:
        head = await BatchQueueRepository(session).head(task.id)
        assert head is not None and head.source_first_message_id == 2


@pytest.mark.asyncio
async def test_unsupported_message_is_visible_and_blocks(database) -> None:
    task = await add_task(database)
    async with database.session() as session:
        row = await BatchQueueRepository(session).enqueue(
            MessageBatch(task.id, task.source_chat_id, [source(1, supported=False)]),
            BatchPhase.BACKFILL,
        )
        assert row.status is BatchStatus.UNSUPPORTED
        assert row.error_code == "UNSUPPORTED_MESSAGE_TYPE"
        assert row.error_detail == "poll is unsupported"
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        assert stored is not None and stored.blocked_batch_id == row.id


@pytest.mark.asyncio
async def test_restart_turns_unconfirmed_send_into_ambiguous_block(database) -> None:
    task = await add_task(database)
    async with database.session() as session:
        queue = BatchQueueRepository(session)
        row = await queue.enqueue(
            MessageBatch(task.id, task.source_chat_id, [source(1)]), BatchPhase.BACKFILL
        )
        await queue.mark_sending(row)
    async with database.session() as session:
        assert await BatchQueueRepository(session).recover_inflight() == 1
    async with database.session() as session:
        row = await BatchQueueRepository(session).head(task.id)
        assert row is not None
        assert row.status is BatchStatus.AMBIGUOUS
        assert row.error_code == "AMBIGUOUS_SEND_AFTER_RESTART"


def test_random_plan_is_generated_once_and_persisted(monkeypatch) -> None:
    task = RelayTask(
        id=1,
        source_chat_id=-1,
        source_title="s",
        target_chat_id=-2,
        target_title="t",
        start_message_id=1,
        normalized_start_message_id=1,
        live_pacing_mode=HistoryPacingMode.RANDOM_INTERVAL,
        live_random_min_seconds=5,
        live_random_max_seconds=30,
        last_delivery_succeeded_at=NOW,
        status=TaskStatus.RUNNING,
    )
    previous = SimpleNamespace(source_time=NOW - timedelta(minutes=1))
    row = RelayBatch(
        task_id=1,
        source_chat_id=-1,
        batch_key="message:2",
        source_first_message_id=2,
        source_last_message_id=2,
        source_time=NOW + timedelta(minutes=5),
        member_message_ids=[2],
        payload=[],
        phase=BatchPhase.LIVE,
        status=BatchStatus.QUEUED,
        operation_key="relay:1:message:2",
    )
    calls: list[tuple[float, float]] = []

    def draw(minimum: float, maximum: float) -> float:
        calls.append((minimum, maximum))
        return 17.0

    monkeypatch.setattr("relay.scheduler.random.uniform", draw)
    PersistentTaskScheduler._ensure_plan(task, row, previous, NOW + timedelta(minutes=5))
    PersistentTaskScheduler._ensure_plan(task, row, previous, NOW + timedelta(minutes=6))
    assert row.planned_delay_seconds == 17
    assert calls == [(5, 30)]
    assert row.due_at == NOW + timedelta(seconds=17)


def test_utf16_entity_offset_tracks_replacement_after_astral_character() -> None:
    text = "😀abc Z"
    entity = TextEntity("MessageEntityBold", offset=6, length=1)
    replaced, entities = apply_replacements_with_entities(
        text,
        [entity],
        [ReplacementRule(kind=RuleKind.PLAIN, pattern="abc", replacement="x")],
    )
    assert replaced == "😀x Z"
    assert entities == [TextEntity("MessageEntityBold", offset=4, length=1)]


class DraftGateway:
    async def inspect_chat_access(self, chat_id: int) -> ChatAccess:
        return ChatAccess(chat_id, "target", True, True, True)

    async def latest_message_id(self, _chat_id: int) -> int:
        return 20

    async def expand_album_boundary(self, _chat_id: int, message_id: int) -> tuple[int, int]:
        assert message_id == 20
        return 20, 22


@pytest.mark.asyncio
async def test_task_creation_freezes_endpoint_and_expands_both_album_edges(database) -> None:
    source_link = ResolvedMessageLink(-1001, "source", 11, 7, 10, 12)
    async with database.session() as session:
        service = TaskApplicationService(session, DraftGateway())  # type: ignore[arg-type]
        draft = await service.prepare_draft(source_link, -1002, RelayMode.HISTORY_AND_LIVE)
        assert draft.normalized_start_message_id == 10
        assert draft.history_end_message_id == 20
        assert draft.normalized_end_message_id == 22
        task = await service.create(draft, 42)
        assert task.phase is TaskPhase.BACKFILL
        assert task.normalized_end_message_id == 22


@pytest.mark.asyncio
async def test_account_limiter_coordinates_normal_spacing_and_floodwait(monkeypatch) -> None:
    delays: list[float] = []

    clock = [datetime.now(UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr("relay.rate_limit.datetime", Clock)

    async def record_sleep(seconds: float) -> None:
        delays.append(seconds)
        clock[0] += timedelta(seconds=seconds)

    monkeypatch.setattr("relay.rate_limit.asyncio.sleep", record_sleep)
    limiter = AccountRateLimiter(2)
    await limiter.wait()
    await limiter.wait()
    await limiter.flood_wait(10)
    await limiter.wait()
    assert delays[0] > 1.9
    assert delays[1] > 10.9


class PartialAlbumGateway:
    def __init__(self) -> None:
        self.seen: list[list[int]] = []

    async def send_batch(self, _target_chat_id: int, batch: MessageBatch) -> list[int]:
        self.seen.append([message.message_id for message in batch.messages])
        return [9001]


class RecordingNotifier:
    def __init__(self) -> None:
        self.failures: list[str] = []

    async def failure(self, _task_id: int, _batch: MessageBatch, detail: str) -> None:
        self.failures.append(detail)

    async def detection(self, _task_id: int, _hits: object) -> None:
        return None

    async def album_anomaly(self, _task_id: int, _batch: MessageBatch, _detail: str) -> None:
        return None


@pytest.mark.asyncio
async def test_album_target_count_mismatch_is_ambiguous_for_whole_durable_batch(database) -> None:
    task = await add_task(database)
    gateway = PartialAlbumGateway()
    notifier = RecordingNotifier()
    processor = BatchProcessor(
        database,
        gateway,  # type: ignore[arg-type]
        notifier,  # type: ignore[arg-type]
        DetectionPipeline([]),
        SimpleNamespace(max_retry_attempts=1, retry_max_seconds=1, retry_base_seconds=0.1),
    )
    batch = MessageBatch(
        task.id,
        task.source_chat_id,
        [source(1, grouped_id=88), source(2, grouped_id=88)],
    )
    with pytest.raises(AmbiguousDeliveryError, match="target member count mismatch"):
        await processor.deliver(task, batch, [], {}, durable_delivery=True)
    assert gateway.seen == [[1, 2]]
    assert notifier.failures and "DeliveryInvariantError" in notifier.failures[0]
    assert "received_target_ids=[9001]" in notifier.failures[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OSError("receipt lost"), TimeoutError("receipt lost")])
async def test_lost_receipt_blocks_durable_queue_without_a_second_send(database, error) -> None:
    class Gateway:
        calls = 0

        async def send_batch(self, _target, _batch):
            self.calls += 1
            raise error

    task = await add_task(database)
    async with database.session() as session:
        repository = BatchQueueRepository(session)
        first = await repository.enqueue(
            MessageBatch(task.id, task.source_chat_id, [source(1)]), BatchPhase.BACKFILL
        )
        first_id = first.id
        second = await repository.enqueue(
            MessageBatch(task.id, task.source_chat_id, [source(2)]), BatchPhase.BACKFILL
        )
        second_id = second.id
    gateway = Gateway()
    processor = BatchProcessor(
        database,
        gateway,  # type: ignore[arg-type]
        RecordingNotifier(),  # type: ignore[arg-type]
        DetectionPipeline([]),
        SimpleNamespace(max_retry_attempts=5, retry_max_seconds=1, retry_base_seconds=0.1),
    )
    scheduler = PersistentTaskScheduler(database, processor)
    from relay.scheduler import SchedulerResult

    assert await scheduler.run_once(task.id, [], {}) is SchedulerResult.BLOCKED
    assert await scheduler.run_once(task.id, [], {}) is SchedulerResult.BLOCKED
    assert gateway.calls == 1
    async with database.session() as session:
        first = await session.get(RelayBatch, first_id)
        second = await session.get(RelayBatch, second_id)
        assert first.status is BatchStatus.AMBIGUOUS
        assert first.error_code == "AMBIGUOUS_SEND"
        assert second.status is BatchStatus.QUEUED


@pytest.mark.asyncio
async def test_paused_task_never_sends_on_a_scheduler_wakeup(database):
    task = await add_task(database)
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        stored.paused = True
        row = await BatchQueueRepository(session).enqueue(
            MessageBatch(task.id, task.source_chat_id, [source(1)]), BatchPhase.LIVE
        )

    class ShouldNotSend:
        async def deliver(self, *args, **kwargs):
            raise AssertionError("paused task sent")

    from relay.scheduler import SchedulerResult

    scheduler = PersistentTaskScheduler(database, ShouldNotSend())
    assert await scheduler.run_once(task.id, [], {}) is SchedulerResult.BLOCKED
    async with database.session() as session:
        stored = await session.get(RelayBatch, row.id)
        assert stored.status is BatchStatus.QUEUED and stored.attempt_count == 0
