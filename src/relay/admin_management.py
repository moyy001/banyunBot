from __future__ import annotations

import asyncio
import base64
import math
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from aiohttp import web
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from relay.bot_menu import BotMenuService
from relay.bot_ui import NOTIFICATION_PRESETS, refresh_if_running
from relay.config import Settings
from relay.contracts import TelegramGateway
from relay.db import Database
from relay.domain import NotificationMode, RelayMode, RuleKind, TaskStatus
from relay.image_api import rule_options
from relay.models import (
    AuditLog,
    DetectorRule,
    NotificationSetting,
    RelayBatch,
    RelayTask,
    TextRule,
)
from relay.pacing import (
    IMMEDIATE_PACING,
    ORIGINAL_PACING,
    pacing_from_live_task,
    pacing_from_payload,
    pacing_from_task,
    pacing_payload,
)
from relay.queueing import BatchQueueRepository
from relay.rules import ReplacementRule, validate_rule
from relay.supervisor import RelaySupervisor
from relay.task_service import TaskApplicationService
from relay.task_settings import (
    ConfigurationApplyError,
    ConfigurationConflict,
    apply_task_configuration,
)


def register_management_routes(
    app: web.Application,
    database: Database,
    supervisor: RelaySupervisor,
    gateway: TelegramGateway | None,
    settings: Settings | None,
    menu: BotMenuService | None,
    locks: dict[int, asyncio.Lock],
    invalidate: Callable[[], None],
) -> None:
    def fail(message: str, status: int = 400) -> web.HTTPException:
        return web.HTTPBadRequest(text=message) if status == 400 else web.HTTPNotFound(text=message)

    async def body(request: web.Request) -> dict[str, Any]:
        try:
            value = await request.json()
        except (ValueError, TypeError) as exc:
            raise fail("请求内容不是有效 JSON") from exc
        if not isinstance(value, dict):
            raise fail("请求内容必须为对象")
        return value

    def pacing(value: object) -> Any:
        parsed = pacing_from_payload(value)
        for number in (
            parsed.speed_factor,
            parsed.min_delay_seconds,
            parsed.max_delay_seconds,
            parsed.fixed_delay_seconds,
        ):
            if not math.isfinite(number):
                raise ValueError("发送节奏必须为有限数字")
        return parsed

    async def task(request: web.Request) -> int:
        try:
            task_id = int(request.match_info["task_id"])
        except ValueError as exc:
            raise fail("任务 ID 必须为整数") from exc
        async with database.session() as session:
            if await session.get(RelayTask, task_id) is None:
                raise fail("任务不存在", 404)
        return task_id

    async def changed(task_id: int, action: str) -> dict[str, Any]:
        async with database.session() as session:
            session.add(
                AuditLog(
                    admin_user_id=0,
                    action=f"web.{action}",
                    object_type="relay_task",
                    object_id=str(task_id),
                )
            )
        invalidate()
        return {"ok": True, "bot_sync": await menu.synchronize(task_id=task_id) if menu else None}

    @web.middleware
    async def validation(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        try:
            return await handler(request)
        except ConfigurationConflict as exc:
            return web.json_response(
                {
                    "ok": False,
                    "error": str(exc),
                    "code": "configuration_changed",
                    "revision": exc.revision,
                },
                status=409,
            )
        except ConfigurationApplyError as exc:
            return web.json_response(
                {
                    "ok": False,
                    "error": str(exc),
                    "code": "configuration_not_applied",
                    "applied": False,
                    "paused": True,
                },
                status=503,
            )
        except (ValueError, KeyError, TypeError) as exc:
            return web.json_response({"ok": False, "error": str(exc)[:240]}, status=400)
        except IntegrityError:
            return web.json_response(
                {"ok": False, "error": "该映射或规则已存在，请刷新后检查"}, status=409
            )
        except web.HTTPException as exc:
            # API errors keep the same JSON contract used by the Vue client.
            if request.path.startswith("/admin/api/") and exc.status in {400, 404}:
                return web.json_response({"ok": False, "error": exc.text}, status=exc.status)
            raise

    app.middlewares.append(validation)

    async def targets(_: web.Request) -> web.Response:
        if gateway is None or not getattr(gateway, "has_reader", True):
            return web.json_response({"ok": True, "targets": [], "ready": False})
        values = await gateway.list_writable_targets(limit=100)
        return web.json_response(
            {
                "ok": True,
                "ready": True,
                "targets": [{"id": str(item.chat_id), "title": item.title} for item in values],
            }
        )

    async def create(request: web.Request) -> web.Response:
        value = await body(request)
        start_paused = value.get("start_paused", False)
        if not isinstance(start_paused, bool):
            raise fail("创建后暂停必须为布尔值")
        if gateway is None or not getattr(gateway, "has_reader", True):
            raise fail("请先添加搬运账号")
        async with database.session() as session:
            service = TaskApplicationService(session, gateway)
            source = await service.resolve_start(str(value.get("source_link", "")))
            end = (
                await service.resolve_start(str(value["end_link"]))
                if value.get("end_link")
                else None
            )
            draft = await service.prepare_draft(
                source,
                int(value["target_id"]),
                RelayMode(value["mode"]),
                pacing(value.get("history", pacing_payload(ORIGINAL_PACING))),
                history_end=end,
                live_pacing=pacing(value.get("live", pacing_payload(IMMEDIATE_PACING))),
            )
            administrator = (
                min(settings.admin_user_ids) if settings and settings.admin_user_ids else 0
            )
            created = await service.create(draft, administrator)
            if start_paused:
                created.paused = True
                created.status = TaskStatus.PAUSED
            task_id = created.id
        if not start_paused:
            await supervisor.activate_task(task_id)
        result = await changed(task_id, "create")
        result["task_id"] = task_id
        result["paused"] = start_paused
        return web.json_response(result)

    async def detail(request: web.Request) -> web.Response:
        task_id = await task(request)
        async with database.session() as session:
            item = await session.get(RelayTask, task_id)
            assert item is not None
            notification = await session.get(NotificationSetting, task_id)
            texts = list(
                await session.scalars(
                    select(TextRule).where(TextRule.task_id == task_id).order_by(TextRule.priority)
                )
            )
            images = list(
                await session.scalars(
                    select(DetectorRule)
                    .where(DetectorRule.task_id == task_id)
                    .order_by(DetectorRule.id)
                )
            )
            batches = list(
                await session.scalars(
                    select(RelayBatch)
                    .where(
                        RelayBatch.task_id == task_id,
                        RelayBatch.status.in_(["failed", "ambiguous", "unsupported"]),
                    )
                    .order_by(RelayBatch.source_first_message_id)
                    .limit(200)
                )
            )
        flags = list(NOTIFICATION_PRESETS["all"])
        return web.json_response(
            {
                "ok": True,
                "task": {
                    "id": item.id,
                    "source": item.source_title,
                    "target": item.target_title,
                    "mode": item.relay_mode.value,
                    "paused": item.paused,
                    "sync_deletions": item.delete_sync_enabled_at is not None,
                    "revision": item.version,
                    "history": pacing_payload(pacing_from_task(item)),
                    "live": pacing_payload(pacing_from_live_task(item)),
                },
                "texts": [
                    {
                        "id": r.id,
                        "kind": r.kind.value,
                        "pattern": r.pattern,
                        "replacement": r.replacement,
                        "ignore_case": r.ignore_case,
                        "enabled": r.enabled,
                        "priority": r.priority,
                    }
                    for r in texts
                ],
                "images": [
                    {
                        "id": r.id,
                        "detector": r.detector,
                        "pattern": r.pattern,
                        "enabled": r.enabled,
                        "has_template": bool(r.options.get("template_path")),
                        "image_action": r.options.get("action", "notify"),
                        "replacement": r.options.get("replacement", ""),
                    }
                    for r in images
                ],
                "notifications": (
                    {
                        "mode": notification.mode.value,
                        "channel_id": str(notification.channel_id)
                        if notification.channel_id is not None
                        else "",
                        "message_thread_id": notification.message_thread_id,
                        "history_digest_every": notification.history_digest_every,
                        **{key: getattr(notification, key) for key in flags},
                    }
                    if notification
                    else None
                ),
                "failures": [
                    {
                        "id": b.id,
                        "status": b.status.value,
                        "first": b.source_first_message_id,
                        "last": b.source_last_message_id,
                        "error": b.error_detail or b.error_code,
                    }
                    for b in batches
                ],
                "detectors": {
                    "ocr": bool(settings and settings.ocr_enabled),
                    "qr": bool(settings and settings.qr_enabled),
                    "logo": bool(settings and settings.logo_enabled),
                },
            }
        )

    async def save_settings(request: web.Request) -> web.Response:
        task_id, value = await task(request), await body(request)
        mode = RelayMode(value["mode"])
        history, live = pacing(value["history"]), pacing(value["live"])
        revision = value.get("revision")
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
            return web.json_response(
                {
                    "ok": False,
                    "error": "配置缺少版本，请刷新页面后重试；你的草稿仍保留",
                    "code": "configuration_changed",
                },
                status=409,
            )
        if "sync_deletions" in value and not isinstance(value["sync_deletions"], bool):
            raise fail("跟随源帖删除必须为布尔值")
        result = await apply_task_configuration(
            database,
            gateway,
            supervisor,
            task_id,
            mode=mode,
            history=history,
            live=live,
            expected_revision=revision,
            sync_deletions=value.get("sync_deletions"),
        )
        # Audit is already committed by the application service. Telegram menu editing
        # remains on its periodic synchronization path, not this save's critical path.
        invalidate()
        return web.json_response({"ok": True, "bot_sync": {"pending": bool(menu)}, **result})

    async def notifications(request: web.Request) -> web.Response:
        task_id, value = await task(request), await body(request)
        flags = NOTIFICATION_PRESETS["all"]
        mode = NotificationMode(value["mode"])
        channel = int(value["channel_id"]) if value.get("channel_id") else None
        thread = int(value["message_thread_id"]) if value.get("message_thread_id") else None
        every = int(value["history_digest_every"])
        if every not in {10, 20, 50} or (thread is not None and thread <= 0):
            raise fail("摘要间隔或话题 ID 无效")
        if mode is not NotificationMode.PRIVATE and channel is None:
            raise fail("群/频道通知模式必须填写通知目标 ID")
        if any(type(value.get(key)) is not bool for key in flags):
            raise fail("通知开关必须为布尔值")
        async with locks.setdefault(task_id, asyncio.Lock()):
            async with database.session() as session:
                item = await session.get(NotificationSetting, task_id)
                if item is None:
                    raise fail("通知配置不存在", 404)
                item.mode, item.channel_id, item.message_thread_id = mode, channel, thread
                item.history_digest_every = every
                for key in flags:
                    setattr(item, key, value[key])
            return web.json_response(await changed(task_id, "notifications"))

    async def notification_test(request: web.Request) -> web.Response:
        task_id = await task(request)
        if supervisor.notifier is None:
            raise fail("通知服务未启动")
        await supervisor.notifier.test(task_id)
        return web.json_response(await changed(task_id, "notification_test"))

    async def text_rule(request: web.Request) -> web.Response:
        task_id, value = await task(request), await body(request)
        async with locks.setdefault(task_id, asyncio.Lock()):
            kind = RuleKind(value.get("kind", "plain"))
            if value.get("action") != "delete":
                if (
                    type(value.get("enabled", True)) is not bool
                    or type(value.get("ignore_case", True)) is not bool
                ):
                    raise fail("规则开关无效")
                rule = ReplacementRule(
                    kind,
                    str(value["pattern"]),
                    str(value.get("replacement", "")),
                    ignore_case=value.get("ignore_case", True),
                )
                validate_rule(rule)
            async with database.session() as session:
                if value.get("id"):
                    item = await session.get(TextRule, int(value["id"]))
                    if item is None or item.task_id != task_id:
                        raise fail("规则不存在", 404)
                else:
                    priority = (
                        int(
                            await session.scalar(
                                select(func.coalesce(func.max(TextRule.priority), -10)).where(
                                    TextRule.task_id == task_id
                                )
                            )
                            or 0
                        )
                        + 10
                    )
                    item = TextRule(task_id=task_id, priority=priority)
                    session.add(item)
                if value.get("action") == "delete":
                    if not value.get("id"):
                        raise fail("删除规则必须指定 ID")
                    await session.delete(item)
                else:
                    item.kind, item.pattern, item.replacement = kind, rule.pattern, rule.replacement
                    item.enabled, item.ignore_case = value.get("enabled", True), rule.ignore_case
            await refresh_if_running(database, supervisor, task_id)
            return web.json_response(await changed(task_id, "text_rule"))

    async def image_rule(request: web.Request) -> web.Response:
        task_id, value = await task(request), await body(request)
        new_path: Path | None = None
        removed_path: Path | None = None
        async with locks.setdefault(task_id, asyncio.Lock()):
            try:
                async with database.session() as session:
                    item = (
                        await session.get(DetectorRule, int(value["id"]))
                        if value.get("id")
                        else None
                    )
                    if value.get("id") and (item is None or item.task_id != task_id):
                        raise fail("检测规则不存在", 404)
                    if value.get("action") == "delete":
                        if item is None:
                            raise fail("删除规则必须指定 ID")
                        if item.detector == "logo" and settings is not None:
                            raw_path = str(item.options.get("template_path", ""))
                            if raw_path:
                                candidate = settings.logo_template_dir.joinpath(raw_path).resolve()
                                directory = (settings.logo_template_dir / str(task_id)).resolve()
                                if candidate.is_relative_to(directory) and candidate.is_file():
                                    # A legacy rule can share its template with another rule.
                                    others = list(
                                        await session.scalars(
                                            select(DetectorRule).where(
                                                DetectorRule.id != item.id,
                                                DetectorRule.detector == "logo",
                                            )
                                        )
                                    )
                                    if not any(
                                        settings.logo_template_dir.joinpath(
                                            str(other.options.get("template_path", ""))
                                        ).resolve()
                                        == candidate
                                        for other in others
                                    ):
                                        removed_path = candidate
                        await session.delete(item)
                    elif item is not None:
                        if type(value.get("enabled")) is not bool:
                            raise fail("检测开关无效")
                        item.enabled = value["enabled"]
                        if "pattern" in value:
                            pattern = str(value["pattern"]).strip()
                            if not pattern or len(pattern) > 2000:
                                raise fail("匹配内容不能为空或超过 2000 字")
                            item.pattern = pattern
                        if "image_action" in value:
                            item.options = {
                                **item.options,
                                **rule_options(
                                    item.detector,
                                    {
                                        "action": value["image_action"],
                                        "replacement": value.get("replacement", ""),
                                    },
                                ),
                            }
                        if item.options.get("action", "notify") != "notify":
                            if len(item.pattern) > 300:
                                raise fail("图片编辑匹配文字最多 300 字")
                            if item.enabled:
                                service = getattr(
                                    getattr(supervisor, "processor", None), "image_api", None
                                )
                                config = await service.store.load() if service is not None else None
                                if config is None or not config.enabled or not config.api_key:
                                    raise fail("请先配置并启用图片 API，再开启编辑规则")
                    else:
                        detector, pattern = str(value["detector"]), str(value["pattern"]).strip()
                        if detector not in {"ocr", "qr", "logo"} or not pattern:
                            raise fail("检测器和匹配内容无效")
                        options: dict[str, Any] = dict(
                            rule_options(
                                detector,
                                {
                                    "action": value.get("image_action", "notify"),
                                    "replacement": value.get("replacement", ""),
                                },
                            )
                        )
                        is_edit = options["action"] != "notify"
                        if is_edit and len(pattern) > 300:
                            raise fail("图片编辑匹配文字最多 300 字")
                        enabled = value.get("enabled", not is_edit)
                        if type(enabled) is not bool:
                            raise fail("图片规则启用状态无效")
                        if is_edit and enabled:
                            service = getattr(
                                getattr(supervisor, "processor", None), "image_api", None
                            )
                            config = await service.store.load() if service is not None else None
                            if config is None or not config.enabled or not config.api_key:
                                raise fail("请先配置并启用图片 API，再开启编辑规则")
                        if detector == "logo":
                            if settings is None:
                                raise fail("Logo 配置未启用")
                            from io import BytesIO

                            from PIL import Image

                            raw = base64.b64decode(value["template"], validate=True)
                            if len(raw) > 2 * 1024 * 1024:
                                raise fail("Logo 模板最大 2 MB")
                            with Image.open(BytesIO(raw)) as image:
                                if image.width * image.height > 16_000_000:
                                    raise fail("Logo 模板尺寸过大")
                                image.verify()
                            directory = settings.logo_template_dir / str(task_id)
                            directory.mkdir(parents=True, exist_ok=True)
                            new_path = directory / f"{uuid4().hex}.png"
                            with Image.open(BytesIO(raw)) as image:
                                image.convert("RGB").save(new_path, format="PNG")
                            options["template_path"] = str(new_path)
                        session.add(
                            DetectorRule(
                                task_id=task_id,
                                detector=detector,
                                pattern=pattern[:2000],
                                options=options,
                                enabled=enabled,
                            )
                        )
            except BaseException:
                if new_path is not None:
                    new_path.unlink(missing_ok=True)
                raise
            # Only remove the owned file after the database deletion has committed.
            if removed_path is not None:
                removed_path.unlink(missing_ok=True)
            await refresh_if_running(database, supervisor, task_id)
            return web.json_response(await changed(task_id, "image_rule"))

    async def remove(request: web.Request) -> web.Response:
        task_id = await task(request)
        async with locks.setdefault(task_id, asyncio.Lock()):
            await supervisor.pause_task(task_id, persist=False)
            async with database.session() as session:
                await session.execute(delete(RelayTask).where(RelayTask.id == task_id))
            return web.json_response(await changed(task_id, "delete"))

    async def skip(request: web.Request) -> web.Response:
        task_id, value = await task(request), await body(request)
        async with locks.setdefault(task_id, asyncio.Lock()):
            async with database.session() as session:
                skipped = await BatchQueueRepository(session).skip(
                    task_id,
                    int(value["batch_id"]),
                    confirmed_received=value.get("confirmed_received") is True,
                    confirmed_not_delivered=value.get("confirmed_not_delivered") is True,
                )
            if not skipped:
                raise fail("该批次状态已改变，请刷新后重试")
            await supervisor.wake_task(task_id)
            return web.json_response(await changed(task_id, "skip"))

    async def menu_get(_: web.Request) -> web.Response:
        return web.json_response(
            menu.payload() if menu else {"ok": True, "buttons": [], "sync": {"available": False}}
        )

    async def menu_save(request: web.Request) -> web.Response:
        if menu is None:
            raise fail("Bot 菜单服务未启动")
        value = await body(request)
        async with menu.lock:
            if value.get("action") != "sync":
                menu.update(value.get("buttons"), reset=value.get("action") == "reset")
        await menu.synchronize(settings.admin_user_ids if settings else frozenset())
        async with database.session() as session:
            session.add(AuditLog(admin_user_id=0, action="web.bot_menu", object_type="bot_menu"))
        return web.json_response(menu.payload())

    app.router.add_get("/admin/api/management/targets", targets)
    app.router.add_post("/admin/api/management/tasks", create)
    app.router.add_get("/admin/api/management/tasks/{task_id}", detail)
    for route, handler in {
        "settings": save_settings,
        "notifications": notifications,
        "notification-test": notification_test,
        "text-rules": text_rule,
        "image-rules": image_rule,
        "delete": remove,
        "skip": skip,
    }.items():
        app.router.add_post(f"/admin/api/management/tasks/{{task_id}}/{route}", handler)
    app.router.add_get("/admin/api/bot/menu", menu_get)
    app.router.add_post("/admin/api/bot/menu", menu_save)
