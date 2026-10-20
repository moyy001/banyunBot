from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any, cast
from uuid import uuid4

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import BaseFilter, Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.types.base import TelegramObject
from sqlalchemy import delete, func, select

from relay.account_pool import WebAccountLoginService
from relay.audit_labels import audit_status_label
from relay.bot_accounts import BotAccountManager, build_bot_accounts_router
from relay.bot_channels import BotChannelManager, build_bot_channels_router
from relay.bot_commands import COMMAND_MAP, command_help
from relay.bot_group_menu import build_bot_group_router, group_input_middleware, group_keyboard
from relay.bot_help import HELP_TOPICS
from relay.bot_login import BotLoginCoordinator, build_bot_login_router
from relay.bot_menu import BotMenuService, default_markup, reference_keyboard
from relay.bot_menu_editor import build_bot_menu_editor_router
from relay.bot_workflow import BotWorkflowGuard
from relay.config import Settings
from relay.contracts import ResolvedMessageLink, TelegramGateway
from relay.db import Database
from relay.domain import (
    AuditScope,
    AuditStatus,
    BatchStatus,
    HistoryPacingMode,
    ItemStatus,
    NotificationMode,
    RelayMode,
    RuleKind,
    TaskStatus,
)
from relay.models import (
    DetectorRule,
    NotificationSetting,
    ProcessingItem,
    RelayAuditRun,
    RelayBatch,
    RelayTask,
    TextRule,
)
from relay.notifier import BotNotifier
from relay.operator_tools import health_payload, setup_payload
from relay.pacing import (
    FIXED_5_SECONDS,
    FIXED_30_SECONDS,
    IMMEDIATE_PACING,
    ORIGINAL_PACING,
    RANDOM_5_TO_30_SECONDS,
    SMART_PACING,
    HistoryPacing,
    pacing_from_live_task,
    pacing_from_payload,
    pacing_from_task,
    pacing_payload,
)
from relay.queueing import BatchQueueRepository
from relay.reconciliation import RelayReconciler
from relay.repositories import MaintenanceRepository, ProcessingRepository
from relay.rules import ReplacementRule, apply_replacements, validate_rule
from relay.supervisor import RelaySupervisor
from relay.task_service import TaskApplicationService, TaskValidationError
from relay.task_settings import apply_task_configuration, change_relay_mode


class AdminOnly(BaseFilter):
    def __init__(self, admin_ids: frozenset[int]) -> None:
        self.admin_ids = admin_ids

    async def __call__(self, event: Message | CallbackQuery) -> bool:
        return event.from_user is not None and event.from_user.id in self.admin_ids


class AddRelay(StatesGroup):
    waiting_start_link = State()
    choosing_mode = State()
    choosing_pacing = State()
    choosing_live_pacing = State()
    choosing_target = State()


class EditTextRule(StatesGroup):
    waiting_pattern = State()
    waiting_replacement = State()
    waiting_test_text = State()


class EditDetectorRule(StatesGroup):
    waiting_pattern = State()
    waiting_replacement = State()
    waiting_preview = State()


class EditNotification(StatesGroup):
    waiting_channel = State()


class EditHistoryPacing(StatesGroup):
    waiting_custom = State()


class EditLivePacing(StatesGroup):
    waiting_custom = State()


