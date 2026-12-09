from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime
from weakref import WeakValueDictionary

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from relay.contracts import TelegramGateway
from relay.db import Database
from relay.delete_sync import delete_guard
from relay.domain import BatchStatus, RelayMode, TaskStatus
from relay.models import AuditLog, HistoryFinalization, RelayBatch, RelayTask
from relay.pacing import HistoryPacing
from relay.supervisor import RelaySupervisor

_locks: WeakValueDictionary[tuple[int, int], asyncio.Lock] = WeakValueDictionary()


class ConfigurationConflict(ValueError):
    def __init__(self, revision: int) -> None:
        super().__init__("配置或运行状态已被后续操作修改，请刷新最新配置后重试；你的草稿仍保留")
        self.revision = revision


class ConfigurationApplyError(ValueError):
    """Boundary preparation failed; existing configuration was not committed."""


async def apply_task_configuration(
    database: Database,
    gateway: TelegramGateway | None,
    supervisor: RelaySupervisor,
    task_id: int,
    *,
    mode: RelayMode | None = None,
    history: HistoryPacing | None = None,
    live: HistoryPacing | None = None,
    expected_revision: int | None = None,
    sync_deletions: bool | None = None,
) -> dict[str, object]:
    identity = (id(database), task_id)
    lock = _locks.setdefault(identity, asyncio.Lock())
    async with lock:
        if history is not None:
            history = history.validated()
        if live is not None:
            live = live.validated()
        for strategy in (history, live):
            if strategy is not None and not all(
                math.isfinite(value)
                for value in (
                    strategy.speed_factor,
                    strategy.min_delay_seconds,
                    strategy.max_delay_seconds,
                    strategy.fixed_delay_seconds,
                )
            ):
                raise ValueError("发送节奏必须为有限数字")
        async with database.session() as session:
            stored = await session.get(RelayTask, task_id)
            if stored is None:
                raise ValueError("任务不存在")
            revision = stored.version
            if expected_revision is not None and expected_revision != revision:
                raise ConfigurationConflict(revision)
            selected_mode = mode or stored.relay_mode
            mode_changed = selected_mode != stored.relay_mode
            source_id, was_paused = stored.source_chat_id, stored.paused
            was_active = not stored.paused and stored.status in {
                TaskStatus.RUNNING,
                TaskStatus.BACKFILLING,
                TaskStatus.CATCHING_UP,
            }
        latest = boundary = 0
        if mode_changed:
            if gateway is None or not getattr(gateway, "has_reader", True):
                raise ValueError("请先登录搬运账号，再切换搬运模式")
            await supervisor.pause_task(task_id, persist=True, invalidate_configuration=False)
            try:
                latest = await gateway.latest_message_id(source_id)
                _, boundary = await gateway.expand_album_boundary(source_id, latest)
            except Exception as exc:
                async with database.session() as session:
                    current = await session.get(RelayTask, task_id)
                    if current is not None and current.version != revision:
                        raise ConfigurationConflict(current.version) from exc
                raise ConfigurationApplyError(
                    "切换失败：配置未更改，任务已安全暂停；请检查账号和网络后重试"
                ) from exc
            if selected_mode is RelayMode.LIVE_ONLY:
                cancel = getattr(supervisor, "cancel_history_finalizations", None)
                if cancel is not None:
                    await cancel(task_id)
        async with delete_guard(database, task_id), database.session() as session:
            stored = await session.get(RelayTask, task_id)
            if stored is None:
                raise ValueError("任务不存在")
            changed = await session.scalar(
                update(RelayTask)
                .where(RelayTask.id == task_id, RelayTask.version == revision)
                .values(version=revision + 1)
                .returning(RelayTask.id)
                .execution_options(synchronize_session=False)
            )
            if changed is None:
                await session.refresh(stored)
                raise ConfigurationConflict(stored.version)
            stored.version = revision + 1
            previous_sync = stored.delete_sync_enabled_at is not None
            if sync_deletions is not None and sync_deletions != previous_sync:
                stored.delete_sync_enabled_at = datetime.now(UTC) if sync_deletions else None
            if history is not None:
                stored.history_pacing_mode = history.mode
                stored.history_speed_factor = history.speed_factor
                stored.history_min_delay_seconds = history.min_delay_seconds
                stored.history_max_delay_seconds = history.max_delay_seconds
                stored.history_fixed_delay_seconds = history.fixed_delay_seconds
            if live is not None:
                stored.live_pacing_mode = live.mode
                stored.live_fixed_delay_seconds = live.fixed_delay_seconds
                stored.live_random_min_seconds = live.min_delay_seconds
                stored.live_random_max_seconds = live.max_delay_seconds
            if mode_changed:
                await _apply_mode(session, stored, selected_mode, latest, boundary, was_paused)
            session.add(
                AuditLog(
                    admin_user_id=0,
                    action="task.configuration_applied",
                    object_type="relay_task",
                    object_id=str(task_id),
                    before={"revision": revision, "sync_deletions": previous_sync},
                    after={
                        "revision": revision + 1,
                        "mode": selected_mode.value,
                        "sync_deletions": stored.delete_sync_enabled_at is not None,
                    },
                )
            )
        reload_pending = False
        generation = getattr(supervisor, "control_generation", lambda _: 0)(task_id)
        if not was_paused and (mode_changed or was_active):
            try:
                await supervisor.activate_task(task_id)
            except Exception:
                async with database.session() as session:
                    changed = await session.scalar(
                        update(RelayTask)
                        .where(RelayTask.id == task_id, RelayTask.version == revision + 1)
                        .values(paused=True, status=TaskStatus.PAUSED)
                        .returning(RelayTask.id)
                    )
                if changed is not None:
                    try:
                        await supervisor.pause_task(
                            task_id,
                            persist=True,
                            invalidate_configuration=False,
                            expected_generation=generation,
                        )
                    except Exception:
                        pass
                    reload_pending = True
        async with database.session() as session:
            current = await session.get(RelayTask, task_id)
            paused = current.paused if current is not None else True
            superseded = current is None or current.version != revision + 1
        return {
            "applied": True,
            "revision": revision + 1,
            "reload_pending": reload_pending,
            "paused": paused,
            "superseded": superseded,
            "state": "superseded"
            if superseded
            else "applied_paused"
            if reload_pending
            else "applied",
        }


