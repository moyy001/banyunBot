"""Private Bot account login, with temporary credentials kept only in memory."""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import BaseFilter, Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from relay.bot_commands import COMMANDS
from relay.bot_menu import REPLY_BUTTONS


@dataclass(slots=True)
class BotLoginSession:
    user_id: int
    chat_id: int
    nonce: str
    expires_at: float
    phase: str = "phone"
    api_id: int = field(default=0, repr=False)
    api_hash: str = field(default="", repr=False)
    phone: str = field(default="", repr=False)
    code: str = field(default="", repr=False)
    login_id: str = field(default="", repr=False)
    last_edit_at: float = field(default=0, repr=False)

    def erase(self) -> None:
        self.api_id = 0
        self.api_hash = self.phone = self.code = self.login_id = ""


def normalize_phone(value: str) -> str:
    phone = re.sub(r"[\s()\-]", "", value)
    if phone.isascii() and phone.isdigit():
        phone = "+" + phone
    if re.fullmatch(r"\+[1-9][0-9]{6,14}", phone) is None:
        raise ValueError("invalid_phone")
    return phone


def login_error(error: Exception) -> tuple[str, bool]:
    """Return a safe explanation and whether this login must be restarted."""
    name = type(error).__name__
    if name in {"FloodWaitError", "FloodWait"}:
        seconds = max(1, int(getattr(error, "seconds", 60)))
        return f"Telegram 请求过于频繁，请等待 {seconds} 秒后重新登录。", True
    errors = {
        "PhoneCodeInvalidError": ("验证码不正确，请重新点数字键盘输入。", False),
        "PhoneCodeEmptyError": ("请先点数字键盘输入验证码，再点确认。", False),
        "PhoneCodeExpiredError": ("验证码已过期，请重新点击登录账号获取新的验证码。", True),
        "PasswordHashInvalidError": ("两步验证密码不正确，请重新输入。", False),
        "PhoneNumberInvalidError": ("手机号无效，请输入包含国家区号的手机号。", False),
        "PhoneNumberBannedError": ("这个手机号被 Telegram 禁止登录，请换用可登录的账号。", True),
        "ApiIdInvalidError": ("API ID 或 API Hash 无效，请重新配置后登录。", True),
        "AuthKeyUnregisteredError": ("登录会话已失效，请重新点击登录账号。", True),
        "AuthRestartError": ("Telegram 要求重新验证，请重新点击登录账号。", True),
        "SessionRevokedError": ("登录会话已被撤销，请重新点击登录账号。", True),
    }
    if name in errors:
        return errors[name]
    if isinstance(error, ValueError):
        key = str(error)
        return {
            "invalid_api_id": ("API ID 必须是有效的正整数，请重新输入。", False),
            "invalid_api_hash": ("API Hash 应为 32 位字母和数字，请重新输入。", False),
            "invalid_phone": ("手机号格式不正确，请输入国家区号和手机号。", False),
            "invalid_code": ("验证码不正确，请使用数字键盘重新输入。", False),
            "invalid_password": ("两步验证密码不正确，请重新输入。", False),
            "code_expired": ("验证码已过期，请重新点击登录账号获取新的验证码。", True),
            "too_many_pending_logins": ("正在登录的人数较多，请稍后重试。", True),
            "login session expired": ("登录已超时，请重新点击登录账号。", True),
            "account_already_exists": (
                "这个账号已经添加，无需重复登录。请在账号管理中使用。",
                True,
            ),
            "phone_login_pending": (
                "该手机号正在登录，请继续原来的验证步骤，不会重复发送验证码。",
                False,
            ),
            "account_verification_unavailable": ("暂时无法核实已有账号，请稍后重试。", False),
        }.get(key, ("登录信息校验未通过，请重新点击登录账号。", True))
    if isinstance(error, (OSError, TimeoutError, ConnectionError)):
        return "连接 Telegram 失败，请检查本地网络或代理后重新登录。", True
    return "Telegram 登录暂时失败，请稍后重新点击登录账号。", True