def button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def keyboard(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


@dataclass(slots=True)
class PageCapture:
    text: str = ""
    markup: InlineKeyboardMarkup | None = None


def page_task_id(event: Message | CallbackQuery | PageCapture, explicit: int | None = None) -> int:
    if explicit is not None:
        return explicit
    if isinstance(event, CallbackQuery):
        return int((event.data or "").rsplit(":", 1)[1])
    raise ValueError("请选择任务")


async def answer_event(
    event: Message | CallbackQuery | PageCapture,
    text: str | None = None,
    *,
    show_alert: bool = False,
) -> None:
    if isinstance(event, PageCapture):
        return
    if isinstance(event, CallbackQuery):
        await event.answer(text, show_alert=show_alert)
    elif text:
        await event.answer(text)


async def show_event(
    event: Message | CallbackQuery | PageCapture,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if reply_markup is None:
        reply_markup = keyboard([button("🔘 主菜单", "ref:menu")])
    if len(text.encode("utf-16-le")) > 7800:
        text = (
            text.encode("utf-16-le")[:7700].decode("utf-16-le", errors="ignore")
            + "\n…更多记录请在网页后台查看。"
        )
    if isinstance(event, PageCapture):
        event.text, event.markup = text, reply_markup
    elif isinstance(event, Message):
        await event.answer(text, reply_markup=reply_markup)
    else:
        await edit_callback_message(event, text, reply_markup)


def task_settings_text(task: RelayTask) -> str:
    return (
        f"⚙️ 任务 #{task.id} 设置中心\n"
        f"{task.source_title} → {task.target_title}\n\n"
        f"当前模式：{mode_label(task.relay_mode)}\n"
        f"历史节奏：{pacing_summary(pacing_from_task(task))}\n"
        f"实时节奏：{pacing_summary(pacing_from_live_task(task))}\n\n"
        "① 搬运策略：模式、历史节奏、实时节奏。\n"
        "② 内容处理：换词、删行、屏蔽/触发词、链接、后缀、图片检测。\n"
        "③ 通知与核对：投递目标、提醒开关、搬运规则。\n"
        "点击对应按钮查看当前值和选项，预设一点即保存。\n\n"
        "去重和自定义表情保护始终开启，无需另设开关。\n"
        "更换设置直接点下面按钮，返回后可继续设置其他项目。"
    )


async def edit_callback_message(
    callback: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        await callback.message.edit_text(text, reply_markup=reply_markup)  # type: ignore[union-attr]
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


def home_keyboard() -> InlineKeyboardMarkup:
    return default_markup("home")


MODE_LABELS = {
    RelayMode.HISTORY_AND_LIVE: "历史 + 实时",
    RelayMode.HISTORY_ONLY: "仅历史",
    RelayMode.LIVE_ONLY: "仅实时",
}


def mode_label(mode: RelayMode) -> str:
    return MODE_LABELS[RelayMode(mode)]


PACING_PRESETS = {
    "smart": SMART_PACING,
    "original": ORIGINAL_PACING,
    "fixed5": FIXED_5_SECONDS,
    "fixed30": FIXED_30_SECONDS,
    "immediate": IMMEDIATE_PACING,
    "random5_30": RANDOM_5_TO_30_SECONDS,
}


def pacing_summary(pacing: HistoryPacing) -> str:
    if pacing.mode.value == "immediate":
        return "立即发送（无历史等待）"
    if pacing.mode.value == "fixed_interval":
        return f"固定每批等待 {pacing.fixed_delay_seconds:g} 秒"
    if pacing.mode.value == "random_interval":
        return f"每批随机 {pacing.min_delay_seconds:g}–{pacing.max_delay_seconds:g} 秒（落库一次）"
    if pacing.speed_factor == 1 and pacing.min_delay_seconds == 0 and pacing.max_delay_seconds == 0:
        return "按原频道相邻消息时间差"
    return (
        f"按源时间差 ÷ {pacing.speed_factor:g}，"
        f"每批等待 {pacing.min_delay_seconds:g}–{pacing.max_delay_seconds:g} 秒"
    )


def task_keyboard(task: RelayTask) -> InlineKeyboardMarkup:
    return default_markup("task", task.id, paused=task.paused)


def task_settings_keyboard(task_id: int) -> InlineKeyboardMarkup:
    return default_markup("settings", task_id)


NOTIFICATION_PRESETS: dict[str, dict[str, bool]] = {
    "essential": {
        "notify_history_progress": False,
        "notify_history_complete": True,
        "notify_live_discovered": False,
        "notify_live_delivered": False,
        "notify_audit_anomaly": True,
        "notify_audit_summary": True,
        "notify_failure": True,
        "notify_detection": True,
        "notify_album_anomaly": True,
    },
    "standard": {
        "notify_history_progress": True,
        "notify_history_complete": True,
        "notify_live_discovered": False,
        "notify_live_delivered": True,
        "notify_audit_anomaly": True,
        "notify_audit_summary": True,
        "notify_failure": True,
        "notify_detection": True,
        "notify_album_anomaly": True,
    },
    "all": {
        "notify_history_progress": True,
        "notify_history_complete": True,
        "notify_live_discovered": True,
        "notify_live_delivered": True,
        "notify_audit_anomaly": True,
        "notify_audit_summary": True,
        "notify_failure": True,
        "notify_detection": True,
        "notify_album_anomaly": True,
    },
}


async def load_task(database: Database, task_id: int) -> RelayTask | None:
    async with database.session() as session:
        return await session.get(RelayTask, task_id)


async def task_card(database: Database, task_id: int) -> tuple[str, RelayTask] | None:
    async with database.session() as session:
        task = await session.get(RelayTask, task_id)
        if task is None:
            return None
        legacy_failed = await MaintenanceRepository(session).count_failed(task_id)
        blocked = await BatchQueueRepository(session).count_blocking(task_id)
        latest_audit = await session.scalar(
            select(RelayAuditRun)
            .where(RelayAuditRun.task_id == task_id)
            .order_by(RelayAuditRun.created_at.desc())
            .limit(1)
        )
    audit_text = (
        f"{audit_status_label(latest_audit.status)}（{len(latest_audit.issues)} 个问题）"
        if latest_audit is not None
        else "尚未执行总核对"
    )
    if task.paused:
        status_icon = "⏸"
    elif task.status is TaskStatus.ERROR:
        status_icon = "🔴"
    elif task.status is TaskStatus.COMPLETED:
        status_icon = "✅"
    else:
        status_icon = "🟢"
    text = (
        f"{status_icon} 任务 #{task.id}\n"
        f"来源 → 目标：{task.source_title} → {task.target_title}\n"
        f"状态：{task.status}\n"
        f"阶段：{task.phase}\n"
        f"搬运模式：{mode_label(task.relay_mode)}\n"
        f"历史节奏：{pacing_summary(pacing_from_task(task))}\n"
        f"后续节奏：{pacing_summary(pacing_from_live_task(task))}\n"
        f"原始起点：{task.start_message_id}\n"
        f"归一起点：{task.normalized_start_message_id}\n"
        f"冻结历史终点：{task.normalized_end_message_id or '-'}\n"
        f"投递游标：{task.delivery_cursor if task.delivery_cursor is not None else '-'}\n"
        "发现高水位："
        f"{task.discovered_highwater if task.discovered_highwater is not None else '-'}\n"
        f"今日搬运：{task.today_success_count}\n"
        f"阻塞批次：{blocked}；旧失败记录：{legacy_failed}\n"
        f"最近核对：{audit_text}\n"
        "自定义表情：保护开启（无引用重发 + 发送后核对）\n"
        "去重：固定开启"
    )
    return text, task


async def home_summary(database: Database, supervisor: RelaySupervisor) -> str:
    active_statuses = {
        TaskStatus.BACKFILLING,
        TaskStatus.CATCHING_UP,
        TaskStatus.RUNNING,
    }
    async with database.session() as session:
        tasks = list(await session.scalars(select(RelayTask)))
        failed_batches = int(
            await session.scalar(
                select(func.count())
                .select_from(RelayBatch)
                .where(
                    RelayBatch.status.in_(
                        [
                            BatchStatus.FAILED,
                            BatchStatus.AMBIGUOUS,
                            BatchStatus.UNSUPPORTED,
                        ]
                    )
                )
            )
            or 0
        )
        audit_anomalies = int(
            await session.scalar(
                select(func.count())
                .select_from(RelayAuditRun)
                .where(RelayAuditRun.status.in_([AuditStatus.WARNING, AuditStatus.FAILED]))
            )
            or 0
        )
    active = sum(1 for task in tasks if not task.paused and task.status in active_statuses)
    paused = sum(1 for task in tasks if task.paused)
    today = sum(task.today_success_count for task in tasks)
    return (
        "📡 Telegram 搬运控制台\n\n"
        f"任务：{len(tasks)} 个 · 活跃 {active} · 暂停 {paused}\n"
        f"今日成功：{today} 批\n"
        f"待处理异常：{failed_batches} 批\n"
        f"历史核对异常记录：{audit_anomalies} 次\n"
        f"当前已加载运行实例：{len(supervisor.runtimes)}\n\n"
        "选择下面的功能继续。"
    )


async def refresh_if_running(database: Database, supervisor: RelaySupervisor, task_id: int) -> None:
    task = await load_task(database, task_id)
    active_statuses = {
        TaskStatus.BACKFILLING,
        TaskStatus.CATCHING_UP,
        TaskStatus.RUNNING,
    }
    if task is not None and not task.paused and task.status in active_statuses:
        await supervisor.activate_task(task_id)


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

    async def premium_status_text() -> str:
        if not getattr(gateway, "has_reader", True):
            return "尚未登录搬运账号，请点击“登录账号”"
        try:
            if await gateway.account_is_premium():
                return "已开通，可使用会员专属表情"
            return "未开通，仅保证免费表情"
        except Exception:
            return "检测失败，请检查用户 Session"

    async def require_reader(
        event: Message | CallbackQuery | PageCapture, *, answer: bool = True
    ) -> bool:
        if getattr(gateway, "has_reader", True):
            return True
        await show_event(
            event,
            "请先登录搬运账号，再开始、恢复、补搬或切换模式。\n"
            "任务进度与待处理批次保留，仍可查看任务、暂停或修改内容规则。",
            keyboard(
                [button("🟢 登录搬运账号", "ref:login")],
                [button("📋 查看任务", "home:tasks")],
            ),
        )
        if answer:
            await answer_event(event)
        return False

    async def show_target_picker(
        callback: CallbackQuery,
        state: FSMContext,
        relay_mode: RelayMode,
        pacing: HistoryPacing,
        live_pacing: HistoryPacing,
    ) -> bool:
        try:
            targets = await gateway.list_writable_targets()
        except Exception as exc:
            await callback.answer(f"读取目标频道失败：{type(exc).__name__}", show_alert=True)
            return False
        if not targets:
            await callback.answer("用户账号当前没有可发送文字和媒体的目标频道", show_alert=True)
            return False
        await state.update_data(
            relay_mode=relay_mode.value,
            history_pacing=pacing_payload(pacing),
            live_pacing=pacing_payload(live_pacing),
        )
        await state.set_state(AddRelay.choosing_target)
        rows = [[button(item.title[:45], f"target:{item.chat_id}")] for item in targets]
        rows.append([button("取消", "home:cancel")])
        await callback.message.edit_text(  # type: ignore[union-attr]
            f"模式：{mode_label(relay_mode)}\n"
            f"历史节奏：{pacing_summary(pacing)}\n"
            f"后续节奏：{pacing_summary(live_pacing)}\n请选择目标频道：",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await callback.answer()
        return True

    async def show_live_pacing_picker(
        callback: CallbackQuery,
        state: FSMContext,
        relay_mode: RelayMode,
        history_pacing: HistoryPacing,
    ) -> None:
        await state.update_data(
            relay_mode=relay_mode.value,
            history_pacing=pacing_payload(history_pacing),
        )
        await state.set_state(AddRelay.choosing_live_pacing)
        await callback.message.edit_text(  # type: ignore[union-attr]
            "请选择历史追完后的发送节奏。固定/随机间隔以目标上一批成功时间为锚点；"
            "若来源空闲已经满足间隔，新批次立即发送。",
            reply_markup=keyboard(
                [button("立即发送（推荐）", "live_pacing:immediate")],
                [button("按原帖间隔", "live_pacing:original")],
                [
                    button("固定 5 秒", "live_pacing:fixed5"),
                    button("固定 30 秒", "live_pacing:fixed30"),
                ],
                [button("随机 5–30 秒", "live_pacing:random5_30")],
                [button("取消", "home:cancel")],
            ),
        )
        await callback.answer()

    async def save_history_pacing(task_id: int, pacing: HistoryPacing) -> bool:
        await apply_task_configuration(database, gateway, supervisor, task_id, history=pacing)
        return True

    async def save_live_pacing(task_id: int, pacing: HistoryPacing) -> bool:
        await apply_task_configuration(database, gateway, supervisor, task_id, live=pacing)
        return True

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

    async def begin_add(event: Message | CallbackQuery | PageCapture, state: FSMContext) -> None:
        if not getattr(gateway, "has_reader", True):
            await show_event(
                event,
                "先登录一个搬运账号，再创建任务。\n"
                "点击“登录账号”输入手机号，在数字按钮中输入验证码完成登录。\n"
                "账号需要加入来源频道，并在目标频道有发消息和媒体权限。",
                keyboard(
                    [button("👤 账号与权限", "home:accounts")],
                    [button("🟢 登录账号", "ref:login")],
                    [button("⬅️ 返回首页", "home:cancel")],
                ),
            )
            return
        await state.set_state(AddRelay.waiting_start_link)
        await show_event(
            event,
            "➕ 创建搬运 · 第 1 步 / 共 5 步\n\n"
            "请发送来源频道中要开始搬运的那一条帖子链接。\n"
            "公开频道例：https://t.me/channelname/123\n"
            "私有频道例：https://t.me/c/1234567890/123\n\n"
            "起点属于相册时会扩展到整组第一条。\n"
            "后续依次选择：搬运模式 → 历史节奏 → 实时节奏 → 目标频道。\n"
            "到最后一步点选目标才会创建并启动。点击“取消创建”可退出。",
            keyboard(
                [button("❓ 创建任务帮助", "help:create")], [button("取消创建", "home:cancel")]
            ),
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
            if not paused and not await require_reader(event, answer=False):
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
        pages = {
            "view": view_task,
            "settings": task_settings_page,
            "mode": relay_mode_page,
            "pacing": history_pacing_page,
            "live_pacing": live_pacing_page,
            "text": text_rules,
            "image": image_rules,
            "notify": notification_page,
            "audit": manual_reconciliation,
            "retry": retry_page,
            "logs": task_logs,
            "delete_confirm": delete_confirm,
            "custom_emoji": custom_emoji_relay_page,
            "rules": relay_rules,
        }
        page = pages.get(action)
        if page is None:
            await answer_event(event, "该功能入口不存在", show_alert=True)
            return
        await page(event, requested_task_id=task_id)

    async def task_picker(
        event: Message | CallbackQuery | PageCapture, action: str = "view", offset: int = 0
    ) -> None:
        allowed = {
            "view",
            "settings",
            "mode",
            "pacing",
            "live_pacing",
            "text",
            "image",
            "notify",
            "audit",
            "retry",
            "logs",
            "delete_confirm",
            "custom_emoji",
            "rules",
            "pause_confirm",
            "resume_confirm",
        }
        if action not in allowed:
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

    @router.message(Command("notify_here"))
    async def bind_notification_chat(message: Message, state: FSMContext) -> None:
        await state.clear()
        if message.chat.type not in {"group", "supergroup"}:
            await show_event(
                message,
                "请把机器人加入通知群，在群里打开任务的通知设置，点击“绑定当前群”。",
                keyboard(
                    [button("🔔 选择任务通知设置", "pick:notify:0")],
                    [button("🔘 主菜单", "ref:menu")],
                ),
            )
            return
        parts = (message.text or "").split()
        if len(parts) != 2 or not parts[1].isdigit():
            await show_event(
                message,
                "请选择任务，进入通知设置后点击“绑定当前群”。\n兼容命令格式：/notify_here 任务ID。",
                keyboard([button("🔔 选择任务通知设置", "pick:notify:0")]),
            )
            return
        task_id = int(parts[1])
        bound = await notifier.bind_chat(task_id, message.chat.id, message.message_thread_id)
        if not bound:
            await show_event(
                message,
                f"任务 #{task_id} 不存在或提醒配置尚未建立。请重新选择任务。",
                keyboard([button("🔔 选择任务通知设置", "pick:notify:0")]),
            )
            return
        topic = f"，话题 #{message.message_thread_id}" if message.message_thread_id else ""
        await message.answer(
            f"✅ 已把任务 #{task_id} 的通知绑定到本群{topic}。\n"
            "模式已设为“私聊 + 本群”；点击下面按钮继续调整通知项目。",
            reply_markup=keyboard(
                [button("🔔 通知设置", f"ref:notify:{task_id}")],
                [button("⚙️ 任务设置", f"ref:card:{task_id}")],
                [button("🔘 主菜单", "ref:menu")],
            ),
        )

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

    @router.callback_query(F.data == "home:add")
    async def add(callback: CallbackQuery, state: FSMContext) -> None:
        await begin_add(callback, state)
        await callback.answer()

    @router.message(AddRelay.waiting_start_link)
    async def receive_start_link(message: Message, state: FSMContext) -> None:
        if not message.text:
            await message.answer("请发送一条 Telegram 消息链接。")
            return
        try:
            async with database.session() as session:
                source = await TaskApplicationService(session, gateway).resolve_start(message.text)
        except Exception as exc:
            await message.answer(f"识别失败：{type(exc).__name__}: {str(exc)[:500]}")
            return
        await state.update_data(source=asdict(source))
        await state.set_state(AddRelay.choosing_mode)
        normalized = source.album_first_message_id or source.message_id
        await message.answer(
            f"来源：{source.chat_title}\n链接起点：{normalized}\n\n"
            "请选择搬运模式：\n"
            "• 历史 + 实时：从链接起点追到最新，再持续实时搬运\n"
            "• 仅历史：只搬运创建时已有历史，完成后自动停止\n"
            "• 仅实时：忽略链接之前的旧消息，从任务启用后开始",
            reply_markup=keyboard(
                [button("历史 + 实时（推荐）", f"mode:{RelayMode.HISTORY_AND_LIVE}")],
                [
                    button("仅历史", f"mode:{RelayMode.HISTORY_ONLY}"),
                    button("仅实时", f"mode:{RelayMode.LIVE_ONLY}"),
                ],
                [button("取消", "home:cancel")],
            ),
        )

    @router.callback_query(AddRelay.choosing_mode, F.data.startswith("mode:"))
    async def choose_mode(callback: CallbackQuery, state: FSMContext) -> None:
        try:
            relay_mode = RelayMode((callback.data or "").split(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("搬运模式无效，请重新选择", show_alert=True)
            return
        if relay_mode is RelayMode.LIVE_ONLY:
            await show_live_pacing_picker(callback, state, relay_mode, IMMEDIATE_PACING)
            return
        await state.update_data(relay_mode=relay_mode.value)
        await state.set_state(AddRelay.choosing_pacing)
        await callback.message.edit_text(  # type: ignore[union-attr]
            f"模式：{mode_label(relay_mode)}\n请选择历史发送节奏：\n\n"
            "系统比较相邻源消息的日期、小时和分钟。完全按原频道时间差会"
            "原样保留两帖之间的等待；相册整体按一个帖子批次计算。",
            reply_markup=keyboard(
                [button("完全按原频道时间差（推荐）", "pacing:original")],
                [button("智能压缩（÷60，1–300秒）", "pacing:smart")],
                [
                    button("固定 5 秒/批", "pacing:fixed5"),
                    button("固定 30 秒/批", "pacing:fixed30"),
                ],
                [
                    button("随机 5–30 秒/批", "pacing:random5_30"),
                    button("立即发送", "pacing:immediate"),
                ],
                [button("取消", "home:cancel")],
            ),
        )
        await callback.answer()

    @router.callback_query(AddRelay.choosing_pacing, F.data.startswith("pacing:"))
    async def choose_pacing(callback: CallbackQuery, state: FSMContext) -> None:
        preset = (callback.data or "").split(":", 1)[1]
        pacing = PACING_PRESETS.get(preset)
        data = await state.get_data()
        try:
            relay_mode = RelayMode(str(data["relay_mode"]))
        except (KeyError, ValueError):
            await state.clear()
            await callback.answer("添加状态已过期，请重新开始", show_alert=True)
            return
        if pacing is None:
            await callback.answer("历史发送节奏无效", show_alert=True)
            return
        await show_live_pacing_picker(callback, state, relay_mode, pacing)

    @router.callback_query(AddRelay.choosing_live_pacing, F.data.startswith("live_pacing:"))
    async def choose_live_pacing(callback: CallbackQuery, state: FSMContext) -> None:
        preset = (callback.data or "").split(":", 1)[1]
        live_pacing = PACING_PRESETS.get(preset)
        data = await state.get_data()
        try:
            relay_mode = RelayMode(str(data["relay_mode"]))
            history_pacing = pacing_from_payload(data["history_pacing"])
        except (KeyError, TypeError, ValueError):
            await state.clear()
            await callback.answer("添加状态已过期，请重新开始", show_alert=True)
            return
        if live_pacing is None:
            await callback.answer("后续节奏无效", show_alert=True)
            return
        await show_target_picker(callback, state, relay_mode, history_pacing, live_pacing)

    @router.callback_query(AddRelay.choosing_target, F.data.startswith("target:"))
    async def choose_target(callback: CallbackQuery, state: FSMContext) -> None:
        target_id = int((callback.data or "").split(":", 1)[1])
        data = await state.get_data()
        source_data = data.get("source")
        relay_mode_raw = data.get("relay_mode")
        pacing_data = data.get("history_pacing")
        live_pacing_data = data.get("live_pacing")
        if not isinstance(source_data, dict) or not isinstance(relay_mode_raw, str):
            await state.clear()
            await callback.answer("添加状态已过期，请重新开始", show_alert=True)
            return
        source = ResolvedMessageLink(**source_data)
        relay_mode = RelayMode(relay_mode_raw)
        try:
            history_pacing = pacing_from_payload(pacing_data)
            live_pacing = pacing_from_payload(live_pacing_data)
        except (KeyError, TypeError, ValueError):
            await state.clear()
            await callback.answer("历史节奏配置已过期，请重新开始", show_alert=True)
            return
        try:
            async with database.session() as session:
                service = TaskApplicationService(session, gateway)
                draft = await service.prepare_draft(
                    source,
                    target_id,
                    relay_mode,
                    history_pacing,
                    live_pacing=live_pacing,
                )
                task = await service.create(draft, callback.from_user.id)
                task_id = task.id
            await supervisor.activate_task(task_id)
        except TaskValidationError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
        except Exception as exc:
            await callback.answer(f"创建失败：{type(exc).__name__}", show_alert=True)
            return
        await state.clear()
        normalized = source.album_first_message_id or source.message_id
        result_text = {
            RelayMode.HISTORY_AND_LIVE: f"正在从 {normalized} 追历史，完成后转实时。",
            RelayMode.HISTORY_ONLY: f"正在从 {normalized} 搬运已有历史，完成后自动停止。",
            RelayMode.LIVE_ONLY: "已忽略旧历史，正在建立实时搬运基线。",
        }[relay_mode]
        await callback.message.edit_text(  # type: ignore[union-attr]
            f"✅ 任务 #{task_id} 已创建\n"
            f"模式：{mode_label(relay_mode)}\n"
            f"历史节奏：{pacing_summary(history_pacing)}\n"
            f"后续节奏：{pacing_summary(live_pacing)}\n"
            f"冻结历史终点：{task.normalized_end_message_id}\n"
            f"{result_text}",
            reply_markup=keyboard(
                [button("🔎 检查权限", f"ref:permissions:{task_id}")],
                [
                    button("🚚 搬运模式", f"ref:mode:{task_id}"),
                    button("⚙️ 当前绑定设置", f"ref:card:{task_id}"),
                ],
                [
                    button("⏱ 历史频率", f"task:pacing:{task_id}"),
                    button("⏱ 实时频率", f"task:live_pacing:{task_id}"),
                ],
                [button("📊 状态与记录", f"task:view:{task_id}")],
                [button("🔘 主菜单", "ref:menu")],
            ),
        )
        await callback.answer()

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

    @router.callback_query(F.data.startswith("task:view:"))
    async def view_task(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        card = await task_card(database, task_id)
        if card is None:
            await answer_event(callback, "任务不存在", show_alert=True)
            return
        text, task = card
        await show_event(callback, text, reply_markup=task_keyboard(task))
        await answer_event(
            callback,
        )

    @router.callback_query(F.data.startswith("task:refresh:"))
    async def refresh_task(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        card = await task_card(database, task_id)
        if card is None:
            await answer_event(callback, "任务不存在", show_alert=True)
            return
        text, task = card
        await show_event(callback, text, task_keyboard(task))
        await answer_event(callback, "任务状态已刷新")

    @router.callback_query(F.data.startswith("task:settings:"))
    async def task_settings_page(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        task = await load_task(database, task_id)
        if task is None:
            await answer_event(callback, "任务不存在", show_alert=True)
            return
        await show_event(
            callback,
            task_settings_text(task),
            reply_markup=task_settings_keyboard(task_id),
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data.startswith("task:custom_emoji:"))
    async def custom_emoji_relay_page(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        premium_text = await premium_status_text()
        await show_event(
            callback,
            "✨ 自定义表情搬运保护\n\n"
            "状态：已开启（默认保护）\n"
            f"搬运账号 Premium：{premium_text}\n"
            "发布方式：重新发帖，不显示转发来源\n"
            "文字替换：只改普通文字；碰到表情本体的匹配会跳过\n"
            "发送前：检查表情身份、位置和占位字符\n"
            "发送后：核对数量、顺序和 document_id\n"
            "异常处理：发送核对通知并暂停本任务",
            reply_markup=keyboard(
                [button("🔎 立即核对", f"task:audit:{task_id}")],
                [button("⬅️ 返回设置", f"task:settings:{task_id}")],
            ),
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data.startswith("task:rules:"))
    async def relay_rules(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        await show_event(
            callback,
            "搬运规则\n\n"
            "• 实际消息统一由用户账号发送\n"
            "• 历史模式包含归一起点；仅实时模式忽略旧消息\n"
            "• 同任务严格顺序，不同任务并行\n"
            "• 相册按 grouped_id 整组处理\n"
            "• 编辑和删除不同步\n"
            "• 去重固定开启\n"
            "• 图片命中仅提醒，仍正常搬运",
            reply_markup=keyboard([button("⬅️ 返回任务", f"task:view:{task_id}")]),
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data.startswith("task:mode:"))
    async def relay_mode_page(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        task = await load_task(database, task_id)
        if task is None:
            await answer_event(callback, "任务不存在", show_alert=True)
            return
        await show_event(
            callback,
            f"搬运模式\n\n当前：{mode_label(task.relay_mode)}\n\n"
            "历史 + 实时：补齐安全游标到最新，再自动转实时。\n"
            "仅历史：处理到本次高水位后进入 completed。\n"
            "从现在仅实时：把当前最新消息设为新基线，跳过更早未搬内容。",
            reply_markup=keyboard(
                [
                    button(
                        "补齐后转实时（推荐）",
                        f"task:mode_set:{task_id}:{RelayMode.HISTORY_AND_LIVE}",
                    )
                ],
                [button("切换为仅历史", f"task:mode_set:{task_id}:{RelayMode.HISTORY_ONLY}")],
                [
                    button(
                        "从现在仅实时",
                        f"task:mode_set:{task_id}:{RelayMode.LIVE_ONLY}",
                    )
                ],
                [button("⬅️ 返回任务", f"task:view:{task_id}")],
            ),
        )
        await answer_event(
            callback,
        )

    async def apply_task_mode(callback: CallbackQuery, task_id: int, mode: RelayMode) -> bool:
        try:
            await change_relay_mode(database, gateway, supervisor, task_id, mode)
        except Exception:
            current = await task_card(database, task_id)
            await show_event(
                callback,
                "❌ 搬运模式修改未完成。请检查搬运账号连接，"
                "以当前模式和暂停状态为准，再点击搬运模式重试。\n\n"
                + (current[0] if current else "任务已不存在。"),
                task_keyboard(current[1]) if current else home_keyboard(),
            )
            await callback.answer("模式修改未完成，请查看当前状态后重试。", show_alert=True)
            return False
        return True

    @router.callback_query(F.data.startswith("task:mode_set:"))
    async def set_relay_mode(callback: CallbackQuery) -> None:
        if not await require_reader(callback):
            return
        _, _, task_id_text, mode_text = (callback.data or "").split(":", 3)
        task_id = int(task_id_text)
        try:
            relay_mode = RelayMode(mode_text)
        except ValueError:
            await callback.answer("搬运模式无效", show_alert=True)
            return
        if relay_mode is RelayMode.LIVE_ONLY:
            await show_event(
                callback,
                f"⚠️ 从现在仅实时 · 任务 #{task_id}\n\n"
                "以来源当前最新消息为新基线，跳过之前尚未发送的批次；已成功帖子保留。\n"
                "如果想继续补齐旧内容，请选“历史 + 实时”。确认跳过旧内容并切换？",
                keyboard(
                    [
                        button(
                            "确认从现在开始，跳过旧内容", f"task:mode_confirm:{task_id}:live_only"
                        )
                    ],
                    [button("取消，返回模式选择", f"task:mode:{task_id}")],
                ),
            )
            await callback.answer()
            return
        async with database.session() as session:
            task = await session.get(RelayTask, task_id)
            if task is None:
                await callback.answer("任务不存在", show_alert=True)
                return
        if not await apply_task_mode(callback, task_id, relay_mode):
            return
        detail = {
            RelayMode.HISTORY_AND_LIVE: "将补齐切换期间消息，追到最新后进入实时",
            RelayMode.HISTORY_ONLY: "将处理到当前高水位，完成后自动停止",
            RelayMode.LIVE_ONLY: "已建立从现在开始的实时基线，旧消息将跳过",
        }[relay_mode]
        page = PageCapture()
        await relay_mode_page(page, task_id)
        await show_event(
            callback,
            "✅ 搬运模式已保存，当前转发开关保留。\n\n" + page.text,
            reply_markup=page.markup,
        )
        await callback.answer(f"已切换为{mode_label(relay_mode)}：{detail}", show_alert=True)

    @router.callback_query(F.data.startswith("task:mode_confirm:"))
    async def confirm_live_only(callback: CallbackQuery) -> None:
        if not await require_reader(callback):
            return
        parts = (callback.data or "").split(":")
        if len(parts) != 4 or parts[3] != "live_only":
            await callback.answer("切换选项无效", show_alert=True)
            return
        task_id = int(parts[2])
        if await load_task(database, task_id) is None:
            await callback.answer("任务不存在", show_alert=True)
            return
        if not await apply_task_mode(callback, task_id, RelayMode.LIVE_ONLY):
            return
        card = await task_card(database, task_id)
        if card:
            await show_event(callback, card[0], task_keyboard(card[1]))
        await callback.answer("已从当前最新消息开始监听，旧内容已明确跳过", show_alert=True)

    @router.callback_query(F.data.startswith("task:text:"))
    async def text_rules(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        async with database.session() as session:
            rules = list(
                await session.scalars(
                    select(TextRule).where(TextRule.task_id == task_id).order_by(TextRule.priority)
                )
            )
        lines = ["文字替换（按优先级顺序执行）"]
        rows: list[list[InlineKeyboardButton]] = []
        for rule in rules:
            lines.append(f"#{rule.id} [{rule.kind}] {rule.pattern!r} → {rule.replacement!r}")
            rows.append([button(f"删除规则 #{rule.id}", f"text:delete:{task_id}:{rule.id}")])
        if not rules:
            lines.append("暂无规则")
        rows.extend(
            [
                [
                    button("➕ 普通替换", f"text:add:{task_id}:plain"),
                    button("➕ 正则替换", f"text:add:{task_id}:regex"),
                ],
                [button("🧪 测试替换", f"text:test:{task_id}")],
                [button("⬅️ 返回任务", f"task:view:{task_id}")],
            ]
        )
        await show_event(
            callback, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data.startswith("text:add:"))
    async def add_text_rule(callback: CallbackQuery, state: FSMContext) -> None:
        _, _, task_id, kind = (callback.data or "").split(":", 3)
        await state.set_state(EditTextRule.waiting_pattern)
        await state.set_data({"task_id": int(task_id), "kind": kind})
        await callback.message.edit_text(  # type: ignore[union-attr]
            "请输入要匹配的文本或正则表达式。",
            reply_markup=keyboard([button("取消输入", "home:cancel")]),
        )
        await callback.answer()

    @router.message(EditTextRule.waiting_pattern)
    async def text_rule_pattern(message: Message, state: FSMContext) -> None:
        pattern = message.text or ""
        if pattern == "/cancel":
            await state.clear()
            await message.answer("已取消。", reply_markup=home_keyboard())
            return
        if not pattern:
            await message.answer("匹配内容为空，请重新输入。")
            return
        data = await state.get_data()
        kind = RuleKind(str(data["kind"]))
        try:
            validate_rule(ReplacementRule(kind, pattern, ""))
        except ValueError as exc:
            await message.answer(f"规则无效：{exc}")
            return
        await state.update_data(pattern=pattern)
        await state.set_state(EditTextRule.waiting_replacement)
        await message.answer(
            "请输入替换后的文字。发送单独一个 - 表示替换为空字符串。",
            reply_markup=keyboard([button("取消输入", "home:cancel")]),
        )

    @router.message(EditTextRule.waiting_replacement)
    async def text_rule_replacement(message: Message, state: FSMContext) -> None:
        replacement = message.text or ""
        if replacement == "/cancel":
            await state.clear()
            await message.answer("已取消。", reply_markup=home_keyboard())
            return
        if replacement == "-":
            replacement = ""
        data = await state.get_data()
        task_id = int(data["task_id"])
        kind = RuleKind(str(data["kind"]))
        pattern = str(data["pattern"])
        async with database.session() as session:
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
            session.add(
                TextRule(
                    task_id=task_id,
                    kind=kind,
                    pattern=pattern,
                    replacement=replacement,
                    priority=priority,
                )
            )
        await state.clear()
        await refresh_if_running(database, supervisor, task_id)
        await message.answer(
            f"规则已保存到任务 #{task_id}。",
            reply_markup=keyboard([button("返回文字规则", f"task:text:{task_id}")]),
        )

    @router.callback_query(F.data.startswith("text:delete:"))
    async def delete_text_rule(callback: CallbackQuery) -> None:
        _, _, task_id_text, rule_id_text = (callback.data or "").split(":", 3)
        task_id, rule_id = int(task_id_text), int(rule_id_text)
        async with database.session() as session:
            await session.execute(
                delete(TextRule).where(TextRule.id == rule_id, TextRule.task_id == task_id)
            )
        await refresh_if_running(database, supervisor, task_id)
        captured = PageCapture()
        await text_rules(captured, task_id)
        await show_event(callback, "✅ 规则已删除。\n\n" + captured.text, captured.markup)
        await callback.answer("规则已删除", show_alert=True)

    @router.callback_query(F.data.startswith("text:test:"))
    async def test_text_rule(callback: CallbackQuery, state: FSMContext) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        await state.set_state(EditTextRule.waiting_test_text)
        await state.set_data({"task_id": task_id})
        await callback.message.edit_text(  # type: ignore[union-attr]
            "请输入测试文本；测试不会修改真实消息。",
            reply_markup=keyboard([button("取消输入", "home:cancel")]),
        )
        await callback.answer()

    @router.message(EditTextRule.waiting_test_text)
    async def run_text_test(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        task_id = int(data["task_id"])
        async with database.session() as session:
            rows = list(
                await session.scalars(
                    select(TextRule)
                    .where(TextRule.task_id == task_id, TextRule.enabled.is_(True))
                    .order_by(TextRule.priority)
                )
            )
        rules = [
            ReplacementRule(
                RuleKind(row.kind),
                row.pattern,
                row.replacement,
                row.ignore_case,
                row.priority,
                row.enabled,
            )
            for row in rows
        ]
        original = message.text or ""
        result = apply_replacements(original, rules) or ""
        await state.clear()
        await message.answer(
            f"原文：\n{original}\n\n结果：\n{result}",
            reply_markup=keyboard([button("返回文字规则", f"task:text:{task_id}")]),
        )

    @router.callback_query(F.data.startswith("task:image:"))
    async def image_rules(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        async with database.session() as session:
            rules = list(
                await session.scalars(
                    select(DetectorRule)
                    .where(DetectorRule.task_id == task_id)
                    .order_by(DetectorRule.id)
                )
            )
        enabled = (
            "、".join(
                name
                for name, active in (
                    ("OCR", settings.ocr_enabled),
                    ("二维码", settings.qr_enabled),
                    ("Logo", settings.logo_enabled),
                )
                if active
            )
            or "无"
        )
        image_service = getattr(getattr(supervisor, "processor", None), "image_api", None)
        image_config = await image_service.store.load() if image_service is not None else None
        if image_config is not None and image_config.enabled:
            enabled = (enabled + "、" if enabled != "无" else "") + "API OCR"
        lines = [
            f"🖼 图片检测与替换 · 任务 #{task_id}",
            f"启用的检测器：{enabled}",
            "检测规则只提醒。图片编辑规则修改原图，新规则默认停用，先预览再开启。",
            "",
            "OCR：输入字词；二维码：输入匹配词或 *；Logo：发送模板图片。",
            "",
        ]
        rows: list[list[InlineKeyboardButton]] = []
        for rule in rules:
            action = rule.options.get("action", "notify")
            description = {
                "notify": "检测提醒",
                "replace_text": "替换文字",
                "erase_text": "清除文字水印",
            }.get(str(action), str(action))
            lines.append(
                f"#{rule.id} [{rule.detector}] {description} · "
                f"{'启用' if rule.enabled else '停用'}\n{rule.pattern!r}"
            )
            if action == "replace_text":
                lines.append(f"→ {rule.options.get('replacement', '')}")
            if action != "notify":
                rows.append(
                    [
                        button("预览图片", f"image:preview:{task_id}:{rule.id}"),
                        button(
                            "停用" if rule.enabled else "启用", f"image:toggle:{task_id}:{rule.id}"
                        ),
                    ]
                )
                rows.append([button("修改编辑规则", f"image:change:{task_id}:{rule.id}")])
            rows.append([button(f"删除检测 #{rule.id}", f"image:delete:{task_id}:{rule.id}")])
        if not rules:
            lines.append("暂无规则")
        rows.extend(
            [
                [
                    button("➕ OCR", f"image:add:{task_id}:ocr"),
                    button("➕ 二维码", f"image:add:{task_id}:qr"),
                    button("➕ Logo", f"image:add:{task_id}:logo"),
                ],
                [
                    button("✍️ 图片文字替换", f"image:add:{task_id}:ocr_replace"),
                    button("🧽 清除文字水印", f"image:add:{task_id}:ocr_erase"),
                ],
                [button("⬅️ 返回任务", f"task:view:{task_id}")],
            ]
        )
        await show_event(
            callback, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data.startswith("image:add:"))
    async def add_image_rule(callback: CallbackQuery, state: FSMContext) -> None:
        _, _, task_id, detector = (callback.data or "").split(":", 3)
        action = {"ocr_replace": "replace_text", "ocr_erase": "erase_text"}.get(detector, "notify")
        if action != "notify":
            detector = "ocr"
        await state.set_state(EditDetectorRule.waiting_pattern)
        await state.set_data(
            {"task_id": int(task_id), "detector": detector, "image_action": action}
        )
        if detector == "logo":
            prompt = "请直接发送一张清晰的 Logo/图案模板图片，可在 caption 中填写名称。"
        elif detector == "qr":
            prompt = "请输入二维码内容匹配词；填 * 表示命中任意二维码。"
        else:
            prompt = "请输入 OCR 要匹配的文字、用户名或域名。"
        if action != "notify":
            prompt = (
                "请输入图片中要修改的原文字或文字水印（最多 300 字）。"
                "保存后默认停用，可先预览再开启。"
            )
        await callback.message.edit_text(  # type: ignore[union-attr]
            prompt, reply_markup=keyboard([button("取消输入", "home:cancel")])
        )
        await callback.answer()

    @router.message(EditDetectorRule.waiting_pattern)
    async def image_rule_pattern(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        task_id, detector = int(data["task_id"]), str(data["detector"])
        options: dict[str, object] = {}
        if detector == "logo":
            if not message.photo:
                await message.answer("Logo 规则需要发送图片，请重新发送模板图片。")
                return
            directory = settings.logo_template_dir / str(task_id)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{uuid4().hex}.jpg"
            await notifier.bot.download(message.photo[-1], destination=path)
            pattern = (message.caption or path.stem).strip()[:200]
            options["template_path"] = str(path)
        else:
            pattern = (message.text or "").strip()
            if not pattern:
                await message.answer("规则内容为空，请重新输入。")
                return
            if len(pattern) > (300 if data.get("image_action", "notify") != "notify" else 2000):
                await message.answer("匹配文字过长，请缩短后重新输入。")
                return
        action = str(data.get("image_action", "notify"))
        if action == "replace_text":
            await state.update_data(pattern=pattern)
            await state.set_state(EditDetectorRule.waiting_replacement)
            await message.answer(
                "请输入替换后的图片文字（最多 300 字）。",
                reply_markup=keyboard([button("取消输入", "home:cancel")]),
            )
            return
        options.update({"action": action, "replacement": ""})
        await save_image_input(message, state, task_id, detector, pattern, options)

    async def save_image_input(
        message: Message,
        state: FSMContext,
        task_id: int,
        detector: str,
        pattern: str,
        options: dict[str, object],
    ) -> None:
        from sqlalchemy.exc import IntegrityError

        try:
            async with database.session() as session:
                data = await state.get_data()
                existing = (
                    await session.get(DetectorRule, int(data["rule_id"]))
                    if data.get("rule_id")
                    else None
                )
                if existing is not None and existing.task_id != task_id:
                    raise ValueError("图片规则不属于当前任务")
                if data.get("rule_id") and existing is None:
                    await state.clear()
                    await message.answer(
                        "原图片规则已删除，请返回列表。",
                        reply_markup=keyboard([button("返回图片规则", f"task:image:{task_id}")]),
                    )
                    return
                rule = existing or DetectorRule(
                    task_id=task_id,
                    detector=detector,
                    pattern=pattern,
                    options=options,
                    enabled=options.get("action", "notify") == "notify",
                )
                if existing is not None:
                    rule.pattern = pattern
                    rule.options = options
                    rule.enabled = False
                session.add(rule)
                await session.flush()
                rule_id = rule.id
        except IntegrityError:
            await message.answer(
                "这个匹配内容已有规则，请返回规则列表修改或删除后重建。",
                reply_markup=keyboard([button("返回图片规则", f"task:image:{task_id}")]),
            )
            return
        await state.clear()
        await refresh_if_running(database, supervisor, task_id)
        buttons = [button("返回图片规则", f"task:image:{task_id}")]
        edited = options.get("action", "notify") != "notify"
        if edited:
            buttons.insert(0, button("先预览图片", f"image:preview:{task_id}:{rule_id}"))
        await message.answer(
            "图片编辑规则已保存，默认停用。先预览，再在图片规则中开启。"
            if edited
            else "图片检测规则已保存。",
            reply_markup=keyboard(buttons),
        )

    @router.callback_query(F.data.startswith("image:change:"))
    async def change_image_rule(callback: CallbackQuery, state: FSMContext) -> None:
        _, _, task_text, rule_text = (callback.data or "").split(":", 3)
        task_id, rule_id = int(task_text), int(rule_text)
        async with database.session() as session:
            row = await session.get(DetectorRule, rule_id)
            if (
                row is None
                or row.task_id != task_id
                or row.options.get("action", "notify") == "notify"
            ):
                await callback.answer("编辑规则不存在", show_alert=True)
                return
            action = row.options["action"]
        await state.set_data(
            {"task_id": task_id, "rule_id": rule_id, "detector": "ocr", "image_action": action}
        )
        await state.set_state(EditDetectorRule.waiting_pattern)
        await show_event(
            callback,
            "请输入新的匹配文字。修改保存后先停用规则，预览确认后再开启。",
            reply_markup=keyboard([button("取消修改", "home:cancel")]),
        )
        await callback.answer()

    @router.message(EditDetectorRule.waiting_replacement)
    async def image_replacement_input(message: Message, state: FSMContext) -> None:
        replacement = (message.text or "").strip()
        if not replacement or len(replacement) > 300:
            await message.answer("请填写 1～300 字的替换文字；清除文字请使用“清除文字水印”按钮。")
            return
        data = await state.get_data()
        await save_image_input(
            message,
            state,
            int(data["task_id"]),
            "ocr",
            str(data["pattern"]),
            {"action": "replace_text", "replacement": replacement},
        )

    @router.callback_query(F.data.startswith("image:toggle:"))
    async def toggle_image_rule(callback: CallbackQuery) -> None:
        _, _, task_text, rule_text = (callback.data or "").split(":", 3)
        task_id, rule_id = int(task_text), int(rule_text)
        async with database.session() as session:
            row = await session.get(DetectorRule, rule_id)
            if row is None or row.task_id != task_id:
                await callback.answer("图片规则不存在", show_alert=True)
                return
            if not row.enabled and row.options.get("action", "notify") != "notify":
                service = getattr(getattr(supervisor, "processor", None), "image_api", None)
                config = await service.store.load() if service is not None else None
                if config is None or not config.enabled or not config.api_key:
                    await callback.answer(
                        "请先在后台图片 API 设置中填写 Key 并启用服务", show_alert=True
                    )
                    return
            row.enabled = not row.enabled
        await refresh_if_running(database, supervisor, task_id)
        await image_rules(callback, task_id)

    @router.callback_query(F.data.startswith("image:preview:"))
    async def preview_image_rule(callback: CallbackQuery, state: FSMContext) -> None:
        _, _, task_text, rule_text = (callback.data or "").split(":", 3)
        task_id, rule_id = int(task_text), int(rule_text)
        async with database.session() as session:
            row = await session.get(DetectorRule, rule_id)
            if (
                row is None
                or row.task_id != task_id
                or row.options.get("action", "notify") == "notify"
            ):
                await callback.answer("编辑规则不存在", show_alert=True)
                return
        await state.set_data({"task_id": task_id, "rule_id": rule_id})
        await state.set_state(EditDetectorRule.waiting_preview)
        await callback.message.edit_text(  # type: ignore[union-attr]
            "请发送一张测试图片（最大 10 MB）。图片会发送给百炼进行付费识别和编辑；"
            "预览不向频道发帖，也不开启规则。",
            reply_markup=keyboard([button("取消预览", "home:cancel")]),
        )
        await callback.answer()

    @router.message(EditDetectorRule.waiting_preview)
    async def image_preview_input(message: Message, state: FSMContext) -> None:
        from io import BytesIO

        from aiogram.types import BufferedInputFile

        from relay.image_api import ImageApiError

        source_file = message.photo[-1] if message.photo else message.document
        if source_file is None or (source_file.file_size or 0) > 10 * 1024 * 1024:
            await message.answer("请发送最大 10 MB 的 JPEG、PNG 或静态 WebP 图片。")
            return
        if message.document and message.document.mime_type not in {
            "image/png",
            "image/jpeg",
            "image/webp",
        }:
            await message.answer("请使用 JPEG、PNG 或静态 WebP 图片。")
            return
        data = await state.get_data()
        task_id, rule_id = int(data["task_id"]), int(data["rule_id"])
        async with database.session() as session:
            row = await session.get(DetectorRule, rule_id)
            if row is None or row.task_id != task_id:
                await state.clear()
                await message.answer(
                    "图片规则已删除，请返回任务。",
                    reply_markup=keyboard([button("返回任务", f"task:view:{task_id}")]),
                )
                return
            rules = [{"pattern": row.pattern, **row.options}]
        service = getattr(getattr(supervisor, "processor", None), "image_api", None)
        if service is None:
            await message.answer(
                "当前服务尚未加载图片 API 功能，请安全重启后再试。",
                reply_markup=keyboard([button("返回图片规则", f"task:image:{task_id}")]),
            )
            return
        progress = await message.answer("图片预览处理中，请等待识别、编辑和结果校验完成。")
        try:
            output = BytesIO()
            await notifier.bot.download(source_file, destination=output)
            result = await service.process(output.getvalue(), rules, preview=True)
        except (ImageApiError, ValueError) as exc:
            await progress.edit_text(
                str(exc),
                reply_markup=keyboard(
                    [
                        button("取消预览", "home:cancel"),
                        button("返回图片规则", f"task:image:{task_id}"),
                    ]
                ),
            )
            return
        except (TelegramAPIError, TimeoutError, OSError):
            await progress.edit_text(
                "测试图片下载或处理暂时失败，请重新发送图片；当前预览操作已保留。",
                reply_markup=keyboard([button("取消预览", "home:cancel")]),
            )
            return
        await state.clear()
        await progress.edit_text(
            result.get("warning")
            or (
                "预览完成，文字校验通过。请检查画面后再开启规则。"
                if result["edited"]
                else "未匹配到指定文字，图片保持原样。"
            ),
            reply_markup=keyboard(
                [
                    button("再次预览", f"image:preview:{task_id}:{rule_id}"),
                    button("返回图片规则", f"task:image:{task_id}"),
                ]
            ),
        )
        await message.answer_photo(
            BufferedInputFile(result["image"], filename="image-preview.png"),
            caption="图片编辑预览，不向频道发帖。",
            reply_markup=keyboard(
                [
                    button("再次预览", f"image:preview:{task_id}:{rule_id}"),
                    button("返回图片规则", f"task:image:{task_id}"),
                ]
            ),
        )

    @router.callback_query(F.data.startswith("image:delete:"))
    async def delete_image_rule(callback: CallbackQuery) -> None:
        _, _, task_id_text, rule_id_text = (callback.data or "").split(":", 3)
        task_id, rule_id = int(task_id_text), int(rule_id_text)
        async with database.session() as session:
            row = await session.get(DetectorRule, rule_id)
            if row is not None and row.task_id == task_id and row.detector == "logo":
                raw_path = str(row.options.get("template_path", ""))
                if raw_path:
                    path = settings.logo_template_dir.joinpath(raw_path).resolve()
                    root = settings.logo_template_dir.resolve()
                    if path.is_relative_to(root) and path.is_file():
                        path.unlink()
            await session.execute(
                delete(DetectorRule).where(
                    DetectorRule.id == rule_id, DetectorRule.task_id == task_id
                )
            )
        await refresh_if_running(database, supervisor, task_id)
        captured = PageCapture()
        await image_rules(captured, task_id)
        await show_event(callback, "✅ 检测规则已删除。\n\n" + captured.text, captured.markup)
        await callback.answer("检测规则已删除", show_alert=True)

    async def render_notification_page(
        callback: Message | CallbackQuery | PageCapture, task_id: int
    ) -> bool:
        async with database.session() as session:
            setting = await session.get(NotificationSetting, task_id)
        if setting is None:
            await answer_event(callback, "提醒配置不存在", show_alert=True)
            return False

        def enabled(value: bool) -> str:
            return "✅" if value else "▫️"

        destination = str(setting.channel_id or "-")
        if setting.message_thread_id is not None:
            destination += f" / 话题 {setting.message_thread_id}"
        await show_event(
            callback,
            f"🔔 提醒设置 · 任务 #{task_id}\n"
            f"投递模式：{setting.mode.value}\n"
            f"通知群/频道：{destination}\n\n"
            "【历史搬运】\n"
            f"{enabled(setting.notify_history_progress)} 进度摘要"
            f"（每 {setting.history_digest_every} 批）\n"
            f"{enabled(setting.notify_history_complete)} 完成通知\n\n"
            "【实时搬运】\n"
            f"{enabled(setting.notify_live_discovered)} 来源发现新帖\n"
            f"{enabled(setting.notify_live_delivered)} 目标发布成功\n\n"
            "【核对与异常】\n"
            f"{enabled(setting.notify_audit_anomaly)} 核对异常\n"
            f"{enabled(setting.notify_audit_summary)} 核对完成摘要\n"
            f"{enabled(setting.notify_detection)} 图片检测\n"
            f"{enabled(setting.notify_failure)} 搬运失败\n"
            f"{enabled(setting.notify_album_anomaly)} 相册异常\n\n"
            "在通知群打开此任务，点击“绑定本群通知”，即可绑定当前群。",
            keyboard(
                [button("🔗 绑定本群通知", f"ref:notifybind:{task_id}")],
                [
                    button("精简预设", f"notify:preset:{task_id}:essential"),
                    button("标准预设", f"notify:preset:{task_id}:standard"),
                    button("全部开启", f"notify:preset:{task_id}:all"),
                ],
                [
                    button("Bot 私聊", f"notify:mode:{task_id}:private"),
                    button("群/频道", f"notify:mode:{task_id}:channel"),
                    button("两者", f"notify:mode:{task_id}:both"),
                ],
                [
                    button("历史进度", f"notify:toggle:{task_id}:notify_history_progress"),
                    button("历史完成", f"notify:toggle:{task_id}:notify_history_complete"),
                ],
                [
                    button("来源新帖", f"notify:toggle:{task_id}:notify_live_discovered"),
                    button("实时送达", f"notify:toggle:{task_id}:notify_live_delivered"),
                ],
                [
                    button("核对异常", f"notify:toggle:{task_id}:notify_audit_anomaly"),
                    button("核对摘要", f"notify:toggle:{task_id}:notify_audit_summary"),
                ],
                [
                    button("失败", f"notify:toggle:{task_id}:notify_failure"),
                    button("检测", f"notify:toggle:{task_id}:notify_detection"),
                    button("相册", f"notify:toggle:{task_id}:notify_album_anomaly"),
                ],
                [
                    button("摘要 10 批", f"notify:digest:{task_id}:10"),
                    button("20 批", f"notify:digest:{task_id}:20"),
                    button("50 批", f"notify:digest:{task_id}:50"),
                ],
                [button("手动设置群/频道 ID", f"notify:channel:{task_id}")],
                [button("🧪 测试提醒", f"notify:test:{task_id}")],
                [button("⬅️ 返回任务", f"task:view:{task_id}")],
            ),
        )
        return True

    @router.callback_query(F.data.startswith("task:notify:"))
    async def notification_page(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        if not await render_notification_page(callback, task_id):
            return
        await answer_event(
            callback,
        )

    @router.callback_query(F.data.startswith("notify:toggle:"))
    async def notification_toggle(callback: CallbackQuery) -> None:
        _, _, task_id_text, field = (callback.data or "").split(":", 3)
        task_id = int(task_id_text)
        allowed = {
            "notify_history_progress",
            "notify_history_complete",
            "notify_live_discovered",
            "notify_live_delivered",
            "notify_audit_anomaly",
            "notify_audit_summary",
            "notify_failure",
            "notify_detection",
            "notify_album_anomaly",
        }
        if field not in allowed:
            await callback.answer("未知提醒项目", show_alert=True)
            return
        async with database.session() as session:
            setting = await session.get(NotificationSetting, task_id)
            if setting is None:
                await callback.answer("提醒配置不存在", show_alert=True)
                return
            setattr(setting, field, not bool(getattr(setting, field)))
        await render_notification_page(callback, task_id)
        await callback.answer("提醒项目已更新")

    @router.callback_query(F.data.startswith("notify:preset:"))
    async def notification_preset(callback: CallbackQuery) -> None:
        _, _, task_id_text, preset_name = (callback.data or "").split(":", 3)
        task_id = int(task_id_text)
        values = NOTIFICATION_PRESETS.get(preset_name)
        if values is None:
            await callback.answer("未知通知预设", show_alert=True)
            return
        async with database.session() as session:
            setting = await session.get(NotificationSetting, task_id)
            if setting is None:
                await callback.answer("提醒配置不存在", show_alert=True)
                return
            for field, value in values.items():
                setattr(setting, field, value)
        await render_notification_page(callback, task_id)
        label = {"essential": "精简", "standard": "标准", "all": "全部开启"}[preset_name]
        await callback.answer(f"已应用{label}通知预设")

    @router.callback_query(F.data.startswith("notify:digest:"))
    async def notification_digest(callback: CallbackQuery) -> None:
        _, _, task_id_text, every_text = (callback.data or "").split(":", 3)
        task_id, every = int(task_id_text), int(every_text)
        if every not in {10, 20, 50}:
            await callback.answer("不支持的摘要间隔", show_alert=True)
            return
        async with database.session() as session:
            setting = await session.get(NotificationSetting, task_id)
            if setting is None:
                await callback.answer("提醒配置不存在", show_alert=True)
                return
            setting.history_digest_every = every
        await render_notification_page(callback, task_id)
        await callback.answer(f"历史摘要已改为每 {every} 批")

    @router.callback_query(F.data.startswith("notify:mode:"))
    async def notification_mode(callback: CallbackQuery) -> None:
        _, _, task_id_text, mode_text = (callback.data or "").split(":", 3)
        task_id = int(task_id_text)
        try:
            mode = NotificationMode(mode_text)
        except ValueError:
            await callback.answer("未知提醒模式", show_alert=True)
            return
        async with database.session() as session:
            setting = await session.get(NotificationSetting, task_id)
            if setting is None:
                await callback.answer("提醒配置不存在", show_alert=True)
                return
            setting.mode = mode
        await render_notification_page(callback, task_id)
        await callback.answer(f"提醒模式已改为 {mode.value}")

    @router.callback_query(F.data.startswith("notify:channel:"))
    async def notification_channel(callback: CallbackQuery, state: FSMContext) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        await state.set_state(EditNotification.waiting_channel)
        await state.set_data({"task_id": task_id})
        await callback.message.edit_text(  # type: ignore[union-attr]
            "请输入通知群或频道 ID，例如 -1001234567890。Bot 必须有发消息权限。\n"
            "也可以在通知群打开此任务的通知设置，点击“绑定本群通知”，自动识别群与话题。",
            reply_markup=keyboard([button("取消输入", "home:cancel")]),
        )
        await callback.answer()

    @router.message(EditNotification.waiting_channel)
    async def save_notification_channel(message: Message, state: FSMContext) -> None:
        try:
            channel_id = int(message.text or "")
        except ValueError:
            await message.answer("频道 ID 格式错误，请重新输入整数。")
            return
        task_id = int((await state.get_data())["task_id"])
        async with database.session() as session:
            setting = await session.get(NotificationSetting, task_id)
            if setting is None:
                await state.clear()
                await show_event(
                    message,
                    "通知配置已不存在，本次没有保存。请重新选择任务查看状态。",
                    keyboard(
                        [button("📋 查看任务", "home:tasks")], [button("🔘 主菜单", "ref:menu")]
                    ),
                )
                return
            setting.channel_id = channel_id
            setting.message_thread_id = None
        await state.clear()
        await message.answer(
            "通知群/频道已保存。",
            reply_markup=keyboard([button("返回提醒设置", f"task:notify:{task_id}")]),
        )

    @router.callback_query(F.data.startswith("notify:test:"))
    async def notification_test(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        try:
            await notifier.test(task_id)
        except Exception as exc:
            await callback.answer(
                f"测试失败：{type(exc).__name__}: {str(exc)[:100]}", show_alert=True
            )
            return
        await callback.answer("测试提醒已发送", show_alert=True)

    @router.callback_query(F.data.startswith("task:audit:"))
    async def manual_reconciliation(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        await answer_event(callback, "正在重新扫描来源和目标消息，请稍候…")
        try:
            report = await reconciler.audit_task(task_id, AuditScope.MANUAL)
        except Exception as exc:
            await show_event(
                callback,
                f"核对执行异常：{type(exc).__name__}: {str(exc)[:500]}",
                reply_markup=keyboard([button("⬅️ 返回任务", f"task:view:{task_id}")]),
            )
            return
        label = {
            AuditStatus.PASSED: "✅ 通过",
            AuditStatus.WARNING: "⚠️ 有警告",
            AuditStatus.FAILED: "❌ 发现错误",
        }[report.status]
        lines = [
            f"搬运总核对 · 任务 #{task_id}",
            f"结果：{label}",
            f"核对批次：{report.checked_batches}",
            f"来源消息：{report.checked_messages}",
            f"问题数：{len(report.issues)}",
        ]
        lines.extend(f"• {item.code}: {item.detail[:300]}" for item in report.issues[:10])
        if len(report.issues) > 10:
            lines.append(f"其余 {len(report.issues) - 10} 项已写入数据库。")
        if not report.issues:
            lines.append("数量、顺序、时间间隔、目标存在性和多图结构均通过。")
        await show_event(
            callback,
            "\n".join(lines),
            reply_markup=keyboard(
                [button("🔄 再核对一次", f"task:audit:{task_id}")],
                [button("⬅️ 返回任务", f"task:view:{task_id}")],
            ),
        )

    @router.callback_query(F.data.startswith("task:retry:"))
    async def retry_page(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        async with database.session() as session:
            task = await session.get(RelayTask, task_id)
            failed = await MaintenanceRepository(session).count_failed(task_id)
            blocked = await BatchQueueRepository(session).count_blocking(task_id)
            blocked_row = await session.scalar(
                select(RelayBatch)
                .where(
                    RelayBatch.task_id == task_id,
                    RelayBatch.status.in_(
                        [
                            BatchStatus.FAILED,
                            BatchStatus.AMBIGUOUS,
                            BatchStatus.UNSUPPORTED,
                        ]
                    ),
                )
                .order_by(RelayBatch.source_first_message_id)
                .limit(1)
            )
        if task is None:
            await answer_event(callback, "任务不存在", show_alert=True)
            return
        await show_event(
            callback,
            f"起点与补搬\n原始起点：{task.start_message_id}\n"
            f"归一起点：{task.normalized_start_message_id}\n"
            f"冻结终点：{task.normalized_end_message_id or '-'}\n"
            f"投递游标：{task.delivery_cursor if task.delivery_cursor is not None else '-'}\n"
            "发现高水位："
            f"{task.discovered_highwater if task.discovered_highwater is not None else '-'}\n"
            f"当前阻塞批次：{blocked}；旧失败记录：{failed}\n\n"
            "重试不会重复已确认 success；跳过会显式记录 skipped 后继续。",
            reply_markup=keyboard(
                [
                    button(
                        f"重试阻塞/失败（{blocked + failed}）",
                        f"task:retry_all:{task_id}",
                    )
                ],
                *(
                    [[button("明确跳过当前批次", f"task:skip:{task_id}:{blocked_row.id}")]]
                    if blocked_row is not None
                    else []
                ),
                [button("⬅️ 返回任务", f"task:view:{task_id}")],
            ),
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data.startswith("task:pacing:"))
    async def history_pacing_page(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        task = await load_task(database, task_id)
        if task is None:
            await answer_event(callback, "任务不存在", show_alert=True)
            return
        await show_event(
            callback,
            f"历史发送节奏\n\n当前：{pacing_summary(pacing_from_task(task))}\n\n"
            "系统比较相邻历史批次的源发送时间；相册整体算一个批次。"
            "设置只影响冻结历史段；后续阶段使用独立节奏。",
            reply_markup=keyboard(
                [
                    button(
                        "完全按原频道时间差（推荐）",
                        f"task:pacing_set:{task_id}:original",
                    )
                ],
                [button("智能压缩（÷60，1–300秒）", f"task:pacing_set:{task_id}:smart")],
                [
                    button("固定 5 秒", f"task:pacing_set:{task_id}:fixed5"),
                    button("固定 30 秒", f"task:pacing_set:{task_id}:fixed30"),
                ],
                [button("自定义", f"task:pacing_custom:{task_id}")],
                [button("随机 5–30 秒", f"task:pacing_set:{task_id}:random5_30")],
                [button("立即发送", f"task:pacing_set:{task_id}:immediate")],
                [button("⬅️ 返回频道绑定", f"ref:card:{task_id}")],
                [button("⬅️ 返回任务", f"task:view:{task_id}")],
            ),
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data.startswith("task:pacing_set:"))
    async def set_history_pacing_preset(callback: CallbackQuery) -> None:
        _, _, task_id_text, preset = (callback.data or "").split(":", 3)
        task_id = int(task_id_text)
        pacing = PACING_PRESETS.get(preset)
        if pacing is None:
            await callback.answer("节奏预设不存在", show_alert=True)
            return
        if not await save_history_pacing(task_id, pacing):
            await callback.answer("任务不存在", show_alert=True)
            return
        page = PageCapture()
        await history_pacing_page(page, task_id)
        await show_event(callback, "✅ 历史频率已保存\n\n" + page.text, reply_markup=page.markup)
        await callback.answer(f"已保存：{pacing_summary(pacing)}", show_alert=True)

    @router.callback_query(F.data.startswith("task:pacing_custom:"))
    async def custom_history_pacing(callback: CallbackQuery, state: FSMContext) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        await state.set_state(EditHistoryPacing.waiting_custom)
        await state.set_data({"task_id": task_id})
        await callback.message.edit_text(  # type: ignore[union-attr]
            "输入自定义历史节奏，支持两种格式：\n\n"
            "按源时间差：source 倍率 最小秒 最大秒\n"
            "例如：source 60 1 300\n"
            "完全原速且不设最大等待：source 1 0 0\n\n"
            "固定等待：fixed 秒数\n"
            "例如：fixed 10\n\n"
            "随机范围：random 最小秒 最大秒\n"
            "例如：random 5 30",
            reply_markup=keyboard([button("取消输入", "home:cancel")]),
        )
        await callback.answer()

    @router.message(EditHistoryPacing.waiting_custom)
    async def save_custom_history_pacing(message: Message, state: FSMContext) -> None:
        parts = (message.text or "").strip().lower().split()
        try:
            if len(parts) == 4 and parts[0] == "source":
                pacing = HistoryPacing(
                    mode=SMART_PACING.mode,
                    speed_factor=float(parts[1]),
                    min_delay_seconds=float(parts[2]),
                    max_delay_seconds=float(parts[3]),
                ).validated()
            elif len(parts) == 2 and parts[0] == "fixed":
                pacing = HistoryPacing(
                    mode=FIXED_5_SECONDS.mode,
                    fixed_delay_seconds=float(parts[1]),
                ).validated()
            elif len(parts) == 3 and parts[0] == "random":
                pacing = HistoryPacing(
                    mode=HistoryPacingMode.RANDOM_INTERVAL,
                    min_delay_seconds=float(parts[1]),
                    max_delay_seconds=float(parts[2]),
                ).validated()
            else:
                raise ValueError("格式错误")
        except ValueError as exc:
            await message.answer(f"配置错误：{exc}\n请按示例重新输入。")
            return
        task_id = int((await state.get_data())["task_id"])
        if not await save_history_pacing(task_id, pacing):
            await state.clear()
            await show_event(
                message,
                "任务已不存在，本次没有保存。",
                keyboard([button("📋 查看任务", "home:tasks")]),
            )
            return
        await state.clear()
        await message.answer(
            f"历史节奏已保存：{pacing_summary(pacing)}",
            reply_markup=keyboard([button("返回历史节奏", f"task:pacing:{task_id}")]),
        )

    @router.callback_query(F.data.startswith("task:retry_all:"))
    async def retry_failed_confirmation(callback: CallbackQuery) -> None:
        if not await require_reader(callback):
            return
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        await show_event(
            callback,
            f"重试任务 #{task_id} 的失败批次\n"
            "请先查看目标频道或执行搬运核对，确认这些失败/结果不明的帖子尚未送达。"
            "确认后才会重新发送，并重新计算授权配额。",
            keyboard(
                [button("已核对未收到，确认重试", f"task:retry_confirm:{task_id}")],
                [button("取消，返回失败与补搬", f"task:retry:{task_id}")],
            ),
        )
        await callback.answer()

    @router.callback_query(F.data.startswith("task:retry_confirm:"))
    async def retry_failed(callback: CallbackQuery) -> None:
        if not await require_reader(callback):
            return
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        async with database.session() as session:
            legacy_count = await ProcessingRepository(session).reset_failed(task_id)
            queue_count = await BatchQueueRepository(session).retry(
                task_id, confirmed_not_delivered=True
            )
            count = legacy_count + queue_count
            task = await session.get(RelayTask, task_id)
        if count:
            if task is not None and task.paused:
                await supervisor.resume_task(task_id)
            else:
                await supervisor.wake_task(task_id)
        await show_event(
            callback,
            f"✅ 已请求补搬 {count} 条失败记录。\n可查看处理记录，或继续查看剩余失败与阻塞。",
            keyboard(
                [button("📋 处理记录", f"task:logs:{task_id}")],
                [button("起点与失败补搬", f"task:retry:{task_id}")],
                [button("⚙️ 返回任务", f"task:view:{task_id}")],
            ),
        )
        await callback.answer(f"已请求补搬 {count} 条失败记录", show_alert=True)

    @router.callback_query(F.data.startswith("task:skip:"))
    async def skip_blocked(callback: CallbackQuery) -> None:
        _, _, task_id_text, batch_id_text = (callback.data or "").split(":", 3)
        await show_event(
            callback,
            f"⚠️ 跳过批次 #{batch_id_text} · 任务 #{task_id_text}\n\n"
            "跳过会留下 skipped 记录，该批次不再正常发送，后续内容可继续。\n"
            "如果结果不明，请先查看目标或执行核对，再按实际送达情况选择。",
            keyboard(
                [
                    button(
                        "确认已收到，跳过并计入成功配额",
                        f"task:skip_received:{task_id_text}:{batch_id_text}",
                    )
                ],
                [
                    button(
                        "确认未收到，跳过并释放预占",
                        f"task:skip_not_delivered:{task_id_text}:{batch_id_text}",
                    )
                ],
                [
                    button(
                        "仍无法确定，仅跳过并保留预占",
                        f"task:skip_confirm:{task_id_text}:{batch_id_text}",
                    )
                ],
                [button("取消，返回失败与补搬", f"task:retry:{task_id_text}")],
            ),
        )
        await callback.answer()

    @router.callback_query(
        F.data.startswith(("task:skip_confirm:", "task:skip_received:", "task:skip_not_delivered:"))
    )
    async def confirm_skip_blocked(callback: CallbackQuery) -> None:
        _, _, task_id_text, batch_id_text = (callback.data or "").split(":", 3)
        task_id = int(task_id_text)
        batch_id = int(batch_id_text)
        async with database.session() as session:
            skipped = await BatchQueueRepository(session).skip(
                task_id,
                batch_id,
                confirmed_received=(callback.data or "").startswith("task:skip_received:"),
                confirmed_not_delivered=(callback.data or "").startswith(
                    "task:skip_not_delivered:"
                ),
            )
        if skipped:
            await supervisor.wake_task(task_id)
        await show_event(
            callback,
            "✅ 已记录跳过结果，后续内容可继续处理。"
            if skipped
            else "批次状态已变化，请查看当前记录，避免重复确认。",
            keyboard(
                [button("📋 处理记录", f"task:logs:{task_id}")],
                [button("起点与失败补搬", f"task:retry:{task_id}")],
                [button("⚙️ 返回任务", f"task:view:{task_id}")],
            ),
        )
        await callback.answer(
            "已记录 skipped，任务继续" if skipped else "批次状态已变化",
            show_alert=True,
        )

    @router.callback_query(F.data.startswith("task:live_pacing:"))
    async def live_pacing_page(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        task = await load_task(database, task_id)
        if task is None:
            await answer_event(callback, "任务不存在", show_alert=True)
            return
        await show_event(
            callback,
            f"后续发送节奏\n\n当前：{pacing_summary(pacing_from_live_task(task))}\n\n"
            "固定/随机间隔锚定目标上一批成功时间；来源空闲已满足间隔时立即发送。",
            reply_markup=keyboard(
                [button("立即发送", f"task:live_pacing_set:{task_id}:immediate")],
                [button("按原帖间隔", f"task:live_pacing_set:{task_id}:original")],
                [
                    button("固定 5 秒", f"task:live_pacing_set:{task_id}:fixed5"),
                    button("固定 30 秒", f"task:live_pacing_set:{task_id}:fixed30"),
                ],
                [button("随机 5–30 秒", f"task:live_pacing_set:{task_id}:random5_30")],
                [button("自定义后续节奏", f"task:live_pacing_custom:{task_id}")],
                [button("⬅️ 返回频道绑定", f"ref:card:{task_id}")],
                [button("⬅️ 返回任务", f"task:view:{task_id}")],
            ),
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data.startswith("task:live_pacing_set:"))
    async def set_live_pacing_preset(callback: CallbackQuery) -> None:
        _, _, task_id_text, preset = (callback.data or "").split(":", 3)
        task_id = int(task_id_text)
        pacing = PACING_PRESETS.get(preset)
        if pacing is None or pacing.mode not in {
            HistoryPacingMode.IMMEDIATE,
            HistoryPacingMode.SOURCE_INTERVAL,
            HistoryPacingMode.FIXED_INTERVAL,
            HistoryPacingMode.RANDOM_INTERVAL,
        }:
            await callback.answer("节奏预设不存在", show_alert=True)
            return
        if not await save_live_pacing(task_id, pacing):
            await callback.answer("任务不存在", show_alert=True)
            return
        page = PageCapture()
        await live_pacing_page(page, task_id)
        await show_event(callback, "✅ 实时频率已保存\n\n" + page.text, reply_markup=page.markup)
        await callback.answer(f"已保存：{pacing_summary(pacing)}", show_alert=True)

    @router.callback_query(F.data.startswith("task:live_pacing_custom:"))
    async def custom_live_pacing(callback: CallbackQuery, state: FSMContext) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        await state.set_state(EditLivePacing.waiting_custom)
        await state.set_data({"task_id": task_id})
        await callback.message.edit_text(  # type: ignore[union-attr]
            "输入自定义后续节奏：\n"
            "source（按原帖间隔）\n"
            "fixed 秒数\n"
            "random 最小秒 最大秒\n"
            "immediate",
            reply_markup=keyboard([button("取消输入", "home:cancel")]),
        )
        await callback.answer()

    @router.message(EditLivePacing.waiting_custom)
    async def save_custom_live_pacing(message: Message, state: FSMContext) -> None:
        parts = (message.text or "").strip().lower().split()
        try:
            if parts == ["source"]:
                pacing = ORIGINAL_PACING
            elif parts == ["immediate"]:
                pacing = IMMEDIATE_PACING
            elif len(parts) == 2 and parts[0] == "fixed":
                pacing = HistoryPacing(
                    mode=HistoryPacingMode.FIXED_INTERVAL,
                    fixed_delay_seconds=float(parts[1]),
                ).validated()
            elif len(parts) == 3 and parts[0] == "random":
                pacing = HistoryPacing(
                    mode=HistoryPacingMode.RANDOM_INTERVAL,
                    min_delay_seconds=float(parts[1]),
                    max_delay_seconds=float(parts[2]),
                ).validated()
            else:
                raise ValueError("格式错误")
        except ValueError as exc:
            await message.answer(f"配置错误：{exc}\n请按示例重新输入。")
            return
        task_id = int((await state.get_data())["task_id"])
        if not await save_live_pacing(task_id, pacing):
            await state.clear()
            await show_event(
                message,
                "任务已不存在，本次没有保存。",
                keyboard([button("📋 查看任务", "home:tasks")]),
            )
            return
        await state.clear()
        await message.answer(
            f"后续节奏已保存：{pacing_summary(pacing)}",
            reply_markup=keyboard([button("返回后续节奏", f"task:live_pacing:{task_id}")]),
        )

    @router.callback_query(F.data.startswith("task:logs:"))
    async def task_logs(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        async with database.session() as session:
            batches = list(
                await session.scalars(
                    select(RelayBatch)
                    .where(RelayBatch.task_id == task_id)
                    .order_by(RelayBatch.updated_at.desc())
                    .limit(20)
                )
            )
            items = list(
                await session.scalars(
                    select(ProcessingItem)
                    .where(ProcessingItem.task_id == task_id)
                    .order_by(ProcessingItem.updated_at.desc())
                    .limit(20)
                )
            )
        names = {
            "queued": "待发送",
            "sending": "发送中",
            "success": "已成功",
            "failed": "发送失败",
            "ambiguous": "结果不明",
            "unsupported": "不支持类型",
            "skipped": "已跳过",
        }
        lines = [f"🧾 任务 #{task_id} · 最近 20 个批次", ""]
        lines.extend(
            f"批次 #{b.id} · 消息 {b.source_first_message_id}–{b.source_last_message_id}\n"
            f"{names.get(b.status.value, b.status.value)} · 尝试 {b.attempt_count} 次 · "
            f"{b.updated_at.isoformat(timespec='seconds')}\n"
            f"{(b.error_detail or b.error_code or '')[:100]}"
            for b in batches
        )
        if items:
            lines.append("\n旧版处理记录（最近 5 条）")
        lines.extend(
            f"{item.source_message_id}: {item.status} "
            f"尝试={item.attempt_count} {item.error_code or ''}"
            for item in items[:5]
        )
        if not items and not batches:
            lines.append("暂无记录")
        await show_event(
            callback,
            "\n".join(lines),
            reply_markup=keyboard([button("⬅️ 返回任务", f"task:view:{task_id}")]),
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data.startswith("task:pause:"))
    async def pause_or_resume(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        task = await load_task(database, task_id)
        if task is None:
            await callback.answer("任务不存在", show_alert=True)
            return
        if task.paused:
            if not await require_reader(callback):
                return
            await supervisor.resume_task(task_id)
            text = "任务已恢复"
        else:
            await supervisor.pause_task(task_id)
            text = "暂停请求已生效；当前批次会在安全边界结束"
        await callback.answer(text, show_alert=True)

    @router.callback_query(F.data.startswith("task:delete_confirm:"))
    async def delete_confirm(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        await show_event(
            callback,
            f"确认删除任务 #{task_id}？处理记录、规则和日志将一并删除。",
            reply_markup=keyboard(
                [
                    button("确认删除", f"task:delete:{task_id}"),
                    button("取消", f"task:view:{task_id}"),
                ]
            ),
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data.startswith("task:delete:"))
    async def delete_task(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        await supervisor.pause_task(task_id, persist=False)
        async with database.session() as session:
            await session.execute(delete(RelayTask).where(RelayTask.id == task_id))
        await callback.message.edit_text(  # type: ignore[union-attr]
            "任务已删除。", reply_markup=home_keyboard()
        )
        await callback.answer()

    @router.callback_query(
        F.data.startswith("task:pause_set:") | F.data.startswith("task:resume_set:")
    )
    async def explicit_pause_or_resume(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        task = await load_task(database, task_id)
        if task is None:
            await callback.answer("任务不存在", show_alert=True)
            return
        desired_pause = (callback.data or "").startswith("task:pause_set:")
        if not desired_pause and not await require_reader(callback):
            return
        # An explicit button press is a new control intent even when an older
        # configuration operation has temporarily put the task in this state.
        if desired_pause:
            await supervisor.pause_task(task_id)
        else:
            await supervisor.resume_task(task_id)
        card = await task_card(database, task_id)
        if card:
            await show_event(callback, card[0], task_keyboard(card[1]))
        await callback.answer("任务已暂停" if desired_pause else "任务已恢复")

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
        premium_text = await premium_status_text()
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
        premium_text = await premium_status_text()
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
