from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from relay.domain import ItemStatus, MessageBatch, TaskStatus
from relay.models import AuditLog, ProcessingItem, RelaySourceExclusion, RelayTask, RunLog


def affected_rows(result: object) -> int:
    """Return DML rowcount without depending on SQLAlchemy's narrow async result typing."""
    return int(getattr(result, "rowcount", 0) or 0)


class TaskRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, task_id: int) -> RelayTask | None:
        return await self.session.get(RelayTask, task_id)

    async def record_source_exclusion(self, task_id: int, first: int, last: int) -> None:
        if first > last:
            return
        statement = (
            pg_insert(RelaySourceExclusion)
            if self.session.get_bind().dialect.name == "postgresql"
            else sqlite_insert(RelaySourceExclusion)
        )
        inserted = await self.session.scalar(
            statement.values(task_id=task_id, first_message_id=first, last_message_id=last)
            .on_conflict_do_nothing()
            .returning(RelaySourceExclusion.task_id)
        )
        if inserted is not None:
            self.session.add(
                AuditLog(
                    admin_user_id=0,
                    action="relay.live_only_boundary",
                    object_type="relay_task",
                    object_id=str(task_id),
                    after={"excluded_start": first, "excluded_end": last},
                )
            )

    async def list_active(self) -> list[RelayTask]:
        result = await self.session.scalars(
            select(RelayTask)
            .where(
                RelayTask.status.in_(
                    [TaskStatus.BACKFILLING, TaskStatus.CATCHING_UP, TaskStatus.RUNNING]
                )
            )
            .where(RelayTask.paused.is_(False))
            .order_by(RelayTask.id)
        )
        return list(result)

    async def safe_resume_message_id(self, task: RelayTask) -> int:
        earliest_retry = await self.session.scalar(
            select(func.min(ProcessingItem.source_message_id)).where(
                ProcessingItem.task_id == task.id,
                ProcessingItem.status == ItemStatus.FAILED,
                ProcessingItem.retry_requested.is_(True),
            )
        )
        stored_cursor = (
            task.delivery_cursor
            if task.delivery_cursor is not None
            else task.latest_processed_message_id
        )
        cursor = (
            stored_cursor + 1 if stored_cursor is not None else task.normalized_start_message_id
        )
        return min(cursor, int(earliest_retry)) if earliest_retry is not None else cursor

    async def list_page(self, offset: int = 0, limit: int = 10) -> list[RelayTask]:
        result = await self.session.scalars(
            select(RelayTask).order_by(RelayTask.id.desc()).offset(offset).limit(limit)
        )
        return list(result)

    async def has_path(self, start_chat_id: int, goal_chat_id: int) -> bool:
        """Check whether the directed mapping graph already has start -> ... -> goal."""
        rows = await self.session.execute(
            select(RelayTask.source_chat_id, RelayTask.target_chat_id).where(
                RelayTask.status != TaskStatus.DELETING
            )
        )
        graph: dict[int, set[int]] = {}
        for source, target in rows:
            graph.setdefault(source, set()).add(target)

        todo = [start_chat_id]
        visited: set[int] = set()
        while todo:
            node = todo.pop()
            if node == goal_chat_id:
                return True
            if node in visited:
                continue
            visited.add(node)
            todo.extend(graph.get(node, ()))
        return False

    async def would_create_cycle(self, source_chat_id: int, target_chat_id: int) -> bool:
        if source_chat_id == target_chat_id:
            return True
        return await self.has_path(target_chat_id, source_chat_id)


class ProcessingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def reserve_batch(self, batch: MessageBatch) -> list[int]:
        """Return source ids newly claimed for processing.

        Successful/pending/processing members are filtered. Failed members join the returned set
        only after an explicit retry request. If a late album lookup reveals previously unseen
        members, those new members are still claimed rather than silently lost.
        """
        ids = [message.message_id for message in batch.messages]
        existing_result = await self.session.scalars(
            select(ProcessingItem).where(
                ProcessingItem.task_id == batch.task_id,
                ProcessingItem.source_chat_id == batch.source_chat_id,
                ProcessingItem.source_message_id.in_(ids),
            )
        )
        existing = list(existing_result)
        by_id = {item.source_message_id: item for item in existing}
        retry_ids = [
            item.source_message_id
            for item in existing
            if item.status == ItemStatus.FAILED and item.retry_requested
        ]
        new_messages = [message for message in batch.messages if message.message_id not in by_id]
        if retry_ids:
            await self._batch_update(
                MessageBatch(
                    batch.task_id,
                    batch.source_chat_id,
                    [message for message in batch.messages if message.message_id in retry_ids],
                ),
                status=ItemStatus.PENDING,
                retry_requested=False,
                next_retry_at=None,
                error_code=None,
                error_detail=None,
            )
        if not new_messages and not retry_ids:
            return []

        grouped_id = batch.grouped_id
        self.session.add_all(
            ProcessingItem(
                task_id=batch.task_id,
                source_chat_id=batch.source_chat_id,
                source_message_id=message.message_id,
                grouped_id=grouped_id,
                status=ItemStatus.PENDING,
            )
            for message in new_messages
        )
        await self.session.flush()
        return sorted([message.message_id for message in new_messages] + retry_ids)

    async def mark_processing(self, batch: MessageBatch) -> None:
        now = datetime.now(UTC)
        await self._batch_update(
            batch,
            status=ItemStatus.PROCESSING,
            processing_started_at=now,
            attempt_count=ProcessingItem.attempt_count + 1,
            error_code=None,
            error_detail=None,
            retry_requested=False,
        )

    async def mark_success(self, batch: MessageBatch, target_ids: Sequence[int]) -> None:
        await self._batch_update(
            batch,
            status=ItemStatus.SUCCESS,
            target_message_ids=list(target_ids),
            completed_at=datetime.now(UTC),
            next_retry_at=None,
            error_code=None,
            error_detail=None,
        )
        task = await self.session.get(RelayTask, batch.task_id)
        if task is not None:
            now = datetime.now(UTC)
            if task.stats_day is None or task.stats_day.date() != now.date():
                task.today_success_count = len(batch.messages)
                task.stats_day = now
            else:
                task.today_success_count += len(batch.messages)
            task.latest_processed_message_id = max(
                task.latest_processed_message_id or 0,
                batch.last_message_id,
            )
            task.delivery_cursor = max(task.delivery_cursor or 0, batch.last_message_id)
            task.last_delivery_succeeded_at = now
            task.failure_count = await self.count_failed(batch.task_id)

    async def mark_failed(
        self,
        batch: MessageBatch,
        *,
        error_code: str,
        error_detail: str,
        retry_after_seconds: float | None,
    ) -> None:
        next_retry = (
            datetime.now(UTC) + timedelta(seconds=retry_after_seconds)
            if retry_after_seconds is not None
            else None
        )
        await self._batch_update(
            batch,
            status=ItemStatus.FAILED,
            error_code=error_code[:100],
            error_detail=error_detail[:8000],
            next_retry_at=next_retry,
            retry_requested=False,
        )
        task = await self.session.get(RelayTask, batch.task_id)
        if task is not None:
            task.failure_count = await self.count_failed(batch.task_id)

    async def reset_failed(self, task_id: int, message_ids: Sequence[int] | None = None) -> int:
        statement = (
            update(ProcessingItem)
            .where(ProcessingItem.task_id == task_id, ProcessingItem.status == ItemStatus.FAILED)
            .values(
                retry_requested=True,
                next_retry_at=None,
            )
        )
        if message_ids:
            statement = statement.where(ProcessingItem.source_message_id.in_(message_ids))
        result = await self.session.execute(statement)
        return affected_rows(result)

    async def recover_stale(self, older_than: datetime) -> int:
        result = await self.session.execute(
            update(ProcessingItem)
            .where(
                ProcessingItem.status == ItemStatus.PROCESSING,
                ProcessingItem.processing_started_at < older_than,
            )
            .values(
                status=ItemStatus.FAILED,
                retry_requested=True,
                error_code="STALE_PROCESSING_RECOVERED",
                error_detail="进程在发送结果落库前退出；已进入安全恢复队列",
                next_retry_at=None,
            )
        )
        return affected_rows(result)

    async def count_failed(self, task_id: int) -> int:
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(ProcessingItem)
                .where(
                    ProcessingItem.task_id == task_id,
                    ProcessingItem.status == ItemStatus.FAILED,
                )
            )
            or 0
        )

    async def _batch_update(self, batch: MessageBatch, **values: object) -> None:
        await self.session.execute(
            update(ProcessingItem)
            .where(
                ProcessingItem.task_id == batch.task_id,
                ProcessingItem.source_chat_id == batch.source_chat_id,
                ProcessingItem.source_message_id.in_(
                    [message.message_id for message in batch.messages]
                ),
            )
            .values(**values)
        )


class MaintenanceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def purge_logs(self, older_than: datetime) -> int:
        result = await self.session.execute(delete(RunLog).where(RunLog.created_at < older_than))
        return affected_rows(result)

    async def count_failed(self, task_id: int) -> int:
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(ProcessingItem)
                .where(
                    ProcessingItem.task_id == task_id,
                    ProcessingItem.status == ItemStatus.FAILED,
                )
            )
            or 0
        )
