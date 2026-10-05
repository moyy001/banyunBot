"""Actual channel addition and single-pair binding inside the management Bot."""

from __future__ import annotations

from typing import Any

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from relay.channel_bindings import create_catalog_binding
from relay.channel_catalog import CatalogItem, ChannelCatalogService
from relay.models import RelayTask


class ChannelInput(StatesGroup):
    reference = State()
    choosing_source = State()
    choosing_mode = State()
    history_start = State()


def keyboard(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
            for row in rows
        ]
    )


class BotChannelManager:
    def __init__(self, settings: Any, database: Any, gateway: Any) -> None:
        self.settings, self.database, self.gateway = settings, database, gateway
        self.catalog = ChannelCatalogService(database, gateway)

    async def allowed(self, event: Message | CallbackQuery) -> bool:
        if event.from_user and event.from_user.id in self.settings.admin_user_ids:
            return True
        if isinstance(event, CallbackQuery):
            await event.answer("频道目录仅管理员可管理", show_alert=True)
        else:
            await event.answer("频道目录仅管理员可管理")
        return False

    async def reply(self, event: Any, text: str, buttons: InlineKeyboardMarkup) -> None:
        if isinstance(event, CallbackQuery):
            from relay.bot_ui import edit_callback_message

            await edit_callback_message(event, text, buttons)
        else:
            await event.answer(text, reply_markup=buttons)

    async def show(self, event: Any, kind: str, offset: int = 0) -> None:
        if not await self.allowed(event):
            return
        items = await self.catalog.list(kind, offset=max(0, offset), limit=9)
        title = "🔎 来源频道" if kind == "source" else "📩 接收频道"
        rows = [
            [(f"{item.title[:32]} · {item.binding_count} 条绑定", f"ch:view:{item.id}")]
            for item in items[:8]
        ]
        navigation = []
        if offset:
            navigation.append(("上一页", f"ch:list:{kind}:{max(0, offset - 8)}"))
        if len(items) > 8:
            navigation.append(("下一页", f"ch:list:{kind}:{offset + 8}"))
        if navigation:
            rows.append(navigation)
        rows.extend(
            [
                [("➕ 添加来源频道" if kind == "source" else "➕ 添加接收频道", f"ch:add:{kind}")],
                [("⬅️ 主菜单", "home:cancel")],
            ]
        )
        await self.reply(
            event,
            title + "\n先添加频道，再在接收频道选择来源进行绑定。\n"
            "每条来源 → 接收独立保存规则、进度和转发状态。"
            + ("\n暂无频道，请点击添加。" if not items else ""),
            keyboard(*rows),
        )

    async def details(self, event: Any, identity: int, offset: int = 0) -> None:
        from relay.bot_ui import mode_label, pacing_summary
        from relay.pacing import pacing_from_live_task, pacing_from_task

        if not await self.allowed(event):
            return
        offset = max(0, offset)
        item = await self.catalog.get(identity)
        if item is None:
            raise ValueError("频道已经不存在，请重新打开列表")
        async with self.database.session() as session:
            field = RelayTask.source_chat_id if item.kind == "source" else RelayTask.target_chat_id
            tasks = list(
                await session.scalars(
                    select(RelayTask)
                    .where(field == item.chat_id)
                    .order_by(RelayTask.id)
                    .offset(offset)
                    .limit(9)
                )
            )
        rows: list[list[tuple[str, str]]] = []
        summaries = []
        for task in tasks[:8]:
            summaries.append(
                f"\n#{task.id} {task.source_title[:40]} → {task.target_title[:40]}\n"
                f"搬运模式：{mode_label(task.relay_mode)}\n"
                f"历史频率：{pacing_summary(pacing_from_task(task))}\n"
                f"实时频率：{pacing_summary(pacing_from_live_task(task))}"
            )
            rows.append(
                [
                    (
                        f"#{task.id} {task.source_title[:14]} → {task.target_title[:14]}",
                        f"ref:card:{task.id}",
                    )
                ]
            )
            rows.append(
                [
                    ("🔎 检查绑定权限", f"ref:permissions:{task.id}"),
                    ("🚚 搬运模式", f"ref:mode:{task.id}"),
                ]
            )
            rows.append(
                [
                    ("⏱ 历史频率", f"task:pacing:{task.id}"),
                    ("⏱ 实时频率", f"task:live_pacing:{task.id}"),
                ]
            )
            rows.append(
                [
                    ("删除绑定", f"ref:confirm:delete:{task.id}"),
                    ("换词", f"ref:text:{task.id}"),
                    (
                        "▶️ 转发" if task.paused else "⏸ 停止",
                        f"ref:confirm:{'resume' if task.paused else 'pause'}:{task.id}",
                    ),
                ]
            )
        if item.kind == "receiver":
            rows.insert(0, [("🔗 绑定来源", f"ch:pick:{item.id}:0")])
        navigation = []
        if offset:
            navigation.append(("上一页", f"ch:view:{item.id}:{max(0, offset - 8)}"))
        if len(tasks) > 8:
            navigation.append(("下一页", f"ch:view:{item.id}:{offset + 8}"))
        if navigation:
            rows.append(navigation)
        rows.extend(
            [
                [("🔎 检查频道权限", f"ch:check:{item.id}")],
                [("🗑 删除频道记录", f"ch:remove:{item.id}")],
                [("⬅️ 返回频道列表", f"ch:list:{item.kind}:0")],
                [("🔘 主菜单", "ref:menu")],
            ]
        )
        name = f"@{item.username}" if item.username else str(item.chat_id)
        await self.reply(
            event,
            f"{item.title}\n{name}\n独立绑定：{item.binding_count} 条\n"
            "下方每组按钮只设置对应的独立绑定。\n"
            "点击绑定名称可打开全部内容设置；频道记录删除不会退出 Telegram 频道。"
            + "\n".join(summaries),
            keyboard(*rows),
        )

    async def added(self, event: Message, item: CatalogItem, *, receiver_id: int = 0) -> None:
        """Send the committed result and its next actions together, without a second page."""
        name = f"@{item.username}" if item.username else str(item.chat_id)
        if item.kind == "receiver":
            text = (
                "✅ 接收频道已添加\n"
                f"{item.title}\n{name}\n\n"
                "下一步：点击“检查频道权限”。\n"
                "若缺少权限，请在 Telegram 将搬运账号设为此频道管理员，"
                "授予发帖和媒体权限，再点重新检查。通过后继续绑定来源。\n"
                "添加频道不会自动开始转发。"
            )
            rows = [[("🔎 检查频道权限", f"ch:check:{item.id}")]]
            rows.append([("👤 查看搬运账号", "acct:list:0")])
        else:
            text = (
                "✅ 来源频道已添加\n"
                f"{item.title}\n{name}\n已确认搬运账号可读取此频道。\n\n"
                "下一步：选择或添加接收频道，检查接收权限后绑定来源。"
            )
            rows = []
            if receiver_id:
                rows.append([("🔗 继续选择来源并绑定", f"ch:pick:{receiver_id}:0")])
            else:
                rows.append([("📩 选择接收频道", "ch:list:receiver:0")])
                rows.append([("➕ 添加接收频道", "ch:add:receiver")])
            rows.append([("🔎 检查来源权限", f"ch:check:{item.id}")])
        rows.extend(
            [
                [("⚙️ 频道详情与绑定", f"ch:view:{item.id}")],
                [("➕ 继续添加频道", f"ch:add:{item.kind}")],
                [("⬅️ 返回频道列表", f"ch:list:{item.kind}:0"), ("🔘 主菜单", "ref:menu")],
            ]
        )
        await self.reply(event, text, keyboard(*rows))

    async def pick(
        self, event: Any, receiver_id: int, offset: int = 0, *, state: FSMContext | None = None
    ) -> None:
        if not await self.allowed(event):
            return
        receiver = await self.catalog.get(receiver_id)
        if receiver is None or receiver.kind != "receiver":
            raise ValueError("接收频道不存在")
        sources = await self.catalog.list("source", offset=max(0, offset), limit=9)
        rows = [[(item.title[:40], f"ch:pair:{receiver_id}:{item.id}")] for item in sources[:8]]
        navigation = []
        if offset:
            navigation.append(("上一页", f"ch:pick:{receiver_id}:{max(0, offset - 8)}"))
        if len(sources) > 8:
            navigation.append(("下一页", f"ch:pick:{receiver_id}:{offset + 8}"))
        if navigation:
            rows.append(navigation)
        if not sources:
            rows.append([("➕ 先添加来源频道", f"ch:add:source:{receiver_id}")])
        rows.append([("⬅️ 返回接收频道", f"ch:view:{receiver_id}")])
        if state is not None:
            await state.set_state(ChannelInput.choosing_source)
            await state.set_data({"receiver_id": receiver_id})
        await self.reply(
            event,
            f"接收频道：{receiver.title}\n选择一个来源频道。\n"
            "一次只创建一条独立绑定，不改变已有绑定。",
            keyboard(*rows),
        )


