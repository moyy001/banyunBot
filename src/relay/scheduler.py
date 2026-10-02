from __future__ import annotations

import asyncio
import random
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

import structlog

from relay.contracts import AmbiguousDeliveryError
from relay.db import Database
from relay.domain import AuditStatus, BatchPhase, BatchStatus, HistoryPacingMode, TaskStatus
from relay.models import RelayBatch, RelayTask
from relay.processing import BatchProcessor
from relay.queueing import BLOCKING_BATCH_STATUSES, BatchQueueRepository, row_to_batch
from relay.rules import ReplacementRule

if TYPE_CHECKING:
    from relay.notifier import BotNotifier
    from relay.reconciliation import RelayReconciler

log = structlog.get_logger()


class SchedulerResult(StrEnum):
    SENT = "sent"
    IDLE = "idle"
    WAITING = "waiting"
    BLOCKED = "blocked"


class PersistentTaskScheduler:
    """A single ordered scheduler for one task; different task instances run concurrently."""

    def __init__(
        self,
        database: Database,
        processor: BatchProcessor,
        notifier: BotNotifier | None = None,
        reconciler: RelayReconciler | None = None,
    ) -> None:
        self.database = database
        self.processor = processor
        self.notifier = notifier
        self.reconciler = reconciler

    async def run_once(
        self,
        task_id: int,
        replacement_rules: list[ReplacementRule],
        detector_rules: dict[str, list[str]],
        *,
        now: datetime | None = None,
    ) -> SchedulerResult:
        current_time = now or datetime.now(UTC)
        async with self.database.session() as session:
            repository = BatchQueueRepository(session)
            row = await repository.head(task_id)
            if row is None:
                return SchedulerResult.IDLE
            if row.status in BLOCKING_BATCH_STATUSES:
                return SchedulerResult.BLOCKED
            if row.status is BatchStatus.SENDING:
                await repository.mark_failed(
                    row,
                    code="AMBIGUOUS_SEND_AFTER_RESTART",
                    detail="发送状态跨越调度边界且缺少确认结果，已阻塞等待管理员处理",
                    ambiguous=True,
                )
                return SchedulerResult.BLOCKED
            task = await session.get(RelayTask, task_id)
            if task is None:
                return SchedulerResult.IDLE
            previous = await repository.last_success(task_id)
            self._ensure_plan(task, row, previous, current_time)
            if row.due_at is not None and self._utc(row.due_at) > self._utc(current_time):
                return SchedulerResult.WAITING
            await repository.mark_sending(row)
            row_id = row.id

        try:
            result = await self.processor.deliver(
                task,
                row_to_batch(row),
                replacement_rules,
                detector_rules,
                durable_delivery=True,
            )
        except BaseException as exc:
            async with self.database.session() as session:
                stored = await session.get(RelayBatch, row_id)
                if stored is not None:
                    await BatchQueueRepository(session).mark_failed(
                        stored,
                        code=(
                            "AMBIGUOUS_SEND"
                            if isinstance(exc, AmbiguousDeliveryError)
                            else "AMBIGUOUS_DELIVERY_EXCEPTION"
                        ),
                        detail=f"{type(exc).__name__}: {exc}",
                        ambiguous=True,
                    )
            if isinstance(exc, asyncio.CancelledError):
                raise
            return SchedulerResult.BLOCKED
        if result is None:
            async with self.database.session() as session:
                stored = await session.get(RelayBatch, row_id)
                if stored is not None:
                    await BatchQueueRepository(session).mark_failed(
                        stored,
                        code="DELIVERY_FAILED",
                        detail="批次最终发送失败；后续批次保持阻塞",
                    )
            return SchedulerResult.BLOCKED
        async with self.database.session() as session:
            stored = await session.get(RelayBatch, row_id)
            if stored is not None:
                await BatchQueueRepository(session).mark_success(stored, list(result))
        report = None
        if stored is not None and self.reconciler is not None:
            try:
                report = await self.reconciler.audit_batch(row_id)
            except Exception as exc:
                await log.aerror(
                    "inline_reconciliation_failed",
                    task_id=task_id,
                    batch_id=row_id,
                    error=type(exc).__name__,
                )
        if report is not None and report.status is AuditStatus.FAILED:
            async with self.database.session() as session:
                stored_task = await session.get(RelayTask, task_id)
                if stored_task is not None:
                    stored_task.paused = True
                    stored_task.status = TaskStatus.PAUSED
                    stored_task.blocked_batch_id = row_id
            await log.aerror(
                "reconciliation_failed_task_paused",
                task_id=task_id,
                batch_id=row_id,
                issue_codes=[issue.code for issue in report.issues],
            )
            return SchedulerResult.BLOCKED
        if stored is not None and self.notifier is not None:
            try:
                await self.notifier.delivered(stored)
            except Exception as exc:
                await log.aerror(
                    "delivery_notification_failed",
                    task_id=task_id,
                    batch_id=row_id,
                    error=type(exc).__name__,
                )
            else:
                async with self.database.session() as session:
                    persisted = await session.get(RelayBatch, row_id)
                    if persisted is not None:
                        persisted.notified_delivered_at = datetime.now(UTC)
        return SchedulerResult.SENT

    @classmethod
    def _ensure_plan(
        cls,
        task: RelayTask,
        row: RelayBatch,
        previous: RelayBatch | None,
        now: datetime,
    ) -> None:
        if row.planned_delay_seconds is not None:
            return
        mode, fixed, minimum, maximum = cls._pacing_values(task, row.phase)
        if previous is None or mode is HistoryPacingMode.IMMEDIATE:
            delay = 0.0
        elif mode is HistoryPacingMode.FIXED_INTERVAL:
            delay = fixed
        elif mode is HistoryPacingMode.RANDOM_INTERVAL:
            delay = random.uniform(minimum, maximum)
        else:
            delay = max(
                0.0,
                (cls._utc(row.source_time) - cls._utc(previous.source_time)).total_seconds(),
            )
            if row.phase is BatchPhase.BACKFILL:
                delay /= max(task.history_speed_factor, 1e-9)
                delay = max(task.history_min_delay_seconds, delay)
                if task.history_max_delay_seconds > 0:
                    delay = min(task.history_max_delay_seconds, delay)
        row.planned_delay_seconds = delay
        if delay <= 0 or task.last_delivery_succeeded_at is None:
            row.due_at = now
        else:
            # Anchoring to the previous target success means a long source idle period already
            # satisfies fixed/random pacing, so a newly discovered batch becomes due immediately.
            row.due_at = cls._utc(task.last_delivery_succeeded_at) + timedelta(seconds=delay)

    @staticmethod
    def _pacing_values(
        task: RelayTask, phase: BatchPhase
    ) -> tuple[HistoryPacingMode, float, float, float]:
        if phase is BatchPhase.BACKFILL:
            return (
                HistoryPacingMode(task.history_pacing_mode),
                float(task.history_fixed_delay_seconds or 0),
                float(task.history_min_delay_seconds or 0),
                float(task.history_max_delay_seconds or 0),
            )
        return (
            HistoryPacingMode(task.live_pacing_mode),
            float(task.live_fixed_delay_seconds or 0),
            float(task.live_random_min_seconds or 0),
            float(task.live_random_max_seconds or 0),
        )

    @staticmethod
    def _utc(value: datetime) -> datetime:
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
