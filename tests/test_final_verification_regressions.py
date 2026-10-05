from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import select
from test_notification_progress import (
    RecordingBot,
    batch,
    make_notifier,
    wait_rendered,
)
from test_notification_progress import (
    database as database,
)

from relay.domain import (
    BatchPhase,
    DetectionHit,
    NotificationMode,
    RelayMode,
    TaskPhase,
    TaskStatus,
)
from relay.locks import LockRegistry
from relay.models import DetectionEvent, NotificationProgress, NotificationSetting, RelayTask
from relay.notification_progress import ProgressPublisher
from relay.supervisor import RelaySupervisor


async def publish_live(database, notifier, message_id):
    row = batch(database.task_id, message_id, phase=BatchPhase.LIVE)
    async with database.session() as session:
        session.add(row)
    await notifier.delivered(row)


@pytest.mark.asyncio
async def test_turning_off_notification_withdraws_pending_edit_and_can_be_reenabled(database):
    bot = RecordingBot()
    notifier = make_notifier(database, bot)
    notifier.progress.interval_seconds = 0.25
    try:
        await publish_live(database, notifier, 21)
        await publish_live(database, notifier, 22)
        async with database.session() as session:
            setting = await session.get(NotificationSetting, database.task_id)
            setting.notify_live_delivered = False
        await asyncio.sleep(0.3)
        assert len(bot.messages) == 1 and not bot.edits
        async with database.session() as session:
            record = await session.get(NotificationProgress, (database.task_id, 7, 0))
            assert record.desired_text == record.rendered_text
            assert record.message_id == 101
            setting = await session.get(NotificationSetting, database.task_id)
            setting.notify_live_delivered = True
        await publish_live(database, notifier, 23)
        assert len(bot.messages) == 1
        assert bot.edits[-1][:2] == (7, 101) and "成功 3 批" in bot.edits[-1][2]
    finally:
        await notifier.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["recipient", "topic"])
async def test_pending_edit_is_not_delivered_to_a_replaced_recipient_or_topic(database, changed):
    bot = RecordingBot()
    notifier = make_notifier(database, bot)
    notifier.progress.interval_seconds = 0.25
    if changed == "topic":
        async with database.session() as session:
            setting = await session.get(NotificationSetting, database.task_id)
            setting.mode = NotificationMode.CHANNEL
            setting.channel_id = -10088
            setting.message_thread_id = 3
    try:
        await publish_live(database, notifier, 21)
        await publish_live(database, notifier, 22)
        async with database.session() as session:
            setting = await session.get(NotificationSetting, database.task_id)
            if changed == "recipient":
                setting.private_user_id = 8
            else:
                setting.message_thread_id = 4
        await asyncio.sleep(0.3)
        assert len(bot.messages) == 1 and not bot.edits
        await publish_live(database, notifier, 23)
        assert len(bot.messages) == 2
        assert bot.messages[-1][0] == (8 if changed == "recipient" else -10088)
        assert bot.messages[-1][2] == (None if changed == "recipient" else 4)
    finally:
        await notifier.close()


@pytest.mark.asyncio
async def test_start_withdraws_disabled_pending_edit_without_starting_retry_worker(database):
    bot = RecordingBot()
    first = make_notifier(database, bot)
    first.progress.interval_seconds = 300
    await publish_live(database, first, 21)
    await publish_live(database, first, 22)
    await first.close()
    async with database.session() as session:
        setting = await session.get(NotificationSetting, database.task_id)
        setting.notify_live_delivered = False
    second = make_notifier(database, bot)
    try:
        await second.start()
        assert not second.progress._workers and not bot.edits
        async with database.session() as session:
            record = await session.get(NotificationProgress, (database.task_id, 7, 0))
            assert record.desired_text == record.rendered_text
            assert record.message_id == 101
            setting = await session.get(NotificationSetting, database.task_id)
            setting.notify_live_delivered = True
        await publish_live(database, second, 23)
        text = await second._progress_text(database.task_id, BatchPhase.LIVE)
        record = await wait_rendered(database, (database.task_id, 7, 0), text)
        assert record.message_id == 101 and len(bot.messages) == 1
    finally:
        await second.close()


@pytest.mark.asyncio
async def test_legacy_pending_progress_checks_current_destination_after_restart(database):
    bot = RecordingBot()
    first = ProgressPublisher(bot, database, interval_seconds=300)
    await first.publish(database.task_id, 7, None, "旧接收人的已发送进度")
    await first.publish(database.task_id, 7, None, "不能发送到旧接收人的待更新进度")
    await first.close()
    async with database.session() as session:
        setting = await session.get(NotificationSetting, database.task_id)
        setting.private_user_id = 8
    second = make_notifier(database, bot)
    try:
        await second.start()
        assert not second.progress._workers and not bot.edits
        async with database.session() as session:
            record = await session.get(NotificationProgress, (database.task_id, 7, 0))
            assert record.desired_text == record.rendered_text
    finally:
        await second.close()


