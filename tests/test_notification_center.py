from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from relay.domain import (
    AuditIssue,
    AuditReport,
    AuditScope,
    AuditStatus,
    BatchPhase,
    BatchStatus,
    MessageBatch,
    NotificationMode,
    SourceMessage,
    TaskStatus,
)
from relay.models import Base, NotificationSetting, RelayBatch, RelayTask
from relay.notifier import BotNotifier
from relay.queueing import BatchQueueRepository
from relay.scheduler import PersistentTaskScheduler, SchedulerResult

NOW = datetime(2026, 9, 1, 8, 0, tzinfo=UTC)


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


class RecordingBot:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str, int | None]] = []
        self.edits: list[tuple[int, int, str]] = []

    async def send_message(
        self, destination: int, text: str, *, message_thread_id: int | None = None
    ) -> SimpleNamespace:
        self.messages.append((destination, text, message_thread_id))
        return SimpleNamespace(message_id=len(self.messages))

    async def edit_message_text(self, text: str, *, chat_id: int, message_id: int) -> None:
        self.edits.append((chat_id, message_id, text))


@pytest.fixture
async def database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'notifications.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield LocalDatabase(factory)
    await engine.dispose()


async def create_task(database: LocalDatabase) -> RelayTask:
    async with database.session() as session:
        task = RelayTask(
            source_chat_id=-1001,
            source_title="来源频道",
            target_chat_id=-2001,
            target_title="目标频道",
            start_message_id=1,
            normalized_start_message_id=1,
            normalized_end_message_id=20,
            history_end_message_id=20,
            status=TaskStatus.BACKFILLING,
        )
        session.add(task)
        await session.flush()
        session.add(
            NotificationSetting(
                task_id=task.id,
                mode=NotificationMode.PRIVATE,
                private_user_id=7,
                notify_live_discovered=True,
                history_digest_every=2,
            )
        )
        await session.flush()
        return task


def row(task_id: int, message_id: int, phase: BatchPhase) -> RelayBatch:
    return RelayBatch(
        task_id=task_id,
        source_chat_id=-1001,
        batch_key=f"message:{message_id}",
        source_first_message_id=message_id,
        source_last_message_id=message_id,
        source_time=NOW + timedelta(seconds=message_id),
        member_message_ids=[message_id],
        payload=[],
        phase=phase,
        status=BatchStatus.SUCCESS,
        target_message_ids=[message_id + 1000],
        operation_key=f"task:{task_id}:message:{message_id}",
    )


@pytest.mark.asyncio
async def test_history_live_and_completion_reuse_one_progress_message(database) -> None:
    task = await create_task(database)
    async with database.session() as session:
        first = row(task.id, 1, BatchPhase.BACKFILL)
        second = row(task.id, 2, BatchPhase.BACKFILL)
        live = row(task.id, 21, BatchPhase.LIVE)
        session.add_all([first, second, live])
        await session.flush()

    bot = RecordingBot()
    notifier = BotNotifier(
        bot,
        database,
        private_user_ids=(9,),
        default_mode=NotificationMode.PRIVATE,
        channel_id=None,
    )
    await notifier.live_discovered(live)
    await notifier.delivered(live)
    await notifier.delivered(second)
    await notifier.history_complete(task.id, 20)

    assert len(bot.messages) == 1
    assert "实时搬运：监听中" in bot.messages[0][1]
    assert len(bot.edits) == 1
    assert bot.edits[0][:2] == (7, 1)
    assert "▰▰▰▰▰▰▰▰▰▰ 100%" in bot.edits[0][2]
    assert "成功 2 批" in bot.edits[0][2]
    assert "历史完成，继续实时监听" in bot.edits[0][2]
    assert all(destination == 7 for destination, _, _ in bot.messages)
    await notifier.close()


class SuccessfulProcessor:
    async def deliver(self, *_args, **_kwargs):
        return [9001]


class FailingNotifier:
    async def delivered(self, _batch: RelayBatch) -> None:
        raise RuntimeError("bot API unavailable")


class FailedAuditReconciler:
    async def audit_batch(self, batch_id: int) -> AuditReport:
        return AuditReport(
            task_id=1,
            scope=AuditScope.INLINE,
            status=AuditStatus.FAILED,
            checked_batches=1,
            checked_messages=1,
            issues=(
                AuditIssue(
                    "MEDIA_SEQUENCE_MISMATCH",
                    AuditStatus.FAILED,
                    "expected=2 actual=1",
                    batch_id,
                ),
            ),
            metrics={},
        )


@pytest.mark.asyncio
async def test_notification_failure_never_rolls_back_successful_relay(database) -> None:
    task = await create_task(database)
    source = SourceMessage(-1001, 5, NOW, text="hello")
    async with database.session() as session:
        queued = await BatchQueueRepository(session).enqueue(
            MessageBatch(task.id, -1001, [source]), BatchPhase.LIVE
        )
        batch_id = queued.id

    scheduler = PersistentTaskScheduler(database, SuccessfulProcessor(), FailingNotifier())
    result = await scheduler.run_once(task.id, [], {})
    assert result is SchedulerResult.SENT

    async with database.session() as session:
        stored = await session.get(RelayBatch, batch_id)
        assert stored is not None
        assert stored.status is BatchStatus.SUCCESS
        assert stored.target_message_ids == [9001]
        assert stored.notified_delivered_at is None


@pytest.mark.asyncio
async def test_any_failed_readback_audit_pauses_following_delivery(database) -> None:
    task = await create_task(database)
    source = SourceMessage(-1001, 6, NOW, text="😀")
    async with database.session() as session:
        queued = await BatchQueueRepository(session).enqueue(
            MessageBatch(task.id, -1001, [source]), BatchPhase.LIVE
        )

    scheduler = PersistentTaskScheduler(
        database,
        SuccessfulProcessor(),
        reconciler=FailedAuditReconciler(),
    )
    result = await scheduler.run_once(task.id, [], {})

    assert result is SchedulerResult.BLOCKED
    async with database.session() as session:
        stored_task = await session.get(RelayTask, task.id)
        assert stored_task is not None
        assert stored_task.paused is True
        assert stored_task.status is TaskStatus.PAUSED
        assert stored_task.blocked_batch_id == queued.id
