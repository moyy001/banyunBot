from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from relay.authorization import ensure_can_create
from relay.authorization_models import TaskOwnership
from relay.contracts import ResolvedMessageLink, TelegramGateway
from relay.domain import RelayMode, TaskPhase, TaskStatus
from relay.models import NotificationSetting, RelayTask
from relay.pacing import IMMEDIATE_PACING, ORIGINAL_PACING, HistoryPacing
from relay.repositories import TaskRepository
from relay.task_permissions import inspect_task_route


class TaskValidationError(ValueError):
    pass


@dataclass(slots=True, frozen=True)
class TaskDraft:
    source: ResolvedMessageLink
    target_chat_id: int
    target_title: str
    normalized_start_message_id: int
    relay_mode: RelayMode
    history_pacing: HistoryPacing
    history_end_message_id: int
    normalized_end_message_id: int
    live_pacing: HistoryPacing


class TaskApplicationService:
    def __init__(
        self,
        session: AsyncSession,
        gateway: TelegramGateway,
        admin_ids: Collection[int] | None = None,
    ) -> None:
        self.session = session
        self.gateway = gateway
        self.tasks = TaskRepository(session)
        self.admin_ids = frozenset(admin_ids) if admin_ids is not None else None

    async def resolve_start(self, link: str) -> ResolvedMessageLink:
        resolved = await self.gateway.resolve_message_link(link)
        access = await self.gateway.inspect_chat_access(resolved.chat_id)
        if not access.readable:
            raise TaskValidationError("用户账号没有来源频道读取权限")
        return resolved

    async def prepare_draft(
        self,
        source: ResolvedMessageLink,
        target_chat_id: int,
        relay_mode: RelayMode = RelayMode.HISTORY_AND_LIVE,
        history_pacing: HistoryPacing = ORIGINAL_PACING,
        history_end: ResolvedMessageLink | None = None,
        live_pacing: HistoryPacing = IMMEDIATE_PACING,
    ) -> TaskDraft:
        source_access, access = await inspect_task_route(
            self.gateway, source.chat_id, target_chat_id
        )
        if not source_access.readable:
            raise TaskValidationError("用户账号没有来源频道读取权限")
        if not access.can_send_messages or not access.can_send_media:
            raise TaskValidationError("用户账号缺少目标频道发消息或发媒体权限")
        if await self.tasks.would_create_cycle(source.chat_id, target_chat_id):
            raise TaskValidationError("该映射会形成搬运循环")

        normalized = source.album_first_message_id or source.message_id
        if history_end is not None:
            if history_end.chat_id != source.chat_id:
                raise TaskValidationError("历史终点必须与起点属于同一来源频道")
            history_end_message_id = history_end.message_id
            normalized_end = history_end.album_last_message_id or history_end.message_id
        else:
            history_end_message_id = await self.gateway.latest_message_id(source.chat_id)
            _, normalized_end = await self.gateway.expand_album_boundary(
                source.chat_id, history_end_message_id
            )
        if normalized_end < normalized:
            raise TaskValidationError("历史终点不得早于归一化后的起点")
        return TaskDraft(
            source,
            target_chat_id,
            access.title,
            normalized,
            relay_mode,
            history_pacing.validated(),
            history_end_message_id,
            normalized_end,
            live_pacing.validated(),
        )

    async def create(self, draft: TaskDraft, admin_user_id: int) -> RelayTask:
        # Existing administrative call sites remain compatible; customer routers pass real admins.
        await ensure_can_create(
            self.session,
            admin_user_id,
            self.admin_ids if self.admin_ids is not None else {admin_user_id},
        )
        if self.session.get_bind().dialect.name == "postgresql":
            # Web and Bot can confirm different drafts at the same time. Hold the graph
            # write lock until commit so their fresh cycle checks see each committed edge.
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(:mapping_graph)"),
                {"mapping_graph": 0x54475242},
            )
        if await self.tasks.would_create_cycle(draft.source.chat_id, draft.target_chat_id):
            raise TaskValidationError("该映射会形成搬运循环，请重新检查频道绑定")
        task = RelayTask(
            source_chat_id=draft.source.chat_id,
            source_title=draft.source.chat_title,
            target_chat_id=draft.target_chat_id,
            target_title=draft.target_title,
            start_message_id=draft.source.message_id,
            normalized_start_message_id=draft.normalized_start_message_id,
            relay_mode=draft.relay_mode,
            history_pacing_mode=draft.history_pacing.mode,
            history_speed_factor=draft.history_pacing.speed_factor,
            history_min_delay_seconds=draft.history_pacing.min_delay_seconds,
            history_max_delay_seconds=draft.history_pacing.max_delay_seconds,
            history_fixed_delay_seconds=draft.history_pacing.fixed_delay_seconds,
            history_end_message_id=draft.history_end_message_id,
            normalized_end_message_id=draft.normalized_end_message_id,
            phase=TaskPhase.BACKFILL,
            live_pacing_mode=draft.live_pacing.mode,
            live_fixed_delay_seconds=draft.live_pacing.fixed_delay_seconds,
            live_random_min_seconds=draft.live_pacing.min_delay_seconds,
            live_random_max_seconds=draft.live_pacing.max_delay_seconds,
            discovered_highwater=draft.normalized_start_message_id - 1,
            delivery_cursor=draft.normalized_start_message_id - 1,
            status=TaskStatus.BACKFILLING,
        )
        self.session.add(task)
        await self.session.flush()
        if draft.relay_mode is RelayMode.LIVE_ONLY:
            await self.tasks.record_source_exclusion(
                task.id, draft.normalized_start_message_id, draft.normalized_end_message_id
            )
        self.session.add(TaskOwnership(task_id=task.id, user_id=admin_user_id))
        task_notification = NotificationSetting(task_id=task.id, private_user_id=admin_user_id)
        self.session.add(task_notification)
        await self.session.flush()
        return task