@pytest.mark.asyncio
async def test_unsent_progress_is_removed_when_its_destination_is_disabled(database):
    async with database.session() as session:
        session.add(
            NotificationProgress(
                task_id=database.task_id,
                destination_id=7,
                message_thread_id=0,
                desired_text="尚未发送的历史进度",
                event="history_progress",
            )
        )
        setting = await session.get(NotificationSetting, database.task_id)
        setting.notify_history_progress = False
    bot = RecordingBot()
    notifier = make_notifier(database, bot)
    try:
        await notifier.start()
        assert not notifier.progress._workers and not bot.messages
        async with database.session() as session:
            assert await session.get(NotificationProgress, (database.task_id, 7, 0)) is None
    finally:
        await notifier.close()


@pytest.mark.asyncio
async def test_history_finalization_after_manual_pause_does_not_claim_live_listening(database):
    bot = RecordingBot()
    notifier = make_notifier(database, bot)
    async with database.session() as session:
        task = await session.get(RelayTask, database.task_id)
        task.relay_mode = RelayMode.HISTORY_AND_LIVE
        task.paused = True
        task.status = TaskStatus.PAUSED
    try:
        await notifier.history_complete(database.task_id, 20)
        text = bot.messages[-1][1]
        assert "历史完成，任务已暂停" in text
        assert "继续实时监听" not in text
    finally:
        await notifier.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [TaskStatus.BACKFILLING, TaskStatus.RUNNING, TaskStatus.ERROR])
async def test_late_bootstrap_state_write_cannot_override_paused_task(database, status):
    async with database.session() as session:
        task = await session.get(RelayTask, database.task_id)
        task.paused = True
        task.status = TaskStatus.PAUSED
        task.phase = TaskPhase.LIVE
        task.high_water_message_id = 20
        task.discovered_highwater = 20
    supervisor = RelaySupervisor(database, None, None, None, LockRegistry(), max_task_concurrency=1)
    await supervisor._set_task_state(database.task_id, status, 99, TaskPhase.BACKFILL)
    async with database.session() as session:
        task = await session.get(RelayTask, database.task_id)
        assert task.paused and task.status is TaskStatus.PAUSED
        assert task.phase is TaskPhase.LIVE
        assert task.high_water_message_id == task.discovered_highwater == 20


async def seed_detection(database, hit, **overrides):
    fields = {
        "task_id": database.task_id,
        "source_chat_id": -1001,
        "source_message_id": hit.message_id,
        "detector": hit.detector,
        "rule": hit.rule,
        "detail": hit.detail,
    }
    fields.update(overrides)
    async with database.session() as session:
        event = DetectionEvent(**fields)
        session.add(event)
        await session.flush()
        return event.id


class SelectiveBot(RecordingBot):
    def __init__(self, failures):
        super().__init__()
        self.failures = failures

    async def send_message(self, chat_id, text, *, message_thread_id=None):
        if chat_id in self.failures:
            raise ConnectionError("destination unavailable")
        return await super().send_message(chat_id, text, message_thread_id=message_thread_id)


@pytest.mark.asyncio
async def test_detection_marks_only_exact_matches_when_at_least_one_destination_succeeds(database):
    hit = DetectionHit("qr", "测试规则", "https://example.test/?a=<字>", 21)
    match_id = await seed_detection(database, hit)
    # Each identifying field, including task ownership, must constrain the update.
    other_ids = [
        await seed_detection(database, replace(hit, message_id=22)),
        await seed_detection(database, replace(hit, detector="ocr")),
        await seed_detection(database, replace(hit, rule="另一规则")),
        await seed_detection(database, replace(hit, detail="另一详情")),
    ]
    async with database.session() as session:
        task = RelayTask(
            source_chat_id=-1003,
            source_title="另一来源",
            target_chat_id=-1004,
            target_title="另一接收",
            start_message_id=1,
            normalized_start_message_id=1,
        )
        session.add(task)
        await session.flush()
        other_task_id = task.id
        setting = await session.get(NotificationSetting, database.task_id)
        setting.mode = NotificationMode.BOTH
        setting.channel_id = -10088
    other_ids.append(await seed_detection(database, hit, task_id=other_task_id))
    bot = SelectiveBot({-10088})
    notifier = make_notifier(database, bot)
    await notifier.detection(database.task_id, [hit])
    assert len(bot.messages) == 1
    assert "二维码" in bot.messages[0][1] and hit.detail in bot.messages[0][1]
    async with database.session() as session:
        rows = list(await session.scalars(select(DetectionEvent)))
        assert {row.id for row in rows if row.notification_sent} == {match_id}
        assert {row.id for row in rows if not row.notification_sent} == set(other_ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["disabled", "no_destination", "all_failed"])
async def test_detection_keeps_unsent_evidence_when_no_notification_succeeds(database, delivery):
    hit = DetectionHit("logo", "样本", "命中", 21)
    match_id = await seed_detection(database, hit)
    async with database.session() as session:
        setting = await session.get(NotificationSetting, database.task_id)
        if delivery == "disabled":
            setting.notify_detection = False
        elif delivery == "no_destination":
            setting.mode = NotificationMode.CHANNEL
            setting.channel_id = None
    bot = SelectiveBot({7} if delivery == "all_failed" else set())
    notifier = make_notifier(database, bot)
    if delivery == "all_failed":
        with pytest.raises(RuntimeError, match="all notification destinations failed"):
            await notifier.detection(database.task_id, [hit])
    else:
        await notifier.detection(database.task_id, [hit])
    assert not bot.messages
    async with database.session() as session:
        event = await session.get(DetectionEvent, match_id)
        assert not event.notification_sent