class BotLoginCoordinator:
    timeout_seconds = 10 * 60

    def __init__(self, settings: Any, account_login: Any, bot_menu: Any = None) -> None:
        self.settings = settings
        self.account_login = account_login
        self.bot_menu = bot_menu
        self.sessions: dict[int, BotLoginSession] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._cleanup_task: asyncio.Task[None] | None = None
        self.middleware = BotLoginNavigationMiddleware(self)

    def _lock(self, user_id: int) -> asyncio.Lock:
        return self._locks.setdefault(user_id, asyncio.Lock())

    def reply_action(self, text: str | None) -> str | None:
        resolve = getattr(self.bot_menu, "reply_action", None)
        if callable(resolve):
            action = resolve(text)
            return str(action) if action is not None else None
        return next((key for key, label in REPLY_BUTTONS if text == label), None)

    @staticmethod
    def _message(event: Message | CallbackQuery) -> Message | None:
        if isinstance(event, Message):
            return event
        return event.message if isinstance(event.message, Message) else None

    async def _answer(self, event: Message | CallbackQuery, text: str, **kwargs: Any) -> None:
        message = self._message(event)
        if message is not None:
            if kwargs.get("reply_markup") is None:
                current = self.sessions.get(event.from_user.id) if event.from_user else None
                if current is not None and current.chat_id == message.chat.id:
                    kwargs["reply_markup"] = self.cancel_keyboard(current)
                else:
                    rows = []
                    if event.from_user and event.from_user.id in self.settings.admin_user_ids:
                        rows.extend(
                            [
                                [
                                    InlineKeyboardButton(
                                        text="🟢 登录搬运账号", callback_data="ref:login"
                                    )
                                ],
                                [
                                    InlineKeyboardButton(
                                        text="👤 搬运账号", callback_data="acct:list:0"
                                    )
                                ],
                            ]
                        )
                    rows.append([InlineKeyboardButton(text="🔘 主菜单", callback_data="ref:menu")])
                    kwargs["reply_markup"] = InlineKeyboardMarkup(inline_keyboard=rows)
            await message.answer(text, parse_mode=None, **kwargs)

    async def _allowed(self, event: Message | CallbackQuery) -> bool:
        message = self._message(event)
        user = event.from_user
        if user is None or user.id not in self.settings.admin_user_ids:
            if isinstance(event, CallbackQuery):
                await event.answer("账号登录仅管理员可操作。", show_alert=True)
            else:
                await self._answer(event, "账号登录仅管理员可操作。")
            return False
        if message is None or message.chat.type != "private" or message.chat.id != user.id:
            private_button = None
            try:
                bot = event.bot
                me = await bot.me() if bot is not None else None
                username = me.username if me is not None else ""
                username = username or ""
                if re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
                    private_button = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="🟢 私聊登录搬运账号",
                                    url=f"https://t.me/{username}?start=login",
                                )
                            ]
                        ]
                    )
            except Exception:
                pass
            await self._answer(
                event,
                "请私聊机器人，点击「🟢 登录账号」。群聊不接收登录信息。"
                "\n其他频道和任务功能可继续在群内使用。",
                reply_markup=private_button,
            )
            if isinstance(event, CallbackQuery):
                await event.answer()
            return False
        return True

    async def _configured_api(self) -> tuple[int, str]:
        api_id = int(getattr(self.settings, "telegram_api_id", 0) or 0)
        configured_hash = getattr(self.settings, "telegram_api_hash", "")
        api_hash = (
            configured_hash.get_secret_value()
            if hasattr(configured_hash, "get_secret_value")
            else str(configured_hash or "")
        ).strip()
        if api_id > 0 and re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
            return api_id, api_hash
        store = getattr(getattr(self.account_login, "pool", None), "store", None)
        if store is not None:
            try:
                accounts = await store.load()
            except Exception:
                accounts = []
            for account in accounts:
                candidate_id = getattr(account, "api_id", 0)
                candidate_hash = getattr(account, "api_hash", "")
                if isinstance(account, dict):
                    candidate_id, candidate_hash = (
                        account.get("api_id", 0),
                        account.get("api_hash", ""),
                    )
                if (
                    isinstance(candidate_id, int)
                    and candidate_id > 0
                    and isinstance(candidate_hash, str)
                    and re.fullmatch(r"[0-9a-fA-F]{32}", candidate_hash)
                ):
                    return candidate_id, candidate_hash
        return 0, ""

    async def begin(self, event: Message | CallbackQuery, state: FSMContext | None = None) -> None:
        if not await self._allowed(event):
            return
        if self.account_login is None:
            await self._answer(event, "账号登录服务尚未准备好，请稍后重试。")
            return
        assert event.from_user is not None
        user_id = event.from_user.id
        async with self._lock(user_id):
            current = self.sessions.get(user_id)
            if current is not None and current.expires_at > time.monotonic():
                await self._resume(event, current)
                return
            await self._abort(user_id)
            if state is not None:
                await state.clear()
            if isinstance(event, CallbackQuery):
                await event.answer()
            api_id, api_hash = await self._configured_api()
            session = BotLoginSession(
                user_id=user_id,
                chat_id=user_id,
                nonce=secrets.token_hex(6),
                expires_at=time.monotonic() + self.timeout_seconds,
                api_id=api_id,
                api_hash=api_hash,
                phase="phone" if api_id else "api_id",
            )
            self.sessions[user_id] = session
            self.start_cleanup()
            if api_id:
                await self._ask_phone(event, session)
            else:
                await self._answer(
                    event,
                    "🟢 登录搬运账号\n首次登录需要 Telegram API 配置，请先输入 API ID（纯数字）。"
                    "\n登录成功后可复用配置；误点其他菜单会保留进度，点击“取消登录”才退出。",
                    reply_markup=self.cancel_keyboard(session),
                )

    async def _resume(self, event: Message | CallbackQuery, session: BotLoginSession) -> None:
        if isinstance(event, CallbackQuery):
            await event.answer("当前登录进度已保留，请继续登录。")
        prompts = {
            "api_id": "请继续输入 API ID（纯数字）。",
            "api_hash": "请继续输入 API Hash（32 位字母和数字）。",
            "phone": "请继续输入包含国家区号的手机号。",
            "password": "请继续输入 Telegram 两步验证密码。",
        }
        text = (
            "🟢 当前登录进度已保留\n无需重新开始；完成当前步骤即可继续，点击“取消登录”才退出。\n\n"
        )
        if session.phase == "code":
            await self._answer(
                event,
                text + self._code_text(session),
                reply_markup=self.code_keyboard(session),
            )
        else:
            await self._answer(
                event,
                text + prompts.get(session.phase, "请继续当前登录步骤。"),
                reply_markup=self.cancel_keyboard(session),
            )

    async def resume(self, event: Message | CallbackQuery) -> bool:
        if not await self._allowed(event):
            return True
        assert event.from_user is not None
        user_id = event.from_user.id
        async with self._lock(user_id):
            session = self.sessions.get(user_id)
            if session is None:
                return False
            if session.expires_at <= time.monotonic():
                await self._abort(user_id)
                if isinstance(event, CallbackQuery):
                    await event.answer("登录已超时。")
                await self._answer(event, "登录已超时，请重新点击登录账号。")
            else:
                await self._resume(event, session)
            return True

    def cancel_keyboard(self, session: BotLoginSession) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="取消登录", callback_data=f"acctlogin:{session.nonce}:cancel"
                    )
                ]
            ]
        )

    def code_keyboard(self, session: BotLoginSession) -> InlineKeyboardMarkup:
        prefix = f"acctlogin:{session.nonce}:"
        rows = [
            [
                InlineKeyboardButton(text=str(number), callback_data=f"{prefix}digit{number}")
                for number in row
            ]
            for row in ((1, 2, 3), (4, 5, 6), (7, 8, 9))
        ]
        rows += [
            [
                InlineKeyboardButton(text="⌫ 退格", callback_data=prefix + "back"),
                InlineKeyboardButton(text="0", callback_data=prefix + "digit0"),
                InlineKeyboardButton(text="清空", callback_data=prefix + "clear"),
            ],
            [
                InlineKeyboardButton(text="✅ 确认验证码", callback_data=prefix + "submit"),
                InlineKeyboardButton(text="取消登录", callback_data=prefix + "cancel"),
            ],
        ]
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def _ask_phone(self, event: Message | CallbackQuery, session: BotLoginSession) -> None:
        await self._answer(
            event,
            "🟢 登录搬运账号\n请输入包含国家区号的手机号，例如 +86 13800138000，"
            "也可直接输入 8613800138000。\n验证码将在 Telegram 官方通知或短信中收到。"
            "\n输入消息会尽量自动删除，请在 10 分钟内完成；点击“取消登录”才退出。",
            reply_markup=self.cancel_keyboard(session),
        )

    async def _delete_sensitive(self, message: Message) -> None:
        with suppress(Exception):
            await message.delete()

    async def _abort(self, user_id: int) -> bool:
        session = self.sessions.pop(user_id, None)
        if session is None:
            return False
        login_id = session.login_id
        session.erase()
        if login_id:
            with suppress(Exception):
                await self.account_login.cancel(login_id)
        return True

    async def abort(self, user_id: int) -> bool:
        async with self._lock(user_id):
            return await self._abort(user_id)

    async def expire(self) -> None:
        for user_id, session in list(self.sessions.items()):
            if session.expires_at <= time.monotonic():
                async with self._lock(user_id):
                    current = self.sessions.get(user_id)
                    if current is session and current.expires_at <= time.monotonic():
                        await self._abort(user_id)

    def start_cleanup(self) -> None:
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._cleanup(), name="bot-login-cleanup")

    async def _cleanup(self) -> None:
        while True:
            await asyncio.sleep(15)
            await self.expire()

    async def close(self) -> None:
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._cleanup_task
            self._cleanup_task = None
        for user_id in list(self.sessions):
            await self.abort(user_id)

    async def _error(
        self, event: Message | CallbackQuery, session: BotLoginSession, error: Exception
    ) -> None:
        text, terminal = login_error(error)
        pending = getattr(self.account_login, "pending", None)
        if session.login_id and isinstance(pending, dict) and session.login_id not in pending:
            if not terminal:
                text += "\n登录已结束，请重新点击登录账号。"
            terminal = True
        if terminal:
            await self._abort(session.user_id)
        if not terminal and session.phase == "code":
            await self._answer(
                event,
                text + "\n\n" + self._code_text(session),
                reply_markup=self.code_keyboard(session),
            )
        else:
            await self._answer(event, text)

    async def handle_message(self, message: Message) -> None:
        if not await self._allowed(message):
            return
        assert message.from_user is not None
        user_id = message.from_user.id
        async with self._lock(user_id):
            session = self.sessions.get(user_id)
            if session is None:
                return
            await self._delete_sensitive(message)
            if session.expires_at <= time.monotonic():
                await self._abort(user_id)
                await self._answer(message, "登录已超时，请重新点击登录账号。")
                return
            text = message.text or ""
            try:
                if session.phase == "api_id":
                    if re.fullmatch(r"[0-9]{1,10}", text.strip()) is None:
                        raise ValueError("invalid_api_id")
                    api_id = int(text.strip())
                    if not 0 < api_id <= 2**31 - 1:
                        raise ValueError("invalid_api_id")
                    session.api_id, session.phase = api_id, "api_hash"
                    await self._answer(
                        message,
                        "请输入对应的 API Hash（32 位字母和数字）。点击“取消登录”可退出。",
                        reply_markup=self.cancel_keyboard(session),
                    )
                elif session.phase == "api_hash":
                    if re.fullmatch(r"[0-9a-fA-F]{32}", text.strip()) is None:
                        raise ValueError("invalid_api_hash")
                    session.api_hash, session.phase = text.strip(), "phone"
                    await self._ask_phone(message, session)
                elif session.phase == "phone":
                    if message.contact is not None:
                        if message.contact.user_id != user_id:
                            await self._answer(
                                message, "请发送您本人的手机号，不接收其他人的联系人。"
                            )
                            return
                        text = message.contact.phone_number
                    session.phone = normalize_phone(text)
                    session.login_id = await self.account_login.start(
                        session.api_id, session.api_hash, session.phone, ""
                    )
                    session.phase = "code"
                    await self._show_code(message, session, sent=True)
                elif session.phase == "code":
                    await self._answer(
                        message,
                        "请点击下面的数字键盘输入验证码，再点「确认验证码」。"
                        "不要把完整验证码作为聊天消息发送，Telegram 可能使它失效。\n\n"
                        + self._code_text(session),
                        reply_markup=self.code_keyboard(session),
                    )
                elif session.phase == "password":
                    if not text:
                        await self._answer(message, "两步验证密码不能为空，请重新输入。")
                        return
                    if len(text) > 256:
                        await self._answer(message, "两步验证密码过长，请重新输入。")
                        return
                    result = await self.account_login.complete(session.login_id, "", password=text)
                    await self._completed(message, session, result)
            except Exception as error:
                await self._error(message, session, error)

    def _code_text(self, session: BotLoginSession, *, sent: bool = False) -> str:
        lead = "验证码已发送，请查看 Telegram 官方通知或短信。\n" if sent else ""
        return (
            lead + "用下方数字键盘依次输入，输入完后点击「确认验证码」。\n"
            f"当前输入：{'●' * len(session.code) or '（未输入）'}（{len(session.code)} 位）\n"
            "验证码不会显示；点击“取消登录”可退出。"
        )

    async def _show_code(
        self, event: Message | CallbackQuery, session: BotLoginSession, *, sent: bool = False
    ) -> None:
        if isinstance(event, CallbackQuery) and isinstance(event.message, Message):
            try:
                await event.message.edit_text(
                    self._code_text(session, sent=sent),
                    reply_markup=self.code_keyboard(session),
                    parse_mode=None,
                )
                return
            except TelegramBadRequest as error:
                if "message is not modified" in error.message.lower():
                    return
                raise
            except TelegramRetryAfter:
                # Input is already acknowledged by callback text. A delayed mask refresh
                # must not discard the code or trigger repeated edits during a flood wait.
                return
        await self._answer(
            event, self._code_text(session, sent=sent), reply_markup=self.code_keyboard(session)
        )

    async def handle_callback(self, callback: CallbackQuery) -> None:
        if not await self._allowed(callback):
            return
        assert callback.from_user is not None
        parts = (callback.data or "").split(":")
        user_id = callback.from_user.id
        async with self._lock(user_id):
            session = self.sessions.get(user_id)
            if (
                len(parts) != 3
                or session is None
                or parts[1] != session.nonce
                or self._message(callback) is None
                or self._message(callback).chat.id != session.chat_id  # type: ignore[union-attr]
            ):
                await callback.answer("登录按钮已失效，请重新点击登录账号。", show_alert=True)
                return
            if session.expires_at <= time.monotonic():
                await self._abort(user_id)
                await callback.answer("登录已超时，请重新点击登录账号。", show_alert=True)
                return
            action = parts[2]
            if action == "cancel":
                await self._abort(user_id)
                await callback.answer("已取消登录")
                await self._answer(callback, "已取消账号登录。")
                return
            if session.phase != "code":
                await callback.answer("请先完成当前登录步骤。", show_alert=True)
                return
            if re.fullmatch(r"digit[0-9]", action):
                if len(session.code) >= 10:
                    await callback.answer("验证码最多 10 位，请先退格或清空。", show_alert=True)
                    return
                session.code += action[-1]
            elif action == "back":
                session.code = session.code[:-1]
            elif action == "clear":
                session.code = ""
            elif action != "submit":
                await callback.answer("登录操作无效。", show_alert=True)
                return
            await callback.answer(
                f"已输入 {len(session.code)} 位" if action != "submit" else "正在验证，请稍候"
            )
            if action != "submit":
                if time.monotonic() - session.last_edit_at >= 1.2:
                    session.last_edit_at = time.monotonic()
                    await self._show_code(callback, session)
                return
            code, session.code = session.code, ""
            if re.fullmatch(r"[0-9]{3,10}", code) is None:
                await self._answer(
                    callback,
                    "请先完整输入验证码（3 至 10 位），再点击确认。\n\n" + self._code_text(session),
                    reply_markup=self.code_keyboard(session),
                )
                return
            try:
                result = await self.account_login.complete(session.login_id, code)
                await self._completed(callback, session, result)
            except Exception as error:
                await self._error(callback, session, error)

    async def _completed(
        self, event: Message | CallbackQuery, session: BotLoginSession, result: dict[str, object]
    ) -> None:
        if result.get("password_required"):
            session.phase, session.code = "password", ""
            await self._answer(
                event,
                "这个账号启用了两步验证，请输入 Telegram 两步验证密码。"
                "\n密码消息会尽量自动删除，程序不会保存密码；点击“取消登录”可退出。",
                reply_markup=self.cancel_keyboard(session),
            )
            return
        label = str(result.get("label") or "搬运账号")
        phone_hint = "***" + session.phone[-4:]
        session.erase()
        self.sessions.pop(session.user_id, None)
        await self._answer(
            event,
            f"✅ 账号已登录\n账号：{label}\n手机号：{phone_hint}"
            "\n现在可添加来源和接收频道，创建独立来源 → 接收绑定。",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="🔎 来源频道", callback_data="ref:directory:sources:0"
                        ),
                        InlineKeyboardButton(
                            text="📩 接收频道", callback_data="ref:directory:receivers:0"
                        ),
                    ],
                    [
                        InlineKeyboardButton(text="➕ 添加来源频道", callback_data="ch:add:source"),
                        InlineKeyboardButton(
                            text="➕ 添加接收频道", callback_data="ch:add:receiver"
                        ),
                    ],
                    [InlineKeyboardButton(text="👤 搬运账号", callback_data="acct:list:0")],
                    [InlineKeyboardButton(text="🔘 主菜单", callback_data="ref:menu")],
                ]
            ),
        )


