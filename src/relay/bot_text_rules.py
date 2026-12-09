"""Text rule editor and preview for individual relay tasks."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import delete, func, select

from relay.bot_pages import (
    PageCapture,
    TaskPage,
    answer_event,
    button,
    keyboard,
    page_task_id,
    show_event,
)
from relay.bot_task_pages import home_keyboard, refresh_if_running
from relay.db import Database
from relay.domain import RuleKind
from relay.models import TextRule
from relay.rules import ReplacementRule, apply_replacements, validate_rule
from relay.supervisor import RelaySupervisor


class EditTextRule(StatesGroup):
    waiting_pattern = State()
    waiting_replacement = State()
    waiting_test_text = State()


def register_text_rules(
    router: Router, database: Database, supervisor: RelaySupervisor
) -> TaskPage:
    @router.callback_query(F.data.startswith("task:text:"))
    async def text_rules(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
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
        await show_event(
            callback, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data.startswith("text:add:"))
    async def add_text_rule(callback: CallbackQuery, state: FSMContext) -> None:
        _, _, task_id, kind = (callback.data or "").split(":", 3)
        await state.set_state(EditTextRule.waiting_pattern)
        await state.set_data({"task_id": int(task_id), "kind": kind})
        await callback.message.edit_text(  # type: ignore[union-attr]
            "请输入要匹配的文本或正则表达式。",
            reply_markup=keyboard([button("取消输入", "home:cancel")]),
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
        await message.answer(
            "请输入替换后的文字。发送单独一个 - 表示替换为空字符串。",
            reply_markup=keyboard([button("取消输入", "home:cancel")]),
        )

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
        captured = PageCapture()
        await text_rules(captured, task_id)
        await show_event(callback, "✅ 规则已删除。\n\n" + captured.text, captured.markup)
        await callback.answer("规则已删除", show_alert=True)

    @router.callback_query(F.data.startswith("text:test:"))
    async def test_text_rule(callback: CallbackQuery, state: FSMContext) -> None:
        task_id = int((callback.data or "").rsplit(":", 1)[1])
        await state.set_state(EditTextRule.waiting_test_text)
        await state.set_data({"task_id": task_id})
        await callback.message.edit_text(  # type: ignore[union-attr]
            "请输入测试文本；测试不会修改真实消息。",
            reply_markup=keyboard([button("取消输入", "home:cancel")]),
        )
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

    return text_rules
