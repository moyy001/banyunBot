from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import EditMessageText
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from relay.domain import (
    AuditIssue,
    AuditReport,
    AuditScope,
    AuditStatus,
    BatchPhase,
    BatchStatus,
    NotificationMode,
    TaskStatus,
)
from relay.models import Base, NotificationProgress, NotificationSetting, RelayBatch, RelayTask
from relay.notification_progress import ProgressPublisher
from relay.notifier import BotNotifier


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


class RecordingBot:
    def __init__(self):
        self.messages = []
        self.edits = []
        self.edit_error = None

    async def send_message(self, chat_id, text, *, message_thread_id=None):
        self.messages.append((chat_id, text, message_thread_id))
        return SimpleNamespace(message_id=100 + len(self.messages))

    async def edit_message_text(self, text, *, chat_id, message_id):
        self.edits.append((chat_id, message_id, text))
        if self.edit_error is not None:
            raise self.edit_error


@pytest.fixture
async def database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'progress.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    database = LocalDatabase(factory)
    async with database.session() as session:
        task = RelayTask(
            source_chat_id=-1001,
            target_chat_id=-1002,
            source_title="来源",
            target_title="接收",
            start_message_id=1,
            normalized_start_message_id=1,
            normalized_end_message_id=20,
            history_end_message_id=20,
            status=TaskStatus.BACKFILLING,
        )
        session.add(task)
        await session.flush()
        session.add(NotificationSetting(task_id=task.id, private_user_id=7))
        database.task_id = task.id
    yield database
    await engine.dispose()


async def wait_rendered(database, key, text):
    async with asyncio.timeout(2):
        while True:
            async with database.session() as session:
                record = await session.get(NotificationProgress, key)
            if record is not None and record.rendered_text == text:
                return record
            await asyncio.sleep(0.005)


def make_notifier(database, bot):
    notifier = BotNotifier(
        bot,
        database,
        private_user_ids=(7,),
        default_mode=NotificationMode.PRIVATE,
        channel_id=None,
    )
    notifier.progress.interval_seconds = 0.03
    return notifier


def batch(task_id, message_id, *, phase=BatchPhase.BACKFILL, status=BatchStatus.SUCCESS):
    return RelayBatch(
        task_id=task_id,
        source_chat_id=-1001,
        batch_key=f"message:{message_id}",
        source_first_message_id=message_id,
        source_last_message_id=message_id,
        source_time=datetime.now(UTC),
        member_message_ids=[message_id],
        payload=[],
        phase=phase,
        status=status,
        target_message_ids=[message_id + 1000],
        operation_key=f"task:{task_id}:message:{message_id}",
    )


@pytest.mark.asyncio
async def test_burst_updates_are_coalesced_and_latest_state_is_not_lost(database, monkeypatch):
    # The burst is a logical interval, not a promise that SQLite writes finish
    # within 40 ms on a busy machine. Advance its clock only after all updates.
    clock = [datetime.now(UTC)]
    monkeypatch.setattr(
        "relay.notification_progress.datetime", SimpleNamespace(now=lambda tz: clock[0])
    )
    bot = RecordingBot()
    publisher = ProgressPublisher(bot, database, interval_seconds=0.04)
    key = (database.task_id, 7, 0)
    try:
        assert await publisher.publish(database.task_id, 7, None, "1 批") == 1
        for text in ("2 批", "3 批", "4 批"):
            assert await publisher.publish(database.task_id, 7, None, text) == 0
        assert len(bot.messages) == 1 and not bot.edits
        clock[0] += timedelta(seconds=0.04)
        record = await wait_rendered(database, key, "4 批")
        assert record.message_id == 101
        assert bot.edits == [(7, 101, "4 批")]
    finally:
        await publisher.close()


