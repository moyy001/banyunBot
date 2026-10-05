from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from relay.domain import AuditIssue, AuditReport, AuditScope, AuditStatus, NotificationMode
from relay.notifier import BotNotifier


class FakeBot:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str]] = []
        self.thread_ids: list[int | None] = []

    async def send_message(
        self, destination: int, text: str, *, message_thread_id: int | None = None
    ) -> None:
        self.messages.append((destination, text))
        self.thread_ids.append(message_thread_id)


class FakeSession:
    def __init__(self, setting) -> None:
        self.setting = setting

    async def get(self, _model, _key):
        return self.setting


class FakeDatabase:
    def __init__(self, setting) -> None:
        self.setting = setting

    @asynccontextmanager
    async def session(self):
        yield FakeSession(self.setting)


def setting(**overrides):
    values = {
        "mode": NotificationMode.BOTH,
        "private_user_id": 42,
        "channel_id": -10077,
        "notify_detection": True,
        "notify_failure": True,
        "notify_album_anomaly": True,
        "notify_history_progress": True,
        "notify_history_complete": True,
        "notify_live_discovered": True,
        "notify_live_delivered": True,
        "history_digest_every": 20,
        "message_thread_id": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_per_task_both_mode_sends_to_private_and_channel() -> None:
    bot = FakeBot()
    notifier = BotNotifier(
        bot,
        FakeDatabase(setting()),
        private_user_ids=(1,),
        default_mode=NotificationMode.PRIVATE,
        channel_id=None,
    )
    await notifier.test(99)
    assert [destination for destination, _ in bot.messages] == [42, -10077]


@pytest.mark.asyncio
async def test_disabled_detection_notification_is_suppressed() -> None:
    bot = FakeBot()
    notifier = BotNotifier(
        bot,
        FakeDatabase(setting(notify_detection=False)),
        private_user_ids=(1,),
        default_mode=NotificationMode.PRIVATE,
        channel_id=None,
    )
    await notifier._send(99, "hit", "detection")
    assert bot.messages == []


@pytest.mark.asyncio
async def test_global_fallback_deduplicates_destination() -> None:
    bot = FakeBot()
    notifier = BotNotifier(
        bot,
        FakeDatabase(None),
        private_user_ids=(42, 42),
        default_mode=NotificationMode.BOTH,
        channel_id=42,
    )
    await notifier.test(None)
    assert len(bot.messages) == 1


@pytest.mark.asyncio
async def test_group_topic_is_used_only_for_group_destination() -> None:
    bot = FakeBot()
    notifier = BotNotifier(
        bot,
        FakeDatabase(setting(message_thread_id=321)),
        private_user_ids=(1,),
        default_mode=NotificationMode.PRIVATE,
        channel_id=None,
    )
    await notifier.test(99)
    assert [destination for destination, _ in bot.messages] == [42, -10077]
    assert bot.thread_ids == [None, 321]


@pytest.mark.asyncio
async def test_disabled_live_delivery_notification_is_suppressed() -> None:
    bot = FakeBot()
    notifier = BotNotifier(
        bot,
        FakeDatabase(setting(notify_live_delivered=False)),
        private_user_ids=(1,),
        default_mode=NotificationMode.PRIVATE,
        channel_id=None,
    )
    await notifier._send(99, "delivered", "live_delivered")
    assert bot.messages == []


@pytest.mark.asyncio
async def test_bind_chat_enables_private_and_group_mode() -> None:
    current = setting(mode=NotificationMode.PRIVATE, channel_id=None)
    notifier = BotNotifier(
        FakeBot(),
        FakeDatabase(current),
        private_user_ids=(1,),
        default_mode=NotificationMode.PRIVATE,
        channel_id=None,
    )
    assert await notifier.bind_chat(99, -10088, 77)
    assert current.mode is NotificationMode.BOTH
    assert current.channel_id == -10088
    assert current.message_thread_id == 77


@pytest.mark.asyncio
async def test_audit_notification_uses_chinese_without_changing_report() -> None:
    bot = FakeBot()
    notifier = BotNotifier(
        bot,
        FakeDatabase(None),
        private_user_ids=(42,),
        default_mode=NotificationMode.PRIVATE,
        channel_id=None,
    )
    report = AuditReport(
        3,
        AuditScope.FINAL,
        AuditStatus.FAILED,
        44,
        51,
        (
            AuditIssue("SOURCE_MESSAGES_NOT_QUEUED", AuditStatus.FAILED, "missing=[140]"),
            AuditIssue("SKIPPED_BATCHES_PRESENT", AuditStatus.WARNING, "batch_ids=[33]"),
            AuditIssue(
                "TIME_INTERVAL_LATE",
                AuditStatus.WARNING,
                "previous_batch=38 expected=6.000s actual=314.000s tolerance=10.000s",
                39,
            ),
        ),
        {},
    )
    assert await notifier.audit_report(report) == 1
    text = bot.messages[0][1]
    assert "结果：未通过" in text
    assert "未进入搬运队列的来源帖子" in text and "[140]" in text
    assert "主动跳过的批次" in text and "[33]" in text
    assert "发送间隔超出预期（批次 #39）" in text
    assert "实际间隔 314 秒" in text
    assert "允许偏差 10 秒" in text
    assert not any(issue.code in text for issue in report.issues)
    assert "failed" not in text and "missing=" not in text
    assert report.issues[0].detail == "missing=[140]"
