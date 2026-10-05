from __future__ import annotations

from collections.abc import Sequence

import structlog
from aiogram import Bot
from sqlalchemy import and_, func, or_, select, update

from relay.audit_labels import (
    audit_issue_detail_label,
    audit_issue_label,
    audit_scope_label,
    audit_status_label,
)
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
    RelayMode,
    TaskStatus,
)
from relay.models import DetectionEvent, NotificationSetting, RelayBatch, RelayTask
from relay.notification_progress import ProgressPublisher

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
        self.progress = ProgressPublisher(bot, database, allowed=self._progress_allowed)

    async def start(self) -> None:
        await self.progress.start()

    async def close(self) -> None:
        await self.progress.close()

    async def task_state(self, task_id: int) -> int:
        task = await self._task(task_id)
        if task is None:
            return 0
        phase = (
            BatchPhase.BACKFILL
            if RelayMode(task.relay_mode) is RelayMode.HISTORY_ONLY
            else BatchPhase.LIVE
        )
        return await self._progress(
            task_id,
            await self._progress_text(task_id, phase),
            "history_progress" if phase is BatchPhase.BACKFILL else "live_delivered",
        )

    async def blocked(self, batch: RelayBatch) -> int:
        next_step = (
            "请在授权管理续期、启用授权或增加额度，然后手动恢复当前绑定。"
            if batch.error_code == "AUTHORIZATION_BLOCKED"
            else "请在当前绑定修正内容设置或处理异常，再补搬当前批次。"
        )
        return await self._send(
            batch.task_id,
            f"❗ 搬运需要处理 · 任务 #{batch.task_id}\n"
            f"批次：#{batch.id}（来源帖子 {batch.source_first_message_id}"
            f"-{batch.source_last_message_id}）\n"
            f"原因：{(batch.error_detail or '当前批次无法继续')[:2000]}\n{next_step}",
            "failure",
        )

    async def detection(self, task_id: int, hits: Sequence[DetectionHit]) -> None:
        if not hits:
            return
        labels = {"qr": "二维码", "logo": "Logo", "ocr": "文字识别"}
        lines = [f"⚠️ 图片检测命中 · 任务 #{task_id}"]
        lines.extend(
            f"• 消息 {hit.message_id} / {labels.get(hit.detector, hit.detector)} / "
            f"{hit.rule}: {hit.detail}"
            for hit in hits
        )
        sent = await self._send(task_id, "\n".join(lines), "detection")
        if sent:
            matches = [
                and_(
                    DetectionEvent.source_message_id == hit.message_id,
                    DetectionEvent.detector == hit.detector,
                    DetectionEvent.rule == hit.rule,
                    DetectionEvent.detail == hit.detail,
                )
                for hit in hits
            ]
            async with self.database.session() as session:
                await session.execute(
                    update(DetectionEvent)
                    .where(
                        DetectionEvent.task_id == task_id,
                        DetectionEvent.notification_sent.is_(False),
                        or_(*matches),
                    )
                    .values(notification_sent=True)
                )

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
        return await self._progress(
            batch.task_id,
            await self._progress_text(batch.task_id, BatchPhase.LIVE),
            "live_discovered",
        )

    async def delivered(self, batch: RelayBatch) -> int:
        if BatchPhase(batch.phase) is BatchPhase.LIVE:
            return await self._progress(
                batch.task_id,
                await self._progress_text(batch.task_id, BatchPhase.LIVE),
                "live_delivered",
            )

        setting = await self._setting(batch.task_id)
        every = max(1, int(getattr(setting, "history_digest_every", 20)))
        success_batches, _ = await self._batch_counts(batch.task_id)
        if success_batches != 1 and success_batches % every:
            return 0
        return await self._progress(
            batch.task_id,
            await self._progress_text(batch.task_id, BatchPhase.BACKFILL),
            "history_progress",
        )

    async def history_complete(self, task_id: int, high_water: int) -> int:
        return await self._progress(
            task_id,
            await self._progress_text(task_id, BatchPhase.BACKFILL, completed=True),
            "history_complete",
            force=True,
        )

    async def audit_report(self, report: AuditReport) -> int:
        if report.scope is AuditScope.INLINE and report.status is AuditStatus.PASSED:
            return 0
        icon = {
            AuditStatus.PASSED: "✅",
            AuditStatus.WARNING: "⚠️",
            AuditStatus.FAILED: "❌",
        }[report.status]
        scope = audit_scope_label(report.scope)
        lines = [
            f"{icon} 搬运核对 · 任务 #{report.task_id}",
            f"范围：{scope}",
            f"结果：{audit_status_label(report.status)}",
            f"已核对：{report.checked_batches} 批 / {report.checked_messages} 条来源消息",
        ]
        if report.issues:
            lines.append(f"问题数：{len(report.issues)}")
            for issue in report.issues[:8]:
                batch = f"（批次 #{issue.batch_id}）" if issue.batch_id is not None else ""
                lines.append(
                    f"• {audit_issue_label(issue.code)}{batch}："
                    f"{audit_issue_detail_label(issue.code, issue.detail)[:400]}"
                )
            if len(report.issues) > 8:
                lines.append(f"• 其余 {len(report.issues) - 8} 项已写入数据库核对记录")
        else:
            lines.append("数量、顺序、时间间隔、目标存在性和相册结构均通过。")
        if report.scope is AuditScope.MANUAL:
            # The user explicitly requested this result, even when automatic summaries are off.
            return await self._send(report.task_id, "\n".join(lines), "manual_audit")
        event = "audit_summary" if report.status is AuditStatus.PASSED else "audit_anomaly"
        if report.status is AuditStatus.FAILED:
            return await self._send(report.task_id, "\n".join(lines), event)
        progress_text = await self._progress_text(
            report.task_id,
            BatchPhase.BACKFILL if report.scope is AuditScope.FINAL else BatchPhase.LIVE,
            completed=report.scope is AuditScope.FINAL,
        )
        summary = [f"核对：{audit_status_label(report.status)}"]
        if report.issues:
            summary.extend(lines[4:])
        return await self._progress(
            report.task_id,
            progress_text + "\n" + "\n".join(summary),
            event,
            force=report.scope is AuditScope.FINAL,
        )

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

    async def _progress_text(
        self, task_id: int, phase: BatchPhase, *, completed: bool = False
    ) -> str:
        async with self.database.session() as session:
            task = await session.get(RelayTask, task_id)
            rows = await session.execute(
                select(RelayBatch.status, func.count())
                .where(RelayBatch.task_id == task_id, RelayBatch.phase == phase)
                .group_by(RelayBatch.status)
            )
            counts = {BatchStatus(status): int(count) for status, count in rows}
        success = counts.get(BatchStatus.SUCCESS, 0)
        skipped = counts.get(BatchStatus.SKIPPED, 0)
        pending = counts.get(BatchStatus.QUEUED, 0) + counts.get(BatchStatus.SENDING, 0)
        blocking = sum(
            counts.get(status, 0)
            for status in (BatchStatus.FAILED, BatchStatus.AMBIGUOUS, BatchStatus.UNSUPPORTED)
        )
        total = sum(counts.values())
        source = task.source_title if task is not None else "来源频道"
        target = task.target_title if task is not None else "接收频道"
        lines = [f"📊 搬运进度 · 任务 #{task_id}", f"{source} → {target}"]
        if task is not None and task.paused and not completed:
            lines.append("状态：任务已暂停，等待手动恢复")
        if phase is BatchPhase.BACKFILL:
            end = task.history_end_message_id if task is not None else None
            scan_complete = bool(
                completed
                or (
                    task is not None
                    and end is not None
                    and task.discovered_highwater is not None
                    and task.discovered_highwater >= end
                )
            )
            if scan_complete and (total or completed):
                done = success + skipped
                percent = min(100, int(done * 100 / total)) if total else 100
                filled = percent // 10
                lines.append(f"历史搬运：{'▰' * filled}{'▱' * (10 - filled)} {percent}%")
                lines.append(f"已处理：{done}/{total} 批")
            else:
                lines.append("历史搬运：正在扫描来源帖子，总批次尚未确定")
            if completed:
                history_only = (
                    task is not None and RelayMode(task.relay_mode) is RelayMode.HISTORY_ONLY
                )
                lines.append(
                    "状态：历史搬运已完成"
                    if history_only
                    else (
                        "状态：历史完成，任务已暂停，等待手动恢复"
                        if task is not None and task.paused
                        else "状态：历史完成，继续实时监听"
                    )
                )
        else:
            paused = task is not None and (
                task.paused or TaskStatus(task.status) is TaskStatus.PAUSED
            )
            lines.append("实时搬运：已暂停" if paused else "实时搬运：监听中")
            lines.append("实时帖子持续增加，按实际数量更新")
        lines.append(
            f"成功 {success} 批 · 跳过 {skipped} 批 · 待处理 {pending} 批 · 异常 {blocking} 批"
        )
        return "\n".join(lines)

    async def _progress(self, task_id: int, text: str, event: str, *, force: bool = False) -> int:
        destinations = await self._destinations(task_id, event)
        sent = 0
        for destination, thread_id in destinations:
            sent += await self.progress.publish(
                task_id, destination, thread_id, text, force=force, event=event
            )
        return sent

    async def _progress_allowed(
        self, task_id: int, destination_id: int, thread_id: int, event: str | None
    ) -> bool:
        # Records written before event tracking still require a currently enabled
        # progress destination. New records also obey their exact event toggle.
        events = (
            (event,)
            if event is not None
            else (
                "history_progress",
                "history_complete",
                "live_discovered",
                "live_delivered",
                "audit_anomaly",
                "audit_summary",
            )
        )
        for pending_event in events:
            destinations = await self._destinations(task_id, pending_event)
            if any(
                destination == destination_id and (topic or 0) == thread_id
                for destination, topic in destinations
            ):
                return True
        return False

    async def _destinations(self, task_id: int | None, event: str) -> list[tuple[int, int | None]]:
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
                return []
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
        return list(dict.fromkeys(destinations))

    async def _send(self, task_id: int | None, text: str, event: str) -> int:
        destinations = await self._destinations(task_id, event)
        sent = 0
        failures: list[str] = []
        for destination, thread_id in destinations:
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
                    notification_event=event,
                    destination=destination,
                    error=type(exc).__name__,
                )
        if failures and sent == 0:
            raise RuntimeError("all notification destinations failed: " + ", ".join(failures))
        return sent