async def _apply_mode(
    session: AsyncSession,
    task: RelayTask,
    mode: RelayMode,
    latest: int,
    boundary: int,
    was_paused: bool,
) -> None:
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
                HistoryFinalization.task_id == task.id,
                HistoryFinalization.end_message_id <= boundary,
                HistoryFinalization.completed_at.is_(None),
                HistoryFinalization.cancelled_at.is_(None),
            )
            .values(cancelled_at=datetime.now(UTC), next_attempt_at=None)
        )
        previous_cursor = (
            task.delivery_cursor
            if task.delivery_cursor is not None
            else task.latest_processed_message_id
        )
        excluded_start = (
            previous_cursor + 1 if previous_cursor is not None else task.normalized_start_message_id
        )
        if excluded_start <= boundary:
            session.add(
                AuditLog(
                    admin_user_id=0,
                    action="relay.live_only_boundary",
                    object_type="relay_task",
                    object_id=str(task.id),
                    after={"excluded_start": excluded_start, "excluded_end": boundary},
                )
            )
        await session.execute(
            update(RelayBatch)
            .where(
                RelayBatch.task_id == task.id,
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


async def change_relay_mode(
    database: Database,
    gateway: TelegramGateway,
    supervisor: RelaySupervisor,
    task_id: int,
    mode: RelayMode,
) -> None:
    await apply_task_configuration(database, gateway, supervisor, task_id, mode=mode)
