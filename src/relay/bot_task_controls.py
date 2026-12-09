"""Operational controls for task recovery, pacing, reconciliation, and lifecycle."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy import delete, select

from relay.bot_accounts import require_reader
from relay.bot_pages import (
    PageCapture,
    TaskPage,
    answer_event,
    button,
    keyboard,
    page_task_id,
    show_event,
)
from relay.bot_task_pages import (
    PACING_PRESETS,
    home_keyboard,
    load_task,
    pacing_summary,
    task_card,
    task_keyboard,
)
from relay.contracts import TelegramGateway
from relay.db import Database
from relay.domain import AuditScope, AuditStatus, BatchStatus, HistoryPacingMode
from relay.models import ProcessingItem, RelayBatch, RelayTask
from relay.pacing import (
    FIXED_5_SECONDS,
    IMMEDIATE_PACING,
    ORIGINAL_PACING,
    SMART_PACING,
    HistoryPacing,
    pacing_from_live_task,
    pacing_from_task,
)
from relay.queueing import BatchQueueRepository
from relay.reconciliation import RelayReconciler
from relay.repositories import MaintenanceRepository, ProcessingRepository
from relay.supervisor import RelaySupervisor
from relay.task_settings import apply_task_configuration


class EditHistoryPacing(StatesGroup):
    waiting_custom = State()


class EditLivePacing(StatesGroup):
    waiting_custom = State()


def register_task_controls(
    router: Router,
    database: Database,
    gateway: TelegramGateway,
    supervisor: RelaySupervisor,
    reconciler: RelayReconciler,
) -> dict[str, TaskPage]:
    async def save_history_pacing(task_id: int, pacing: HistoryPacing) -> bool:
        await apply_task_configuration(database, gateway, supervisor, task_id, history=pacing)
        return True

    async def save_live_pacing(task_id: int, pacing: HistoryPacing) -> bool:
        await apply_task_configuration(database, gateway, supervisor, task_id, live=pacing)
        return True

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
        if not await require_reader(gateway, callback):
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
        if not await require_reader(gateway, callback):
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
            if not await require_reader(gateway, callback):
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
        if not desired_pause and not await require_reader(gateway, callback):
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

    return {
        "audit": manual_reconciliation,
        "retry": retry_page,
        "pacing": history_pacing_page,
        "live_pacing": live_pacing_page,
        "logs": task_logs,
        "delete_confirm": delete_confirm,
    }