class BotLoginNavigationMiddleware(BaseMiddleware):
    def __init__(self, coordinator: BotLoginCoordinator) -> None:
        self.coordinator = coordinator

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message) and event.from_user:
            user_id = event.from_user.id
            if (
                user_id in self.coordinator.sessions
                and event.chat.id == self.coordinator.sessions[user_id].chat_id
            ):
                text = event.text or ""
                command = text.strip().split(maxsplit=1)[0].split("@")[0] if text.strip() else ""
                if command == "/cancel":
                    await self.coordinator.abort(user_id)
                    state = data.get("state")
                    if state is not None:
                        await state.clear()
                    await self.coordinator._answer(event, "已取消账号登录。")
                    return None
                command_names = {"/" + item.command for item in COMMANDS} | {
                    "/login",
                    "/login_account",
                    "/menu",
                }
                if (
                    command in command_names
                    or self.coordinator.reply_action(event.text)
                    or text.strip().casefold() in {"菜单", "主菜单", "menu"}
                ):
                    if await self.coordinator.resume(event):
                        return None
                else:
                    await self.coordinator.handle_message(event)
                    return None
        elif isinstance(event, CallbackQuery):
            if (event.data or "").startswith("acctlogin:"):
                await self.coordinator.handle_callback(event)
                return None
            current = self.coordinator.sessions.get(event.from_user.id)
            message = self.coordinator._message(event)
            if current is not None and message is not None and message.chat.id == current.chat_id:
                if await self.coordinator.resume(event):
                    return None
        return await handler(event, data)


class LoginAction(BaseFilter):
    def __init__(self, coordinator: BotLoginCoordinator) -> None:
        self.coordinator = coordinator

    async def __call__(self, message: Message) -> bool:
        return self.coordinator.reply_action(message.text) == "login"


class LoginInput(BaseFilter):
    def __init__(self, coordinator: BotLoginCoordinator) -> None:
        self.coordinator = coordinator

    async def __call__(self, message: Message) -> bool:
        session = self.coordinator.sessions.get(message.from_user.id) if message.from_user else None
        return bool(session and message.chat.id == session.chat_id)


def build_bot_login_router(coordinator: BotLoginCoordinator) -> Router:
    router = Router(name="private-bot-account-login")

    @router.message(LoginAction(coordinator))
    @router.message(Command("login", "login_account"))
    @router.message(CommandStart(deep_link=True, magic=F.args == "login"))
    async def start(message: Message, state: FSMContext) -> None:
        await coordinator.begin(message, state)

    @router.message(LoginInput(coordinator))
    async def input_message(message: Message) -> None:
        await coordinator.handle_message(message)

    @router.callback_query(F.data.startswith("acctlogin:"))
    async def callback(callback: CallbackQuery) -> None:
        await coordinator.handle_callback(callback)

    return router
