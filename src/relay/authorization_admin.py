from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from aiohttp import web
from sqlalchemy import select

from relay.account_pool import WebAccountLoginService
from relay.authorization import AuthorizationError, AuthorizationService
from relay.config import Settings
from relay.db import Database
from relay.models import AuditLog, RelayTask
from relay.supervisor import RelaySupervisor

_account_deletion_lock = asyncio.Lock()


async def delete_managed_account(
    database: Database,
    supervisor: RelaySupervisor,
    account_login: WebAccountLoginService,
    account_id: str,
    *,
    confirm: bool = False,
) -> dict[str, Any]:
    """Preview and recheck account deletion for both authenticated web and Bot callers."""
    async with _account_deletion_lock:
        preview = await account_login.pool.delete_preview(account_id)
        async with database.session() as session:
            tasks = list(await session.scalars(select(RelayTask).order_by(RelayTask.id)))
        affected: list[dict[str, Any]] = []
        if preview["allowed"]:
            for task in tasks:
                if preview.get("reader") is True:
                    affected.append(
                        {
                            "id": task.id,
                            "source": task.source_title,
                            "target": task.target_title,
                            "paused": task.paused,
                        }
                    )
                    continue
                assignment = await account_login.pool.route_assignment(
                    task.source_chat_id, task.target_chat_id, task_id=task.id, force=True
                )
                if any(
                    str(account["account_id"]) == account_id and account["eligible"]
                    for account in assignment.accounts
                ):
                    affected.append(
                        {
                            "id": task.id,
                            "source": task.source_title,
                            "target": task.target_title,
                            "paused": task.paused,
                        }
                    )
        preview["tasks"] = affected
        preview["task_count"] = len(affected)
        preview["message"] = (
            "删除只移除这个账号。受影响任务会先暂停，绑定、规则和已发布帖子保留；确认其他账号权限后可手动恢复。"
        )
        if preview.get("reader") is True:
            preview["message"] = (
                "这是当前监听账号，删除前会暂停全部任务。若有备用账号会自动接管监听；"
                "若无备用账号，登录新账号后可手动恢复。绑定、规则和已发布帖子保留。"
            )
        if not confirm:
            return {"ok": True, "preview": preview}
        if preview["allowed"] is not True:
            raise AuthorizationError(str(preview["reason"]))
        for affected_task in affected:
            await supervisor.pause_task(affected_task["id"])
        if not await account_login.delete_account(account_id):
            raise AuthorizationError("账号已经被删除，请刷新列表")
        async with database.session() as session:
            session.add(
                AuditLog(
                    admin_user_id=0,
                    action="account.delete",
                    object_type="telegram_account",
                    object_id=account_id,
                    after={"paused_tasks": [task["id"] for task in affected]},
                )
            )
        return {
            "ok": True,
            "deleted": True,
            "account_id": account_id,
            "paused_tasks": [task["id"] for task in affected],
            "preview": preview,
        }


def register_authorization_routes(
    app: web.Application,
    database: Database,
    settings: Settings | None,
    supervisor: RelaySupervisor,
    account_login: WebAccountLoginService | None = None,
    invalidate: Callable[[], None] | None = None,
) -> None:
    service = AuthorizationService(database, settings.admin_user_ids if settings else ())

    async def body(request: web.Request) -> dict[str, Any]:
        try:
            value = await request.json()
        except (ValueError, TypeError) as exc:
            raise AuthorizationError("请求内容不是有效 JSON") from exc
        if not isinstance(value, dict):
            raise AuthorizationError("请求内容必须为对象")
        return value

    async def users(_: web.Request) -> web.Response:
        return web.json_response({"ok": True, "users": await service.list_grants()})

    async def user(request: web.Request) -> web.Response:
        try:
            user_id = int(request.match_info["user_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "用户 ID 必须为整数"}, status=400)
        value = await service.get_grant(user_id)
        return web.json_response(
            {"ok": True, "user": value} if value else {"ok": False, "error": "授权用户不存在"},
            status=200 if value else 404,
        )

    async def save(request: web.Request) -> web.Response:
        try:
            value = await service.save_grant(await body(request))
            if not value["active"]:
                for task in await service.list_owned_tasks(value["user_id"]):
                    if not task.paused:
                        await supervisor.pause_task(task.id)
            async with database.session() as session:
                session.add(
                    AuditLog(
                        admin_user_id=0,
                        action="web.authorization.save",
                        object_type="commercial_grant",
                        object_id=str(value["user_id"]),
                        after={
                            key: value[key]
                            for key in ("enabled", "expires_at", "max_tasks", "daily_post_limit")
                        },
                    )
                )
            if invalidate:
                invalidate()
            return web.json_response(
                {"ok": True, "user": await service.get_grant(value["user_id"])}
            )
        except (AuthorizationError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def owner(request: web.Request) -> web.Response:
        try:
            value = await body(request)
            task_id, user_id = int(request.match_info["task_id"]), int(value["user_id"])
            result = await service.claim_owner(task_id, user_id)
            async with database.session() as session:
                session.add(
                    AuditLog(
                        admin_user_id=0,
                        action="web.authorization.owner",
                        object_type="relay_task",
                        object_id=str(task_id),
                        after={"user_id": user_id},
                    )
                )
            if invalidate:
                invalidate()
            return web.json_response(result)
        except (AuthorizationError, ValueError, KeyError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def account_delete(request: web.Request) -> web.Response:
        if account_login is None:
            return web.json_response({"ok": False, "error": "账号服务未启动"}, status=503)
        try:
            value = await body(request)
            confirm = value.get("confirm", False)
            if not isinstance(confirm, bool):
                raise AuthorizationError("删除确认必须为确认或取消")
            account_id = request.match_info["account_id"]
            result = await delete_managed_account(
                database, supervisor, account_login, account_id, confirm=confirm
            )
            if confirm and invalidate:
                invalidate()
            return web.json_response(result)
        except (AuthorizationError, ValueError, KeyError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    app.router.add_get("/admin/api/authorization/users", users)
    app.router.add_post("/admin/api/authorization/users", save)
    app.router.add_get("/admin/api/authorization/users/{user_id}", user)
    app.router.add_post("/admin/api/tasks/{task_id}/owner", owner)
    app.router.add_post("/admin/api/accounts/{account_id}/delete", account_delete)
