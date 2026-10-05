"""Edit the shared, persisted Bot button catalogue directly from Telegram."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from relay.bot_menu import BotMenuService, reference_keyboard


class BotMenuEdit(StatesGroup):
    label = State()
    position = State()


SECTION_NAMES = {
    "reply": "常驻功能键盘",
    "home": "首页",
    "config": "设置中心",
    "operations": "系统运维",
    "task": "任务详情",
    "settings": "任务设置",
    "notifications": "通知设置",
    "mode": "搬运模式",
    "pacing": "历史节奏",
    "live_pacing": "实时节奏",
    "text": "关键词替换",
    "image": "图片检测",
    "retry": "失败与补搬",
    "other": "其他已注册按钮",
}


def button_id(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def keyboard(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
            for row in rows
        ]
    )


def sync_note(result: dict[str, Any]) -> str:
    if result.get("retry_after"):
        return (
            f"配置已保存。Telegram 暂时限制编辑旧菜单，约 {result['retry_after']} 秒后自动重试。"
            "新打开的菜单使用最新配置；/start 可获取最新常驻键盘。"
        )
    if result.get("failed"):
        return (
            f"配置已保存，{result['failed']} 个旧菜单暂未同步，将自动重试。"
            "新打开的菜单使用最新配置。"
        )
    if result.get("available") is False:
        return "配置已保存。/start 可获取最新常驻键盘。"
    return "配置已保存并同步。/start 可获取最新常驻键盘。"


def build_bot_menu_editor_router(settings: Any, bot_menu: BotMenuService | None) -> Router:
    router = Router(name="bot-button-editor")

    def find(token: str) -> dict[str, Any] | None:
        if bot_menu is None:
            return None
        return next(
            (item for key, item in bot_menu.buttons.items() if button_id(key) == token), None
        )

    async def allowed(event: Message | CallbackQuery) -> bool:
        if event.from_user is None or event.from_user.id not in settings.admin_user_ids:
            if isinstance(event, CallbackQuery):
                await event.answer("按钮设置仅管理员可操作。", show_alert=True)
            else:
                await show(event, "按钮设置仅管理员可操作。", keyboard([("🔘 主菜单", "ref:menu")]))
            return False
        if bot_menu is None:
            if isinstance(event, CallbackQuery):
                await event.answer("按钮设置服务尚未准备好。", show_alert=True)
            else:
                await show(
                    event,
                    "按钮设置服务尚未准备好，请稍后重试。",
                    keyboard(
                        [("🔄 重试", "menuset:home")],
                        [("🛠 系统运维", "home:operations")],
                        [("🔘 主菜单", "ref:menu")],
                    ),
                )
            return False
        return True

    async def show(event: Message | CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
        if isinstance(event, CallbackQuery) and isinstance(event.message, Message):
            from relay.bot_ui import edit_callback_message

            await edit_callback_message(event, text, markup)
        elif isinstance(event, Message):
            await event.answer(text, reply_markup=markup, parse_mode=None)

    async def synchronize() -> str:
        assert bot_menu is not None
        return sync_note(await bot_menu.synchronize(settings.admin_user_ids))

    async def home(event: Message | CallbackQuery, note: str = "") -> None:
        assert bot_menu is not None
        sections = list(dict.fromkeys(item["section"] for item in bot_menu.buttons.values()))
        sections = sorted(
            sections,
            key=lambda name: (
                list(SECTION_NAMES).index(name) if name in SECTION_NAMES else len(SECTION_NAMES)
            ),
        )
        rows = [[(SECTION_NAMES.get(name, name), f"menuset:section:{name}:0")] for name in sections]
        rows += [
            [("👀 预览常驻键盘", "menuset:preview"), ("🔄 立即同步", "menuset:sync")],
            [("↺ 恢复全部默认（需确认）", "menuset:reset-confirm")],
            [("⬅️ 返回系统运维", "home:operations")],
        ]
        await show(
            event,
            "🎛 Bot 按钮设置\n名称、显示状态和顺序与网页共用同一份配置，"
            "每个按钮保留原功能。\n必需入口不能隐藏。" + ("\n\n" + note if note else ""),
            keyboard(*rows),
        )

    async def section(event: Message | CallbackQuery, name: str, offset: int) -> None:
        assert bot_menu is not None
        items = sorted(
            [item for item in bot_menu.buttons.values() if item["section"] == name],
            key=lambda item: (item["row"], item["order"]),
        )
        offset = max(0, offset)
        rows = [
            [
                (
                    f"{'✅' if item['enabled'] else '▫️'} {item['label'] or item['default_label']}",
                    f"menuset:button:{button_id(item['key'])}",
                )
            ]
            for item in items[offset : offset + 10]
        ]
        pagination = []
        if offset:
            pagination.append(("上一页", f"menuset:section:{name}:{max(0, offset - 10)}"))
        if offset + 10 < len(items):
            pagination.append(("下一页", f"menuset:section:{name}:{offset + 10}"))
        if pagination:
            rows.append(pagination)
        rows.append([("⬅️ 返回按钮设置", "menuset:home")])
        await show(
            event,
            f"🎛 {SECTION_NAMES.get(name, name)}\n点击按钮修改，共 {len(items)} 项。",
            keyboard(*rows),
        )

    async def detail(event: Message | CallbackQuery, item: dict[str, Any], note: str = "") -> None:
        token = button_id(item["key"])
        required = bool(item.get("required"))
        rows = [[("✏️ 修改名称", f"menuset:rename:{token}")]]
        if not required:
            rows.append(
                [("隐藏按钮" if item["enabled"] else "显示按钮", f"menuset:toggle:{token}")]
            )
        rows += [
            [("⬆️ 上移", f"menuset:up:{token}"), ("⬇️ 下移", f"menuset:down:{token}")],
            [("↕️ 指定行列", f"menuset:position:{token}")],
            [("↺ 恢复这个按钮默认", f"menuset:default:{token}")],
            [("⬅️ 返回分类", f"menuset:section:{item['section']}:0")],
        ]
        await show(
            event,
            f"🎛 {item['label'] or item['default_label']}\n默认名称：{item['default_label']}"
            f"\n状态：{'显示' if item['enabled'] else '隐藏'}{'（必需入口）' if required else ''}"
            f"\n位置：第 {item['row'] + 1} 行，第 {item['order'] + 1} 列"
            "\n修改名称只改变显示，不会改变按钮的功能。" + ("\n\n" + note if note else ""),
            keyboard(*rows),
        )

    @router.callback_query(F.data.startswith("menuset:"))
    async def callback(callback: CallbackQuery, state: FSMContext) -> None:
        if not await allowed(callback):
            return
        assert bot_menu is not None
        await state.clear()
        await callback.answer()
        parts = (callback.data or "").split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "home":
            await home(callback)
            return
        if action == "section":
            if len(parts) != 4 or not parts[3].isdigit():
                await home(callback, "分类入口已失效，请重新选择。")
                return
            await section(callback, parts[2], int(parts[3]))
            return
        if action == "sync":
            await home(callback, await synchronize())
            return
        if action == "preview":
            if isinstance(callback.message, Message):
                await callback.message.answer(
                    "这是您当前的常驻功能键盘，修改后在这里或 /start 查看。",
                    reply_markup=reference_keyboard(),
                    parse_mode=None,
                )
            return
        if action == "reset-confirm":
            await show(
                callback,
                "确认恢复全部按钮的默认名称、显示状态和顺序？\n"
                "这会覆盖当前网页和 Bot 自定义按钮配置。",
                keyboard([("确认恢复全部默认", "menuset:reset"), ("取消", "menuset:home")]),
            )
            return
        if action == "reset":
            bot_menu.update(None, reset=True)
            await home(callback, await synchronize())
            return
        item = find(parts[2]) if len(parts) == 3 else None
        if item is None:
            await home(callback, "按钮已不存在，请重新选择。")
            return
        if action == "button":
            await detail(callback, item)
            return
        if action in {"rename", "position"}:
            await state.set_state(BotMenuEdit.label if action == "rename" else BotMenuEdit.position)
            await state.set_data({"button_key": item["key"]})
            await show(
                callback,
                "输入新的按钮名称（最多 40 字），输入 - 恢复默认名称。\n/cancel 取消。"
                if action == "rename"
                else "输入行号和列号，从 1 开始，例如：2 1\n可用范围 1 至 51；/cancel 取消。",
                keyboard([("取消编辑", f"menuset:button:{button_id(item['key'])}")]),
            )
            return
        patch = dict(item)
        values = [patch]
        if action == "toggle":
            if item.get("required"):
                await detail(callback, item, "这是必需入口，不能隐藏。")
                return
            patch["enabled"] = not item["enabled"]
        elif action == "default":
            patch.update(
                label="",
                enabled=item.get("default_enabled", True),
                row=item.get("default_row", item["row"]),
                order=item.get("default_order", item["order"]),
            )
        elif action in {"up", "down"}:
            items = sorted(
                [
                    value
                    for value in bot_menu.buttons.values()
                    if value["section"] == item["section"]
                ],
                key=lambda value: (value["row"], value["order"]),
            )
            index = next(index for index, value in enumerate(items) if value["key"] == item["key"])
            target = index + (-1 if action == "up" else 1)
            if not 0 <= target < len(items):
                await detail(callback, item, "已经在这个分类的最前或最后。")
                return
            # Web edits can leave tied column numbers. Allocate distinct positions before
            # swapping so an Up/Down operation always changes the actual keyboard order.
            positions = []
            row_counts: dict[int, int] = {}
            for value in items:
                row = value["row"]
                column = row_counts.get(row, 0)
                if column > 50:
                    await detail(callback, item, "本行按钮过多，请用「指定行列」移动到新的一行。")
                    return
                positions.append((row, column))
                row_counts[row] = column + 1
            items[index], items[target] = items[target], items[index]
            values = [
                {**value, "row": position[0], "order": position[1]}
                for value, position in zip(items, positions, strict=True)
            ]
        else:
            await detail(callback, item, "操作入口已失效，请重新选择。")
            return
        try:
            bot_menu.update(values)
        except ValueError as error:
            await detail(callback, item, str(error))
            return
        await detail(callback, bot_menu.buttons[item["key"]], await synchronize())

    @router.message(BotMenuEdit.label)
    @router.message(BotMenuEdit.position)
    async def input_message(message: Message, state: FSMContext) -> None:
        if not await allowed(message):
            return
        assert bot_menu is not None
        text = (message.text or "").strip()
        if text.startswith("/") or bot_menu.reply_action(message.text):
            await state.clear()
            raise SkipHandler
        data = await state.get_data()
        key = str(data.get("button_key") or "")
        item = bot_menu.buttons.get(key)
        if item is None:
            await state.clear()
            await home(message, "按钮已不存在，请重新选择。")
            return
        patch = dict(item)
        if await state.get_state() == BotMenuEdit.label.state:
            if not text:
                await message.answer("按钮名称不能为空，请重新输入。")
                return
            patch["label"] = "" if text == "-" else text
        else:
            matched = re.fullmatch(r"([0-9]{1,2})[\s,，]+([0-9]{1,2})", text)
            if matched is None or not all(1 <= int(value) <= 51 for value in matched.groups()):
                await message.answer("请输入 1 至 51 的行号和列号，例如：2 1。")
                return
            patch["row"], patch["order"] = (int(value) - 1 for value in matched.groups())
        try:
            bot_menu.update([patch])
        except ValueError as error:
            await message.answer(str(error))
            return
        await state.clear()
        await detail(message, bot_menu.buttons[key], await synchronize())

    return router
