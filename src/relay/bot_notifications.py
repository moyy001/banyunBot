"""Notification destinations, presets, and per-task delivery settings."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from relay.bot_pages import (
    PageCapture,
    TaskPage,
    answer_event,
    button,
    keyboard,
    page_task_id,
    show_event,
)
from relay.db import Database
from relay.domain import NotificationMode
from relay.models import NotificationSetting
from relay.notifier import BotNotifier


class EditNotification(StatesGroup):
    waiting_channel = State()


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


def register_notification_command(router: Router, notifier: BotNotifier) -> None:
    """Register /notify_here before the admin router's catch-all slash command."""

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


def register_notification_editor(
    router: Router, database: Database, notifier: BotNotifier
) -> TaskPage:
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

    return notification_page
