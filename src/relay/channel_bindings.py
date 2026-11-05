"""Create one independent task from the shared channel catalogue."""

from __future__ import annotations

from typing import Any

from sqlalchemy.exc import IntegrityError

from relay.channel_catalog import ChannelCatalogService
from relay.contracts import ResolvedMessageLink
from relay.domain import RelayMode, TaskStatus
from relay.pacing import IMMEDIATE_PACING, ORIGINAL_PACING
from relay.task_permissions import inspect_task_route
from relay.task_service import TaskApplicationService, TaskDraft


async def create_catalog_binding(
    database: Any,
    gateway: Any,
    settings: Any,
    source_id: int,
    receiver_id: int,
    actor_id: int,
    *,
    start_link: str = "",
) -> int:
    if actor_id not in settings.admin_user_ids:
        raise ValueError("频道目录由管理员管理")
    catalog = ChannelCatalogService(database, gateway)
    source = await catalog.get(source_id)
    receiver = await catalog.get(receiver_id)
    if source is None or source.kind != "source":
        raise ValueError("来源频道不存在，请重新选择")
    if receiver is None or receiver.kind != "receiver":
        raise ValueError("接收频道不存在，请重新选择")
    access = await gateway.inspect_chat_access(source.chat_id)
    if not access.readable:
        raise ValueError("搬运账号没有来源频道读取权限")
    try:
        async with database.session() as session:
            service = TaskApplicationService(session, gateway, settings.admin_user_ids)
            if start_link:
                resolved = await service.resolve_start(start_link)
                if resolved.chat_id != source.chat_id:
                    raise ValueError("起始帖子必须属于选中的来源频道")
                draft = await service.prepare_draft(
                    resolved, receiver.chat_id, RelayMode.HISTORY_AND_LIVE
                )
            else:
                latest = await gateway.latest_message_id(source.chat_id)
                resolved = ResolvedMessageLink(
                    source.chat_id, source.title, max(1, latest), None, None
                )
                if latest:
                    draft = await service.prepare_draft(
                        resolved, receiver.chat_id, RelayMode.LIVE_ONLY
                    )
                else:
                    _, target_access = await inspect_task_route(
                        gateway, source.chat_id, receiver.chat_id
                    )
                    if not target_access.can_send_messages or not target_access.can_send_media:
                        raise ValueError("请先授予搬运账号接收频道的发帖和媒体权限")
                    if await service.tasks.would_create_cycle(source.chat_id, receiver.chat_id):
                        raise ValueError("该映射会形成搬运循环")
                    draft = TaskDraft(
                        resolved,
                        receiver.chat_id,
                        target_access.title,
                        1,
                        RelayMode.LIVE_ONLY,
                        ORIGINAL_PACING,
                        0,
                        0,
                        IMMEDIATE_PACING,
                    )
            task = await service.create(draft, actor_id)
            task.paused = True
            task.status = TaskStatus.PAUSED
            return int(task.id)
    except IntegrityError as exc:
        raise ValueError("这条来源 → 接收绑定已经存在，请直接操作原任务") from exc
