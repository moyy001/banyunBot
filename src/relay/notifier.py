from __future__ import annotations

from collections.abc import Sequence

import structlog
from aiogram import Bot
from sqlalchemy import func, select

from relay.db import Database
from relay.domain import (
    AuditReport,
    AuditScope,
    AuditStatus,
    BatchPhase,
    BatchStatus,
    DetectionHit,
    MessageBatch,
    NotificationMode,
)
from relay.models import NotificationSetting, RelayBatch, RelayTask

log = structlog.get_logger()


class BotNotifier:
    """Task-scoped notifications whose failures never change relay delivery state."""

    def __init__(
        self,
        bot: Bot,
        database: Database,
        *,
        private_user_ids: Sequence[int],
        default_mode: NotificationMode,
        channel_id: int | None,
    ) -> None:
        self.bot = bot
        self.database = database
        self.private_user_ids = private_user_ids
        self.default_mode = default_mode
        self.channel_id = channel_id

    async def detection(self, task_id: int, hits: Sequence[DetectionHit]) -> None:
        lines = [f"⚠️ 图片检测命中 · 任务 #{task_id}"]
        lines.extend(
            f"• 消息 {hit.message_id} / {hit.detector} / {hit.rule}: {hit.detail}" for hit in hits
        )
        await self._send(task_id, "\n".join(lines), "detection")

    async def failure(self, task_id: int, batch: MessageBatch, detail: str) -> None:
        await self._send(
            task_id,
            f"❌ 搬运失败 · 任务 #{task_id}\n"
            f"来源消息：{batch.first_message_id}-{batch.last_message_id}\n"
            f"详情：{detail[:3000]}",
            "failure",
        )

    async def album_anomaly(self, task_id: int, batch: MessageBatch, detail: str) -> None:
        await self._send(
            task_id,
            f"⚠️ 相册校验异常 · 任务 #{task_id}\n"
            f"来源消息：{batch.first_message_id}-{batch.last_message_id}\n{detail[:3000]}",
            "album_anomaly",
        )

    async def live_discovered(self, batch: RelayBatch) -> int:
        task = await self._task(batch.task_id)
        source = task.source_title if task is not None else str(batch.source_chat_id)
        return await self._send(
            batch.task_id,
            f"🆕 来源频道发现新帖 · 任务 #{batch.task_id}\n"
            f"来源：{source}\n"
            f"消息：{batch.source_first_message_id}-{batch.source_last_message_id}\n"
            "状态：已进入持久化队列，等待搬运",
            "live_discovered",
        )

    async def delivered(self, batch: RelayBatch) -> int:
        task = await self._task(batch.task_id)
        source = task.source_title if task is not None else str(batch.source_chat_id)
        target = task.target_title if task is not None else "目标频道"
        target_ids = ", ".join(str(item) for item in (batch.target_message_ids or [])) or "-"
        if BatchPhase(batch.phase) is BatchPhase.LIVE:
            return await self._send(
                batch.task_id,
                f"✅ 实时搬运已发布 · 任务 #{batch.task_id}\n"
                f"{source} → {target}\n"
                f"来源消息：{batch.source_first_message_id}-{batch.source_last_message_id}\n"
                f"目标消息：{target_ids}",
                "live_delivered",
            )

        setting = await self._setting(batch.task_id)
        every = max(1, int(getattr(setting, "history_digest_every", 20)))
        success_batches, blocking_batches = await self._batch_counts(batch.task_id)
        if success_batches % every:
            return 0
        end = task.normalized_end_message_id if task is not None else None
        return await self._send(
            batch.task_id,
            f"📚 历史搬运核对 · 任务 #{batch.task_id}\n"
            f"{source} → {target}\n"
            f"已送达批次：{success_batches}\n"
            f"本批来源：{batch.source_first_message_id}-{batch.source_last_message_id}\n"
            f"历史游标：{batch.source_last_message_id}/{end or '-'}\n"
            f"阻塞批次：{blocking_batches}",
            "history_progress",
        )

    async def history_complete(self, task_id: int, high_water: int) -> int:
        task = await self._task(task_id)
        success_batches, blocking_batches = await self._batch_counts(task_id)
        source = task.source_title if task is not None else "来源频道"
        target = task.target_title if task is not None else "目标频道"
        is_history_only = bool(task is not None and task.paused)
        return await self._send(
            task_id,
            f"🏁 历史消息核对完成 · 任务 #{task_id}\n"
            f"{source} → {target}\n"
            f"历史终点：{high_water}\n"
            f"成功批次：{success_batches}\n"
            f"阻塞批次：{blocking_batches}\n"
            f"后续状态：{'历史任务已完成' if is_history_only else '进入实时监听'}",
            "history_complete",
        )

    async def audit_report(self, report: AuditReport) -> int:
        if report.scope is AuditScope.INLINE and report.status is AuditStatus.PASSED:
            return 0
        icon = {
            AuditStatus.PASSED: "✅",
            AuditStatus.WARNING: "⚠️",
            AuditStatus.FAILED: "❌",
        }[report.status]
        scope = {
            AuditScope.INLINE: "发送后即时核对",
            AuditScope.FINAL: "历史完成总核对",
            AuditScope.MANUAL: "手动总核对",
        }[report.scope]
        lines = [
            f"{icon} 搬运核对 · 任务 #{report.task_id}",
            f"范围：{scope}",
            f"结果：{report.status.value}",
            f"已核对：{report.checked_batches} 批 / {report.checked_messages} 条来源消息",
        ]
        if report.issues:
            lines.append(f"问题数：{len(report.issues)}")
            lines.extend(f"• {issue.code}: {issue.detail[:400]}" for issue in report.issues[:8])
            if len(report.issues) > 8:
                lines.append(f"• 其余 {len(report.issues) - 8} 项已写入数据库核对记录")
        else:
            lines.append("数量、顺序、时间间隔、目标存在性和相册结构均通过。")
        event = "audit_summary" if report.status is AuditStatus.PASSED else "audit_anomaly"
        return await self._send(report.task_id, "\n".join(lines), event)

    async def test(self, task_id: int | None = None) -> None:
        await self._send(task_id, "✅ Telegram Relay 测试提醒成功", "test")

    async def bind_chat(
        self, task_id: int, chat_id: int, message_thread_id: int | None = None
    ) -> bool:
        async with self.database.session() as session:
            setting = await session.get(NotificationSetting, task_id)
            if setting is None:
                return False
            setting.channel_id = chat_id
            setting.message_thread_id = message_thread_id
            setting.mode = NotificationMode.BOTH
        return True

    async def _task(self, task_id: int) -> RelayTask | None:
        async with self.database.session() as session:
            return await session.get(RelayTask, task_id)

    async def _setting(self, task_id: int) -> NotificationSetting | None:
        async with self.database.session() as session:
            return await session.get(NotificationSetting, task_id)

    async def _batch_counts(self, task_id: int) -> tuple[int, int]:
        async with self.database.session() as session:
            success = int(
                await session.scalar(
                    select(func.count())
                    .select_from(RelayBatch)
                    .where(
                        RelayBatch.task_id == task_id,
                        RelayBatch.phase == BatchPhase.BACKFILL,
                        RelayBatch.status == BatchStatus.SUCCESS,
                    )
                )
                or 0
            )
            blocking = int(
                await session.scalar(
                    select(func.count())
                    .select_from(RelayBatch)
                    .where(
                        RelayBatch.task_id == task_id,
                        RelayBatch.status.in_(
                            [
                                BatchStatus.FAILED,
                                BatchStatus.AMBIGUOUS,
                                BatchStatus.UNSUPPORTED,
                            ]
                        ),
                    )
                )
                or 0
            )
        return success, blocking

    async def _send(self, task_id: int | None, text: str, event: str) -> int:
        setting: NotificationSetting | None = None
        if task_id is not None:
            setting = await self._setting(task_id)

        if setting is not None:
            toggle = {
                "detection": "notify_detection",
                "failure": "notify_failure",
                "album_anomaly": "notify_album_anomaly",
                "history_progress": "notify_history_progress",
                "history_complete": "notify_history_complete",
                "live_discovered": "notify_live_discovered",
                "live_delivered": "notify_live_delivered",
                "audit_anomaly": "notify_audit_anomaly",
                "audit_summary": "notify_audit_summary",
            }.get(event)
            if toggle is not None and not bool(getattr(setting, toggle, True)):
                return 0
            mode = NotificationMode(setting.mode)
            private_ids = (
                [setting.private_user_id]
                if setting.private_user_id is not None
                else list(self.private_user_ids)
            )
            channel_id = setting.channel_id
            message_thread_id = getattr(setting, "message_thread_id", None)
        else:
            mode = self.default_mode
            private_ids = list(self.private_user_ids)
            channel_id = self.channel_id
            message_thread_id = None

        destinations: list[tuple[int, int | None]] = []
        if mode in (NotificationMode.PRIVATE, NotificationMode.BOTH):
            destinations.extend((item, None) for item in private_ids)
        if mode in (NotificationMode.CHANNEL, NotificationMode.BOTH) and channel_id:
            destinations.append((channel_id, message_thread_id))

        sent = 0
        failures: list[str] = []
        for destination, thread_id in dict.fromkeys(destinations):
            try:
                if thread_id is None:
                    await self.bot.send_message(destination, text)
                else:
                    await self.bot.send_message(destination, text, message_thread_id=thread_id)
                sent += 1
            except Exception as exc:
                failures.append(f"{destination}:{type(exc).__name__}")
                await log.aerror(
                    "notification_destination_failed",
                    task_id=task_id,
                    event=event,
                    destination=destination,
                    error=type(exc).__name__,
                )
        if failures and sent == 0:
            raise RuntimeError("all notification destinations failed: " + ", ".join(failures))
        return sent
