"""Shared event and keyboard primitives for message, callback, and captured Bot pages."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message


def button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def keyboard(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


@dataclass(slots=True)
class PageCapture:
    text: str = ""
    markup: InlineKeyboardMarkup | None = None


type BotEvent = Message | CallbackQuery | PageCapture
type TaskPage = Callable[[BotEvent, int], Awaitable[None]]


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
