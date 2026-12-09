from __future__ import annotations

import asyncio
import random
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import select

from relay.authorization import reserve_delivery, settle_delivery
from relay.content_policy import FilteredBatch, apply_content_policy, load_content_settings
from relay.contracts import AmbiguousDeliveryError
from relay.db import Database
from relay.delivery_timing import DeliveryTimings
from relay.domain import (
    AuditStatus,
    BatchPhase,
    BatchStatus,
    DeliveryOperationStatus,
    HistoryPacingMode,
    TaskStatus,
)
from relay.image_api import ImageApiError, can_edit_media
from relay.models import DeliveryOperation, RelayBatch, RelayTask
from relay.processing import AuthorizationDeliveryDenied, BatchProcessor
from relay.queueing import BLOCKING_BATCH_STATUSES, BatchQueueRepository, batch_key, row_to_batch
from relay.rate_limit import DeliveryPaused
from relay.rules import ReplacementRule

if TYPE_CHECKING:
    from relay.notifier import BotNotifier
    from relay.reconciliation import RelayReconciler

log = structlog.get_logger()


class SchedulerResult(StrEnum):
    SENT = "sent"
    FILTERED = "filtered"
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
        self.timings = DeliveryTimings()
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
        stop_event: asyncio.Event | None = None,
        source_highwater: int | None = None,
    ) -> SchedulerResult:
        current_time = now or datetime.now(UTC)
        async with self.database.session() as session:
            repository = BatchQueueRepository(session)
            row = await repository.head(task_id)
            if row is None:
                return SchedulerResult.IDLE
            if source_highwater is not None and row.source_last_message_id > source_highwater:
                # A live event can arrive before older history has been discovered.
                return SchedulerResult.IDLE
            task = await session.get(RelayTask, task_id)
            if task is None:
                return SchedulerResult.IDLE
            if task.paused:
                # A wakeup or a renewed grant must not silently resume a paused task.
                return SchedulerResult.BLOCKED
            if row.status in {BatchStatus.QUEUED, BatchStatus.UNSUPPORTED}:
                try:
                    content = apply_content_policy(
                        row_to_batch(row),
                        await load_content_settings(session, task_id),
                        replacement_rules,
                    )
                except ValueError as exc:
                    await repository.mark_failed(
                        row,
                        code=type(exc).__name__,
                        detail=str(exc),
                    )
                    return SchedulerResult.BLOCKED
                if content.filtered:
                    await repository.mark_filtered(row, content.reason or "已按内容规则跳过")
                    return SchedulerResult.FILTERED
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
            previous = await repository.last_success(task_id)
            self._ensure_plan(task, row, previous, current_time)
            if row.due_at is not None and self._utc(row.due_at) > self._utc(current_time):
                return SchedulerResult.WAITING
            quota = await reserve_delivery(
                self.database,
                task.id,
                batch_key(row_to_batch(row)),
                getattr(getattr(self.processor, "settings", None), "admin_user_ids", frozenset()),
            )
            if not quota.allowed:
                row.error_code = "AUTHORIZATION_BLOCKED"
                row.error_detail = quota.reason
                task.paused = True
                task.status = TaskStatus.PAUSED
                return SchedulerResult.BLOCKED
            image_api = getattr(self.processor, "image_api", None)
            prepare_images = (
                image_api is not None
                and any(can_edit_media(message.media) for message in content.batch.messages)
                and bool(await image_api.rules(task_id))
            )
            delivery_batch = content.batch
            row.error_code = "IMAGE_PROCESSING" if prepare_images else None
            row.error_detail = "正在识别和编辑图片" if prepare_images else None
            if not prepare_images:
                await repository.mark_sending(row)
            row_id = row.id

        if prepare_images:
            assert image_api is not None
            try:
                with self.timings.measure(task_id, row_id, "image"):
                    image_job = asyncio.create_task(image_api.prepare_batch(content.batch))
                    stop_job = (
                        asyncio.create_task(stop_event.wait()) if stop_event is not None else None
                    )
                    try:
                        if stop_job is not None:
                            await asyncio.wait(
                                (image_job, stop_job), return_when=asyncio.FIRST_COMPLETED
                            )
                            if stop_event is not None and stop_event.is_set():
                                image_job.cancel()
                        delivery_batch = await image_job
                    finally:
                        if not image_job.done():
                            image_job.cancel()
                        if stop_job is not None:
                            stop_job.cancel()
                        await asyncio.gather(
                            image_job,
                            *([stop_job] if stop_job is not None else []),
                            return_exceptions=True,
                        )
            except asyncio.CancelledError:
                async with self.database.session() as session:
                    stored = await session.get(RelayBatch, row_id)
                    if stored is not None:
                        await settle_delivery(
                            session,
                            task_id,
                            stored.batch_key,
                            success=False,
                            confirmed_not_delivered=True,
                        )
                        stored.error_code = None
                        stored.error_detail = None
                raise
            except Exception as exc:
                async with self.database.session() as session:
                    stored = await session.get(RelayBatch, row_id)
                    if stored is not None:
                        await BatchQueueRepository(session).mark_failed(
                            stored,
                            code="IMAGE_API_FAILED",
                            detail=str(exc)
                            if isinstance(exc, ImageApiError)
                            else "图片快照读取或保存失败",
                        )
                return SchedulerResult.BLOCKED
            async with self.database.session() as session:
                stored = await session.get(RelayBatch, row_id)
                current_task = await session.get(RelayTask, task_id)
                if stored is None or current_task is None:
                    return SchedulerResult.IDLE
                if current_task.paused or (stop_event is not None and stop_event.is_set()):
                    await settle_delivery(
                        session,
                        task_id,
                        stored.batch_key,
                        success=False,
                        confirmed_not_delivered=True,
                    )
                    stored.error_code = None
                    stored.error_detail = None
                    return SchedulerResult.BLOCKED
                if stored.status != BatchStatus.QUEUED:
                    return SchedulerResult.BLOCKED
                stored.error_code = None
                stored.error_detail = None
                await BatchQueueRepository(session).mark_sending(stored)

        try:
            kwargs = {"stop_event": stop_event} if stop_event is not None else {}
            with self.timings.measure(task_id, row_id, "processing", resume=prepare_images):
                result = await self.processor.deliver(
                    task,
                    row_to_batch(row),
                    replacement_rules,
                    detector_rules,
                    durable_delivery=True,
                    prepared_batch=delivery_batch,
                    **kwargs,
                )
        except (AuthorizationDeliveryDenied, DeliveryPaused) as exc:
            async with self.database.session() as session:
                stored = await session.get(RelayBatch, row_id)
                current_task = await session.get(RelayTask, task_id)
                if stored is not None:
                    await settle_delivery(
                        session,
                        task_id,
                        stored.batch_key,
                        success=False,
                        confirmed_not_delivered=True,
                    )
                    stored.status = BatchStatus.QUEUED
                    stored.sending_started_at = None
                    stored.error_code = (
                        "AUTHORIZATION_BLOCKED"
                        if isinstance(exc, AuthorizationDeliveryDenied)
                        else "PAUSED_BEFORE_SEND"
                    )
                    stored.error_detail = str(exc)
                    stored.attempt_count = max(0, stored.attempt_count - 1)
                    operation = await session.scalar(
                        select(DeliveryOperation).where(DeliveryOperation.batch_id == row_id)
                    )
                    if operation is not None:
                        operation.status = DeliveryOperationStatus.FAILED
                        operation.target_message_ids = None
                        operation.error_detail = f"{stored.error_code}: 已在发送前阻止，{exc}"
                        operation.attempt_count = max(0, operation.attempt_count - 1)
                if current_task is not None and isinstance(exc, AuthorizationDeliveryDenied):
                    current_task.paused = True
                    current_task.status = TaskStatus.PAUSED
            return SchedulerResult.BLOCKED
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
        if isinstance(result, FilteredBatch):
            async with self.database.session() as session:
                stored = await session.get(RelayBatch, row_id)
                if stored is not None:
                    await BatchQueueRepository(session).mark_filtered(stored, result.reason)
            return SchedulerResult.FILTERED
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
                await BatchQueueRepository(session).mark_success(
                    stored,
                    list(result),
                    delivered_batch=delivery_batch,
                    sent_to=task.target_chat_id,
                    delete_epoch=task.delete_sync_enabled_at,
                )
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