def build_bot_channels_router(manager: BotChannelManager) -> Router:
    router = Router(name="bot-channel-catalog")

    @router.callback_query(F.data.startswith("ch:"))
    async def action(callback: CallbackQuery, state: FSMContext) -> None:
        if not await manager.allowed(callback):
            return
        parts = (callback.data or "").split(":")
        try:
            name = parts[1]
            if name not in {"pick", "pair", "live", "history"}:
                await state.clear()
            if name in {"list", "cancel"}:
                await manager.show(callback, parts[2], int(parts[3]) if len(parts) > 3 else 0)
            elif name == "view":
                await manager.details(
                    callback, int(parts[2]), int(parts[3]) if len(parts) > 3 else 0
                )
            elif name == "add":
                if not getattr(manager.gateway, "has_reader", True):
                    await manager.reply(
                        callback,
                        "请先登录搬运账号，再添加频道并检查权限。",
                        keyboard([("🟢 登录账号", "ref:login")], [("返回", "home:cancel")]),
                    )
                    await callback.answer()
                    return
                kind = parts[2]
                if kind not in {"source", "receiver"}:
                    raise ValueError("频道类型无效")
                return_receiver_id = 0
                if kind == "source" and len(parts) > 3:
                    receiver = await manager.catalog.get(int(parts[3]))
                    if receiver is None or receiver.kind != "receiver":
                        raise ValueError("接收频道不存在，请重新选择")
                    return_receiver_id = receiver.id
                await state.set_state(ChannelInput.reference)
                await state.set_data({"kind": kind, "return_receiver_id": return_receiver_id})
                await manager.reply(
                    callback,
                    "请输入频道 @用户名、频道链接或数字 ID。\n"
                    "搬运账号会尝试加入你指定的频道；私有频道需有效邀请链接。",
                    keyboard([("取消添加", f"ch:cancel:{kind}")]),
                )
            elif name == "check":
                item = await manager.catalog.get(int(parts[2]))
                if item is None:
                    raise ValueError("频道不存在")
                if item.kind == "source":
                    access = await manager.gateway.inspect_chat_access(item.chat_id)
                    result = (
                        "✅ 可读取来源帖子"
                        if access.readable
                        else "❌ 无法读取来源帖子，请加入频道"
                    )
                    rows = (
                        [
                            [("📩 选择接收频道", "ch:list:receiver:0")],
                            [("➕ 添加接收频道", "ch:add:receiver")],
                        ]
                        if access.readable
                        else [[("👤 查看搬运账号", "acct:list:0")]]
                    )
                    result += (
                        "\n下一步：选择接收频道，检查权限后绑定此来源。"
                        if access.readable
                        else "\n请先用搬运账号加入此来源频道，再点击重新检查。"
                    )
                else:
                    target_access = await manager.gateway.inspect_chat_access(item.chat_id)
                    ready = target_access.can_send_messages and target_access.can_send_media
                    result = (
                        ("✅ 可发送文字" if target_access.can_send_messages else "❌ 缺少发帖权限")
                        + "\n"
                        + ("✅ 可发送媒体" if target_access.can_send_media else "❌ 缺少媒体权限")
                    )
                    result += (
                        "\n权限检查通过。下一步：点击“绑定来源”，选择来源和搬运模式。"
                        if ready
                        else "\n请在 Telegram 将搬运账号设为此接收频道管理员，"
                        "授予缺少的发帖和媒体权限，再点击重新检查。"
                    )
                    rows = (
                        [[("🔗 绑定来源", f"ch:pick:{item.id}:0")]]
                        if ready
                        else [[("👤 查看搬运账号", "acct:list:0")]]
                    )
                rows.extend(
                    [
                        [("🔄 重新检查", f"ch:check:{item.id}")],
                        [("⚙️ 频道详情与绑定", f"ch:view:{item.id}")],
                        [("⬅️ 返回频道列表", f"ch:list:{item.kind}:0"), ("🔘 主菜单", "ref:menu")],
                    ]
                )
                await manager.reply(
                    callback,
                    f"🔎 {item.title} · 权限检查\n{result}",
                    keyboard(*rows),
                )
            elif name == "remove":
                item = await manager.catalog.get(int(parts[2]))
                if item is None:
                    raise ValueError("频道不存在")
                if item.binding_count:
                    raise ValueError("该频道还有独立绑定，请先删除对应绑定")
                await manager.reply(
                    callback,
                    f"删除频道记录“{item.title}”？Telegram 频道保留。",
                    keyboard(
                        [("确认删除记录", f"ch:removeok:{item.id}")],
                        [("取消", f"ch:view:{item.id}")],
                    ),
                )
            elif name == "removeok":
                item = await manager.catalog.get(int(parts[2]))
                if item is None:
                    raise ValueError("频道不存在")
                await manager.catalog.remove(item.id)
                await manager.show(callback, item.kind)
            elif name == "pick":
                await manager.pick(callback, int(parts[2]), int(parts[3]), state=state)
            elif name == "pair":
                receiver_id, source_id = int(parts[2]), int(parts[3])
                source, receiver = (
                    await manager.catalog.get(source_id),
                    await manager.catalog.get(receiver_id),
                )
                if (
                    source is None
                    or receiver is None
                    or source.kind != "source"
                    or receiver.kind != "receiver"
                ):
                    raise ValueError("请重新选择来源与接收频道")
                await state.set_state(ChannelInput.choosing_mode)
                await state.set_data({"receiver_id": receiver_id, "source_id": source_id})
                await manager.reply(
                    callback,
                    f"确认独立绑定：\n{source.title} → {receiver.title}\n"
                    "选择从现在实时转发，或指定起始帖子补搬历史。创建后默认停止，需点转发开始。",
                    keyboard(
                        [("实时绑定", f"ch:live:{receiver_id}:{source_id}")],
                        [("历史＋实时", f"ch:history:{receiver_id}:{source_id}")],
                        [("取消", f"ch:view:{receiver_id}")],
                    ),
                )
            elif name in {"live", "history"}:
                receiver_id, source_id = int(parts[2]), int(parts[3])
                if name == "history":
                    await state.set_state(ChannelInput.history_start)
                    await state.set_data({"receiver_id": receiver_id, "source_id": source_id})
                    await manager.reply(
                        callback,
                        "请发送选中来源频道的起始帖子链接。\n"
                        "保留原程序的历史＋实时搬运，可在绑定设置中调整发送节奏。",
                        keyboard([("取消", f"ch:view:{receiver_id}")]),
                    )
                else:
                    assert callback.from_user is not None
                    task_id = await create_catalog_binding(
                        manager.database,
                        manager.gateway,
                        manager.settings,
                        source_id,
                        receiver_id,
                        callback.from_user.id,
                    )
                    await state.clear()
                    await manager.reply(
                        callback,
                        f"独立绑定 #{task_id} 已创建，当前停止。",
                        keyboard(
                            [("🔎 检查权限", f"ref:permissions:{task_id}")],
                            [("▶️ 开始转发", f"ref:confirm:resume:{task_id}")],
                            [("⚙️ 绑定与全部设置", f"ref:card:{task_id}")],
                            [("返回接收频道", f"ch:view:{receiver_id}")],
                        ),
                    )
            else:
                raise ValueError("频道选项不存在")
            await callback.answer()
        except (ValueError, IndexError, KeyError) as exc:
            await callback.answer(str(exc), show_alert=True)
        except Exception:
            await callback.answer("频道操作暂未完成，请检查搬运账号连接后重试", show_alert=True)

    @router.message(ChannelInput.reference, ~F.text.startswith("/"))
    async def receive_channel(message: Message, state: FSMContext) -> None:
        if not await manager.allowed(message):
            await state.clear()
            return
        data = await state.get_data()
        kind = data.get("kind")
        if kind not in {"source", "receiver"}:
            await state.clear()
            await message.answer(
                "添加流程已过期，请重新选择频道类型。",
                reply_markup=keyboard(
                    [("➕ 添加来源频道", "ch:add:source"), ("➕ 添加接收频道", "ch:add:receiver")],
                    [("🔘 主菜单", "ref:menu")],
                ),
            )
            return
        try:
            item = await manager.catalog.add(kind, message.text or "")
        except ValueError as exc:
            await message.answer(
                f"添加未完成：{exc}", reply_markup=keyboard([("取消添加", f"ch:cancel:{kind}")])
            )
            return
        except Exception:
            await message.answer(
                "频道添加暂未完成，请检查账号连接和频道地址后重试",
                reply_markup=keyboard([("取消添加", f"ch:cancel:{kind}")]),
            )
            return
        await state.clear()
        await manager.added(message, item, receiver_id=int(data.get("return_receiver_id") or 0))

    @router.message(ChannelInput.history_start, ~F.text.startswith("/"))
    async def history_start(message: Message, state: FSMContext) -> None:
        if not await manager.allowed(message):
            await state.clear()
            return
        data = await state.get_data()
        try:
            assert message.from_user is not None
            task_id = await create_catalog_binding(
                manager.database,
                manager.gateway,
                manager.settings,
                int(data["source_id"]),
                int(data["receiver_id"]),
                message.from_user.id,
                start_link=message.text or "",
            )
        except (ValueError, KeyError) as exc:
            await message.answer(
                f"创建未完成：{exc}\n当前选择已保留，请重新发送起始帖子链接。",
                reply_markup=keyboard([("取消创建", f"ch:view:{data.get('receiver_id', 0)}")]),
            )
            return
        except Exception:
            await message.answer(
                "绑定暂未完成，请检查账号连接和频道权限后重试；当前选择已保留。",
                reply_markup=keyboard([("取消创建", f"ch:view:{data.get('receiver_id', 0)}")]),
            )
            return
        await state.clear()
        await message.answer(
            f"独立绑定 #{task_id} 已创建，当前停止。",
            reply_markup=keyboard(
                [("🔎 检查权限", f"ref:permissions:{task_id}")],
                [("▶️ 开始转发", f"ref:confirm:resume:{task_id}")],
                [("⚙️ 绑定与全部设置", f"ref:card:{task_id}")],
                [("返回接收频道", f"ch:view:{data['receiver_id']}")],
                [("🔘 主菜单", "ref:menu")],
            ),
        )

    return router
