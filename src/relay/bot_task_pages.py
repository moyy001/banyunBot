"""Task cards, task settings pages, and mode selection."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy import func, select

from relay.audit_labels import audit_status_label
from relay.bot_accounts import premium_status_text, require_reader
from relay.bot_menu import default_markup
from relay.bot_pages import (
    PageCapture,
    TaskPage,
    answer_event,
    button,
    keyboard,
    page_task_id,
    show_event,
)
from relay.contracts import TelegramGateway
from relay.db import Database
from relay.domain import AuditStatus, BatchStatus, RelayMode, TaskStatus
from relay.models import RelayAuditRun, RelayBatch, RelayTask
from relay.pacing import (
    FIXED_5_SECONDS,
    FIXED_30_SECONDS,
    IMMEDIATE_PACING,
    ORIGINAL_PACING,
    RANDOM_5_TO_30_SECONDS,
    SMART_PACING,
    HistoryPacing,
    pacing_from_live_task,
    pacing_from_task,
)
from relay.queueing import BatchQueueRepository
from relay.repositories import MaintenanceRepository
from relay.supervisor import RelaySupervisor
from relay.task_settings import change_relay_mode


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


def register_task_pages(
    router: Router, database: Database, gateway: TelegramGateway, supervisor: RelaySupervisor
) -> dict[str, TaskPage]:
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
        premium_text = await premium_status_text(gateway)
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
            "• 默认编辑和删除不同步；可在网页任务设置开启跟随源帖删除\n"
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
        if not await require_reader(gateway, callback):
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
        if not await require_reader(gateway, callback):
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

    return {
        "view": view_task,
        "settings": task_settings_page,
        "mode": relay_mode_page,
        "custom_emoji": custom_emoji_relay_page,
        "rules": relay_rules,
    }
