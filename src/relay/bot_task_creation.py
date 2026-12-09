"""Task creation wizard, from source link to target selection."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import asdict

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from relay.bot_pages import BotEvent, PageCapture, button, keyboard, show_event
from relay.bot_task_pages import PACING_PRESETS, mode_label, pacing_summary
from relay.contracts import ResolvedMessageLink, TelegramGateway
from relay.db import Database
from relay.domain import RelayMode
from relay.pacing import IMMEDIATE_PACING, HistoryPacing, pacing_from_payload, pacing_payload
from relay.supervisor import RelaySupervisor
from relay.task_service import TaskApplicationService, TaskValidationError


class AddRelay(StatesGroup):
    waiting_start_link = State()
    choosing_mode = State()
    choosing_pacing = State()
    choosing_live_pacing = State()
    choosing_target = State()


def register_task_creation(
    router: Router, database: Database, gateway: TelegramGateway, supervisor: RelaySupervisor
) -> Callable[[BotEvent, FSMContext], Awaitable[None]]:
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

    return begin_add
