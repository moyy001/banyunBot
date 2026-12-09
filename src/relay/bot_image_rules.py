"""Image rule editor, template handling, and local preview."""

from __future__ import annotations

from uuid import uuid4

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import delete, select

from relay.bot_pages import (
    PageCapture,
    TaskPage,
    answer_event,
    button,
    keyboard,
    page_task_id,
    show_event,
)
from relay.bot_task_pages import refresh_if_running
from relay.config import Settings
from relay.db import Database
from relay.models import DetectorRule
from relay.notifier import BotNotifier
from relay.supervisor import RelaySupervisor


class EditDetectorRule(StatesGroup):
    waiting_pattern = State()
    waiting_replacement = State()
    waiting_preview = State()


def register_image_rules(
    router: Router,
    settings: Settings,
    database: Database,
    supervisor: RelaySupervisor,
    notifier: BotNotifier,
) -> TaskPage:
    @router.callback_query(F.data.startswith("task:image:"))
    async def image_rules(
        callback: Message | CallbackQuery | PageCapture, requested_task_id: int | None = None
    ) -> None:
        task_id = page_task_id(callback, requested_task_id)
        async with database.session() as session:
            rules = list(
                await session.scalars(
                    select(DetectorRule)
                    .where(DetectorRule.task_id == task_id)
                    .order_by(DetectorRule.id)
                )
            )
        enabled = (
            "、".join(
                name
                for name, active in (
                    ("OCR", settings.ocr_enabled),
                    ("二维码", settings.qr_enabled),
                    ("Logo", settings.logo_enabled),
                )
                if active
            )
            or "无"
        )
        image_service = getattr(getattr(supervisor, "processor", None), "image_api", None)
        image_config = await image_service.store.load() if image_service is not None else None
        if image_config is not None and image_config.enabled:
            enabled = (enabled + "、" if enabled != "无" else "") + "API OCR"
        lines = [
            f"🖼 图片检测与替换 · 任务 #{task_id}",
            f"启用的检测器：{enabled}",
            "检测规则只提醒。图片编辑规则修改原图，新规则默认停用，先预览再开启。",
            "",
            "OCR：输入字词；二维码：输入匹配词或 *；Logo：发送模板图片。",
            "",
        ]
        rows: list[list[InlineKeyboardButton]] = []
        for rule in rules:
            action = rule.options.get("action", "notify")
            description = {
                "notify": "检测提醒",
                "replace_text": "替换文字",
                "erase_text": "清除文字水印",
            }.get(str(action), str(action))
            lines.append(
                f"#{rule.id} [{rule.detector}] {description} · "
                f"{'启用' if rule.enabled else '停用'}\n{rule.pattern!r}"
            )
            if action == "replace_text":
                lines.append(f"→ {rule.options.get('replacement', '')}")
            if action != "notify":
                rows.append(
                    [
                        button("预览图片", f"image:preview:{task_id}:{rule.id}"),
                        button(
                            "停用" if rule.enabled else "启用", f"image:toggle:{task_id}:{rule.id}"
                        ),
                    ]
                )
                rows.append([button("修改编辑规则", f"image:change:{task_id}:{rule.id}")])
            rows.append([button(f"删除检测 #{rule.id}", f"image:delete:{task_id}:{rule.id}")])
        if not rules:
            lines.append("暂无规则")
        rows.extend(
            [
                [
                    button("➕ OCR", f"image:add:{task_id}:ocr"),
                    button("➕ 二维码", f"image:add:{task_id}:qr"),
                    button("➕ Logo", f"image:add:{task_id}:logo"),
                ],
                [
                    button("✍️ 图片文字替换", f"image:add:{task_id}:ocr_replace"),
                    button("🧽 清除文字水印", f"image:add:{task_id}:ocr_erase"),
                ],
                [button("⬅️ 返回任务", f"task:view:{task_id}")],
            ]
        )
        await show_event(
            callback, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
        )
        await answer_event(
            callback,
        )

    @router.callback_query(F.data.startswith("image:add:"))
    async def add_image_rule(callback: CallbackQuery, state: FSMContext) -> None:
        _, _, task_id, detector = (callback.data or "").split(":", 3)
        action = {"ocr_replace": "replace_text", "ocr_erase": "erase_text"}.get(detector, "notify")
        if action != "notify":
            detector = "ocr"
        await state.set_state(EditDetectorRule.waiting_pattern)
        await state.set_data(
            {"task_id": int(task_id), "detector": detector, "image_action": action}
        )
        if detector == "logo":
            prompt = "请直接发送一张清晰的 Logo/图案模板图片，可在 caption 中填写名称。"
        elif detector == "qr":
            prompt = "请输入二维码内容匹配词；填 * 表示命中任意二维码。"
        else:
            prompt = "请输入 OCR 要匹配的文字、用户名或域名。"
        if action != "notify":
            prompt = (
                "请输入图片中要修改的原文字或文字水印（最多 300 字）。"
                "保存后默认停用，可先预览再开启。"
            )
        await callback.message.edit_text(  # type: ignore[union-attr]
            prompt, reply_markup=keyboard([button("取消输入", "home:cancel")])
        )
        await callback.answer()

    @router.message(EditDetectorRule.waiting_pattern)
    async def image_rule_pattern(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        task_id, detector = int(data["task_id"]), str(data["detector"])
        options: dict[str, object] = {}
        if detector == "logo":
            if not message.photo:
                await message.answer("Logo 规则需要发送图片，请重新发送模板图片。")
                return
            directory = settings.logo_template_dir / str(task_id)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{uuid4().hex}.jpg"
            await notifier.bot.download(message.photo[-1], destination=path)
            pattern = (message.caption or path.stem).strip()[:200]
            options["template_path"] = str(path)
        else:
            pattern = (message.text or "").strip()
            if not pattern:
                await message.answer("规则内容为空，请重新输入。")
                return
            if len(pattern) > (300 if data.get("image_action", "notify") != "notify" else 2000):
                await message.answer("匹配文字过长，请缩短后重新输入。")
                return
        action = str(data.get("image_action", "notify"))
        if action == "replace_text":
            await state.update_data(pattern=pattern)
            await state.set_state(EditDetectorRule.waiting_replacement)
            await message.answer(
                "请输入替换后的图片文字（最多 300 字）。",
                reply_markup=keyboard([button("取消输入", "home:cancel")]),
            )
            return
        options.update({"action": action, "replacement": ""})
        await save_image_input(message, state, task_id, detector, pattern, options)

    async def save_image_input(
        message: Message,
        state: FSMContext,
        task_id: int,
        detector: str,
        pattern: str,
        options: dict[str, object],
    ) -> None:
        from sqlalchemy.exc import IntegrityError

        try:
            async with database.session() as session:
                data = await state.get_data()
                existing = (
                    await session.get(DetectorRule, int(data["rule_id"]))
                    if data.get("rule_id")
                    else None
                )
                if existing is not None and existing.task_id != task_id:
                    raise ValueError("图片规则不属于当前任务")
                if data.get("rule_id") and existing is None:
                    await state.clear()
                    await message.answer(
                        "原图片规则已删除，请返回列表。",
                        reply_markup=keyboard([button("返回图片规则", f"task:image:{task_id}")]),
                    )
                    return
                rule = existing or DetectorRule(
                    task_id=task_id,
                    detector=detector,
                    pattern=pattern,
                    options=options,
                    enabled=options.get("action", "notify") == "notify",
                )
                if existing is not None:
                    rule.pattern = pattern
                    rule.options = options
                    rule.enabled = False
                session.add(rule)
                await session.flush()
                rule_id = rule.id
        except IntegrityError:
            await message.answer(
                "这个匹配内容已有规则，请返回规则列表修改或删除后重建。",
                reply_markup=keyboard([button("返回图片规则", f"task:image:{task_id}")]),
            )
            return
        await state.clear()
        await refresh_if_running(database, supervisor, task_id)
        buttons = [button("返回图片规则", f"task:image:{task_id}")]
        edited = options.get("action", "notify") != "notify"
        if edited:
            buttons.insert(0, button("先预览图片", f"image:preview:{task_id}:{rule_id}"))
        await message.answer(
            "图片编辑规则已保存，默认停用。先预览，再在图片规则中开启。"
            if edited
            else "图片检测规则已保存。",
            reply_markup=keyboard(buttons),
        )

    @router.callback_query(F.data.startswith("image:change:"))
    async def change_image_rule(callback: CallbackQuery, state: FSMContext) -> None:
        _, _, task_text, rule_text = (callback.data or "").split(":", 3)
        task_id, rule_id = int(task_text), int(rule_text)
        async with database.session() as session:
            row = await session.get(DetectorRule, rule_id)
            if (
                row is None
                or row.task_id != task_id
                or row.options.get("action", "notify") == "notify"
            ):
                await callback.answer("编辑规则不存在", show_alert=True)
                return
            action = row.options["action"]
        await state.set_data(
            {"task_id": task_id, "rule_id": rule_id, "detector": "ocr", "image_action": action}
        )
        await state.set_state(EditDetectorRule.waiting_pattern)
        await show_event(
            callback,
            "请输入新的匹配文字。修改保存后先停用规则，预览确认后再开启。",
            reply_markup=keyboard([button("取消修改", "home:cancel")]),
        )
        await callback.answer()

    @router.message(EditDetectorRule.waiting_replacement)
    async def image_replacement_input(message: Message, state: FSMContext) -> None:
        replacement = (message.text or "").strip()
        if not replacement or len(replacement) > 300:
            await message.answer("请填写 1～300 字的替换文字；清除文字请使用“清除文字水印”按钮。")
            return
        data = await state.get_data()
        await save_image_input(
            message,
            state,
            int(data["task_id"]),
            "ocr",
            str(data["pattern"]),
            {"action": "replace_text", "replacement": replacement},
        )

    @router.callback_query(F.data.startswith("image:toggle:"))
    async def toggle_image_rule(callback: CallbackQuery) -> None:
        _, _, task_text, rule_text = (callback.data or "").split(":", 3)
        task_id, rule_id = int(task_text), int(rule_text)
        async with database.session() as session:
            row = await session.get(DetectorRule, rule_id)
            if row is None or row.task_id != task_id:
                await callback.answer("图片规则不存在", show_alert=True)
                return
            if not row.enabled and row.options.get("action", "notify") != "notify":
                service = getattr(getattr(supervisor, "processor", None), "image_api", None)
                config = await service.store.load() if service is not None else None
                if config is None or not config.enabled or not config.api_key:
                    await callback.answer(
                        "请先在后台图片 API 设置中填写 Key 并启用服务", show_alert=True
                    )
                    return
            row.enabled = not row.enabled
        await refresh_if_running(database, supervisor, task_id)
        await image_rules(callback, task_id)

    @router.callback_query(F.data.startswith("image:preview:"))
    async def preview_image_rule(callback: CallbackQuery, state: FSMContext) -> None:
        _, _, task_text, rule_text = (callback.data or "").split(":", 3)
        task_id, rule_id = int(task_text), int(rule_text)
        async with database.session() as session:
            row = await session.get(DetectorRule, rule_id)
            if (
                row is None
                or row.task_id != task_id
                or row.options.get("action", "notify") == "notify"
            ):
                await callback.answer("编辑规则不存在", show_alert=True)
                return
        await state.set_data({"task_id": task_id, "rule_id": rule_id})
        await state.set_state(EditDetectorRule.waiting_preview)
        await callback.message.edit_text(  # type: ignore[union-attr]
            "请发送一张测试图片（最大 10 MB）。图片会发送给百炼进行付费识别和编辑；"
            "预览不向频道发帖，也不开启规则。",
            reply_markup=keyboard([button("取消预览", "home:cancel")]),
        )
        await callback.answer()

    @router.message(EditDetectorRule.waiting_preview)
    async def image_preview_input(message: Message, state: FSMContext) -> None:
        from io import BytesIO

        from aiogram.types import BufferedInputFile

        from relay.image_api import ImageApiError

        source_file = message.photo[-1] if message.photo else message.document
        if source_file is None or (source_file.file_size or 0) > 10 * 1024 * 1024:
            await message.answer("请发送最大 10 MB 的 JPEG、PNG 或静态 WebP 图片。")
            return
        if message.document and message.document.mime_type not in {
            "image/png",
            "image/jpeg",
            "image/webp",
        }:
            await message.answer("请使用 JPEG、PNG 或静态 WebP 图片。")
            return
        data = await state.get_data()
        task_id, rule_id = int(data["task_id"]), int(data["rule_id"])
        async with database.session() as session:
            row = await session.get(DetectorRule, rule_id)
            if row is None or row.task_id != task_id:
                await state.clear()
                await message.answer(
                    "图片规则已删除，请返回任务。",
                    reply_markup=keyboard([button("返回任务", f"task:view:{task_id}")]),
                )
                return
            rules = [{"pattern": row.pattern, **row.options}]
        service = getattr(getattr(supervisor, "processor", None), "image_api", None)
        if service is None:
            await message.answer(
                "当前服务尚未加载图片 API 功能，请安全重启后再试。",
                reply_markup=keyboard([button("返回图片规则", f"task:image:{task_id}")]),
            )
            return
        progress = await message.answer("图片预览处理中，请等待识别、编辑和结果校验完成。")
        try:
            output = BytesIO()
            await notifier.bot.download(source_file, destination=output)
            result = await service.process(output.getvalue(), rules, preview=True)
        except (ImageApiError, ValueError) as exc:
            await progress.edit_text(
                str(exc),
                reply_markup=keyboard(
                    [
                        button("取消预览", "home:cancel"),
                        button("返回图片规则", f"task:image:{task_id}"),
                    ]
                ),
            )
            return
        except (TelegramAPIError, TimeoutError, OSError):
            await progress.edit_text(
                "测试图片下载或处理暂时失败，请重新发送图片；当前预览操作已保留。",
                reply_markup=keyboard([button("取消预览", "home:cancel")]),
            )
            return
        await state.clear()
        await progress.edit_text(
            result.get("warning")
            or (
                "预览完成，文字校验通过。请检查画面后再开启规则。"
                if result["edited"]
                else "未匹配到指定文字，图片保持原样。"
            ),
            reply_markup=keyboard(
                [
                    button("再次预览", f"image:preview:{task_id}:{rule_id}"),
                    button("返回图片规则", f"task:image:{task_id}"),
                ]
            ),
        )
        await message.answer_photo(
            BufferedInputFile(result["image"], filename="image-preview.png"),
            caption="图片编辑预览，不向频道发帖。",
            reply_markup=keyboard(
                [
                    button("再次预览", f"image:preview:{task_id}:{rule_id}"),
                    button("返回图片规则", f"task:image:{task_id}"),
                ]
            ),
        )

    @router.callback_query(F.data.startswith("image:delete:"))
    async def delete_image_rule(callback: CallbackQuery) -> None:
        _, _, task_id_text, rule_id_text = (callback.data or "").split(":", 3)
        task_id, rule_id = int(task_id_text), int(rule_id_text)
        async with database.session() as session:
            row = await session.get(DetectorRule, rule_id)
            if row is not None and row.task_id == task_id and row.detector == "logo":
                raw_path = str(row.options.get("template_path", ""))
                if raw_path:
                    path = settings.logo_template_dir.joinpath(raw_path).resolve()
                    root = settings.logo_template_dir.resolve()
                    if path.is_relative_to(root) and path.is_file():
                        path.unlink()
            await session.execute(
                delete(DetectorRule).where(
                    DetectorRule.id == rule_id, DetectorRule.task_id == task_id
                )
            )
        await refresh_if_running(database, supervisor, task_id)
        captured = PageCapture()
        await image_rules(captured, task_id)
        await show_event(callback, "✅ 检测规则已删除。\n\n" + captured.text, captured.markup)
        await callback.answer("检测规则已删除", show_alert=True)

    return image_rules