@pytest.mark.asyncio
async def test_pending_edit_survives_restart_without_reposting(database):
    bot = RecordingBot()
    first = ProgressPublisher(bot, database, interval_seconds=0.03)
    await first.publish(database.task_id, 7, None, "1 批")
    await first.publish(database.task_id, 7, None, "2 批")
    await first.close()
    second = ProgressPublisher(bot, database, interval_seconds=0.03)
    await second.start()
    record = await wait_rendered(database, (database.task_id, 7, 0), "2 批")
    assert record.message_id == 101
    assert len(bot.messages) == 1
    assert bot.edits == [(7, 101, "2 批")]
    await second.close()


@pytest.mark.asyncio
async def test_private_chat_and_topics_have_separate_durable_messages(database):
    bot = RecordingBot()
    publisher = ProgressPublisher(bot, database)
    for destination, thread in ((7, None), (-10088, 10), (-10088, 20)):
        await publisher.publish(database.task_id, destination, thread, "进度 1")
        await publisher.publish(database.task_id, destination, thread, "进度 2", force=True)
    assert bot.messages == [(7, "进度 1", None), (-10088, "进度 1", 10), (-10088, "进度 1", 20)]
    assert [item[1] for item in bot.edits] == [101, 102, 103]
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(NotificationProgress)) == 3
    await publisher.close()


@pytest.mark.asyncio
async def test_unchanged_state_does_not_call_telegram_again(database):
    bot = RecordingBot()
    publisher = ProgressPublisher(bot, database)
    await publisher.publish(database.task_id, 7, None, "没有新帖")
    await publisher.publish(database.task_id, 7, None, "没有新帖", force=True)
    assert len(bot.messages) == 1 and not bot.edits
    await publisher.close()


@pytest.mark.asyncio
async def test_floodwait_is_persisted_and_does_not_trigger_fallback_send(database):
    bot = RecordingBot()
    publisher = ProgressPublisher(bot, database, interval_seconds=0)
    await publisher.publish(database.task_id, 7, None, "1 批")
    bot.edit_error = TelegramRetryAfter(
        EditMessageText(text="2 批", chat_id=7, message_id=101), "Too Many Requests", retry_after=30
    )
    assert await publisher.publish(database.task_id, 7, None, "2 批", force=True) == 0
    assert await publisher.publish(database.task_id, 7, None, "3 批", force=True) == 0
    assert len(bot.messages) == 1 and len(bot.edits) == 1
    async with database.session() as session:
        record = await session.get(NotificationProgress, (database.task_id, 7, 0))
        assert record.desired_text == "3 批" and record.rendered_text == "1 批"
        assert record.retry_after > datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=20)
    await publisher.close()


@pytest.mark.asyncio
async def test_deleted_progress_message_can_be_replaced_once(database):
    bot = RecordingBot()
    publisher = ProgressPublisher(bot, database, interval_seconds=0)
    await publisher.publish(database.task_id, 7, None, "1 批")
    bot.edit_error = TelegramBadRequest(
        EditMessageText(text="2 批", chat_id=7, message_id=101), "message to edit not found"
    )
    await publisher.publish(database.task_id, 7, None, "2 批")
    assert len(bot.messages) == 2
    async with database.session() as session:
        record = await session.get(NotificationProgress, (database.task_id, 7, 0))
        assert record.message_id == 102 and record.rendered_text == "2 批"
    await publisher.close()


@pytest.mark.asyncio
async def test_network_edit_failure_keeps_original_message_and_defers_retry(database):
    bot = RecordingBot()
    publisher = ProgressPublisher(bot, database, interval_seconds=0)
    await publisher.publish(database.task_id, 7, None, "1 批")
    bot.edit_error = ConnectionError("unavailable")
    assert await publisher.publish(database.task_id, 7, None, "2 批") == 0
    assert len(bot.messages) == 1
    async with database.session() as session:
        record = await session.get(NotificationProgress, (database.task_id, 7, 0))
        assert record.message_id == 101 and record.retry_after is not None
    await publisher.close()


