from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path

import structlog
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from relay.batching import BatchAssembler, iter_history_batches
from relay.contracts import TelegramGateway
from relay.db import Database
from relay.domain import (
    BatchPhase,
    BatchStatus,
    RelayMode,
    RuleKind,
    SourceMessage,
    TaskPhase,
    TaskStatus,
)
from relay.locks import LockRegistry
from relay.models import (
    AuditLog,
    DetectorRule,
    HistoryFinalization,
    RelayBatch,
    RelayTask,
    TextRule,
)
from relay.notifier import BotNotifier
from relay.pacing import calculate_history_delay, pacing_from_task
from relay.processing import BatchProcessor
from relay.queueing import BatchQueueRepository, materialize_batch
from relay.reconciliation import RelayReconciler
from relay.repositories import TaskRepository
from relay.rules import ReplacementRule
from relay.scheduler import PersistentTaskScheduler, SchedulerResult

log = structlog.get_logger()


class RuntimeMode(StrEnum):
    BUFFERING = "buffering"
    RUNNING = "running"
    STOPPED = "stopped"


@dataclass(slots=True)
class TaskRuntime:
    task: RelayTask
    replacement_rules: list[ReplacementRule]
    detector_rules: dict[str, list[str]]
    queue: asyncio.Queue[SourceMessage | None] = field(
        default_factory=lambda: asyncio.Queue(maxsize=2000)
    )
    buffer: list[SourceMessage] = field(default_factory=list)
    mode: RuntimeMode = RuntimeMode.BUFFERING
    stop_requested: bool = False
    last_history_source_time: datetime | None = None
    last_history_target_time: datetime | None = None
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    worker: asyncio.Task[None] | None = None
    bootstrap: asyncio.Task[None] | None = None
    wake_event: asyncio.Event = field(default_factory=asyncio.Event)
    last_notified_block: tuple[int, str | None] | None = None


