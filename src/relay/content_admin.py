from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from aiohttp import web
from sqlalchemy import select

from relay.content_policy import (
    apply_content_policy,
    entity_payload,
    load_content_settings,
    parse_entities,
    save_content_settings,
    validate_content_settings,
)
from relay.db import Database
from relay.domain import MessageBatch, SourceMessage
from relay.models import AuditLog, RelayTask, TextRule
from relay.rules import ReplacementRule

if TYPE_CHECKING:
    from relay.bot_menu import BotMenuService
    from relay.supervisor import RelaySupervisor


def register_content_routes(
    app: web.Application,
    database: Database,
    supervisor: RelaySupervisor,
    menu: BotMenuService | None,
    locks: dict[int, asyncio.Lock],
    invalidate: Callable[[], None],
) -> None:
    async def resolve_task(request: web.Request) -> int:
        try:
            task_id = int(request.match_info["task_id"])
        except ValueError as exc:
            raise web.HTTPBadRequest(text="任务 ID 必须为整数") from exc
        async with database.session() as session:
            if task_id <= 0 or await session.get(RelayTask, task_id) is None:
                raise web.HTTPNotFound(text="任务不存在")
        return task_id

    async def read_body(request: web.Request) -> dict[str, Any]:
        value = await request.json()
        if not isinstance(value, dict):
            raise ValueError("请求内容必须为对象")
        return value

    async def content(request: web.Request) -> web.Response:
        try:
            task_id = await resolve_task(request)
            if request.method == "GET":
                async with database.session() as session:
                    settings = await load_content_settings(session, task_id)
            else:
                payload = await read_body(request)
                async with locks.setdefault(task_id, asyncio.Lock()):
                    async with database.session() as session:
                        before = await load_content_settings(session, task_id)
                        settings = await save_content_settings(session, task_id, payload)
                        session.add(
                            AuditLog(
                                admin_user_id=0,
                                action="web.content_settings",
                                object_type="relay_task",
                                object_id=str(task_id),
                                before=before,
                                after=settings,
                            )
                        )
                invalidate()
                await supervisor.wake_task(task_id)
                if menu is not None:
                    await menu.synchronize(task_id=task_id)
            return web.json_response({"ok": True, "settings": settings})
        except (ValueError, KeyError, TypeError) as exc:
            return web.json_response({"ok": False, "error": str(exc)[:500]}, status=400)

    async def preview(request: web.Request) -> web.Response:
        try:
            task_id = await resolve_task(request)
            payload = await read_body(request)
            text = payload.get("text")
            if not isinstance(text, str) or len(text.encode("utf-16-le")) > 16384:
                raise ValueError("预览文字必须为字符串，最多 8192 个 UTF-16 单位")
            entities = parse_entities(text, payload.get("entities", []))
            async with database.session() as session:
                settings = await load_content_settings(session, task_id)
                if "settings" in payload:
                    if not isinstance(payload["settings"], dict):
                        raise ValueError("试验内容配置必须为对象")
                    settings = validate_content_settings({**settings, **payload["settings"]})
                stored = list(
                    await session.scalars(
                        select(TextRule)
                        .where(TextRule.task_id == task_id)
                        .order_by(TextRule.priority)
                    )
                )
            rules = [
                ReplacementRule(
                    row.kind,
                    row.pattern,
                    row.replacement,
                    row.ignore_case,
                    row.priority,
                    row.enabled,
                )
                for row in stored
            ]
            batch = MessageBatch(
                task_id, 0, [SourceMessage(0, 1, datetime.now(UTC), text=text, entities=entities)]
            )
            result = await asyncio.to_thread(apply_content_policy, batch, settings, rules)
            message = result.batch.messages[0]
            return web.json_response(
                {
                    "ok": True,
                    "filtered": result.filtered,
                    "reason": result.reason,
                    "original": text,
                    "result": message.text,
                    "entities": [entity_payload(item) for item in message.entities],
                }
            )
        except (ValueError, KeyError, TypeError) as exc:
            return web.json_response({"ok": False, "error": str(exc)[:500]}, status=400)

    app.router.add_get("/admin/api/tasks/{task_id}/content", content)
    app.router.add_post("/admin/api/tasks/{task_id}/content", content)
    app.router.add_post("/admin/api/tasks/{task_id}/content/preview", preview)
