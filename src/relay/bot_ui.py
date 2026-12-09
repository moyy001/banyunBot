"""Admin Bot router composition, command dispatch, navigation, and compatibility exports."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, cast

from aiogram import F, Router
from aiogram.filters import BaseFilter, Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.types.base import TelegramObject
from sqlalchemy import func, select

from relay.account_pool import WebAccountLoginService
from relay.audit_labels import audit_status_label
from relay.bot_accounts import (
    BotAccountManager,
    build_bot_accounts_router,
    premium_status_text,
    require_reader,
)
from relay.bot_channels import BotChannelManager, build_bot_channels_router
from relay.bot_commands import COMMAND_MAP, command_help
from relay.bot_group_menu import build_bot_group_router, group_input_middleware, group_keyboard
from relay.bot_help import HELP_TOPICS
from relay.bot_image_rules import EditDetectorRule, register_image_rules
from relay.bot_login import BotLoginCoordinator, build_bot_login_router
from relay.bot_menu import BotMenuService, default_markup, reference_keyboard
from relay.bot_menu_editor import build_bot_menu_editor_router
from relay.bot_notifications import (
    NOTIFICATION_PRESETS,
    EditNotification,
    register_notification_command,
    register_notification_editor,
)
from relay.bot_pages import (
    PageCapture,
    answer_event,
    button,
    edit_callback_message,
    keyboard,
    page_task_id,
    show_event,
)
from relay.bot_task_controls import EditHistoryPacing, EditLivePacing, register_task_controls
from relay.bot_task_creation import AddRelay, register_task_creation
from relay.bot_task_pages import (
    MODE_LABELS,
    PACING_PRESETS,
    home_keyboard,
    home_summary,
    load_task,
    mode_label,
    pacing_summary,
    refresh_if_running,
    register_task_pages,
    task_card,
    task_keyboard,
    task_settings_keyboard,
    task_settings_text,
)
from relay.bot_text_rules import EditTextRule, register_text_rules
from relay.bot_workflow import BotWorkflowGuard
from relay.config import Settings
from relay.contracts import TelegramGateway
from relay.db import Database
from relay.domain import BatchStatus, ItemStatus
from relay.models import ProcessingItem, RelayAuditRun, RelayBatch, RelayTask
from relay.notifier import BotNotifier
from relay.operator_tools import health_payload, setup_payload
from relay.reconciliation import RelayReconciler
from relay.supervisor import RelaySupervisor

# Public names historically provided by relay.bot_ui.
__all__ = [
    "AddRelay",
    "AdminOnly",
    "EditDetectorRule",
    "EditHistoryPacing",
    "EditLivePacing",
    "EditNotification",
    "EditTextRule",
    "MODE_LABELS",
    "NOTIFICATION_PRESETS",
    "PACING_PRESETS",
    "PageCapture",
    "answer_event",
    "build_router",
    "button",
    "edit_callback_message",
    "home_keyboard",
    "home_summary",
    "keyboard",
    "load_task",
    "mode_label",
    "pacing_summary",
    "page_task_id",
    "refresh_if_running",
    "show_event",
    "task_card",
    "task_keyboard",
    "task_settings_keyboard",
    "task_settings_text",
]


class AdminOnly(BaseFilter):
    def __init__(self, admin_ids: frozenset[int]) -> None:
        self.admin_ids = admin_ids

    async def __call__(self, event: Message | CallbackQuery) -> bool:
        return event.from_user is not None and event.from_user.id in self.admin_ids


def build_router(
    settings: Settings,
    database: Database,
    gateway: TelegramGateway,
    supervisor: RelaySupervisor,
    notifier: BotNotifier,
    reconciler: RelayReconciler,
    bot_menu: BotMenuService | None = None,
    account_login: WebAccountLoginService | None = None,
    bot_login: BotLoginCoordinator | None = None,
) -> Router:
    bot_login = bot_login or BotLoginCoordinator(settings, account_login, bot_menu)
    workflow = BotWorkflowGuard(bot_menu, gateway=gateway)
    if bot_menu is not None:
        bot_menu.workflow_guard = workflow
    accounts_manager = BotAccountManager(settings, database, account_login)
    channels_manager = BotChannelManager(settings, database, gateway)
    router = Router(name="admin-ui")
    router.message.filter(AdminOnly(settings.admin_user_ids))
    router.callback_query.filter(AdminOnly(settings.admin_user_ids))

    async def leave_pending_input(
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        # These callbacks navigate or start a fresh task editor. Creation's mode/pacing/target
        # callbacks retain their draft and use separate prefixes and explicit FSM filters.
        if isinstance(event, CallbackQuery) and (event.data or "").startswith(
            ("home:", "ops:", "pick:", "choose:", "help:", "task:", "text:", "image:", "notify:")
        ):
            state = data.get("state")
            if isinstance(state, FSMContext):
                await state.clear()
        return await handler(event, data)

    router.callback_query.middleware(leave_pending_input)

    if bot_menu is not None:

        async def synchronize_buttons(
            handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
            event: TelegramObject,
            data: dict[str, Any],
        ) -> Any:
            result = await handler(event, data)
            mutation = isinstance(event, Message) or (
                isinstance(event, CallbackQuery)
                and any(
                    part in (event.data or "")
                    for part in (
                        "_set:",
                        "_confirm:",
                        ":toggle:",
                        ":preset:",
                        ":digest:",
                        ":mode:",
                        ":delete:",
                        ":pause:",
                        ":retry_all:",
                        ":skip:",
                    )
                )
            )
            if mutation:
                await bot_menu.synchronize()
            return result

        router.message.middleware(synchronize_buttons)
        router.callback_query.middleware(synchronize_buttons)

    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(
            "频道与内容功能可用下方常驻按钮；每条来源 → 接收绑定独立设置。",
            reply_markup=(
                group_keyboard(bot_menu=bot_menu)
                if message.chat.type in {"group", "supergroup"}
                else reference_keyboard()
            ),
        )
        await message.answer(await home_summary(database, supervisor), reply_markup=home_keyboard())

    async def configuration_center(event: Message | CallbackQuery | PageCapture) -> None:
        await show_event(
            event,
            "⚙️ 设置中心\n\n"
            "先点要设置的功能，再选择任务。\n\n"
            "🚚 搬运模式：历史 + 实时、仅历史、从现在仅实时。\n"
            "⏱ 发送节奏：历史与实时独立设置，常用预设直接点选。\n"
            "✍️ 内容处理：换词、删行、屏蔽/触发词、链接、后缀、图片检测。\n"
            "🔔 通知：精简/标准/全部、私聊/群、逐项开关。\n\n"
            "常用功能直接点下面按钮，无需记住更多命令。\n"
            "登录账号、管理频道和修改规则均可在 Bot 完成。",
            default_markup("config"),
        )

    async def open_task_page(
        event: Message | CallbackQuery | PageCapture, action: str, task_id: int
    ) -> None:
        task = await load_task(database, task_id)
        if task is None:
            await show_event(
                event,
                f"任务 #{task_id} 不存在，请重新选择。",
                keyboard([button("📋 搬运任务", "home:tasks")]),
            )
            return
        if action in {"pause_confirm", "resume_confirm"}:
            paused = action == "pause_confirm"
            if not paused and not await require_reader(gateway, event, answer=False):
                return
            if task.paused == paused:
                await show_event(
                    event,
                    f"任务 #{task_id} 当前已经{'暂停' if paused else '恢复'}，无需重复操作。",
                    task_keyboard(task),
                )
                return
            await show_event(
                event,
                f"{'⏸ 暂停' if paused else '▶️ 恢复'}任务 #{task_id}\n"
                f"{task.source_title} → {task.target_title}\n\n"
                + (
                    "暂停会停止后续处理，正在发送的批次会安全结束，保存进度。"
                    if paused
                    else "恢复后从保存的进度继续；失败阻塞仍需先处理。"
                ),
                keyboard(
                    [
                        button(
                            "确认暂停" if paused else "确认恢复",
                            f"task:{'pause_set' if paused else 'resume_set'}:{task_id}",
                        )
                    ],
                    [button("取消，返回任务", f"task:view:{task_id}")],
                ),
            )
            return
        page = task_pages.get(action)
        if page is None:
            await answer_event(event, "该功能入口不存在", show_alert=True)
            return
        await page(event, task_id)

    async def task_picker(
        event: Message | CallbackQuery | PageCapture, action: str = "view", offset: int = 0
    ) -> None:
        if action not in task_pages and action not in {"pause_confirm", "resume_confirm"}:
            await answer_event(event, "功能不存在", show_alert=True)
            return
        offset = max(0, offset)
        async with database.session() as session:
            total = int(await session.scalar(select(func.count()).select_from(RelayTask)) or 0)
            if total and offset >= total:
                offset = ((total - 1) // 10) * 10
            tasks = list(
                await session.scalars(
                    select(RelayTask).order_by(RelayTask.id.desc()).offset(offset).limit(10)
                )
            )
        label = next(
            (
                spec.description.split("：")[0]
                for spec in COMMAND_MAP.values()
                if spec.task_action == action
            ),
            "搬运任务",
        )
        rows = [
            [
                button(
                    f"#{task.id} {task.source_title[:14]} → {task.target_title[:14]}",
                    f"choose:{action}:{task.id}",
                )
            ]
            for task in tasks
        ]
        navigation = []
        if offset:
            navigation.append(button("上一页", f"pick:{action}:{max(0, offset - 10)}"))
        if offset + 10 < total:
            navigation.append(button("下一页", f"pick:{action}:{offset + 10}"))
        if navigation:
            rows.append(navigation)
        rows.extend(
            [
                [button("➕ 创建任务", "home:add")],
                [button("⚙️ 设置中心", "home:config"), button("⬅️ 返回首页", "home:cancel")],
            ]
        )
        text = f"📋 {label} · 选择任务\n\n共 {total} 个任务" + (
            f"，第 {offset // 10 + 1} 页。\n点击对应来源 → 目标进入该功能。"
            if tasks
            else "。\n还没有任务，请先登录搬运账号，再创建任务。"
        )
        await show_event(event, text, keyboard(*rows))

    @router.message(
        Command(*[name for name in COMMAND_MAP if name not in {"start", "notify_here"}])
    )
    async def command_dispatch(message: Message, state: FSMContext, command: CommandObject) -> None:
        await state.clear()
        name, argument = command.command, (command.args or "").strip()
        spec = COMMAND_MAP[name]
        if name == "add":
            await begin_add(message, state)
        elif spec.task_action:
            if argument:
                if not argument.isdecimal() or int(argument) <= 0:
                    await message.answer(
                        f"用法：{spec.usage}\n例：/{name} 12\n也可不写任务 ID，点下面按钮选择。",
                        reply_markup=keyboard(
                            [button("📋 选择任务", f"pick:{spec.task_action}:0")]
                        ),
                    )
                    return
                await open_task_page(message, spec.task_action, int(argument))
            elif name == "settings":
                await configuration_center(message)
            else:
                await task_picker(message, spec.task_action)
        elif name == "tasks":
            await task_picker(message)
        elif name in {"overview", "cancel"}:
            await message.answer(
                await home_summary(database, supervisor), reply_markup=home_keyboard()
            )
        elif name == "status":
            await status(message)
        elif name == "global":
            await settings_page(message)
        elif name == "accounts":
            await accounts_page(message)
        elif name == "web":
            await web_page(message)
        elif name in {"check", "health"}:
            await operations_page(message, name)
        elif name == "buttons":
            await synchronize_page(message)
        elif name == "commands":
            await show_event(message, command_help(), help_navigation())
        elif name == "help":
            await help_page(message)

    def help_navigation() -> InlineKeyboardMarkup:
        return keyboard(
            [button("🌐 网页后台", "home:web"), button("❓ 使用帮助", "home:help")],
            [button("⚙️ 设置中心", "home:config"), button("⬅️ 首页", "home:cancel")],
        )

    async def operations_page(
        event: Message | CallbackQuery | PageCapture, name: str, offset: int = 0
    ) -> None:
        offset = max(0, offset)
        if name == "check":
            payload: dict[str, Any] = await setup_payload(
                database,
                gateway,
                account_login,
                settings,
                event.bot.get_me if not isinstance(event, PageCapture) and event.bot else None,
                offset,
                10,
            )
            marks = {"passed": "✅", "warning": "⚠️", "failed": "❌", "unknown": "❔"}
            lines = ["🔎 配置检查", ""]
            for check in payload["checks"]:
                lines.append(
                    f"{marks.get(check['status'], '❔')} {check['label']}：{check['detail']}"
                )
            for task in payload["tasks"]:
                lines.append(f"任务 #{task['id']}：{task['detail']}")
            lines.extend(["", "缺少账号时点击登录账号，再检查来源和目标权限。"])
        else:
            payload = cast(
                dict[str, Any],
                await health_payload(database, supervisor, settings, gateway, offset, 10),
            )
            heartbeat_labels = {
                "fresh": "正常",
                "stale": "过期，请检查服务",
                "missing": "尚未生成",
                "waiting_account": "等待登录搬运账号",
                "unknown": "未检测",
            }
            summary = payload["summary"]
            lines = [
                "🩺 运行检查",
                "",
                f"数据库：查询正常 · 任务 {payload['total_tasks']} 个",
                f"心跳：{heartbeat_labels.get(payload['heartbeat']['status'], '未知')}",
                f"待发送 {summary['pending']} 批 · 阻塞 {summary['blocked']} 批"
                f" · 已成功 {summary['successful']} 批",
            ]
            for index, storage in enumerate(payload["storage"], start=1):
                free = storage.get("free_bytes")
                free_text = f"{free / 1024**3:.1f} GB" if isinstance(free, int) else "未知"
                storage_label = {"ok": "正常", "low": "空间不足"}.get(storage["status"], "未检测")
                writable = "可写" if storage.get("writable") else "不可写"
                lines.append(f"存储 {index}：{storage_label} · 可用 {free_text} · {writable}")
            for task in payload["tasks"]:
                lines.append(f"任务 #{task['id']}：{task['label']}")
        navigation = []
        if offset:
            navigation.append(button("上一页", f"ops:{name}:{max(0, offset - 10)}"))
        if payload.get("has_more"):
            navigation.append(button("下一页", f"ops:{name}:{offset + 10}"))
        rows = [navigation] if navigation else []
        rows.extend(operations_navigation().inline_keyboard)
        await show_event(event, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))

    async def synchronize_page(event: Message | CallbackQuery | PageCapture) -> None:
        if bot_menu is None:
            text = "按钮同步服务尚未连接，请检查服务启动配置。"
        else:
            result = await bot_menu.synchronize(settings.admin_user_ids)
            text = (
                f"命令菜单：{'已同步' if result['commands'] else '同步失败，请检查网络'}\n"
                f"管理消息更新：{result['updated']} 条 · 失败 {result['failed']} 条"
                f"\n常驻键盘更新：{result.get('reply_updated', 0)} 个会话"
            )
        await show_event(
            event,
            "🔄 按钮与命令同步\n\n" + text + "\n\n"
            "点击“菜单按钮设置”修改名称、显示状态与排列顺序。\n"
            "启动时自动设置命令菜单；运行中每 30 秒同步已记录的管理消息。"
            "常驻键盘的改动以新消息更新；群内按钮会直接更新，可点击“主菜单”重新打开。",
            operations_navigation(),
        )

    def operations_navigation() -> InlineKeyboardMarkup:
        return keyboard(
            [button("🔘 菜单按钮设置", "menuset:home")],
            [button("⬅️ 系统运维", "home:operations")],
            [button("🌐 网页后台", "home:web"), button("返回首页", "home:cancel")],
        )

    @router.callback_query(F.data == "home:operations")
    async def operations_center(callback: CallbackQuery) -> None:
        await show_event(
            callback,
            "🛠 系统运维\n\n"
            "运行状态：任务、队列与检测器。\n"
            "配置检查：数据库、Bot、账号及频道权限。\n"
            "运行检查：心跳、存储空间和等待原因。\n"
            "全局参数：查看部署级运行配置。\n"
            "按钮同步：立即更新命令菜单和管理消息。",
            default_markup("operations"),
        )
        await callback.answer()

    @router.callback_query(
        F.data.in_({"ops:check", "ops:health", "ops:sync"})
        | F.data.startswith("ops:check:")
        | F.data.startswith("ops:health:")
    )
    async def operation_callback(callback: CallbackQuery) -> None:
        await callback.answer()
        parts = (callback.data or "").split(":")
        name = parts[1]
        if name == "sync":
            await synchronize_page(callback)
        else:
            await operations_page(callback, name, int(parts[2]) if len(parts) > 2 else 0)

    register_notification_command(router, notifier)

    @router.message(F.text.startswith("/"))
    async def unknown_command(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(
            "没有这个命令，尚未保存的输入已取消。\n输入 /help 查看完整说明，或点下面的设置入口。",
            reply_markup=keyboard(
                [button("⌨️ 全部命令", "help:commands")],
                [button("⚙️ 设置中心", "home:config"), button("⬅️ 首页", "home:cancel")],
            ),
        )

    @router.callback_query(F.data == "home:config")
    async def config_callback(callback: CallbackQuery) -> None:
        await configuration_center(callback)
        await callback.answer()

    @router.callback_query(F.data.startswith("pick:"))
    async def pick_callback(callback: CallbackQuery) -> None:
        _, action, offset = (callback.data or "").split(":", 2)
        await task_picker(callback, action, int(offset))
        await callback.answer()

    @router.callback_query(F.data.startswith("choose:"))
    async def choose_task_page(callback: CallbackQuery) -> None:
        _, action, task_id = (callback.data or "").split(":", 2)
        await open_task_page(callback, action, int(task_id))
        if action in {"pause_confirm", "resume_confirm"}:
            await callback.answer()

    @router.callback_query(F.data.startswith("help:"))
    async def help_topic(callback: CallbackQuery) -> None:
        topic = (callback.data or "").split(":", 1)[1]
        if topic == "commands":
            text = command_help()
        elif topic in HELP_TOPICS:
            title, detail = HELP_TOPICS[topic]
            text = f"{title}\n\n{detail}"
        else:
            await callback.answer("帮助主题不存在", show_alert=True)
            return
        await show_event(
            callback,
            text,
            keyboard(
                [button("⚙️ 设置中心", "home:config")],
                [button("⬅️ 帮助目录", "home:help"), button("返回首页", "home:cancel")],
            ),
        )
        await callback.answer()

    async def web_page(event: Message | CallbackQuery | PageCapture) -> None:
        url = settings.admin_web_public_url
        await show_event(
            event,
            "🌐 网页管理后台\n\n"
            + (f"管理地址：{url}\n\n" if settings.admin_web_enabled else "当前未启用网页后台。\n\n")
            + "网页包含任务、账号轮询、文字和图片规则、通知、Bot 按钮配置以及运行检查。\n"
            "本地地址 127.0.0.1 只能在运行项目的电脑打开，手机点击不会连接到电脑。\n"
            "本地启动入口：http://127.0.0.1:8090/\n"
            "在电脑浏览器打开入口，点“进入管理后台”。远程部署请使用实际后台地址。\n"
            "后台令牌在本地配置，Bot 不会显示或索取令牌。",
            keyboard(
                [button("👤 账号与权限说明", "home:accounts")],
                [button("⬅️ 设置中心", "home:config"), button("返回首页", "home:cancel")],
            ),
        )

    async def accounts_page(event: Message | CallbackQuery | PageCapture) -> None:
        await accounts_manager.show(event)

    @router.callback_query(F.data == "home:web")
    async def web_callback(callback: CallbackQuery) -> None:
        await web_page(callback)
        await callback.answer()

    @router.callback_query(F.data == "home:accounts")
    async def accounts_callback(callback: CallbackQuery) -> None:
        await accounts_page(callback)
        await callback.answer()

    begin_add = register_task_creation(router, database, gateway, supervisor)

    @router.callback_query(F.data == "home:tasks")
    async def list_tasks(callback: CallbackQuery) -> None:
        await task_picker(callback)
        await callback.answer()

    @router.callback_query(F.data == "home:overview")
    async def overview_page(callback: Message | CallbackQuery | PageCapture) -> None:
        await show_event(
            callback,
            await home_summary(database, supervisor),
            home_keyboard(),
        )
        await answer_event(callback, "总览已刷新")

    # Register on the admin router itself so its filters and middleware apply to every feature.
    task_pages = register_task_pages(router, database, gateway, supervisor)
    task_pages["text"] = register_text_rules(router, database, supervisor)
    task_pages["image"] = register_image_rules(router, settings, database, supervisor, notifier)
    task_pages["notify"] = register_notification_editor(router, database, notifier)
    task_pages.update(register_task_controls(router, database, gateway, supervisor, reconciler))

    @router.callback_query(
        F.data.startswith("task:pause_confirm:") | F.data.startswith("task:resume_confirm:")
    )
    async def pause_resume_confirm_page(callback: CallbackQuery) -> None:
        parts = (callback.data or "").split(":")
        await open_task_page(callback, parts[1], int(parts[2]))
        await callback.answer()

    @router.callback_query(F.data == "home:status")
    async def status(callback: Message | CallbackQuery | PageCapture) -> None:
        running = sum(1 for item in supervisor.runtimes.values() if item.mode == "running")
        async with database.session() as session:
            failed = int(
                await session.scalar(
                    select(func.count())
                    .select_from(ProcessingItem)
                    .where(ProcessingItem.status == ItemStatus.FAILED)
                )
                or 0
            )
            queued = int(
                await session.scalar(
                    select(func.count())
                    .select_from(RelayBatch)
                    .where(RelayBatch.status.in_([BatchStatus.QUEUED, BatchStatus.SENDING]))
                )
                or 0
            )
            blocked = int(
                await session.scalar(
                    select(func.count())
                    .select_from(RelayBatch)
                    .where(
                        RelayBatch.status.in_(
                            [BatchStatus.FAILED, BatchStatus.AMBIGUOUS, BatchStatus.UNSUPPORTED]
                        )
                    )
                )
                or 0
            )
            latest_audit = await session.scalar(
                select(RelayAuditRun).order_by(RelayAuditRun.created_at.desc()).limit(1)
            )
        audit_line = (
            f"{audit_status_label(latest_audit.status)} · 任务 #{latest_audit.task_id} · "
            f"{len(latest_audit.issues)} 个问题"
            if latest_audit is not None
            else "暂无"
        )
        premium_text = await premium_status_text(gateway)
        await show_event(
            callback,
            "📊 系统运行状态\n\n"
            f"运行中任务：{running}\n"
            f"已加载任务：{len(supervisor.runtimes)}\n"
            f"排队/发送中批次：{queued}\n"
            f"阻塞批次：{blocked}；旧版失败记录：{failed}\n"
            f"最近总核对：{audit_line}\n\n"
            f"搬运账号：{'已连接' if getattr(gateway, 'has_reader', True) else '等待登录'}\n"
            f"搬运账号 Premium：{premium_text}\n"
            "自定义表情保护：已开启\n"
            "去重：固定开启\n"
            "数据库：连接正常",
            keyboard(
                [button("🔄 刷新状态", "home:status")],
                [button("⬅️ 返回首页", "home:cancel")],
            ),
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data == "home:settings")
    async def settings_page(callback: Message | CallbackQuery | PageCapture) -> None:
        detector_names = [
            name
            for name, enabled in (
                ("OCR", settings.ocr_enabled),
                ("二维码", settings.qr_enabled),
                ("Logo", settings.logo_enabled),
            )
            if enabled
        ]
        web_state = "已启用" if settings.admin_web_enabled else "未启用"
        premium_text = await premium_status_text(gateway)
        await show_event(
            callback,
            "⚙️ 全局设置\n\n"
            "【运行与队列】\n"
            f"日志保留：{settings.log_retention_days} 天\n"
            f"最大任务并行：{settings.max_task_concurrency}\n"
            f"失败自动尝试：{settings.max_retry_attempts} 次\n"
            f"全局发送最小间隔：{settings.global_send_min_interval_seconds:g} 秒\n"
            f"缺口扫描：每 {settings.gap_scan_interval_seconds} 秒\n\n"
            "【媒体与检测】\n"
            f"相册等待：{settings.album_settle_ms}ms + {settings.album_recheck_ms}ms\n"
            f"已启用检测器：{('、'.join(detector_names) or '无')}\n"
            "自定义表情搬运：保护开启\n"
            f"搬运账号 Premium：{premium_text}\n\n"
            "【Web 管理后台】\n"
            f"状态：{web_state}\n"
            f"入口：{settings.admin_web_public_url if settings.admin_web_enabled else '-'}\n\n"
            "【凭据】\n"
            "密钥与 Session：仅进程配置，Bot 内不展示\n"
            "全局参数来自本地 .env，修改后需要重启。\n"
            "Windows 本地：使用“停止本地服务.cmd”和“启动本地服务.cmd”。\n"
            "Linux Docker：按部署教程使用 update.sh 或重启容器。\n"
            "任务参数可直接从 Bot“设置中心”或网页修改。",
            reply_markup=keyboard(
                [button("📊 运行状态", "home:status"), button("📋 任务设置", "home:tasks")],
                [button("❓ 配置帮助", "home:help")],
                [button("⬅️ 返回首页", "home:cancel")],
            ),
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data == "home:help")
    async def help_page(callback: Message | CallbackQuery | PageCapture) -> None:
        await show_event(
            callback,
            "❓ 使用帮助目录\n\n"
            "新用户：账号与权限 → 创建任务 → 设置节奏 → 配置通知。\n"
            "需要修改：点击“设置中心”，进入相应分类。\n"
            "进入设置中心后点“历史节奏”或“通知设置”，再选择任务。\n"
            "通过任务选择按钮进入，无需记住任务编号。\n\n"
            "按钮预设一点即保存，自定义内容按页面提示输入。\n"
            "暂停、恢复、删除和跳过都有明确操作入口；“取消输入”不会停止已有任务。\n"
            "以下每一项包含用途、操作步骤、例子和限制：",
            reply_markup=keyboard(
                [button("🔘 菜单按钮与入口说明", "help:commands")],
                *[[button(title, f"help:{key}")] for key, (title, _) in HELP_TOPICS.items()],
                [button("⚙️ 设置中心", "home:config")],
                [button("⬅️ 返回首页", "home:cancel")],
            ),
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data == "home:cancel")
    async def cancel(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await callback.message.edit_text(  # type: ignore[union-attr]
            await home_summary(database, supervisor),
            reply_markup=(
                group_keyboard(bot_menu=bot_menu)
                if callback.message and callback.message.chat.type in {"group", "supergroup"}
                else home_keyboard()
            ),
        )
        await callback.answer()

    if bot_menu is not None:

        async def capture_page(
            section: str, task_id: int
        ) -> tuple[str, InlineKeyboardMarkup | None]:
            target = PageCapture()
            await open_task_page(target, section, task_id)
            return target.text, target.markup

        bot_menu.page_renderer = capture_page

    from relay.bot_reference import build_reference_router

    combined = Router(name="relay-bot-ui")
    combined.message.outer_middleware(bot_login.middleware)
    combined.callback_query.outer_middleware(bot_login.middleware)
    combined.message.outer_middleware(workflow.middleware)
    combined.callback_query.outer_middleware(workflow.middleware)
    combined.message.outer_middleware(group_input_middleware)
    combined.callback_query.outer_middleware(group_input_middleware)
    combined.include_router(build_bot_login_router(bot_login))
    combined.include_router(build_bot_group_router(settings, database, bot_menu))
    combined.include_router(build_bot_menu_editor_router(settings, bot_menu))
    combined.include_router(build_bot_channels_router(channels_manager))
    combined.include_router(build_bot_accounts_router(accounts_manager))
    combined.include_router(
        build_reference_router(
            settings,
            database,
            gateway,
            supervisor,
            account_login,
            bot_menu,
            bot_login,
            channels_manager,
            accounts_manager,
        )
    )
    combined.include_router(router)
    return combined
