"""Group navigation uses inline buttons, including when Bot privacy mode is enabled."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
    TelegramObject,
)

from relay.authorization import AuthorizationService
from relay.bot_menu import REPLY_BUTTONS, REPLY_POSITIONS, REPLY_ROWS, BotMenuService

GROUP_INPUT_STATES = frozenset(
    {
        "AddRelay:waiting_start_link",
        "EditTextRule:waiting_pattern",
        "EditTextRule:waiting_replacement",
        "EditTextRule:waiting_test_text",
        "EditDetectorRule:waiting_pattern",
        "EditNotification:waiting_channel",
        "EditHistoryPacing:waiting_custom",
        "EditLivePacing:waiting_custom",
        "ReferenceInput:source",
        "ReferenceInput:target",
        "ReferenceInput:content",
        "ReferenceInput:grant",
        "ReferenceInput:preview",
        "ChannelInput:reference",
        "ChannelInput:history_start",
        "BotMenuEdit:label",
        "BotMenuEdit:position",
    }
)


async def group_input_middleware(
    handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
    event: TelegramObject,
    data: dict[str, Any],
) -> Any:
    result = await handler(event, data)
    state = data.get("state")
    if not isinstance(state, FSMContext) or await state.get_state() not in GROUP_INPUT_STATES:
        return result
    message = (
        event
        if isinstance(event, Message)
        else (
            event.message
            if isinstance(event, CallbackQuery) and isinstance(event.message, Message)
            else None
        )
    )
    if message is None or message.chat.type not in {"group", "supergroup"}:
        return result
    actor = event.from_user if isinstance(event, (Message, CallbackQuery)) else None
    if actor is None or actor.is_bot:
        return result
    name = actor.full_name
    await message.answer(
        f"{name}，请回复这条消息输入内容，或点击上方取消。",
        entities=[
            MessageEntity(
                type="text_mention", offset=0, length=len(name.encode("utf-16-le")) // 2, user=actor
            )
        ],
        reply_markup=ForceReply(
            force_reply=True, selective=True, input_field_placeholder="回复这条消息输入内容"
        ),
        parse_mode=None,
    )
    return result


def group_keyboard(
    admin: bool = True, bot_menu: BotMenuService | None = None
) -> InlineKeyboardMarkup:
    configured = getattr(bot_menu, "buttons", {})
    labels = dict(REPLY_BUTTONS)
    primary: dict[int, list[tuple[int, InlineKeyboardButton]]] = {}
    actions = [action for row in REPLY_ROWS for action in row] + ["authorization"]
    for action in actions:
        if not admin and action in {"login", "delete_account", "authorization"}:
            continue
        config = configured.get(f"reply:{action}", {})
        if not config.get("enabled", action != "authorization") and not (
            action == "receivers" or config.get("required")
        ):
            continue
        default_row, default_order = REPLY_POSITIONS[action]
        row, order = config.get("row", default_row), config.get("order", default_order)
        if type(row) is not int:
            row = default_row
        if type(order) is not int:
            order = default_order
        primary.setdefault(row, []).append(
            (
                order,
                InlineKeyboardButton(
                    text=config.get("label") or labels[action], callback_data=f"ref:nav:{action}"
                ),
            )
        )
    rows = [
        [button for _, button in sorted(entries, key=lambda item: item[0])]
        for _, entries in sorted(primary.items())
    ]
    if admin:
        for entries in (
            (("📋 搬运任务", "home:tasks"), ("⚙️ 设置中心", "home:config")),
            (("🛠 系统运维", "home:operations"), ("🔘 菜单按钮设置", "menuset:home")),
        ):
            footer_row = []
            for label, callback in entries:
                config = configured.get(callback, {})
                if not config.get("enabled", True) and not config.get("required"):
                    continue
                footer_row.append(
                    InlineKeyboardButton(text=config.get("label") or label, callback_data=callback)
                )
            if footer_row:
                rows.append(footer_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_bot_group_router(
    settings: Any, database: Any, bot_menu: BotMenuService | None = None
) -> Router:
    router = Router(name="group-button-menu")
    authorizer = AuthorizationService(database, settings.admin_user_ids)

    async def permitted(user_id: int) -> bool:
        return (await authorizer.can_manage(user_id)).allowed

    async def show_menu(message: Message, user_id: int) -> None:
        await message.answer(
            "📋 搬运机器人功能菜单\n点击按钮操作。频道绑定与内容设置可直接在群内完成。"
            "\n账号登录凭据仅在机器人私聊输入。",
            reply_markup=group_keyboard(user_id in settings.admin_user_ids, bot_menu),
            parse_mode=None,
        )

    @router.my_chat_member()
    async def added(event: ChatMemberUpdated) -> None:
        if event.chat.type not in {"group", "supergroup"}:
            return
        if event.old_chat_member.status not in {"left", "kicked"}:
            return
        if event.new_chat_member.status not in {"member", "administrator"}:
            return
        if not await permitted(event.from_user.id):
            return
        bot = event.bot
        if bot is None:
            return
        await bot.send_message(
            event.chat.id,
            "📋 机器人已加入群组\n点击下方按钮操作搬运任务和内容设置。"
            "\n只有管理员或已授权用户可操作；登录凭据仅在私聊输入。",
            reply_markup=group_keyboard(event.from_user.id in settings.admin_user_ids, bot_menu),
            parse_mode=None,
        )

    @router.message(F.text.casefold().in_({"菜单", "主菜单", "menu"}))
    @router.message(Command("menu"))
    async def menu(message: Message, state: FSMContext) -> None:
        if message.from_user is None:
            return
        if not await permitted(message.from_user.id):
            await message.answer(
                "您暂未获得操作授权，请联系管理员。",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="🔐 查看我的授权", callback_data="ref:authorization"
                            )
                        ]
                    ]
                ),
                parse_mode=None,
            )
            return
        await state.clear()
        await show_menu(message, message.from_user.id)

    return router