@pytest.mark.asyncio
async def test_saved_disabled_toggles_suppress_progress(database):
    bot = RecordingBot()
    notifier = make_notifier(database, bot)
    async with database.session() as session:
        setting = await session.get(NotificationSetting, database.task_id)
        setting.notify_live_discovered = False
        setting.notify_live_delivered = False
        live = batch(database.task_id, 21, phase=BatchPhase.LIVE)
        session.add(live)
    await notifier.live_discovered(live)
    await notifier.delivered(live)
    assert not bot.messages and not bot.edits
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(NotificationProgress)) == 0
    await notifier.close()


@pytest.mark.asyncio
async def test_unknown_history_total_and_realtime_do_not_claim_percentage(database):
    bot = RecordingBot()
    notifier = make_notifier(database, bot)
    async with database.session() as session:
        task = await session.get(RelayTask, database.task_id)
        task.discovered_highwater = 10
        session.add(batch(database.task_id, 1))
    history_text = await notifier._progress_text(database.task_id, BatchPhase.BACKFILL)
    assert "总批次尚未确定" in history_text and "%" not in history_text
    live_text = await notifier._progress_text(database.task_id, BatchPhase.LIVE)
    assert "按实际数量更新" in live_text and "%" not in live_text
    await notifier.close()


@pytest.mark.asyncio
async def test_history_progress_counts_album_once_and_skips_as_processed(database):
    bot = RecordingBot()
    notifier = make_notifier(database, bot)
    async with database.session() as session:
        task = await session.get(RelayTask, database.task_id)
        task.discovered_highwater = 20
        album = batch(database.task_id, 1)
        album.source_last_message_id = 3
        album.member_message_ids = [1, 2, 3]
        session.add_all(
            [
                album,
                batch(database.task_id, 4, status=BatchStatus.SKIPPED),
                batch(database.task_id, 5, status=BatchStatus.QUEUED),
            ]
        )
    text = await notifier._progress_text(database.task_id, BatchPhase.BACKFILL)
    assert "66%" in text and "已处理：2/3 批" in text
    assert "成功 1 批 · 跳过 1 批 · 待处理 1 批" in text
    await notifier.close()


@pytest.mark.asyncio
async def test_automatic_pass_updates_progress_but_manual_audit_always_replies(database):
    bot = RecordingBot()
    notifier = make_notifier(database, bot)
    task_id = database.task_id
    async with database.session() as session:
        session.add(batch(task_id, 1))
    await notifier.history_complete(task_id, 20)
    await notifier.audit_report(
        AuditReport(task_id, AuditScope.FINAL, AuditStatus.PASSED, 1, 1, (), {})
    )
    assert len(bot.messages) == 1
    assert len(bot.edits) == 1 and "核对：通过" in bot.edits[0][2]
    async with database.session() as session:
        setting = await session.get(NotificationSetting, task_id)
        setting.notify_audit_summary = False
    await notifier.audit_report(
        AuditReport(task_id, AuditScope.MANUAL, AuditStatus.PASSED, 1, 1, (), {})
    )
    assert len(bot.messages) == 2 and "手动总核对" in bot.messages[-1][1]
    await notifier.close()


@pytest.mark.asyncio
async def test_failed_automatic_audit_remains_a_separate_actionable_alert(database):
    bot = RecordingBot()
    notifier = make_notifier(database, bot)
    await notifier.history_complete(database.task_id, 20)
    await notifier.audit_report(
        AuditReport(
            database.task_id,
            AuditScope.INLINE,
            AuditStatus.FAILED,
            1,
            1,
            (AuditIssue("SOURCE_MESSAGES_NOT_QUEUED", AuditStatus.FAILED, "missing=[5]"),),
            {},
        )
    )
    assert len(bot.messages) == 2
    assert "未进入搬运队列的来源帖子" in bot.messages[-1][1]
    assert "❌" in bot.messages[-1][1]
    await notifier.close()
