"""Fresh, public permission checks for an independently bound relay task."""

from __future__ import annotations

from typing import Any

from relay.contracts import ChatAccess, TelegramGateway
from relay.models import RelayTask


async def inspect_task_route(
    gateway: TelegramGateway, source_id: int, target_id: int, *, task_id: int = 0
) -> tuple[ChatAccess, ChatAccess]:
    """One contract for creation, startup and explicit task permission checks.

    The process reader must read the source. An eligible sender must independently
    satisfy the same route predicate used by MultiAccountGateway.send_batch.
    """
    source = await gateway.inspect_chat_access(source_id)
    route_assignment = getattr(gateway, "route_assignment", None)
    if route_assignment is None:
        return source, await gateway.inspect_chat_access(target_id)
    assignment = await route_assignment(source_id, target_id, task_id=task_id, force=True)
    sender = next((item for item in assignment.accounts if item.get("eligible") is True), None)
    target = ChatAccess(
        target_id,
        str(sender.get("target_title") or target_id) if sender else str(target_id),
        sender is not None,
        sender is not None,
        sender is not None,
    )
    return source, target


async def check_task_permissions(database: Any, gateway: Any, task_id: int) -> dict[str, Any]:
    """Callers authorize the current actor before asking for task details."""
    if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
        raise ValueError("任务不存在，请重新选择绑定")
    async with database.session() as session:
        task = await session.get(RelayTask, task_id)
        if task is None:
            raise ValueError("任务不存在，请重新选择绑定")
        source_id, target_id = task.source_chat_id, task.target_chat_id
        source_title, target_title = task.source_title, task.target_title
    if gateway is None or not bool(getattr(gateway, "has_reader", True)):
        raise ValueError("尚未登录搬运账号，请先点击登录账号完成登录，再检查频道权限")
    try:
        source_access, target_access = await inspect_task_route(
            gateway, source_id, target_id, task_id=task_id
        )
    except Exception:
        # RPC error messages can contain account details or supplied invite links. They
        # must never become Bot text, web JSON, or the new ValueError's chained cause.
        raise ValueError(
            "无法完成频道权限检查，请确认搬运账号已加入来源和接收频道，稍后重试"
        ) from None
    source_readable = bool(source_access.readable)
    can_send_messages = bool(target_access.can_send_messages)
    can_send_media = bool(target_access.can_send_media)
    problems = []
    if not source_readable:
        problems.append("来源频道不可读取，请确认搬运账号已经加入")
    if not can_send_messages:
        problems.append("接收频道不能发送文字，请授予搬运账号发帖权限")
    if not can_send_media:
        problems.append("接收频道不能发送媒体，请授予搬运账号媒体权限")
    return {
        "task_id": task_id,
        "source": source_title,
        "target": target_title,
        "source_readable": source_readable,
        "target_can_send_messages": can_send_messages,
        "target_can_send_media": can_send_media,
        "passed": not problems,
        "message": "权限检查通过：来源可读取，接收可发送文字和媒体"
        if not problems
        else "；".join(problems),
    }
