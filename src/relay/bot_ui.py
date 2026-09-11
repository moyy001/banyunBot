from __future__ import annotations

from dataclasses import asdict
from uuid import uuid4

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter, Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import delete, func, select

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
    return keyboard(
        [button("➕ 添加搬运", "home:add"), button("📈 今日总览", "home:overview")],
        [button("📋 搬运任务", "home:tasks")],
        [button("⚙️ 全局设置", "home:settings"), button("📊 运行状态", "home:status")],
        [button("❓ 使用帮助", "home:help")],
    )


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
    pause_text = "▶️ 恢复" if task.paused else "⏸ 暂停"
    return keyboard(
        [
            button("🔄 刷新状态", f"task:refresh:{task.id}"),
            button("🔎 搬运核对", f"task:audit:{task.id}"),
        ],
        [button("⚙️ 任务设置", f"task:settings:{task.id}")],
        [
            button("🧰 失败与补搬", f"task:retry:{task.id}"),
            button("🧾 运行记录", f"task:logs:{task.id}"),
        ],
        [
            button(pause_text, f"task:pause:{task.id}"),
            button("🗑 删除", f"task:delete_confirm:{task.id}"),
        ],
        [button("⬅️ 返回任务列表", "home:tasks")],
    )


def task_settings_keyboard(task_id: int) -> InlineKeyboardMarkup:
    return keyboard(
        [button("🚚 搬运模式", f"task:mode:{task_id}")],
        [
            button("⏱ 历史节奏", f"task:pacing:{task_id}"),
            button("⚡ 实时节奏", f"task:live_pacing:{task_id}"),
        ],
        [
            button("✍️ 文字替换", f"task:text:{task_id}"),
            button("🖼 图片检测", f"task:image:{task_id}"),
        ],
        [
            button("🔔 通知设置", f"task:notify:{task_id}"),
            button("📐 搬运规则", f"task:rules:{task_id}"),
        ],
        [button("✨ 自定义表情搬运", f"task:custom_emoji:{task_id}")],
        [button("⬅️ 返回任务", f"task:view:{task_id}")],
    )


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
        f"{latest_audit.status.value}（{len(latest_audit.issues)} 个问题）"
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
) -> Router:
    router = Router(name="admin-ui")
    router.message.filter(AdminOnly(settings.admin_user_ids))
    router.callback_query.filter(AdminOnly(settings.admin_user_ids))

    async def premium_status_text() -> str:
        try:
            if await gateway.account_is_premium():
                return "已开通，可使用会员专属表情"
            return "未开通，仅保证免费表情"
        except Exception:
            return "检测失败，请检查用户 Session"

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
        pacing.validated()
        async with database.session() as session:
            task = await session.get(RelayTask, task_id)
            if task is None:
                return False
            task.history_pacing_mode = pacing.mode
            task.history_speed_factor = pacing.speed_factor
            task.history_min_delay_seconds = pacing.min_delay_seconds
            task.history_max_delay_seconds = pacing.max_delay_seconds
            task.history_fixed_delay_seconds = pacing.fixed_delay_seconds
        await refresh_if_running(database, supervisor, task_id)
        return True

    async def save_live_pacing(task_id: int, pacing: HistoryPacing) -> bool:
        pacing.validated()
        async with database.session() as session:
            task = await session.get(RelayTask, task_id)
            if task is None:
                return False
            task.live_pacing_mode = pacing.mode
            task.live_fixed_delay_seconds = pacing.fixed_delay_seconds
            task.live_random_min_seconds = pacing.min_delay_seconds
            task.live_random_max_seconds = pacing.max_delay_seconds
        await supervisor.wake_task(task_id)
        return True

    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(await home_summary(database, supervisor), reply_markup=home_keyboard())

    @router.message(Command("settings"))
    async def settings_command(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(
            "⚙️ 设置中心\n\n"
            "任务级参数请先打开“搬运任务”，进入具体任务后选择“任务设置”。\n"
            "全局运行参数、后台入口和检测器状态可从下面打开。",
            reply_markup=keyboard(
                [button("⚙️ 全局设置", "home:settings")],
                [button("📋 选择任务", "home:tasks")],
            ),
        )

    @router.message(Command("notify_here"))
    async def bind_notification_chat(message: Message) -> None:
        if message.chat.type not in {"group", "supergroup"}:
            await message.answer("请把机器人加入通知群，然后在群里发送 /notify_here 任务ID。")
            return
        parts = (message.text or "").split()
        if len(parts) != 2 or not parts[1].isdigit():
            await message.answer("格式：/notify_here 任务ID，例如 /notify_here 12")
            return
        task_id = int(parts[1])
        bound = await notifier.bind_chat(task_id, message.chat.id, message.message_thread_id)
        if not bound:
            await message.answer(f"任务 #{task_id} 不存在或提醒配置尚未建立。")
            return
        topic = f"，话题 #{message.message_thread_id}" if message.message_thread_id else ""
        await message.answer(
            f"✅ 已把任务 #{task_id} 的通知绑定到本群{topic}。\n"
            "模式已设为“私聊 + 本群”；可在机器人私聊的提醒设置里调整通知项目。"
        )

    @router.callback_query(F.data == "home:add")
    async def add(callback: CallbackQuery, state: FSMContext) -> None:
        await state.set_state(AddRelay.waiting_start_link)
        await callback.message.edit_text(  # type: ignore[union-attr]
            "请发送来源频道的起始消息链接。\n"
            "若链接属于相册，系统会自动归一到整组第一条。\n\n"
            "支持：t.me/<username>/<id> 和 t.me/c/<id>/<id>"
        )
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
            reply_markup=home_keyboard(),
        )
        await callback.answer()

    @router.callback_query(F.data == "home:tasks")
    async def list_tasks(callback: CallbackQuery) -> None:
        async with database.session() as session:
            tasks = list(
                await session.scalars(select(RelayTask).order_by(RelayTask.id.desc()).limit(30))
            )
        rows = [
            [
                button(
                    f"#{task.id} {task.source_title[:14]} → "
                    f"{task.target_title[:14]} [{mode_label(task.relay_mode)} / {task.status}]",
                    f"task:view:{task.id}",
                )
            ]
            for task in tasks
        ]
        rows.append([button("⬅️ 首页", "home:cancel")])
        await callback.message.edit_text(  # type: ignore[union-attr]
            "搬运任务（最多显示最近 30 条）" if tasks else "暂无搬运任务",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await callback.answer()

    @router.callback_query(F.data == "home:overview")
    async def overview_page(callback: CallbackQuery) -> None:
        await edit_callback_message(
            callback,
            await home_summary(database, supervisor),
            home_keyboard(),
        )
        await callback.answer("总览已刷新")

    @router.callback_query(F.data.startswith("task:view:"))
    async def view_task(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        card = await task_card(database, task_id)
        if card is None:
            await callback.answer("任务不存在", show_alert=True)
            return
        text, task = card
        await callback.message.edit_text(text, reply_markup=task_keyboard(task))  # type: ignore[union-attr]
        await callback.answer()

    @router.callback_query(F.data.startswith("task:refresh:"))
    async def refresh_task(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        card = await task_card(database, task_id)
        if card is None:
            await callback.answer("任务不存在", show_alert=True)
            return
        text, task = card
        await edit_callback_message(callback, text, task_keyboard(task))
        await callback.answer("任务状态已刷新")

    @router.callback_query(F.data.startswith("task:settings:"))
    async def task_settings_page(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        task = await load_task(database, task_id)
        if task is None:
            await callback.answer("任务不存在", show_alert=True)
            return
        await callback.message.edit_text(  # type: ignore[union-attr]
            f"⚙️ 任务 #{task_id} 设置中心\n\n"
            f"当前模式：{mode_label(task.relay_mode)}\n"
            f"历史节奏：{pacing_summary(pacing_from_task(task))}\n"
            f"实时节奏：{pacing_summary(pacing_from_live_task(task))}\n\n"
            "自定义表情搬运：保护已开启，无需单独配置。\n"
            "设置已按搬运策略、内容处理、通知核对分组。",
            reply_markup=task_settings_keyboard(task_id),
        )
        await callback.answer()

    @router.callback_query(F.data.startswith("task:custom_emoji:"))
    async def custom_emoji_relay_page(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        premium_text = await premium_status_text()
        await callback.message.edit_text(  # type: ignore[union-attr]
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
        await callback.answer()

    @router.callback_query(F.data.startswith("task:rules:"))
    async def relay_rules(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        await callback.message.edit_text(  # type: ignore[union-attr]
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
        await callback.answer()

    @router.callback_query(F.data.startswith("task:mode:"))
    async def relay_mode_page(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        task = await load_task(database, task_id)
        if task is None:
            await callback.answer("任务不存在", show_alert=True)
            return
        await callback.message.edit_text(  # type: ignore[union-attr]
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
        await callback.answer()

    @router.callback_query(F.data.startswith("task:mode_set:"))
    async def set_relay_mode(callback: CallbackQuery) -> None:
        _, _, task_id_text, mode_text = (callback.data or "").split(":", 3)
        task_id = int(task_id_text)
        try:
            relay_mode = RelayMode(mode_text)
        except ValueError:
            await callback.answer("搬运模式无效", show_alert=True)
            return
        async with database.session() as session:
            task = await session.get(RelayTask, task_id)
            if task is None:
                await callback.answer("任务不存在", show_alert=True)
                return
            task.relay_mode = relay_mode
            task.paused = False
            task.status = TaskStatus.BACKFILLING
            if relay_mode is RelayMode.LIVE_ONLY:
                # A null cursor tells the live-only bootstrap to establish a fresh high-water
                # baseline. Existing per-message success records remain available for auditing.
                task.latest_processed_message_id = None
                task.history_last_source_time = None
                task.history_last_target_time = None
        await supervisor.activate_task(task_id)
        detail = {
            RelayMode.HISTORY_AND_LIVE: "将补齐切换期间消息，追到最新后进入实时",
            RelayMode.HISTORY_ONLY: "将处理到当前高水位，完成后自动停止",
            RelayMode.LIVE_ONLY: "已建立从现在开始的实时基线，旧消息将跳过",
        }[relay_mode]
        await callback.answer(f"已切换为{mode_label(relay_mode)}：{detail}", show_alert=True)

    @router.callback_query(F.data.startswith("task:text:"))
    async def text_rules(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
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
        await callback.message.edit_text(  # type: ignore[union-attr]
            "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
        )
        await callback.answer()

    @router.callback_query(F.data.startswith("text:add:"))
    async def add_text_rule(callback: CallbackQuery, state: FSMContext) -> None:
        _, _, task_id, kind = (callback.data or "").split(":", 3)
        await state.set_state(EditTextRule.waiting_pattern)
        await state.set_data({"task_id": int(task_id), "kind": kind})
        await callback.message.edit_text(  # type: ignore[union-attr]
            "请输入要匹配的文本或正则表达式。发送 /cancel 取消。"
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
        await message.answer("请输入替换后的文字。发送单独一个 - 表示替换为空字符串。")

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
        await callback.answer("规则已删除", show_alert=True)

    @router.callback_query(F.data.startswith("text:test:"))
    async def test_text_rule(callback: CallbackQuery, state: FSMContext) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        await state.set_state(EditTextRule.waiting_test_text)
        await state.set_data({"task_id": task_id})
        await callback.message.edit_text("请输入测试文本；测试不会修改真实消息。")  # type: ignore[union-attr]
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
    async def image_rules(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        async with database.session() as session:
            rules = list(
                await session.scalars(
                    select(DetectorRule)
                    .where(DetectorRule.task_id == task_id)
                    .order_by(DetectorRule.id)
                )
            )
        lines = ["图片检测规则（命中只提醒，图片照常搬运）"]
        rows: list[list[InlineKeyboardButton]] = []
        for rule in rules:
            lines.append(f"#{rule.id} [{rule.detector}] {rule.pattern!r}")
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
                [button("⬅️ 返回任务", f"task:view:{task_id}")],
            ]
        )
        await callback.message.edit_text(  # type: ignore[union-attr]
            "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
        )
        await callback.answer()

    @router.callback_query(F.data.startswith("image:add:"))
    async def add_image_rule(callback: CallbackQuery, state: FSMContext) -> None:
        _, _, task_id, detector = (callback.data or "").split(":", 3)
        await state.set_state(EditDetectorRule.waiting_pattern)
        await state.set_data({"task_id": int(task_id), "detector": detector})
        if detector == "logo":
            prompt = "请直接发送一张清晰的 Logo/图案模板图片，可在 caption 中填写名称。"
        elif detector == "qr":
            prompt = "请输入二维码内容匹配词；填 * 表示命中任意二维码。"
        else:
            prompt = "请输入 OCR 要匹配的文字、用户名或域名。"
        await callback.message.edit_text(prompt)  # type: ignore[union-attr]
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
            pattern = message.text or ""
            if not pattern:
                await message.answer("规则内容为空，请重新输入。")
                return
        async with database.session() as session:
            session.add(
                DetectorRule(
                    task_id=task_id,
                    detector=detector,
                    pattern=pattern,
                    options=options,
                )
            )
        await state.clear()
        await refresh_if_running(database, supervisor, task_id)
        await message.answer(
            "图片检测规则已保存。",
            reply_markup=keyboard([button("返回图片检测", f"task:image:{task_id}")]),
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
        await callback.answer("检测规则已删除", show_alert=True)

    async def render_notification_page(callback: CallbackQuery, task_id: int) -> bool:
        async with database.session() as session:
            setting = await session.get(NotificationSetting, task_id)
        if setting is None:
            await callback.answer("提醒配置不存在", show_alert=True)
            return False

        def enabled(value: bool) -> str:
            return "✅" if value else "▫️"

        destination = str(setting.channel_id or "-")
        if setting.message_thread_id is not None:
            destination += f" / 话题 {setting.message_thread_id}"
        await edit_callback_message(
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
            "群内快捷绑定：/notify_here 任务ID",
            keyboard(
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
    async def notification_page(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        if not await render_notification_page(callback, task_id):
            return
        await callback.answer()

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
            "群聊推荐直接在群内发送 /notify_here 任务ID，可自动识别群 ID 和话题。"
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
            if setting is not None:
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
    async def manual_reconciliation(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        await callback.answer("正在重新扫描来源和目标消息，请稍候…")
        try:
            report = await reconciler.audit_task(task_id, AuditScope.MANUAL)
        except Exception as exc:
            await callback.message.edit_text(  # type: ignore[union-attr]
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
        await callback.message.edit_text(  # type: ignore[union-attr]
            "\n".join(lines),
            reply_markup=keyboard(
                [button("🔄 再核对一次", f"task:audit:{task_id}")],
                [button("⬅️ 返回任务", f"task:view:{task_id}")],
            ),
        )

    @router.callback_query(F.data.startswith("task:retry:"))
    async def retry_page(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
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
            await callback.answer("任务不存在", show_alert=True)
            return
        await callback.message.edit_text(  # type: ignore[union-attr]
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
        await callback.answer()

    @router.callback_query(F.data.startswith("task:pacing:"))
    async def history_pacing_page(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        task = await load_task(database, task_id)
        if task is None:
            await callback.answer("任务不存在", show_alert=True)
            return
        await callback.message.edit_text(  # type: ignore[union-attr]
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
                [button("⬅️ 返回任务", f"task:view:{task_id}")],
            ),
        )
        await callback.answer()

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
            "例如：random 5 30"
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
            await message.answer("任务不存在。")
            return
        await state.clear()
        await message.answer(
            f"历史节奏已保存：{pacing_summary(pacing)}",
            reply_markup=keyboard([button("返回历史节奏", f"task:pacing:{task_id}")]),
        )

    @router.callback_query(F.data.startswith("task:retry_all:"))
    async def retry_failed(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        async with database.session() as session:
            legacy_count = await ProcessingRepository(session).reset_failed(task_id)
            queue_count = await BatchQueueRepository(session).retry(task_id)
            count = legacy_count + queue_count
            task = await session.get(RelayTask, task_id)
        if count:
            if task is not None and task.paused:
                await supervisor.resume_task(task_id)
            else:
                await supervisor.wake_task(task_id)
        await callback.answer(f"已请求补搬 {count} 条失败记录", show_alert=True)

    @router.callback_query(F.data.startswith("task:skip:"))
    async def skip_blocked(callback: CallbackQuery) -> None:
        _, _, task_id_text, batch_id_text = (callback.data or "").split(":", 3)
        task_id = int(task_id_text)
        batch_id = int(batch_id_text)
        async with database.session() as session:
            skipped = await BatchQueueRepository(session).skip(task_id, batch_id)
        if skipped:
            await supervisor.wake_task(task_id)
        await callback.answer(
            "已记录 skipped，任务继续" if skipped else "批次状态已变化",
            show_alert=True,
        )

    @router.callback_query(F.data.startswith("task:live_pacing:"))
    async def live_pacing_page(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        task = await load_task(database, task_id)
        if task is None:
            await callback.answer("任务不存在", show_alert=True)
            return
        await callback.message.edit_text(  # type: ignore[union-attr]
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
                [button("⬅️ 返回任务", f"task:view:{task_id}")],
            ),
        )
        await callback.answer()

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
            "immediate"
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
            await message.answer("任务不存在。")
            return
        await state.clear()
        await message.answer(
            f"后续节奏已保存：{pacing_summary(pacing)}",
            reply_markup=keyboard([button("返回后续节奏", f"task:live_pacing:{task_id}")]),
        )

    @router.callback_query(F.data.startswith("task:logs:"))
    async def task_logs(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        async with database.session() as session:
            items = list(
                await session.scalars(
                    select(ProcessingItem)
                    .where(ProcessingItem.task_id == task_id)
                    .order_by(ProcessingItem.updated_at.desc())
                    .limit(20)
                )
            )
        lines = ["最近 20 条处理记录"]
        lines.extend(
            f"{item.source_message_id}: {item.status} "
            f"尝试={item.attempt_count} {item.error_code or ''}"
            for item in items
        )
        if not items:
            lines.append("暂无记录")
        await callback.message.edit_text(  # type: ignore[union-attr]
            "\n".join(lines),
            reply_markup=keyboard([button("⬅️ 返回任务", f"task:view:{task_id}")]),
        )
        await callback.answer()

    @router.callback_query(F.data.startswith("task:pause:"))
    async def pause_or_resume(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        task = await load_task(database, task_id)
        if task is None:
            await callback.answer("任务不存在", show_alert=True)
            return
        if task.paused:
            await supervisor.resume_task(task_id)
            text = "任务已恢复"
        else:
            await supervisor.pause_task(task_id)
            text = "暂停请求已生效；当前批次会在安全边界结束"
        await callback.answer(text, show_alert=True)

    @router.callback_query(F.data.startswith("task:delete_confirm:"))
    async def delete_confirm(callback: CallbackQuery) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        await callback.message.edit_text(  # type: ignore[union-attr]
            f"确认删除任务 #{task_id}？处理记录、规则和日志将一并删除。",
            reply_markup=keyboard(
                [
                    button("确认删除", f"task:delete:{task_id}"),
                    button("取消", f"task:view:{task_id}"),
                ]
            ),
        )
        await callback.answer()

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

    @router.callback_query(F.data == "home:status")
    async def status(callback: CallbackQuery) -> None:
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
            latest_audit = await session.scalar(
                select(RelayAuditRun).order_by(RelayAuditRun.created_at.desc()).limit(1)
            )
        audit_line = (
            f"{latest_audit.status.value} · 任务 #{latest_audit.task_id} · "
            f"{len(latest_audit.issues)} 个问题"
            if latest_audit is not None
            else "暂无"
        )
        premium_text = await premium_status_text()
        await edit_callback_message(
            callback,
            "📊 系统运行状态\n\n"
            f"运行中任务：{running}\n"
            f"已加载任务：{len(supervisor.runtimes)}\n"
            f"排队/发送中批次：{queued}\n"
            f"失败消息：{failed}\n"
            f"最近总核对：{audit_line}\n\n"
            "用户 Session：已配置（不显示内容）\n"
            f"搬运账号 Premium：{premium_text}\n"
            "自定义表情保护：已开启\n"
            "去重：固定开启\n"
            "数据库：连接正常",
            keyboard(
                [button("🔄 刷新状态", "home:status")],
                [button("⬅️ 返回首页", "home:cancel")],
            ),
        )
        await callback.answer()

    @router.callback_query(F.data == "home:settings")
    async def settings_page(callback: CallbackQuery) -> None:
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
        await callback.message.edit_text(  # type: ignore[union-attr]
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
            "修改全局参数后执行部署目录中的 update.sh 重启。",
            reply_markup=keyboard(
                [button("📊 运行状态", "home:status"), button("📋 任务设置", "home:tasks")],
                [button("❓ 配置帮助", "home:help")],
                [button("⬅️ 返回首页", "home:cancel")],
            ),
        )
        await callback.answer()

    @router.callback_query(F.data == "home:help")
    async def help_page(callback: CallbackQuery) -> None:
        await callback.message.edit_text(  # type: ignore[union-attr]
            "❓ 使用帮助\n\n"
            "1. 添加搬运：发送来源起始消息链接，选择历史/实时模式和发送节奏。\n"
            "2. 任务设置：集中配置模式、历史节奏、实时节奏、文字替换、图片检测和通知。\n"
            "3. 通知群：把 Bot 拉进群后发送 /notify_here 任务ID。\n"
            "4. 搬运核对：任务页点击“搬运核对”，检查漏发、乱序、间隔和多图。\n"
            "5. 自定义表情：任务设置打开“自定义表情搬运”，查看保护及会员状态。\n"
            "6. 异常补搬：任务页打开“失败与补搬”，核对后再重试。\n"
            "7. Web 后台：在 .env 启用 ADMIN_WEB_ENABLED 并设置访问令牌。\n\n"
            "快捷命令：/start 返回首页；/settings 打开设置入口。",
            reply_markup=keyboard(
                [button("➕ 添加搬运", "home:add"), button("📋 搬运任务", "home:tasks")],
                [button("⬅️ 返回首页", "home:cancel")],
            ),
        )
        await callback.answer()

    @router.callback_query(F.data == "home:cancel")
    async def cancel(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await callback.message.edit_text(  # type: ignore[union-attr]
            await home_summary(database, supervisor), reply_markup=home_keyboard()
        )
        await callback.answer()

    return router
