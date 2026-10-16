"""Protect a Bot conversation draft before an unrelated handler can mutate it.

Only Bot-authored prompts are persisted. Login credentials are handled separately
by BotLoginCoordinator and never enter this middleware's conversation metadata.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from aiogram import Bot
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.methods import EditMessageReplyMarkup, EditMessageText, SendMessage
from aiogram.methods.base import TelegramMethod
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
    TelegramObject,
)
from pydantic import ValidationError

from relay.bot_menu import REPLY_BUTTONS

METADATA_KEY = "_bot_workflow"
PICKER_PREFIXES = {
    "AddRelay:choosing_mode": "mode:",
    "AddRelay:choosing_pacing": "pacing:",
    "AddRelay:choosing_live_pacing": "live_pacing:",
    "AddRelay:choosing_target": "target:",
    "ReferenceInput:choosing_mode": "ref:createmode:",
    "ChannelInput:choosing_source": "ch:",
    "ChannelInput:choosing_mode": "ch:",
}
FALLBACK_PROMPTS = {
    "AddRelay:waiting_start_link": "请发送来源频道中起始帖子的链接。",
    "EditTextRule:waiting_pattern": "请输入要匹配的文本或正则表达式。",
    "EditTextRule:waiting_replacement": "请输入替换后的文字；单独一个 - 表示替换为空。",
    "EditTextRule:waiting_test_text": "请输入测试文本；测试不会修改真实消息。",
    "EditDetectorRule:waiting_pattern": "请继续输入检测内容；Logo 规则请发送模板图片。",
    "EditDetectorRule:waiting_replacement": "请继续输入替换后的图片文字。",
    "EditDetectorRule:waiting_preview": "请继续发送测试图片进行预览；不向频道发帖。",
    "EditNotification:waiting_channel": "请输入通知群或频道的数字 ID。",
    "EditHistoryPacing:waiting_custom": "请输入历史节奏，例如 fixed 10、random 5 30。",
    "EditLivePacing:waiting_custom": "请输入后续节奏：source、fixed 秒数、random 最小秒 最大秒。",
    "ReferenceInput:source": "请发送来源频道起始帖子链接。",
    "ReferenceInput:target": "请发送接收频道数字 ID，或该频道的一条帖子链接。",
    "ReferenceInput:grant": "请输入：用户ID 名称 最大任务数 每日帖子数 有效期。",
    "ReferenceInput:content": "请继续输入当前规则的内容。",
    "ChannelInput:reference": "请输入频道 @用户名、频道链接或数字 ID。",
    "ChannelInput:history_start": "请发送所选来源频道的起始帖子链接。",
    "BotMenuEdit:label": "请输入新的按钮名称；单独一个 - 恢复默认名称。",
    "BotMenuEdit:position": "请输入按钮行号和列号，例如：2 1。",
}


@dataclass
class Prompt:
    state: str
    nonce: str
    chat_id: int
    user_id: int
    text: str
    markup: InlineKeyboardMarkup
    message_id: int | None = None
    thread_id: int | None = None
    entities: list[MessageEntity] | None = None
    parse_mode: str | None = None

    def payload(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "nonce": self.nonce,
            "chat_id": self.chat_id,
            "user_id": self.user_id,
            "text": self.text,
            "markup": self.markup.model_dump(mode="json", exclude_none=True),
            "message_id": self.message_id,
            "thread_id": self.thread_id,
            "entities": [item.model_dump(mode="json", exclude_none=True) for item in self.entities]
            if self.entities
            else None,
            "parse_mode": self.parse_mode,
        }


@dataclass
class Scope:
    state: FSMContext
    event: Message | CallbackQuery
    capture: bool = True


def event_message(event: Message | CallbackQuery) -> Message | None:
    if isinstance(event, Message):
        return event
    return event.message if isinstance(event.message, Message) else None


def buttons(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data=data) for text, data in row]
            for row in rows
        ]
    )


class BotWorkflowGuard:
    """Register middleware on both observers and session_middleware on Bot.session.

    The observer middleware must run outside navigation handlers. Register login's
    credential coordinator before this guard. BotMenu can use is_active_request and
    owns_message to avoid decorating or auto-refreshing an active input prompt.
    """

    def __init__(self, bot_menu: Any = None, *, gateway: Any = None) -> None:
        self.bot_menu = bot_menu
        self.gateway = gateway
        self.scope: ContextVar[Scope | None] = ContextVar("bot_workflow_scope", default=None)
        self.busy: dict[StorageKey, tuple[int, int, float]] = {}

    def bind(self, bot: Bot) -> None:
        """Install once, ahead of menu decoration, including in test dispatchers."""
        manager = bot.session.middleware
        if self.session_middleware in manager:
            return
        menu_middleware = getattr(self.bot_menu, "middleware", None)
        had_menu = menu_middleware is not None and menu_middleware in manager
        if had_menu and menu_middleware is not None:
            manager.unregister(menu_middleware)
        manager.register(self.session_middleware)
        if had_menu and menu_middleware is not None:
            manager.register(menu_middleware)

    async def is_active_request(self) -> bool:
        scope = self.scope.get()
        return scope is not None and await scope.state.get_state() is not None

    def owns_message(self, chat_id: int, message_id: int) -> bool:
        now = time.monotonic()
        return any(
            chat == chat_id and message == message_id and deadline > now
            for chat, message, deadline in self.busy.values()
        )

    def _remember(self, state: FSMContext, prompt: Prompt) -> None:
        if prompt.message_id is not None:
            self.busy[state.key] = (
                prompt.chat_id,
                prompt.message_id,
                time.monotonic() + 7200,
            )

    async def _prompt(self, state: FSMContext, value: str) -> Prompt:
        data = await state.get_data()
        saved = data.get(METADATA_KEY)
        if isinstance(saved, dict) and (
            saved.get("state") == value
            and saved.get("chat_id") == state.key.chat_id
            and saved.get("user_id") == state.key.user_id
        ):
            try:
                prompt = Prompt(
                    state=value,
                    nonce=str(saved["nonce"]),
                    chat_id=state.key.chat_id,
                    user_id=state.key.user_id,
                    text=str(saved["text"]),
                    markup=InlineKeyboardMarkup.model_validate(saved["markup"]),
                    message_id=saved.get("message_id"),
                    thread_id=saved.get("thread_id"),
                    entities=[MessageEntity.model_validate(item) for item in saved["entities"]]
                    if saved.get("entities")
                    else None,
                    parse_mode=saved.get("parse_mode"),
                )
                self._remember(state, prompt)
                if await self._recover_targets(prompt):
                    await state.update_data({METADATA_KEY: prompt.payload()})
                return prompt
            except (KeyError, TypeError, ValueError, ValidationError):
                pass
        prompt = self._fallback(state, value, data)
        await self._recover_targets(prompt)
        await state.update_data({METADATA_KEY: prompt.payload()})
        return prompt

    async def _recover_targets(self, prompt: Prompt) -> bool:
        if (
            prompt.state != "AddRelay:choosing_target"
            or self.gateway is None
            or any(
                (button.callback_data or "").startswith("target:")
                for row in prompt.markup.inline_keyboard
                for button in row
            )
        ):
            return False
        try:
            targets = await self.gateway.list_writable_targets()
            rows = [[(str(item.title)[:45], f"target:{int(item.chat_id)}")] for item in targets]
            text = (
                "目标选择草稿已保留，请继续选择接收频道。"
                if rows
                else (
                    "暂无可发送文字和媒体的接收频道。请为搬运账号授予频道权限后重新读取；"
                    "当前任务草稿保持不变。"
                )
            )
        except Exception:
            rows = []
            text = "读取接收频道暂未完成。当前草稿保持不变，可重新读取或手动取消。"
        if not rows:
            rows.append([("重新读取接收频道", f"workflow:resume:{prompt.nonce}")])
        rows.append([("取消当前操作", f"workflow:cancel:{prompt.nonce}")])
        prompt.text, prompt.markup = text, buttons(*rows)
        return True

    def _fallback(self, state: FSMContext, value: str, data: dict[str, Any]) -> Prompt:
        rows: list[list[tuple[str, str]]] = []
        text = FALLBACK_PROMPTS.get(value, "请继续当前操作，或手动取消。")
        if value in {"AddRelay:choosing_mode", "ReferenceInput:choosing_mode"}:
            prefix = PICKER_PREFIXES[value]
            rows = [
                [(label, prefix + mode)]
                for label, mode in (
                    ("历史 + 实时", "history_and_live"),
                    ("仅历史", "history_only"),
                    ("仅实时", "live_only"),
                )
            ]
            text = "来源草稿已保留，请继续选择搬运模式。"
        elif value in {"AddRelay:choosing_pacing", "AddRelay:choosing_live_pacing"}:
            prefix = PICKER_PREFIXES[value]
            rows = [
                [(label, prefix + preset)]
                for label, preset in (
                    ("按原频道时间差", "original"),
                    ("智能压缩", "smart"),
                    ("固定 5 秒", "fixed5"),
                    ("固定 30 秒", "fixed30"),
                    ("随机 5–30 秒", "random5_30"),
                    ("立即发送", "immediate"),
                )
            ]
            text = "任务草稿已保留，请继续选择发送节奏。"
        elif value == "AddRelay:choosing_target":
            # A real target picker is captured whenever this state is entered. Old
            # persisted drafts without a prompt remain usable via their original picker.
            text = "目标选择草稿已保留，请点击原消息下方的目标频道按钮。"
        elif value == "ReferenceInput:content":
            text = {
                "blocked": "每行输入一个屏蔽词。",
                "trigger": "每行输入一个触发词。",
                "text": "请输入：原词 -> 替换词；替换为空请用 -。",
                "lines": "请输入：匹配词 -> 替换文案；只删除整行请用 -。",
                "suffix": "请发送完整后缀文案，可保留文字格式与链接。",
            }.get(str(data.get("section")), text)
        prompt = Prompt(
            value, secrets.token_hex(8), state.key.chat_id, state.key.user_id, text, buttons(*rows)
        )
        prompt.markup.inline_keyboard.append(
            [
                InlineKeyboardButton(
                    text="取消当前操作", callback_data=f"workflow:cancel:{prompt.nonce}"
                )
            ]
        )
        return prompt

    @staticmethod
    def _is_cancel(prompt: Prompt, callback: CallbackQuery) -> bool:
        message = event_message(callback)
        if message is None or (
            prompt.message_id is not None and message.message_id != prompt.message_id
        ):
            return False
        markup = message.reply_markup or prompt.markup
        return any(
            button.callback_data == callback.data and "取消" in button.text
            for row in markup.inline_keyboard
            for button in row
        )

    @staticmethod
    def _is_step(prompt: Prompt, callback: CallbackQuery) -> bool:
        prefix = PICKER_PREFIXES.get(prompt.state)
        if not prefix or not (callback.data or "").startswith(prefix):
            return False
        message = event_message(callback)
        if message is None or (
            prompt.message_id is not None and message.message_id != prompt.message_id
        ):
            return False
        offered = {
            button.callback_data
            for row in prompt.markup.inline_keyboard
            for button in row
            if (button.callback_data or "").startswith(prefix)
        }
        return callback.data in offered or (not offered and prefix != "ch:")

    def _is_navigation(self, text: str | None) -> bool:
        if not text:
            return False
        if text.strip().startswith("/") or text.strip().casefold() in {"菜单", "主菜单", "menu"}:
            return True
        if text in {label for _, label in REPLY_BUTTONS}:
            return True
        return bool(self.bot_menu and self.bot_menu.reply_action(text))

    async def _cancel(self, event: Message | CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        self.busy.pop(state.key, None)
        message = event_message(event)
        if isinstance(event, CallbackQuery):
            await event.answer("已手动取消当前操作")
        if message:
            await message.answer(
                "当前操作已手动取消。请点击菜单选择下一项。",
                reply_markup=buttons([("🔘 主菜单", "ref:menu")]),
            )

    async def _resume(
        self, event: Message | CallbackQuery, state: FSMContext, prompt: Prompt
    ) -> None:
        message = event_message(event)
        if isinstance(event, CallbackQuery):
            await event.answer("继续当前操作，已填写内容保留")
        if message is None:
            return
        bot = event.bot
        if bot is None:
            return
        markup = prompt.markup.model_copy(deep=True)
        if not any(
            (item.callback_data or "").startswith("workflow:cancel:")
            for row in markup.inline_keyboard
            for item in row
        ):
            markup.inline_keyboard.append(
                [
                    InlineKeyboardButton(
                        text="取消当前操作", callback_data=f"workflow:cancel:{prompt.nonce}"
                    )
                ]
            )
        sent = await bot.send_message(
            chat_id=message.chat.id,
            text=prompt.text,
            reply_markup=markup,
            parse_mode=prompt.parse_mode,
            entities=prompt.entities,
            message_thread_id=prompt.thread_id,
        )
        prompt.message_id = sent.message_id
        prompt.markup = markup
        await state.update_data({METADATA_KEY: prompt.payload()})
        self._remember(state, prompt)
        if message.chat.type in {"group", "supergroup"} and prompt.state not in PICKER_PREFIXES:
            actor = event.from_user
            if actor:
                name = actor.full_name
                await bot.send_message(
                    chat_id=message.chat.id,
                    text=f"{name}，请回复这条消息继续输入，或点击上方取消。",
                    entities=[
                        MessageEntity(
                            type="text_mention",
                            offset=0,
                            length=len(name.encode("utf-16-le")) // 2,
                            user=actor,
                        )
                    ],
                    reply_markup=ForceReply(force_reply=True, selective=True),
                    parse_mode=None,
                    message_thread_id=prompt.thread_id,
                )

    async def _blocked(self, event: Message | CallbackQuery, prompt: Prompt) -> None:
        if isinstance(event, CallbackQuery):
            await event.answer("当前操作继续保留，误触不会重新开始。")
        message = event_message(event)
        if message:
            await message.answer(
                "您还有一项操作正在进行，已填写内容保持不变。\n"
                "默认继续当前操作；点击“继续当前操作”回到当前步骤，或手动取消。",
                reply_markup=buttons(
                    [
                        ("▶️ 继续当前操作", f"workflow:resume:{prompt.nonce}"),
                        ("取消当前操作", f"workflow:cancel:{prompt.nonce}"),
                    ]
                ),
            )

    async def middleware(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        state = data.get("state")
        if not isinstance(state, FSMContext) or not isinstance(event, (Message, CallbackQuery)):
            return await handler(event, data)
        if event.bot is not None:
            self.bind(event.bot)
        message = event_message(event)
        actor = event.from_user
        if (
            message is None
            or actor is None
            or (message.chat.id, actor.id)
            != (
                state.key.chat_id,
                state.key.user_id,
            )
        ):
            return await handler(event, data)
        token = self.scope.set(Scope(state, event))
        try:
            value = await state.get_state()
            if isinstance(event, CallbackQuery) and (event.data or "").startswith("workflow:"):
                if value is None:
                    await event.answer("这项操作已结束，请重新打开菜单。")
                    return None
                prompt = await self._prompt(state, value)
                action, _, nonce = (event.data or "").removeprefix("workflow:").partition(":")
                if nonce != prompt.nonce or action not in {"resume", "cancel"}:
                    await event.answer(
                        "这是另一项或已结束的操作；当前草稿保持不变。",
                        show_alert=True,
                    )
                    return None
                self.scope.get().capture = False  # type: ignore[union-attr]
                if action == "cancel":
                    await self._cancel(event, state)
                else:
                    await self._resume(event, state, prompt)
                return None
            if value is not None:
                prompt = await self._prompt(state, value)
                if isinstance(event, Message) and (
                    (event.text or "").strip().split("@", 1)[0] == "/cancel"
                ):
                    self.scope.get().capture = False  # type: ignore[union-attr]
                    await self._cancel(event, state)
                    return None
                if isinstance(event, CallbackQuery) and self._is_cancel(prompt, event):
                    await state.clear()
                    self.busy.pop(state.key, None)
                elif isinstance(event, CallbackQuery) and not self._is_step(prompt, event):
                    self.scope.get().capture = False  # type: ignore[union-attr]
                    await self._blocked(event, prompt)
                    return None
                elif isinstance(event, Message) and (
                    self._is_navigation(event.text) or value in PICKER_PREFIXES
                ):
                    self.scope.get().capture = False  # type: ignore[union-attr]
                    await self._blocked(event, prompt)
                    return None
            return await handler(event, data)
        finally:
            if await state.get_state() is None:
                self.busy.pop(state.key, None)
            self.scope.reset(token)

    async def session_middleware(
        self, make_request: Callable[..., Awaitable[Any]], bot: Bot, method: TelegramMethod[Any]
    ) -> Any:
        scope = self.scope.get()
        if (
            scope is None
            or not scope.capture
            or not isinstance(
                method,
                (SendMessage, EditMessageText, EditMessageReplyMarkup),
            )
            or method.chat_id != scope.state.key.chat_id
        ):
            return await make_request(bot, method)
        value = await scope.state.get_state()
        if value is None:
            return await make_request(bot, method)
        current = await scope.state.get_data()
        previous = current.get(METADATA_KEY)
        markup = method.reply_markup
        # Plain validation replies get usable controls without replacing the original
        # selectable prompt. ForceReply and other keyboard types keep their group behavior.
        if not isinstance(markup, InlineKeyboardMarkup):
            if isinstance(method, SendMessage) and markup is None:
                prompt = await self._prompt(scope.state, value)
                method.reply_markup = buttons(
                    [("▶️ 继续当前操作", f"workflow:resume:{prompt.nonce}")],
                    [("取消当前操作", f"workflow:cancel:{prompt.nonce}")],
                )
            return await make_request(bot, method)
        if isinstance(method, EditMessageReplyMarkup):
            if not isinstance(previous, dict) or previous.get("state") != value:
                return await make_request(bot, method)
            text = str(previous.get("text", ""))
            entities = None
            parse_mode = None
        else:
            text = method.text or ""
            entities = method.entities
            parse_mode = method.parse_mode if isinstance(method.parse_mode, str) else None
        old_nonce = (
            previous.get("nonce")
            if isinstance(previous, dict) and previous.get("state") == value
            else None
        )
        nonce = str(old_nonce or secrets.token_hex(8))
        markup = markup.model_copy(deep=True)
        if not any(
            (item.callback_data or "").startswith("workflow:cancel:")
            for row in markup.inline_keyboard
            for item in row
        ):
            markup.inline_keyboard.append(
                [
                    InlineKeyboardButton(
                        text="取消当前操作",
                        callback_data=f"workflow:cancel:{nonce}",
                    )
                ]
            )
        method.reply_markup = markup
        result = await make_request(bot, method)
        event_msg = event_message(scope.event)
        prompt = Prompt(
            value,
            nonce,
            scope.state.key.chat_id,
            scope.state.key.user_id,
            text,
            markup.model_copy(deep=True),
            message_id=result.message_id
            if isinstance(result, Message)
            else getattr(method, "message_id", None),
            thread_id=event_msg.message_thread_id if event_msg else None,
            entities=entities,
            parse_mode=parse_mode,
        )
        await scope.state.update_data({METADATA_KEY: prompt.payload()})
        self._remember(scope.state, prompt)
        return result
