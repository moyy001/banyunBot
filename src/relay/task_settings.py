from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import update

from relay.contracts import TelegramGateway
from relay.db import Database
from relay.domain import BatchStatus, RelayMode, TaskStatus
from relay.models import AuditLog, HistoryFinalization, RelayBatch, RelayTask
from relay.supervisor import RelaySupervisor


async def change_relay_mode(
    database: Database,
    gateway: TelegramGateway,
    supervisor: RelaySupervisor,
    task_id: int,
    mode: RelayMode,
) -> None:
    """Used by both Bot and Web. Freeze a new boundary when explicitly changing modes."""
    if not getattr(gateway, "has_reader", True):
        raise ValueError("请先登录搬运账号，再切换搬运模式")
    async with database.session() as session:
        task = await session.get(RelayTask, task_id)
        if task is None:
            raise ValueError("任务不存在")
        was_paused = task.paused
    await supervisor.pause_task(task_id, persist=True)
    if mode is RelayMode.LIVE_ONLY:
        cancel = getattr(supervisor, "cancel_history_finalizations", None)
        if cancel is not None:
            await cancel(task_id)
    async with database.session() as session:
        task = await session.get(RelayTask, task_id)
        if task is None:
            raise ValueError("任务不存在")
        source_id = task.source_chat_id
    latest = await gateway.latest_message_id(source_id)
    _, boundary = await gateway.expand_album_boundary(source_id, latest)
    async with database.session() as session:
        task = await session.get(RelayTask, task_id)
        if task is None:
            raise ValueError("任务不存在")
        task.relay_mode = mode
        task.paused = was_paused
        task.status = TaskStatus.PAUSED if was_paused else TaskStatus.BACKFILLING
        if mode in {RelayMode.LIVE_ONLY, RelayMode.HISTORY_ONLY}:
            task.history_end_message_id = latest
            task.normalized_end_message_id = boundary
        if mode is RelayMode.LIVE_ONLY:
            await session.execute(
                update(HistoryFinalization)
                .where(
                    HistoryFinalization.task_id == task_id,
                    HistoryFinalization.end_message_id <= boundary,
                    HistoryFinalization.completed_at.is_(None),
                    HistoryFinalization.cancelled_at.is_(None),
                )
                .values(cancelled_at=datetime.now(UTC), next_attempt_at=None)
            )
            # Read the final cursor after any in-flight send has finished pausing.
            previous_cursor = (
                task.delivery_cursor
                if task.delivery_cursor is not None
                else task.latest_processed_message_id
            )
            excluded_start = (
                previous_cursor + 1
                if previous_cursor is not None
                else task.normalized_start_message_id
            )
            if excluded_start <= boundary:
                session.add(
                    AuditLog(
                        admin_user_id=0,
                        action="relay.live_only_boundary",
                        object_type="relay_task",
                        object_id=str(task_id),
                        after={"excluded_start": excluded_start, "excluded_end": boundary},
                    )
                )
            await session.execute(
                update(RelayBatch)
                .where(
                    RelayBatch.task_id == task_id,
                    RelayBatch.source_last_message_id <= boundary,
                    RelayBatch.status.not_in([BatchStatus.SUCCESS, BatchStatus.SKIPPED]),
                )
                .values(
                    status=BatchStatus.SKIPPED,
                    completed_at=datetime.now(UTC),
                    error_code="MODE_SWITCH_LIVE_ONLY",
                    error_detail="管理员明确切换为从现在仅实时，跳过切换前未发送内容",
                )
            )
            task.latest_processed_message_id = boundary
            task.delivery_cursor = boundary
            task.discovered_highwater = boundary
            task.blocked_batch_id = None
            task.failure_count = 0
            task.history_last_source_time = None
            task.history_last_target_time = None
    if not was_paused:
        await supervisor.activate_task(task_id)