class RelaySupervisor:
    def __init__(
        self,
        database: Database,
        gateway: TelegramGateway,
        processor: BatchProcessor,
        assembler: BatchAssembler,
        locks: LockRegistry,
        notifier: BotNotifier | None = None,
        reconciler: RelayReconciler | None = None,
        *,
        max_task_concurrency: int,
        snapshot_root: Path = Path("data/relay-snapshots"),
        gap_scan_interval_seconds: float = 30.0,
        max_media_bytes: int = 2 * 1024 * 1024 * 1024,
        max_task_snapshot_bytes: int = 20 * 1024 * 1024 * 1024,
    ) -> None:
        self.database = database
        self.gateway = gateway
        self.processor = processor
        self.assembler = assembler
        self.locks = locks
        self.notifier = notifier
        self.reconciler = reconciler
        self.runtimes: dict[int, TaskRuntime] = {}
        self._finalizers: dict[tuple[int, int], asyncio.Task[None]] = {}
        self._finalization_retry_seconds = 30.0
        self._closing = False
        self.by_source: dict[int, list[TaskRuntime]] = {}
        self._parallel = asyncio.Semaphore(max_task_concurrency)
        self.snapshot_root = snapshot_root
        self.gap_scan_interval_seconds = max(1.0, gap_scan_interval_seconds)
        self.max_media_bytes = max_media_bytes
        self.max_task_snapshot_bytes = max_task_snapshot_bytes
        self.scheduler = PersistentTaskScheduler(database, processor, notifier, reconciler)

    async def start(self) -> None:
        self._closing = False
        # Handler is installed before the first high-water mark is read. This closes the classic
        # history-to-live gap: new events are buffered until backfill and catch-up finish.
        install = getattr(self.gateway, "install_live_handler", None)
        if install is None:
            raise RuntimeError("Telegram gateway does not support live event installation")
        install(self.on_live_message)

        async with self.database.session() as session:
            await BatchQueueRepository(session).recover_inflight()

        await self._reconcile_notifications()

        for runtime in await self._load_runtimes():
            self._activate_runtime(runtime)
        await self._restore_history_finalizations()

    async def activate_task(self, task_id: int) -> None:
        if not getattr(self.gateway, "has_reader", True):
            # Content edits remain available while the process waits for account login.
            return
        await self.pause_task(task_id, persist=False)
        runtimes = await self._load_runtimes(task_id)
        if not runtimes:
            raise LookupError(f"task {task_id} not found or paused")
        self._activate_runtime(runtimes[0])

    async def pause_task(self, task_id: int, *, persist: bool = True) -> None:
        requested_at = datetime.now(UTC)
        runtime = self.runtimes.pop(task_id, None)
        if runtime is not None:
            runtime.stop_requested = True
            runtime.stop_event.set()
            runtime.wake_event.set()
            if runtime.bootstrap is not None and runtime.bootstrap is not asyncio.current_task():
                runtime.bootstrap.cancel()
            runtime.mode = RuntimeMode.STOPPED
            self._remove_source_runtime(runtime)
            try:
                runtime.queue.put_nowait(None)
            except asyncio.QueueFull:
                # The worker exits at the next safe batch boundary.
                pass
            # Let any in-flight send finish. Replacing/deleting a runtime must not leave an
            # older worker or bootstrap changing its queue and state behind the new runtime.
            pending = [
                job
                for job in (runtime.worker, runtime.bootstrap)
                if job is not None and job is not asyncio.current_task()
            ]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        if persist:
            async with self.database.session() as session:
                task = await session.get(RelayTask, task_id)
                if task is not None and not task.paused:
                    session.add(
                        AuditLog(
                            admin_user_id=0,
                            action="relay.task_paused",
                            object_type="relay_task",
                            object_id=str(task_id),
                            created_at=requested_at,
                        )
                    )
                await session.execute(
                    update(RelayTask)
                    .where(RelayTask.id == task_id)
                    .values(paused=True, status=TaskStatus.PAUSED)
                )
            await self._notify_task_state(task_id)

    async def resume_task(self, task_id: int) -> None:
        if not getattr(self.gateway, "has_reader", True):
            raise ValueError("请先登录搬运账号，再开始或恢复任务")
        async with self.database.session() as session:
            task = await session.get(RelayTask, task_id)
            if task is not None and task.paused:
                session.add(
                    AuditLog(
                        admin_user_id=0,
                        action="relay.task_resumed",
                        object_type="relay_task",
                        object_id=str(task_id),
                    )
                )
            await session.execute(
                update(RelayTask)
                .where(RelayTask.id == task_id)
                .values(paused=False, status=TaskStatus.BACKFILLING)
            )
        await self.activate_task(task_id)
        await self._notify_task_state(task_id)

    async def _notify_task_state(self, task_id: int) -> None:
        callback = getattr(self.notifier, "task_state", None)
        if callback is None:
            return
        try:
            await callback(task_id)
        except Exception as exc:
            await log.aerror(
                "task_progress_update_failed", task_id=task_id, error=type(exc).__name__
            )

    async def _notify_blocked(self, runtime: TaskRuntime) -> None:
        callback = getattr(self.notifier, "blocked", None)
        if callback is None:
            return
        async with self.database.session() as session:
            row = await BatchQueueRepository(session).head(runtime.task.id)
        if row is None or (
            row.error_code not in {"AUTHORIZATION_BLOCKED", "ContentPolicyError"}
            and row.status is not BatchStatus.UNSUPPORTED
        ):
            return
        key = (row.id, row.error_code)
        if runtime.last_notified_block == key:
            return
        try:
            await callback(row)
        except Exception as exc:
            await log.aerror(
                "blocked_notification_failed", task_id=runtime.task.id, error=type(exc).__name__
            )
        else:
            runtime.last_notified_block = key

    async def stop(self) -> None:
        self._closing = True
        pending: list[asyncio.Task[None]] = []
        for job in self._finalizers.values():
            job.cancel()
            pending.append(job)
        for runtime in self.runtimes.values():
            runtime.stop_requested = True
            runtime.stop_event.set()
            runtime.mode = RuntimeMode.STOPPED
            if runtime.bootstrap:
                runtime.bootstrap.cancel()
                pending.append(runtime.bootstrap)
            if runtime.worker:
                runtime.worker.cancel()
                pending.append(runtime.worker)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._finalizers.clear()

    async def on_live_message(self, message: SourceMessage) -> None:
        for runtime in self.by_source.get(message.chat_id, ()):  # tasks stay independent
            if runtime.task.relay_mode is RelayMode.HISTORY_ONLY:
                continue
            if runtime.task.relay_mode is RelayMode.LIVE_ONLY:
                boundary = self._live_only_boundary(runtime.task)
                if boundary is None or message.message_id <= boundary:
                    # Telegram can deliver an old update after a new runtime has been activated.
                    # Freezing the cursor and skipping rows already in the queue is not enough.
                    continue
            batch = await self.assembler.from_message(runtime.task.id, message)
            if runtime.stop_requested:
                continue
            await self._enqueue_batch(runtime, batch, BatchPhase.LIVE)
            runtime.wake_event.set()

    async def _bootstrap(self, runtime: TaskRuntime) -> None:
        task = runtime.task
        async with self._parallel, self.locks.task(task.id):
            try:
                async with self.database.session() as session:
                    safe_start = await TaskRepository(session).safe_resume_message_id(task)
                current_highwater = await self.gateway.latest_message_id(task.source_chat_id)
                if (
                    task.relay_mode is RelayMode.LIVE_ONLY
                    and task.normalized_end_message_id is not None
                ):
                    # Zero is a valid creation baseline for an empty source channel.
                    frozen_end = task.normalized_end_message_id
                elif (
                    task.relay_mode is RelayMode.LIVE_ONLY
                    and task.history_end_message_id is not None
                ):
                    frozen_end = task.history_end_message_id
                else:
                    frozen_end = (
                        task.normalized_end_message_id
                        or task.history_end_message_id
                        or current_highwater
                    )
                start_message_id, first_live_only_run = self._bootstrap_start(
                    task, safe_start, frozen_end
                )
                if task.relay_mode is RelayMode.LIVE_ONLY:
                    await self._prepare_live_only_boundary(runtime, frozen_end)
                if first_live_only_run:
                    # Establish a durable baseline. Restarts then catch up from this point rather
                    # than replaying messages that predate creation of a live-only task.
                    await self._set_latest(task.id, frozen_end)
                await self._set_task_state(
                    task.id, TaskStatus.BACKFILLING, frozen_end, TaskPhase.BACKFILL
                )
                if task.relay_mode is not RelayMode.LIVE_ONLY:
                    await self._enqueue_range(
                        runtime,
                        start_message_id,
                        frozen_end,
                        BatchPhase.BACKFILL,
                    )
                if runtime.stop_requested:
                    return
                second_highwater = await self.gateway.latest_message_id(task.source_chat_id)
                await self._set_task_state(
                    task.id, TaskStatus.CATCHING_UP, second_highwater, TaskPhase.DRAINING
                )
                if task.relay_mode is not RelayMode.HISTORY_ONLY and second_highwater > frozen_end:
                    await self._enqueue_range(
                        runtime,
                        max(start_message_id, frozen_end + 1)
                        if task.relay_mode is RelayMode.LIVE_ONLY
                        else frozen_end + 1,
                        second_highwater,
                        BatchPhase.LIVE,
                    )
                runtime.mode = RuntimeMode.RUNNING
                runtime.wake_event.set()
                await log.ainfo(
                    "task_draining",
                    task_id=task.id,
                    frozen_end=frozen_end,
                    discovered_highwater=second_highwater,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                runtime.mode = RuntimeMode.STOPPED
                await self._set_task_state(task.id, TaskStatus.ERROR, None)
                await log.aerror(
                    "task_bootstrap_failed",
                    task_id=task.id,
                    error=f"{type(exc).__name__}: {exc}",
                )

    async def _finish_history_only(self, runtime: TaskRuntime, high_water: int) -> None:
        runtime.stop_requested = True
        runtime.stop_event.set()
        runtime.mode = RuntimeMode.STOPPED
        self.runtimes.pop(runtime.task.id, None)
        self._remove_source_runtime(runtime)
        try:
            runtime.queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        await self._set_latest(runtime.task.id, high_water)
        async with self.database.session() as session:
            changed = await session.scalar(
                update(RelayTask)
                .where(RelayTask.id == runtime.task.id, RelayTask.paused.is_(False))
                .values(
                    paused=True,
                    status=TaskStatus.COMPLETED,
                    high_water_message_id=high_water,
                )
                .returning(RelayTask.id)
            )
            finalize = changed is not None and await self._register_history_finalization(
                session, runtime.task.id, high_water
            )
        await log.ainfo(
            "history_only_completed",
            task_id=runtime.task.id,
            high_water=high_water,
        )
        if finalize:
            self._schedule_history_finalization(runtime.task.id, high_water)

    async def _enter_live_phase(self, task_id: int, high_water: int) -> None:
        async with self.database.session() as session:
            changed = await session.scalar(
                update(RelayTask)
                .where(RelayTask.id == task_id, RelayTask.paused.is_(False))
                .values(status=TaskStatus.RUNNING, phase=TaskPhase.LIVE)
                .returning(RelayTask.id)
            )
            finalize = changed is not None and await self._register_history_finalization(
                session, task_id, high_water
            )
        if finalize:
            self._schedule_history_finalization(task_id, high_water)

    async def _register_history_finalization(
        self, session: AsyncSession, task_id: int, high_water: int
    ) -> bool:
        if self.notifier is None and self.reconciler is None:
            return False
        task = await session.get(RelayTask, task_id)
        if task is None or RelayMode(task.relay_mode) is RelayMode.LIVE_ONLY:
            return False
        record = await session.get(HistoryFinalization, (task_id, high_water))
        if record is None:
            session.add(HistoryFinalization(task_id=task_id, end_message_id=high_water))
            return True
        if record.completed_at is not None:
            return False
        if record.cancelled_at is not None:
            # A later, explicit history run may reuse an end that was cancelled by
            # switching to live-only. Old in-flight work cannot finish this generation.
            record.generation += 1
            record.cancelled_at = None
            record.next_attempt_at = None
            record.last_error = None
            record.attempt_count = 0
        return True

    async def _restore_history_finalizations(self) -> None:
        async with self.database.session() as session:
            records = list(
                await session.scalars(
                    select(HistoryFinalization).where(
                        HistoryFinalization.completed_at.is_(None),
                        HistoryFinalization.cancelled_at.is_(None),
                    )
                )
            )
        for record in records:
            self._schedule_history_finalization(record.task_id, record.end_message_id)

    async def cancel_history_finalizations(self, task_id: int) -> None:
        """Stop in-memory readback before a live-only mode change; persistence is transactional."""
        jobs = [job for key, job in self._finalizers.items() if key[0] == task_id]
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    def _schedule_history_finalization(self, task_id: int, high_water: int) -> None:
        if self._closing or (self.reconciler is None and self.notifier is None):
            return
        key = (task_id, high_water)
        if key in self._finalizers:
            return

        async def finalize() -> None:
            cancelled = False
            try:
                await self._run_history_finalization(key)
            except asyncio.CancelledError:
                cancelled = True
                raise
            finally:
                if self._finalizers.get(key) is asyncio.current_task():
                    self._finalizers.pop(key, None)
                if not cancelled and not self._closing:
                    # Registration can reuse this key while the older generation is
                    # finishing. Retire first, then restore any newer pending work.
                    if await self._pending_history_finalization(key) is not None:
                        self._schedule_history_finalization(*key)

        self._finalizers[key] = asyncio.create_task(
            finalize(), name=f"relay-history-finalize-{task_id}-{high_water}"
        )

    async def _pending_history_finalization(
        self, key: tuple[int, int]
    ) -> HistoryFinalization | None:
        async with self.database.session() as session:
            record = await session.get(HistoryFinalization, key)
            if record is None or record.completed_at is not None or record.cancelled_at is not None:
                return None
            task = await session.get(RelayTask, key[0])
            if task is None or RelayMode(task.relay_mode) is RelayMode.LIVE_ONLY:
                record.cancelled_at = datetime.now(UTC)
                record.next_attempt_at = None
                return None
            return record

    async def _run_history_finalization(self, key: tuple[int, int]) -> None:
        while not self._closing:
            try:
                record = await self._pending_history_finalization(key)
                if record is None:
                    return
                if record.next_attempt_at is not None:
                    due = record.next_attempt_at
                    due = due.replace(tzinfo=UTC) if due.tzinfo is None else due.astimezone(UTC)
                    delay = (due - datetime.now(UTC)).total_seconds()
                    if delay > 0:
                        await asyncio.sleep(delay)
                        continue
                if record.attempt_count == 0:
                    await self._notify_history_complete(*key)
                # Revalidate after the best-effort notification, which may have awaited
                # Telegram while a user switched mode or deleted this binding.
                current = await self._pending_history_finalization(key)
                if current is None:
                    return
                generation = current.generation
                attempts = current.attempt_count + 1
                error: str | None = None
                try:
                    completed = await self._audit_history_complete(*key)
                    if not completed:
                        error = "READBACK_NOT_COMPLETED"
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    completed = False
                    error = type(exc).__name__
                async with self.database.session() as session:
                    values: dict[str, object] = {"attempt_count": attempts, "last_error": error}
                    if completed:
                        values.update(completed_at=datetime.now(UTC), next_attempt_at=None)
                    else:
                        retry = min(
                            300.0,
                            self._finalization_retry_seconds * 2 ** min(attempts - 1, 4),
                        )
                        values["next_attempt_at"] = datetime.now(UTC) + timedelta(seconds=retry)
                    await session.execute(
                        update(HistoryFinalization)
                        .where(
                            HistoryFinalization.task_id == key[0],
                            HistoryFinalization.end_message_id == key[1],
                            HistoryFinalization.generation == generation,
                            HistoryFinalization.completed_at.is_(None),
                            HistoryFinalization.cancelled_at.is_(None),
                        )
                        .values(**values)
                    )
                if completed:
                    # This exact end is complete. A newer end retains its own pending row.
                    return
                if attempts == 1 or attempts & (attempts - 1) == 0:
                    await log.awarning(
                        "history_reconciliation_retry_scheduled",
                        task_id=key[0],
                        high_water=key[1],
                        attempt=attempts,
                        error=error,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await log.aerror(
                    "history_finalization_worker_failed",
                    task_id=key[0],
                    high_water=key[1],
                    error=type(exc).__name__,
                )
                await asyncio.sleep(self._finalization_retry_seconds)

    @staticmethod
    def _bootstrap_start(task: RelayTask, safe_start: int, high_water: int) -> tuple[int, bool]:
        first_live_only_run = (
            task.relay_mode == RelayMode.LIVE_ONLY and task.latest_processed_message_id is None
        )
        return (high_water + 1, True) if first_live_only_run else (safe_start, False)

    @staticmethod
    def _live_only_boundary(task: RelayTask) -> int | None:
        if task.normalized_end_message_id is not None:
            return task.normalized_end_message_id
        return task.history_end_message_id

    async def _prepare_live_only_boundary(self, runtime: TaskRuntime, boundary: int) -> None:
        # Persist the fallback for older tasks that predate frozen endpoints. Live callbacks
        # admit no updates until this baseline is known; catch-up then recovers the new ones.
        runtime.task.normalized_end_message_id = boundary
        async with self.database.session() as session:
            task = await session.get(RelayTask, runtime.task.id)
            if task is None:
                return
            if (
                task.latest_processed_message_id is None
                and task.normalized_start_message_id <= boundary
            ):
                session.add(
                    AuditLog(
                        admin_user_id=0,
                        action="relay.live_only_boundary",
                        object_type="relay_task",
                        object_id=str(task.id),
                        after={
                            "excluded_start": task.normalized_start_message_id,
                            "excluded_end": boundary,
                        },
                    )
                )
            task.normalized_end_message_id = boundary
            skipped_ids = set(
                await session.scalars(
                    update(RelayBatch)
                    .where(
                        RelayBatch.task_id == task.id,
                        RelayBatch.source_first_message_id <= boundary,
                        RelayBatch.status.in_([BatchStatus.QUEUED, BatchStatus.UNSUPPORTED]),
                    )
                    .values(
                        status=BatchStatus.SKIPPED,
                        completed_at=datetime.now(UTC),
                        error_code="LIVE_ONLY_BOUNDARY",
                        error_detail="仅实时模式跳过创建或切换前内容，不拆分跨越边界的相册",
                    )
                    .returning(RelayBatch.id)
                )
            )
            if task.blocked_batch_id in skipped_ids:
                task.blocked_batch_id = None
                task.failure_count = await BatchQueueRepository(session).count_blocking(task.id)

    def _remove_source_runtime(self, runtime: TaskRuntime) -> None:
        self.by_source[runtime.task.source_chat_id] = [
            item
            for item in self.by_source.get(runtime.task.source_chat_id, [])
            if item is not runtime
        ]

    async def _process_range(self, runtime: TaskRuntime, start: int, end: int) -> bool:
        if end < start:
            return True
        stream = self.gateway.iter_history(
            runtime.task.source_chat_id,
            min_message_id=start,
            max_message_id=end,
        )
        async for batch in iter_history_batches(runtime.task.id, stream):
            if runtime.stop_requested:
                return False
            current_source_time = batch.messages[0].date
            delay = calculate_history_delay(
                pacing_from_task(runtime.task),
                runtime.last_history_source_time,
                current_source_time,
                runtime.last_history_target_time,
                datetime.now(UTC),
            )
            if delay > 0:
                await log.ainfo(
                    "history_pacing_wait",
                    task_id=runtime.task.id,
                    source_message_id=batch.first_message_id,
                    delay_seconds=round(delay, 3),
                )
                if not await self._wait_history_delay(runtime, delay):
                    return False
            await self.processor.process(
                runtime.task,
                batch,
                runtime.replacement_rules,
                runtime.detector_rules,
            )
            target_time = datetime.now(UTC)
            runtime.last_history_source_time = current_source_time
            runtime.last_history_target_time = target_time
            await self._set_history_anchor(runtime.task.id, current_source_time, target_time)
            await self._set_latest(runtime.task.id, batch.last_message_id)
        return True

    @staticmethod
    async def _wait_history_delay(runtime: TaskRuntime, delay: float) -> bool:
        try:
            await asyncio.wait_for(runtime.stop_event.wait(), timeout=delay)
        except TimeoutError:
            return True
        return False

    async def _worker(self, runtime: TaskRuntime) -> None:
        while not runtime.stop_requested:
            if runtime.mode is RuntimeMode.BUFFERING:
                await runtime.wake_event.wait()
                runtime.wake_event.clear()
                continue
            # Consume the previous signal before checking the queue. Signals emitted while
            # scheduling or discovering must survive until the subsequent wait.
            runtime.wake_event.clear()
            async with self.locks.task(runtime.task.id):
                if runtime.stop_requested:
                    return
                result = await self.scheduler.run_once(
                    runtime.task.id,
                    runtime.replacement_rules,
                    runtime.detector_rules,
                    stop_event=runtime.stop_event,
                )
            if runtime.stop_requested:
                return
            if result in {SchedulerResult.SENT, SchedulerResult.FILTERED}:
                runtime.last_notified_block = None
                continue
            if result is SchedulerResult.BLOCKED:
                await self._notify_blocked(runtime)
                async with self.database.session() as session:
                    task = await session.get(RelayTask, runtime.task.id)
                    paused = task is not None and task.paused
                if paused:
                    await self.pause_task(runtime.task.id, persist=False)
                    await self._notify_task_state(runtime.task.id)
                    return
                await runtime.wake_event.wait()
                continue
            if result is SchedulerResult.WAITING:
                try:
                    await asyncio.wait_for(runtime.wake_event.wait(), timeout=1.0)
                except TimeoutError:
                    pass
                continue

            if await self._phase(runtime) is TaskPhase.DRAINING:
                if runtime.task.relay_mode is RelayMode.HISTORY_ONLY:
                    await self._finish_history_only(
                        runtime, runtime.task.normalized_end_message_id or 0
                    )
                    return
                # Persist the pending readback in the same transaction as the phase
                # transition. Running it in the background never stalls new live posts.
                await self._enter_live_phase(
                    runtime.task.id, runtime.task.normalized_end_message_id or 0
                )
            if runtime.task.relay_mode is not RelayMode.HISTORY_ONLY:
                await self._discover_gap(runtime)
            if runtime.stop_requested:
                return
            try:
                await asyncio.wait_for(
                    runtime.wake_event.wait(), timeout=self.gap_scan_interval_seconds
                )
            except TimeoutError:
                pass

    def _activate_runtime(self, runtime: TaskRuntime) -> None:
        self.runtimes[runtime.task.id] = runtime
        self.by_source.setdefault(runtime.task.source_chat_id, []).append(runtime)
        runtime.worker = asyncio.create_task(
            self._worker(runtime), name=f"relay-worker-{runtime.task.id}"
        )
        runtime.bootstrap = asyncio.create_task(
            self._bootstrap(runtime), name=f"relay-bootstrap-{runtime.task.id}"
        )

    async def wake_task(self, task_id: int) -> None:
        runtime = self.runtimes.get(task_id)
        if runtime is not None:
            runtime.wake_event.set()

    async def _enqueue_range(
        self,
        runtime: TaskRuntime,
        start: int,
        end: int,
        phase: BatchPhase,
    ) -> None:
        if end < start:
            return
        stream = self.gateway.iter_history(
            runtime.task.source_chat_id,
            min_message_id=start,
            max_message_id=end,
        )
        async for batch in iter_history_batches(runtime.task.id, stream):
            if runtime.stop_requested:
                return
            await self._enqueue_batch(runtime, batch, phase)

    async def _enqueue_batch(
        self,
        runtime: TaskRuntime,
        batch: object,
        phase: BatchPhase,
    ) -> None:
        from relay.domain import MessageBatch

        if not isinstance(batch, MessageBatch):
            raise TypeError("expected MessageBatch")
        if runtime.stop_requested:
            return
        if runtime.task.relay_mode is RelayMode.LIVE_ONLY:
            boundary = self._live_only_boundary(runtime.task)
            if boundary is None or batch.first_message_id <= boundary:
                # Check the assembled batch too: a new member can be a late update for an
                # album that started before the boundary. Keep albums atomic instead of
                # forwarding a partial or previously excluded source post.
                return
        frozen = await materialize_batch(
            self.gateway,
            batch,
            self.snapshot_root,
            max_media_bytes=self.max_media_bytes,
            max_task_snapshot_bytes=self.max_task_snapshot_bytes,
        )
        async with self.database.session() as session:
            if runtime.stop_requested:
                return
            row = await BatchQueueRepository(session).enqueue(frozen, phase)
            should_notify = phase is BatchPhase.LIVE and row.notified_discovered_at is None
            row_id = row.id
        # Delivery must not wait for a best-effort Bot notification or the next gap scan.
        runtime.wake_event.set()
        if should_notify and self.notifier is not None:
            try:
                await self.notifier.live_discovered(row)
            except Exception as exc:
                await log.aerror(
                    "live_discovered_notification_failed",
                    task_id=runtime.task.id,
                    batch_id=row_id,
                    error=type(exc).__name__,
                )
            else:
                async with self.database.session() as session:
                    persisted = await session.get(RelayBatch, row_id)
                    if persisted is not None:
                        persisted.notified_discovered_at = datetime.now(UTC)

    async def _notify_history_complete(self, task_id: int, high_water: int) -> None:
        if self.notifier is None:
            return
        try:
            await self.notifier.history_complete(task_id, high_water)
        except Exception as exc:
            await log.aerror(
                "history_complete_notification_failed",
                task_id=task_id,
                error=type(exc).__name__,
            )

    async def _audit_history_complete(self, task_id: int, high_water: int) -> bool:
        if self.reconciler is None:
            return True
        from relay.domain import AuditScope

        await self.reconciler.audit_task(task_id, AuditScope.FINAL, end_message_id=high_water)
        return True

    async def _reconcile_notifications(self) -> None:
        """Retry notification markers left empty by a prior bot/API failure."""
        if self.notifier is None:
            return
        async with self.database.session() as session:
            rows = list(
                await session.scalars(
                    select(RelayBatch)
                    .where(
                        or_(
                            (
                                (RelayBatch.phase == BatchPhase.LIVE)
                                & RelayBatch.notified_discovered_at.is_(None)
                            ),
                            (
                                (RelayBatch.status == BatchStatus.SUCCESS)
                                & RelayBatch.notified_delivered_at.is_(None)
                            ),
                        )
                    )
                    .order_by(RelayBatch.id)
                    .limit(200)
                )
            )
        for row in rows:
            if BatchPhase(row.phase) is BatchPhase.LIVE and row.notified_discovered_at is None:
                try:
                    await self.notifier.live_discovered(row)
                except Exception as exc:
                    await log.aerror(
                        "notification_reconcile_discovered_failed",
                        batch_id=row.id,
                        error=type(exc).__name__,
                    )
                else:
                    async with self.database.session() as session:
                        persisted = await session.get(RelayBatch, row.id)
                        if persisted is not None:
                            persisted.notified_discovered_at = datetime.now(UTC)
            if BatchStatus(row.status) is BatchStatus.SUCCESS and row.notified_delivered_at is None:
                try:
                    await self.notifier.delivered(row)
                except Exception as exc:
                    await log.aerror(
                        "notification_reconcile_delivered_failed",
                        batch_id=row.id,
                        error=type(exc).__name__,
                    )
                else:
                    async with self.database.session() as session:
                        persisted = await session.get(RelayBatch, row.id)
                        if persisted is not None:
                            persisted.notified_delivered_at = datetime.now(UTC)

    async def _discover_gap(self, runtime: TaskRuntime) -> None:
        async with self.database.session() as session:
            task = await session.get(RelayTask, runtime.task.id)
            start = (task.discovered_highwater or 0) + 1 if task is not None else 1
        latest = await self.gateway.latest_message_id(runtime.task.source_chat_id)
        if latest >= start:
            await self._enqueue_range(runtime, start, latest, BatchPhase.LIVE)
            runtime.wake_event.set()

    async def _phase(self, runtime: TaskRuntime) -> TaskPhase:
        async with self.database.session() as session:
            task = await session.get(RelayTask, runtime.task.id)
            return TaskPhase(task.phase) if task is not None else TaskPhase.LIVE

    async def _load_runtimes(self, task_id: int | None = None) -> list[TaskRuntime]:
        async with self.database.session() as session:
            statement = (
                select(RelayTask)
                .where(RelayTask.paused.is_(False))
                .where(
                    RelayTask.status.in_(
                        [
                            TaskStatus.BACKFILLING,
                            TaskStatus.CATCHING_UP,
                            TaskStatus.RUNNING,
                        ]
                    )
                )
                .order_by(RelayTask.id)
            )
            if task_id is not None:
                statement = statement.where(RelayTask.id == task_id)
            tasks = list(await session.scalars(statement))
            runtimes: list[TaskRuntime] = []
            for task in tasks:
                text_rows = list(
                    await session.scalars(
                        select(TextRule)
                        .where(TextRule.task_id == task.id, TextRule.enabled.is_(True))
                        .order_by(TextRule.priority)
                    )
                )
                detector_rows = list(
                    await session.scalars(
                        select(DetectorRule).where(
                            DetectorRule.task_id == task.id,
                            DetectorRule.enabled.is_(True),
                        )
                    )
                )
                replacements = [
                    ReplacementRule(
                        RuleKind(row.kind),
                        row.pattern,
                        row.replacement,
                        row.ignore_case,
                        row.priority,
                        row.enabled,
                    )
                    for row in text_rows
                ]
                detectors: dict[str, list[str]] = {}
                for row in detector_rows:
                    if row.options.get("action", "notify") != "notify":
                        continue
                    value = row.pattern
                    if row.detector == "logo":
                        value = str(row.options.get("template_path", ""))
                    if value:
                        detectors.setdefault(row.detector, []).append(value)
                runtimes.append(
                    TaskRuntime(
                        task,
                        replacements,
                        detectors,
                        last_history_source_time=task.history_last_source_time,
                        last_history_target_time=task.history_last_target_time,
                    )
                )
            return runtimes

    async def _set_task_state(
        self,
        task_id: int,
        status: TaskStatus,
        high_water: int | None,
        phase: TaskPhase | None = None,
    ) -> None:
        values: dict[str, object] = {"status": status}
        if high_water is not None:
            values["high_water_message_id"] = high_water
            values["discovered_highwater"] = high_water
        if phase is not None:
            values["phase"] = phase
        async with self.database.session() as session:
            await session.execute(
                update(RelayTask)
                .where(RelayTask.id == task_id, RelayTask.paused.is_(False))
                .values(**values)
            )

    async def _set_latest(self, task_id: int, message_id: int) -> None:
        async with self.database.session() as session:
            await session.execute(
                update(RelayTask)
                .where(
                    RelayTask.id == task_id,
                    (RelayTask.latest_processed_message_id.is_(None))
                    | (RelayTask.latest_processed_message_id < message_id),
                )
                .values(latest_processed_message_id=message_id)
            )

    async def _set_history_anchor(
        self,
        task_id: int,
        source_time: datetime,
        target_time: datetime,
    ) -> None:
        async with self.database.session() as session:
            await session.execute(
                update(RelayTask)
                .where(RelayTask.id == task_id)
                .values(
                    history_last_source_time=source_time,
                    history_last_target_time=target_time,
                )
            )
