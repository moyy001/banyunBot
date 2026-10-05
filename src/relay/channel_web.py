"""Authenticated web operations for the shared channel directory and bindings."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from aiohttp import web
from sqlalchemy import String, cast, or_, select

from relay.channel_bindings import create_catalog_binding
from relay.channel_catalog import ChannelCatalogService
from relay.contracts import FloodWait
from relay.models import AuditLog, ChannelCatalogEntry, RelayTask


def register_channel_routes(
    app: web.Application,
    database: Any,
    gateway: Any,
    settings: Any,
    *,
    invalidate: Any = None,
) -> None:
    # The parent application authenticates every /admin/api route and checks mutation CSRF.
    catalog = ChannelCatalogService(database, gateway)

    def account_ready() -> bool:
        return gateway is not None and bool(getattr(gateway, "has_reader", True))

    def require_account() -> None:
        if not account_ready():
            raise ValueError("请先登录搬运账号，再添加频道或检查权限")

    def actor_id() -> int:
        if settings is None or not settings.admin_user_ids:
            raise ValueError("尚未配置管理员，无法管理频道目录")
        return int(min(settings.admin_user_ids))

    def positive_id(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError("频道目录 ID 必须为正整数")
        parsed = int(value)
        if parsed <= 0:
            raise ValueError("频道目录 ID 必须为正整数")
        return parsed

    async def body(request: web.Request) -> dict[str, Any]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("请求内容必须为对象")
        return payload

    async def audit(
        action: str, item_id: int, after: Any, object_type: str = "channel_catalog"
    ) -> None:
        async with database.session() as session:
            session.add(
                AuditLog(
                    admin_user_id=actor_id(),
                    action=action,
                    object_type=object_type,
                    object_id=str(item_id),
                    after=after,
                )
            )
        if invalidate is not None:
            invalidate()

    async def directory(request: web.Request) -> web.Response:
        try:
            actor_id()
            if request.method == "POST":
                require_account()
                payload = await body(request)
                kind, reference = payload.get("kind"), payload.get("ref")
                if not isinstance(kind, str) or not isinstance(reference, str):
                    raise ValueError("请填写频道类型和用户名、链接或 ID")
                if len(reference) > 512:
                    raise ValueError("频道链接过长")
                item = await catalog.add(kind, reference)
                await audit("web.channel_add", item.id, asdict(item))
                return web.json_response({"ok": True, "item": asdict(item)})
            kind = request.query.get("kind", "source")
            if kind not in {"source", "receiver"}:
                raise ValueError("频道类型应为 source 或 receiver")
            offset = int(request.query.get("offset", "0"))
            limit = int(request.query.get("limit", "20"))
            search = request.query.get("search", "").strip()
            if offset < 0 or not 1 <= limit <= 100 or len(search) > 100:
                raise ValueError("分页或搜索参数不正确")
            await catalog.seed_existing()
            async with database.session() as session:
                query = select(ChannelCatalogEntry).where(ChannelCatalogEntry.kind == kind)
                if search:
                    query = query.where(
                        or_(
                            ChannelCatalogEntry.title.contains(search, autoescape=True),
                            ChannelCatalogEntry.username.contains(
                                search.lstrip("@"), autoescape=True
                            ),
                            cast(ChannelCatalogEntry.chat_id, String).contains(
                                search, autoescape=True
                            ),
                        )
                    )
                entries = list(
                    await session.scalars(
                        query.order_by(ChannelCatalogEntry.id).offset(offset).limit(limit + 1)
                    )
                )
                has_more = len(entries) > limit
                entries = entries[:limit]
                column = RelayTask.source_chat_id if kind == "source" else RelayTask.target_chat_id
                bindings: dict[int, list[int]] = {}
                if entries:
                    for chat_id, task_id in await session.execute(
                        select(column, RelayTask.id)
                        .where(column.in_([entry.chat_id for entry in entries]))
                        .order_by(RelayTask.id)
                    ):
                        bindings.setdefault(chat_id, []).append(task_id)
                items = [
                    {
                        "id": entry.id,
                        "kind": entry.kind,
                        "chat_id": entry.chat_id,
                        "title": entry.title,
                        "username": entry.username,
                        "binding_count": len(bindings.get(entry.chat_id, [])),
                        "binding_ids": bindings.get(entry.chat_id, []),
                    }
                    for entry in entries
                ]
            return web.json_response(
                {
                    "ok": True,
                    "items": items,
                    "has_more": has_more,
                    "offset": offset,
                    "account_ready": account_ready(),
                }
            )
        except FloodWait as exc:
            return web.json_response(
                {"ok": False, "error": f"Telegram 暂时限流，请 {exc.seconds} 秒后重试"}, status=429
            )
        except (ValueError, TypeError, KeyError) as exc:
            return web.json_response({"ok": False, "error": str(exc)[:500]}, status=400)

    async def remove(request: web.Request) -> web.Response:
        try:
            actor_id()
            entry_id = positive_id(request.match_info["entry_id"])
            item = await catalog.get(entry_id)
            if item is None:
                return web.json_response({"ok": False, "error": "频道目录不存在"}, status=404)
            await catalog.remove(entry_id)
            await audit("web.channel_remove", entry_id, asdict(item))
            return web.json_response({"ok": True})
        except (ValueError, TypeError) as exc:
            return web.json_response({"ok": False, "error": str(exc)[:500]}, status=400)

    async def bind(request: web.Request) -> web.Response:
        try:
            administrator = actor_id()
            require_account()
            payload = await body(request)
            start_link = payload.get("start_link", "")
            if not isinstance(start_link, str) or len(start_link) > 512:
                raise ValueError("历史起始帖子链接不正确")
            task_id = await create_catalog_binding(
                database,
                gateway,
                settings,
                positive_id(payload.get("source_id")),
                positive_id(payload.get("receiver_id")),
                administrator,
                start_link=start_link.strip(),
            )
            await audit(
                "web.channel_binding", task_id, {"task_id": task_id, "paused": True}, "relay_task"
            )
            return web.json_response({"ok": True, "task_id": task_id, "paused": True})
        except FloodWait as exc:
            return web.json_response(
                {"ok": False, "error": f"Telegram 暂时限流，请 {exc.seconds} 秒后重试"}, status=429
            )
        except (ValueError, TypeError, KeyError) as exc:
            return web.json_response({"ok": False, "error": str(exc)[:500]}, status=400)

    async def check(request: web.Request) -> web.Response:
        try:
            actor_id()
            require_account()
            item = await catalog.get(positive_id(request.match_info["entry_id"]))
            if item is None:
                return web.json_response({"ok": False, "error": "频道目录不存在"}, status=404)
            access = await gateway.inspect_chat_access(item.chat_id)
            passed = (
                bool(access.readable)
                if item.kind == "source"
                else bool(access.can_send_messages and access.can_send_media)
            )
            message = (
                (
                    "来源频道可读取，权限检查通过"
                    if passed
                    else "来源频道不可读取，请确认搬运账号已经加入"
                )
                if item.kind == "source"
                else (
                    "接收频道可发送文字和媒体，权限检查通过"
                    if passed
                    else "接收频道发帖权限不足，请将搬运账号设为管理员并授予发帖和媒体权限"
                )
            )
            result = {
                "id": item.id,
                "kind": item.kind,
                "title": item.title,
                "chat_id": item.chat_id,
                "readable": bool(access.readable),
                "can_send_messages": bool(access.can_send_messages),
                "can_send_media": bool(access.can_send_media),
                "passed": passed,
                "message": message,
            }
            await audit("web.channel_check", item.id, result)
            return web.json_response({"ok": True, "permissions": result})
        except FloodWait as exc:
            return web.json_response(
                {"ok": False, "error": f"Telegram 暂时限流，请 {exc.seconds} 秒后重试"}, status=429
            )
        except (ValueError, TypeError) as exc:
            return web.json_response({"ok": False, "error": str(exc)[:500]}, status=400)
        except Exception as exc:
            return web.json_response(
                {
                    "ok": False,
                    "error": (
                        f"无法完成频道权限检查（{type(exc).__name__}），"
                        "请确认账号加入状态并稍后重试"
                    ),
                },
                status=400,
            )

    app.router.add_get("/admin/api/channels/catalog", directory)
    app.router.add_post("/admin/api/channels/catalog", directory)
    app.router.add_post("/admin/api/channels/catalog/{entry_id}/delete", remove)
    app.router.add_post("/admin/api/channels/catalog/{entry_id}/check", check)
    app.router.add_post("/admin/api/channels/bindings", bind)
