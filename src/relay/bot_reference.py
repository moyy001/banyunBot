"""Reference-style persistent navigation and owner-scoped content operations."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Any

from aiogram import F, Router
from aiogram.filters import BaseFilter, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from relay.authorization import AuthorizationService
from relay.bot_group_menu import group_keyboard
from relay.bot_help import HELP_TOPICS
from relay.bot_menu import NOTIFICATION_LABELS, REPLY_BUTTONS, BotMenuService, reference_keyboard
from relay.content_policy import load_content_settings, save_content_settings
from relay.contracts import ResolvedMessageLink
from relay.domain import NotificationMode, RelayMode, RuleKind
from relay.models import ChannelCatalogEntry, NotificationSetting, RelayTask, TextRule
from relay.rules import ReplacementRule, validate_rule
from relay.task_permissions import check_task_permissions
from relay.task_service import TaskApplicationService


@dataclass
class ReferenceCapture:
    from_user: Any
    text: str = ""
    buttons: InlineKeyboardMarkup | None = None


class ReferenceInput(StatesGroup):
    content = State()
    grant = State()
    source = State()
    choosing_mode = State()
    target = State()


class PersistentAction(BaseFilter):
    def __init__(self, menu: BotMenuService | None) -> None:
        self.menu = menu

    async def __call__(self, message: Message) -> bool | dict[str, str]:
        action = (
            self.menu.reply_action(message.text)
            if self.menu and hasattr(self.menu, "reply_action")
            else next((key for key, label in REPLY_BUTTONS if message.text == label), None)
        )
        return {"reference_action": action} if action else False


class NonAdministrator(BaseFilter):
    def __init__(self, admin_ids: frozenset[int]) -> None:
        self.admin_ids = admin_ids

    async def __call__(self, message: Message) -> bool:
        return message.from_user is not None and message.from_user.id not in self.admin_ids


def markup(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
            for row in rows
        ]
    )


def suffix_entities(message: Message) -> list[dict[str, Any]]:
    """Keep Telegram UTF-16 offsets and formatting instead of rebuilding plain text."""
    kinds = {
        "mention": "Mention",
        "hashtag": "Hashtag",
        "cashtag": "Cashtag",
        "bot_command": "BotCommand",
        "url": "Url",
        "email": "Email",
        "bold": "Bold",
        "italic": "Italic",
        "underline": "Underline",
        "strikethrough": "Strike",
        "spoiler": "Spoiler",
        "code": "Code",
        "pre": "Pre",
        "text_link": "TextUrl",
        "text_mention": "MentionName",
        "custom_emoji": "CustomEmoji",
        "blockquote": "Blockquote",
        "expandable_blockquote": "Blockquote",
        "phone_number": "Phone",
    }
    result = []
    for entity in message.entities or []:
        kind = kinds.get(entity.type)
        if kind is None:
            continue
        data: dict[str, Any] = {}
        if entity.url:
            data["url"] = entity.url
        if entity.language:
            data["language"] = entity.language
        if entity.user:
            data["user_id"] = entity.user.id
        if entity.custom_emoji_id:
            data["document_id"] = int(entity.custom_emoji_id)
        if entity.type == "expandable_blockquote":
            data["collapsed"] = True
        result.append(
            {
                "kind": f"MessageEntity{kind}",
                "offset": entity.offset,
                "length": entity.length,
                "data": data,
            }
        )
    return result


def item_signature(value: Any) -> str:
    serialized = json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(serialized).hexdigest()[:8]


def build_reference_router(
    settings: Any,
    database: Any,
    gateway: Any,
    supervisor: Any,
    account_login: Any = None,
    bot_menu: BotMenuService | None = None,
    bot_login: Any = None,
    channels_manager: Any = None,
    accounts_manager: Any = None,
) -> Router:
    router = Router(name="reference-owner-ui")
    authorizer = AuthorizationService(database, settings.admin_user_ids)

    def actor(event: Any) -> int:
        return event.from_user.id if event.from_user else 0

    def is_admin(event: Message | CallbackQuery) -> bool:
        return actor(event) in settings.admin_user_ids

    async def show(event: Any, text: str, buttons: InlineKeyboardMarkup | None = None) -> None:
        if buttons is None:
            buttons = markup([("🔘 主菜单", "ref:menu")])
        if not any(
            item.callback_data == "ref:menu" or (item.callback_data or "").startswith("ref:nav:")
            for row in buttons.inline_keyboard
            for item in row
        ):
            buttons = buttons.model_copy(
                update={
                    "inline_keyboard": [
                        *buttons.inline_keyboard,
                        [InlineKeyboardButton(text="🔘 主菜单", callback_data="ref:menu")],
                    ]
                }
            )
        if len(text.encode("utf-16-le")) > 7800:
            text = (
                text.encode("utf-16-le")[:7700].decode("utf-16-le", errors="ignore")
                + "\n…更多内容请在网页查看。"
            )
        if isinstance(event, ReferenceCapture):
            event.text, event.buttons = text, buttons
            return
        elif isinstance(event, Message):
            shown = await event.answer(text, reply_markup=buttons)
        else:
            from relay.bot_ui import edit_callback_message

            await edit_callback_message(event, text, buttons)
            shown = event.message
        if bot_menu and isinstance(shown, Message):
            tracked = bot_menu.messages.get(f"{shown.chat.id}:{shown.message_id}")
            if tracked and tracked["section"].startswith("content_"):
                tracked["actor_id"] = actor(event)
                bot_menu._save()

    async def permitted(
        event: Message | CallbackQuery, task_id: int | None = None, *, admin: bool = False
    ) -> bool:
        decision = await authorizer.can_manage(actor(event), task_id)
        if admin and not is_admin(event):
            reason = "此功能仅管理员可操作。"
        elif not decision.allowed:
            reason = decision.reason
        else:
            return True
        if isinstance(event, CallbackQuery):
            await event.answer(reason, show_alert=True)
        else:
            await show(event, reason, markup([("🔐 查看我的授权", "ref:authorization")]))
        return False

    async def tasks_for(event: Message | CallbackQuery) -> list[RelayTask]:
        if is_admin(event):
            async with database.session() as session:
                return list(await session.scalars(select(RelayTask).order_by(RelayTask.id.desc())))
        return await authorizer.list_owned_tasks(actor(event))

    async def refresh(task_id: int) -> None:
        from relay.bot_ui import refresh_if_running

        await refresh_if_running(database, supervisor, task_id)
        if bot_menu:
            await bot_menu.synchronize(task_id=task_id)

    async def pick_content(event: Message | CallbackQuery, section: str, offset: int = 0) -> None:
        tasks = await tasks_for(event)
        rows = [
            [
                (
                    f"#{task.id} {task.source_title[:16]} → {task.target_title[:16]}",
                    f"ref:content:{section}:{task.id}",
                )
            ]
            for task in tasks[offset : offset + 10]
        ]
        navigation = []
        if offset:
            navigation.append(("上一页", f"ref:pick:{section}:{max(0, offset - 10)}"))
        if offset + 10 < len(tasks):
            navigation.append(("下一页", f"ref:pick:{section}:{offset + 10}"))
        if navigation:
            rows.append(navigation)
        rows.append([("➕ 创建独立绑定", "home:add" if is_admin(event) else "ref:add")])
        await show(
            event,
            "请选择要设置的独立来源 → 接收频道绑定。\n"
            "同一接收频道的不同来源分别设置，不会误改其他绑定。"
            if tasks
            else "还没有独立绑定，请先创建任务。",
            markup(*rows),
        )

    async def content_page(
        event: Any, section: str, task_id: int, offset: int = 0, *, notice: str = ""
    ) -> None:
        if not await permitted(event, task_id):
            return
        async with database.session() as session:
            task = await session.get(RelayTask, task_id)
            policy = await load_content_settings(session, task_id)
        if task is None:
            await show(event, "任务不存在。")
            return
        title = dict(REPLY_BUTTONS).get(section, "✍️ 关键词替换")
        lines = ([notice, ""] if notice else []) + [
            f"{title} · 任务 #{task_id}",
            f"{task.source_title} → {task.target_title}",
            "",
        ]
        rows: list[list[tuple[str, str]]] = []
        if section in {"blocked", "trigger"}:
            field = "blocked_words" if section == "blocked" else "trigger_words"
            mode = "block" if section == "blocked" else "trigger"
            active = policy["filter_mode"] == mode
            lines.extend(
                [
                    f"当前：{'开启' if active else '关闭'}；匹配："
                    f"{'忽略大小写' if policy['ignore_case'] else '区分大小写'}",
                    "屏蔽模式与触发模式互斥；开启一个会切换掉另一个。",
                    "词语按原始正文和媒体说明匹配，相册按整组判断。",
                ]
            )
            offset = min(max(0, offset), max(0, (len(policy[field]) - 1) // 10 * 10))
            for index, word in enumerate(policy[field][offset : offset + 10], start=offset):
                lines.append(f"{index + 1}. {word}")
                rows.append(
                    [
                        (
                            f"删除 {word[:25]}",
                            f"ref:worddel:{section}:{task_id}:{index}:{item_signature(word)}",
                        )
                    ]
                )
            rows.extend(
                [
                    [("➕ 新增词语", f"ref:input:{section}:{task_id}")],
                    [
                        (
                            "关闭" if active else "开启",
                            f"ref:filter:{task_id}:{'off' if active else mode}",
                        )
                    ],
                    [("切换大小写匹配", f"ref:case:{section}:{task_id}")],
                ]
            )
        elif section == "links":
            lines.extend(
                [
                    f"当前：{'开启' if policy['block_links'] else '关闭'}",
                    "开启后含非 Telegram 网页链接或隐藏超链接的原帖整批跳过；"
                    "Telegram 链接保留。自己的后缀链接不用于判断原帖。",
                ]
            )
            rows.append(
                [
                    (
                        "关闭链接屏蔽" if policy["block_links"] else "开启链接屏蔽",
                        f"ref:links:{task_id}",
                    )
                ]
            )
        elif section == "mentions":
            enabled = policy.get("remove_mentions", False)
            lines.extend(
                [
                    f"当前：{'开启' if enabled else '关闭'}",
                    "开启后删除原帖中的 @用户名及点名用户文字；"
                    "邮箱、链接地址及自己的后缀文案保留。",
                ]
            )
            rows.append([("关闭删@用户" if enabled else "开启删@用户", f"ref:mentions:{task_id}")])
        elif section == "lines":
            lines.append("删除含指定关键词的整行，再在原位置插入替换内容；替换为空表示只删行。")
            offset = min(max(0, offset), max(0, (len(policy["line_rules"]) - 1) // 10 * 10))
            for index, rule in enumerate(policy["line_rules"][offset : offset + 10], start=offset):
                lines.append(
                    f"{index + 1}. {rule['pattern']} → {rule['replacement'] or '（删除整行）'}"
                    f" {'启用' if rule.get('enabled', True) else '停用'}"
                )
                rows.append(
                    [
                        (
                            f"删除规则 {index + 1}",
                            f"ref:linedel:{task_id}:{index}:{item_signature(rule)}",
                        ),
                        (
                            "停用" if rule.get("enabled", True) else "启用",
                            f"ref:linetoggle:{task_id}:{index}:{item_signature(rule)}",
                        ),
                    ]
                )
            rows.append([("➕ 新增删行替换", f"ref:input:lines:{task_id}")])
        elif section == "suffix":
            lines.extend(
                [
                    f"当前：{'开启' if policy['suffix_enabled'] else '关闭'}",
                    "当前文案：",
                    policy["suffix_text"] or "（未设置）",
                    "相册只追加一次；支持保留发送文案的加粗、链接和自定义表情。",
                    '也可发送 HTML：<b>关注我们</b> <a href="https://example.com">网站</a>。',
                ]
            )
            rows.extend(
                [
                    [("✏️ 修改后缀文案", f"ref:input:suffix:{task_id}")],
                    [
                        (
                            "关闭后缀" if policy["suffix_enabled"] else "开启后缀",
                            f"ref:suffixswitch:{task_id}",
                        )
                    ],
                    [("🗑 删除后缀文案", f"ref:suffixdelete:{task_id}")],
                ]
            )
        if section in {"blocked", "trigger", "lines"}:
            count = len(
                policy["line_rules"]
                if section == "lines"
                else policy["blocked_words" if section == "blocked" else "trigger_words"]
            )
            navigation = []
            if offset:
                navigation.append(
                    ("上一页", f"ref:content:{section}:{task_id}:{max(0, offset - 10)}")
                )
            if offset + 10 < count:
                navigation.append(("下一页", f"ref:content:{section}:{task_id}:{offset + 10}"))
            if navigation:
                rows.append(navigation)
            lines.append(f"共 {count} 条；每页 10 条。")
        rows.append([("⬅️ 返回绑定", f"ref:card:{task_id}")])
        await show(event, "\n".join(lines), markup(*rows))

    async def grant_page(event: Message | CallbackQuery) -> None:
        if is_admin(event):
            grants = await authorizer.list_grants()
            rows = [
                [
                    (
                        f"{item['label']} · {item['user_id']} · {item['status']}",
                        f"ref:grant:{item['user_id']}",
                    )
                ]
                for item in grants[:40]
            ]
            rows.append([("➕ 新增或修改授权", "ref:grantedit:0")])
            await show(
                event,
                "🔐 授权管理\n按用户限制任务数量、每日成功帖子和有效期。\n"
                "0 表示不限；相册按帖子计数。",
                markup(*rows),
            )
        else:
            grant = await authorizer.get_grant(actor(event))
            if not grant:
                await show(event, "尚未获得授权，请联系管理员。")
                return
            await show(event, grant_text(grant))

    def grant_text(item: dict[str, Any]) -> str:
        return (
            f"🔐 {item['label']} · 用户 {item['user_id']}\n"
            f"状态：{'有效' if item['active'] else item['reason']}\n"
            f"有效期：{item['expires_at'] or '不限'}\n"
            f"任务：{item['task_count']} / {item['max_tasks'] or '不限'}\n"
            f"今日成功帖子：{item['used_today']} / {item['daily_post_limit'] or '不限'}\n"
            f"发送中预占：{item['reserved_today']}\n配额日期按北京时间计算。"
        )

    async def directory(
        event: Message | CallbackQuery, section: str, offset: int = 0, *, notice: str = ""
    ) -> None:
        if not await permitted(event):
            return
        tasks = await tasks_for(event)
        selected = tasks[offset : offset + 8]
        rows = []
        for task in selected:
            rows.append(
                [
                    (
                        f"#{task.id} {task.source_title[:17]} → {task.target_title[:17]}",
                        f"ref:card:{task.id}",
                    )
                ]
            )
            if section == "receivers":
                rows.append(task_actions(task))
        navigation = []
        if offset:
            navigation.append(("上一页", f"ref:directory:{section}:{max(0, offset - 8)}"))
        if offset + 8 < len(tasks):
            navigation.append(("下一页", f"ref:directory:{section}:{offset + 8}"))
        if navigation:
            rows.append(navigation)
        rows.append([("➕ 添加独立绑定", "home:add" if is_admin(event) else "ref:add")])
        title = "🔎 来源频道" if section == "sources" else "📩 接收频道"
        text = (notice + "\n\n" if notice else "") + f"{title} · {len(tasks)} 个独立绑定\n"
        text += "每一项只有一个来源和一个接收频道；删除、换词、开关都只作用于这一项。\n"
        if not tasks:
            text += "暂无绑定。"
        await show(event, text, markup(*rows))

    def task_actions(task: RelayTask) -> list[tuple[str, str]]:
        task_id = task.id
        return [
            (
                "➖ 删除",
                f"ref:confirm:delete:{task_id}",
            ),
            ("🔗 绑定", f"ref:binding:{task_id}"),
            ("🔀 换词", f"ref:text:{task_id}"),
            (
                "⏸ 停止转发" if not task.paused else "✅ 开始转发",
                f"ref:confirm:{'pause' if not task.paused else 'resume'}:{task_id}",
            ),
        ]

    async def card(event: Message | CallbackQuery, task_id: int, *, notice: str = "") -> None:
        from relay.bot_ui import mode_label, pacing_summary
        from relay.pacing import pacing_from_live_task, pacing_from_task

        if not await permitted(event, task_id):
            return
        async with database.session() as session:
            task = await session.get(RelayTask, task_id)
        if task is None:
            await show(event, "任务不存在。")
            return
        admin = is_admin(event)
        await show(
            event,
            (notice + "\n\n" if notice else "")
            + f"📩 独立频道绑定 #{task.id}\n{task.source_title} → {task.target_title}\n"
            f"状态：{'暂停' if task.paused else task.status.value}\n"
            f"搬运模式：{mode_label(task.relay_mode)}\n"
            f"历史频率：{pacing_summary(pacing_from_task(task))}\n"
            f"实时频率：{pacing_summary(pacing_from_live_task(task))}\n"
            f"今日成功：{task.today_success_count} 帖\n"
            "设置只影响这条来源 → 接收关系。",
            markup(
                task_actions(task),
                [("🔎 检查权限", f"ref:permissions:{task_id}")],
                [
                    ("⛔ 删行替换", f"ref:content:lines:{task_id}"),
                    ("🚫 屏蔽词语", f"ref:content:blocked:{task_id}"),
                ],
                [
                    ("⭕ 触发词语", f"ref:content:trigger:{task_id}"),
                    ("🔗 屏蔽链接", f"ref:content:links:{task_id}"),
                ],
                [("📝 后缀文案", f"ref:content:suffix:{task_id}")],
                [("🗑 删@用户", f"ref:content:mentions:{task_id}")],
                [("🚚 搬运模式", f"ref:mode:{task_id}"), ("🔔 通知设置", f"ref:notify:{task_id}")],
                *(
                    [
                        [
                            ("⏱ 历史频率", f"task:pacing:{task_id}"),
                            ("⏱ 实时频率", f"task:live_pacing:{task_id}"),
                        ],
                        [
                            ("⚙️ 全部任务设置", f"task:settings:{task_id}"),
                            ("📊 状态与记录", f"task:view:{task_id}"),
                        ],
                    ]
                    if admin
                    else []
                ),
                [("⬅️ 接收频道", "ref:directory:receivers:0")],
            ),
        )

    async def binding_details(
        task_id: int, *, admin: bool
    ) -> tuple[str, InlineKeyboardMarkup | None]:
        async with database.session() as session:
            task = await session.get(RelayTask, task_id)
        if task is None:
            return "这条独立绑定已删除。", None
        return (
            f"🔗 频道绑定 #{task.id}\n"
            f"来源：{task.source_title}\n来源 ID：{task.source_chat_id}\n"
            f"接收：{task.target_title}\n接收 ID：{task.target_chat_id}\n\n"
            "当前来源 → 接收绑定已存在。\n"
            "要搬运到其他频道，请新建一条独立绑定；当前绑定和内容规则会保留。",
            markup(
                [("➕ 新建独立绑定", "home:add" if admin else "ref:add")],
                [("⬅️ 返回当前绑定", f"ref:card:{task_id}")],
                [("📩 接收频道目录", "ref:directory:receivers:0")],
                [("🔎 检查权限", f"ref:permissions:{task_id}")],
                [("🔘 主菜单", "ref:menu")],
            ),
        )

    async def binding_page(event: Message | CallbackQuery, task_id: int) -> None:
        if not await permitted(event, task_id):
            return
        text, buttons = await binding_details(task_id, admin=is_admin(event))
        await show(event, text, buttons)

    async def text_page(event: Message | CallbackQuery, task_id: int, *, notice: str = "") -> None:
        if not await permitted(event, task_id):
            return
        async with database.session() as session:
            rules = list(
                await session.scalars(
                    select(TextRule).where(TextRule.task_id == task_id).order_by(TextRule.priority)
                )
            )
        rows = [
            [
                (
                    (item.replacement or "（删除匹配内容）")[:28],
                    f"ref:textview:{task_id}:{item.id}",
                ),
                ("❌ 删除", f"ref:textdelete:{task_id}:{item.id}"),
            ]
            for item in rules
        ]
        rows.extend(
            [
                [("➕ 新增替换词", f"ref:input:text:{task_id}")],
                [("⬅️ 返回绑定", f"ref:card:{task_id}")],
            ]
        )
        if is_admin(event):
            rows.insert(-1, [("🧰 高级规则：普通/正则与预览", f"task:text:{task_id}")])
        await show(
            event,
            (notice + "\n\n" if notice else "")
            + "🔀 替换词列表\n"
            + "\n".join(f"{item.pattern} → {item.replacement or '（删除）'}" for item in rules),
            markup(*rows),
        )

    async def login_page(event: Message | CallbackQuery) -> None:
        if not await permitted(event, admin=True):
            return
        if bot_login is None:
            from relay.bot_login import BotLoginCoordinator

            coordinator = BotLoginCoordinator(settings, account_login, bot_menu)
        else:
            coordinator = bot_login
        await coordinator.begin(event)

    async def account_delete_page(event: Message | CallbackQuery) -> None:
        if not await permitted(event, admin=True):
            return
        if account_login is None:
            await show(event, "账号服务未连接。")
            return
        if accounts_manager is None:
            from relay.bot_accounts import BotAccountManager

            manager = BotAccountManager(settings, database, account_login)
        else:
            manager = accounts_manager
        await manager.show(event)

    async def navigate(event: Message | CallbackQuery, action: str) -> None:
        if action == "profile":
            owned = await authorizer.list_owned_tasks(actor(event))
            text = f"👤 个人中心\n你的 Telegram ID：{actor(event)}\n"
            if is_admin(event):
                text += f"身份：管理员，商业授权和搬运配额豁免。\n自己创建的绑定：{len(owned)} 个。"
            else:
                grant = await authorizer.get_grant(actor(event))
                text += grant_text(grant) if grant else "尚未授权，请联系管理员。"
            rows = [[("📩 我的绑定", "ref:directory:receivers:0")]]
            if is_admin(event):
                rows.append([("👤 账号与权限", "home:accounts"), ("⚙️ 设置中心", "home:config")])
                rows.append([("🔐 授权管理", "ref:authorization")])
            await show(event, text, markup(*rows))
            return
        if action == "guide":
            title, detail = HELP_TOPICS["reference"]
            rows = [[("➕ 创建独立绑定", "home:add" if is_admin(event) else "ref:add")]]
            if is_admin(event):
                rows.append([("查看原完整帮助目录", "home:help")])
            await show(event, title + "\n\n" + detail, markup(*rows))
            return
        if action == "authorization":
            await grant_page(event)
            return
        if not await permitted(event):
            return
        if action == "login":
            await login_page(event)
        elif action == "delete_account":
            await account_delete_page(event)
        elif action in {"sources", "receivers"}:
            if is_admin(event) and channels_manager is not None:
                await channels_manager.show(event, "source" if action == "sources" else "receiver")
            else:
                await directory(event, action)
        else:
            await pick_content(event, action)

    @router.message(PersistentAction(bot_menu))
    async def persistent_navigation(
        message: Message, state: FSMContext, reference_action: str
    ) -> None:
        await state.clear()
        await navigate(message, reference_action)

    @router.message(
        NonAdministrator(settings.admin_user_ids),
        Command("start", "settings", "tasks", "help", "cancel", "add", "notify_here"),
    )
    async def owner_commands(message: Message, state: FSMContext) -> None:
        await state.clear()
        name = (message.text or "").split()[0].split("@")[0][1:]
        if name == "start":
            await message.answer(
                "频道搬运管理\n点击菜单按钮，查看自己的绑定并设置内容。",
                reply_markup=(
                    group_keyboard(admin=False, bot_menu=bot_menu)
                    if message.chat.type in {"group", "supergroup"}
                    else reference_keyboard(admin=False)
                ),
            )
            await grant_page(message)
        elif not await permitted(message):
            return
        elif name == "add":
            await begin_owned_add(message, state)
        elif name == "notify_here":
            parts = (message.text or "").split()
            if (
                message.chat.type not in {"group", "supergroup"}
                or len(parts) != 2
                or not parts[1].isdigit()
            ):
                await show(
                    message,
                    "请在通知群里打开自己的绑定，进入通知设置后点击“绑定当前群”。",
                    markup([("📩 查看我的绑定", "ref:directory:receivers:0")]),
                )
                return
            task_id = int(parts[1])
            if not await permitted(message, task_id):
                return
            async with database.session() as session:
                setting = await session.get(NotificationSetting, task_id)
                if setting is None:
                    await show(
                        message,
                        "任务通知配置尚未建立，请返回绑定查看当前状态。",
                        markup([("查看绑定", f"ref:card:{task_id}")]),
                    )
                    return
                setting.channel_id = message.chat.id
                setting.message_thread_id = message.message_thread_id
                setting.mode = NotificationMode.BOTH
            await show(
                message,
                f"✅ 任务 #{task_id} 已绑定本群通知。\n可继续修改通知项目或查看绑定。",
                markup(
                    [("🔔 通知设置", f"ref:notify:{task_id}")],
                    [("⚙️ 查看绑定", f"ref:card:{task_id}")],
                ),
            )
        elif name == "help":
            await show(
                message,
                "先添加独立绑定，再从接收频道进入换词、删行、屏蔽、触发或后缀。"
                "屏蔽词与触发词互斥。点击页面里的取消或主菜单按钮可退出输入。",
            )
        else:
            await directory(message, "receivers")

    async def begin_owned_add(event: Message | CallbackQuery, state: FSMContext) -> None:
        if not await permitted(event):
            return
        if not getattr(gateway, "has_reader", True):
            await show(event, "搬运账号尚未准备好，请联系管理员。")
            return
        await state.set_state(ReferenceInput.source)
        await show(
            event,
            "创建独立绑定 · 1/3\n请发送来源频道起始帖子链接。",
            markup([("取消创建", "ref:directory:receivers:0")]),
        )

    @router.message(NonAdministrator(settings.admin_user_ids), F.text.startswith("/"))
    async def owner_unknown_command(message: Message, state: FSMContext) -> None:
        await state.clear()
        if await permitted(message):
            await message.answer(
                "入口未识别，请点击主菜单按钮选择功能。",
                reply_markup=markup([("🔘 主菜单", "ref:menu")]),
            )

    @router.callback_query(F.data.startswith("ref:"))
    async def reference_callback(callback: CallbackQuery, state: FSMContext) -> None:
        parts = (callback.data or "").split(":")
        action = parts[1] if len(parts) > 1 else ""
        # The creation mode picker alone consumes the existing source draft. Every other
        # reference action leaves the previous editor or starts a new state explicitly.
        if action != "createmode":
            await state.clear()
        try:
            if action == "menu":
                if not await permitted(callback):
                    return
                if callback.message and callback.message.chat.type in {"group", "supergroup"}:
                    await show(
                        callback,
                        "🔘 频道搬运菜单\n点击功能，再选择频道或独立绑定。",
                        group_keyboard(admin=is_admin(callback), bot_menu=bot_menu),
                    )
                else:
                    await callback.message.answer(  # type: ignore[union-attr]
                        "🔘 请选择下方菜单按钮。",
                        reply_markup=reference_keyboard(admin=is_admin(callback)),
                    )
            elif action == "nav":
                if len(parts) != 3 or parts[2] not in {key for key, _ in REPLY_BUTTONS}:
                    raise ValueError("菜单功能不存在")
                await navigate(callback, parts[2])
            elif action == "permissions":
                task_id = int(parts[2])
                if not await permitted(callback, task_id):
                    return
                result = await check_task_permissions(database, gateway, task_id)
                await show(
                    callback,
                    f"🔎 绑定 #{task_id} · 权限检查\n{result['source']} → {result['target']}\n\n"
                    + ("✅ 来源可读取" if result["source_readable"] else "❌ 来源不可读取")
                    + "\n"
                    + (
                        "✅ 接收可发文字"
                        if result["target_can_send_messages"]
                        else "❌ 接收缺少文字权限"
                    )
                    + "\n"
                    + (
                        "✅ 接收可发媒体"
                        if result["target_can_send_media"]
                        else "❌ 接收缺少媒体权限"
                    )
                    + f"\n\n{result['message']}",
                    markup(
                        [("重新检查", f"ref:permissions:{task_id}")],
                        [("⚙️ 返回绑定设置", f"ref:card:{task_id}")],
                    ),
                )
            elif action == "authorization":
                await grant_page(callback)
            elif action == "grant":
                if not await permitted(callback, admin=True):
                    return
                item = await authorizer.get_grant(int(parts[2]))
                if item:
                    await show(
                        callback,
                        grant_text(item),
                        markup(
                            [("✏️ 修改授权", f"ref:grantedit:{item['user_id']}")],
                            [
                                (
                                    "停用" if item["enabled"] else "启用",
                                    f"ref:granttoggle:{item['user_id']}",
                                )
                            ],
                        ),
                    )
            elif action == "granttoggle":
                if not await permitted(callback, admin=True):
                    return
                item = await authorizer.get_grant(int(parts[2]))
                if item:
                    saved = await authorizer.save_grant({**item, "enabled": not item["enabled"]})
                    if not saved["active"]:
                        for task in await authorizer.list_owned_tasks(saved["user_id"]):
                            if not task.paused:
                                await supervisor.pause_task(task.id)
                await grant_page(callback)
            elif action == "grantedit":
                if not await permitted(callback, admin=True):
                    return
                await state.set_state(ReferenceInput.grant)
                await show(
                    callback,
                    "发送：用户ID 名称 最大任务数 每日帖子数 有效期\n"
                    "例如：123456 客户甲 5 1000 2026-12-31\n0 表示不限；有效期 - 表示不限。"
                    "重新填写同一用户会更新授权并启用。点击“取消修改”可退出。",
                    markup([("取消修改", "ref:authorization")]),
                )
            elif action == "directory":
                if is_admin(callback) and channels_manager is not None:
                    await channels_manager.show(
                        callback, "source" if parts[2] == "sources" else "receiver", int(parts[3])
                    )
                else:
                    await directory(callback, parts[2], int(parts[3]))
            elif action == "login":
                await login_page(callback)
            elif action == "pick":
                if await permitted(callback):
                    await pick_content(callback, parts[2], int(parts[3]))
            elif action == "card":
                await card(callback, int(parts[2]))
            elif action == "binding":
                await binding_page(callback, int(parts[2]))
            elif action in {
                "mode",
                "modeset",
                "modeconfirm",
                "notify",
                "notifytoggle",
                "notifymode",
                "notifybind",
                "notifybindok",
            }:
                task_id = int(parts[2])
                if not await permitted(callback, task_id):
                    return
                if action == "mode":
                    from relay.bot_ui import mode_label

                    async with database.session() as session:
                        task = await session.get(RelayTask, task_id)
                    if task is None:
                        raise ValueError("这条独立绑定已删除，请重新打开频道列表。")
                    await show(
                        callback,
                        f"任务 #{task_id} 搬运模式\n当前：{mode_label(task.relay_mode)}\n"
                        "历史 + 实时：补齐旧帖后持续同步新帖。\n"
                        "仅历史：搬完本次历史范围后停止。\n"
                        "仅实时：确认后跳过未搬旧帖，从当前最新帖子开始。\n"
                        "修改模式保持当前开关；暂停的绑定需要另点开始转发。",
                        markup(
                            [("历史 + 实时", f"ref:modeset:{task_id}:history_and_live")],
                            [("仅历史", f"ref:modeset:{task_id}:history_only")],
                            [("仅实时（确认跳过旧帖）", f"ref:modeset:{task_id}:live_only")],
                            [("⬅️ 返回绑定", f"ref:card:{task_id}")],
                        ),
                    )
                elif action in {"modeset", "modeconfirm"}:
                    from relay.task_settings import change_relay_mode

                    if not getattr(gateway, "has_reader", True):
                        await show(
                            callback,
                            "请先登录搬运账号，再切换搬运模式。",
                            markup(
                                [("🟢 登录搬运账号", "ref:login")],
                                [("返回任务", f"ref:card:{task_id}")],
                            ),
                        )
                        await callback.answer()
                        return
                    mode = RelayMode(parts[3])
                    if action == "modeconfirm" and mode is not RelayMode.LIVE_ONLY:
                        raise ValueError("确认选项已失效，请重新选择搬运模式。")
                    if action == "modeset" and mode is RelayMode.LIVE_ONLY:
                        await show(
                            callback,
                            f"任务 #{task_id} · 确认跳过旧帖？\n"
                            "切换后以来源当前最新帖子为新基线，之前尚未发送的帖子会跳过；"
                            "已成功帖子保留。想继续补搬旧帖，请取消并选择“历史 + 实时”。\n"
                            "确认只修改这条绑定的模式，暂停状态保留。",
                            markup(
                                [
                                    (
                                        "确认跳过旧帖，从现在仅实时",
                                        f"ref:modeconfirm:{task_id}:live_only",
                                    )
                                ],
                                [("取消，返回模式选择", f"ref:mode:{task_id}")],
                            ),
                        )
                        await callback.answer()
                        return
                    try:
                        await change_relay_mode(database, gateway, supervisor, task_id, mode)
                    except Exception:
                        await card(
                            callback,
                            task_id,
                            notice="❌ 搬运模式修改未完成。请检查搬运账号连接，"
                            "以当前模式和暂停状态为准，再点击搬运模式重试。",
                        )
                        await callback.answer(
                            "模式修改未完成，请查看当前状态后重试。", show_alert=True
                        )
                        return
                    await card(callback, task_id, notice="✅ 已保存搬运模式，当前转发开关保留。")
                else:
                    async with database.session() as session:
                        setting = await session.get(NotificationSetting, task_id)
                        if setting is None:
                            raise ValueError("任务通知配置尚未建立。")
                        if action == "notifytoggle":
                            field = parts[3]
                            if field not in NOTIFICATION_LABELS:
                                raise ValueError("通知选项无效")
                            setattr(setting, field, not getattr(setting, field))
                        elif action == "notifymode":
                            setting.mode = NotificationMode(parts[3])
                        elif action in {"notifybind", "notifybindok"}:
                            current = callback.message
                            if not isinstance(current, Message) or current.chat.type not in {
                                "group",
                                "supergroup",
                            }:
                                raise ValueError("请在通知群内打开此任务的通知设置，再点击绑定本群")
                            if action == "notifybind":
                                group_name = current.chat.title or str(current.chat.id)
                                await show(
                                    callback,
                                    f"将任务 #{task_id} 的通知发送到本群“{group_name}”？\n"
                                    "确认后同时保留管理员私聊通知，其他任务的通知群不变。",
                                    markup(
                                        [("确认绑定本群", f"ref:notifybindok:{task_id}")],
                                        [("取消", f"ref:notify:{task_id}")],
                                    ),
                                )
                                await callback.answer()
                                return
                            setting.channel_id = current.chat.id
                            setting.message_thread_id = current.message_thread_id
                            setting.mode = NotificationMode.BOTH
                        mode_names = {
                            "private": "管理员私聊",
                            "channel": "群/频道",
                            "both": "私聊与群",
                        }
                        lines = [
                            f"🔔 任务 #{task_id} 通知",
                            f"通知群：{setting.channel_id or '未绑定'}",
                            f"发送方式：{mode_names[setting.mode.value]}",
                            "在通知群打开此页面，点击“绑定本群通知”，无需输入命令或群 ID。",
                        ]
                        rows = [
                            [
                                (
                                    f"{'✅' if getattr(setting, field) else '▫️'} {label}",
                                    f"ref:notifytoggle:{task_id}:{field}",
                                )
                            ]
                            for field, label in NOTIFICATION_LABELS.items()
                        ]
                        rows.append([("⬅️ 返回绑定", f"ref:card:{task_id}")])
                        rows.insert(
                            0,
                            [
                                ("私聊", f"ref:notifymode:{task_id}:private"),
                                ("群/频道", f"ref:notifymode:{task_id}:channel"),
                                ("两者", f"ref:notifymode:{task_id}:both"),
                            ],
                        )
                        if callback.message and callback.message.chat.type in {
                            "group",
                            "supergroup",
                        }:
                            rows.insert(0, [("🔗 绑定本群通知", f"ref:notifybind:{task_id}")])
                    await show(callback, "\n".join(lines), markup(*rows))
            elif action == "content":
                await content_page(
                    callback, parts[2], int(parts[3]), int(parts[4]) if len(parts) > 4 else 0
                )
            elif action == "input":
                task_id = int(parts[3])
                if not await permitted(callback, task_id):
                    return
                await state.set_state(ReferenceInput.content)
                await state.set_data({"section": parts[2], "task_id": task_id})
                prompts = {
                    "blocked": "每行输入一个屏蔽词；命中原帖时整帖跳过。",
                    "trigger": "每行输入一个触发词；仅匹配这些词的原帖搬运。",
                    "lines": "发送：匹配词 -> 替换文案\n只删除整行：匹配词 -> -",
                    "suffix": "请直接发送完整后缀文案，保留链接和文字格式。",
                    "text": "发送：原词 -> 替换词\n替换为空：原词 -> -",
                }
                await show(
                    callback,
                    prompts[parts[2]] + "\n点击取消可退出当前编辑。",
                    markup([("取消修改", f"ref:content:{parts[2]}:{task_id}")]),
                )
            elif action in {
                "worddel",
                "linedel",
                "linetoggle",
                "filter",
                "case",
                "links",
                "mentions",
                "suffixswitch",
                "suffixdelete",
            }:
                section = (
                    parts[2]
                    if action in {"worddel", "case"}
                    else {
                        "linedel": "lines",
                        "linetoggle": "lines",
                        "filter": "blocked",
                        "links": "links",
                        "mentions": "mentions",
                        "suffixswitch": "suffix",
                        "suffixdelete": "suffix",
                    }[action]
                )
                if action == "filter" and parts[3] == "trigger":
                    section = "trigger"
                task_id = int(parts[3] if action in {"worddel", "case"} else parts[2])
                if not await permitted(callback, task_id):
                    return
                async with database.session() as session:
                    policy = await load_content_settings(session, task_id)
                    patch: dict[str, Any] = {}
                    if action == "worddel":
                        field = "blocked_words" if section == "blocked" else "trigger_words"
                        words = list(policy[field])
                        if len(parts) != 6 or item_signature(words[int(parts[4])]) != parts[5]:
                            raise ValueError("词语列表已变化，请重新打开再删除。")
                        words.pop(int(parts[4]))
                        patch[field] = words
                        if (
                            field == "trigger_words"
                            and not words
                            and policy["filter_mode"] == "trigger"
                        ):
                            patch["filter_mode"] = "off"
                    elif action in {"linedel", "linetoggle"}:
                        rules = list(policy["line_rules"])
                        if len(parts) != 5 or item_signature(rules[int(parts[3])]) != parts[4]:
                            raise ValueError("删行规则已变化，请重新打开再删除。")
                        if action == "linetoggle":
                            index = int(parts[3])
                            rules[index] = {
                                **rules[index],
                                "enabled": not rules[index].get("enabled", True),
                            }
                        else:
                            rules.pop(int(parts[3]))
                        patch["line_rules"] = rules
                    elif action == "filter":
                        patch["filter_mode"] = parts[3]
                    elif action == "case":
                        patch["ignore_case"] = not policy["ignore_case"]
                    elif action == "links":
                        patch["block_links"] = not policy["block_links"]
                    elif action == "mentions":
                        patch["remove_mentions"] = not policy.get("remove_mentions", False)
                    elif action == "suffixswitch":
                        patch["suffix_enabled"] = not policy["suffix_enabled"]
                    else:
                        patch.update(suffix_text="", suffix_entities=[], suffix_enabled=False)
                    await save_content_settings(session, task_id, patch)
                await refresh(task_id)
                await content_page(callback, section, task_id)
            elif action == "text":
                task_id = int(parts[2])
                await text_page(callback, task_id)
            elif action == "textview":
                task_id = int(parts[2])
                if not await permitted(callback, task_id):
                    return
                async with database.session() as session:
                    item = await session.get(TextRule, int(parts[3]))
                if item is None or item.task_id != task_id:
                    raise ValueError("替换词已不存在。")
                await show(
                    callback,
                    f"原词：{item.pattern}\n替换词：{item.replacement or '（删除）'}",
                    markup(
                        [("❌ 删除", f"ref:textdelete:{task_id}:{item.id}")],
                        [("⬅️ 返回替换词列表", f"ref:text:{task_id}")],
                    ),
                )
            elif action == "textdelete":
                task_id = int(parts[2])
                if not await permitted(callback, task_id):
                    return
                async with database.session() as session:
                    await session.execute(
                        delete(TextRule).where(
                            TextRule.task_id == task_id, TextRule.id == int(parts[3])
                        )
                    )
                await refresh(task_id)
                await text_page(callback, task_id)
            elif action in {"confirm", "apply"}:
                operation, task_id = parts[2], int(parts[3])
                if not await permitted(callback, task_id):
                    return
                if operation not in {"pause", "resume", "delete"}:
                    raise ValueError("操作无效")
                if action == "confirm":
                    label = {
                        "delete": "删除独立绑定及记录",
                        "pause": "暂停搬运",
                        "resume": "继续搬运",
                    }[operation]
                    await show(
                        callback,
                        f"确认{label} #{task_id}？",
                        markup(
                            [
                                ("确认", f"ref:apply:{operation}:{task_id}"),
                                ("取消", f"ref:card:{task_id}"),
                            ]
                        ),
                    )
                else:
                    if operation == "resume":
                        if not getattr(gateway, "has_reader", True):
                            await show(
                                callback,
                                "请先登录搬运账号，再开始或恢复任务。",
                                markup(
                                    [("🟢 登录搬运账号", "ref:login")],
                                    [("返回任务", f"ref:card:{task_id}")],
                                ),
                            )
                            await callback.answer()
                            return
                        await supervisor.resume_task(task_id)
                    elif operation == "pause":
                        await supervisor.pause_task(task_id)
                    else:
                        async with database.session() as session:
                            task = await session.get(RelayTask, task_id)
                            receiver_id = (
                                await session.scalar(
                                    select(ChannelCatalogEntry.id).where(
                                        ChannelCatalogEntry.kind == "receiver",
                                        ChannelCatalogEntry.chat_id == task.target_chat_id,
                                    )
                                )
                                if task and is_admin(callback) and channels_manager is not None
                                else None
                            )
                        await supervisor.pause_task(task_id, persist=False)
                        async with database.session() as session:
                            await session.execute(delete(RelayTask).where(RelayTask.id == task_id))
                    if operation == "delete":
                        notice = f"✅ 独立绑定 #{task_id} 已删除，频道记录保留。"
                        if receiver_id:
                            await show(
                                callback,
                                notice
                                + "\n其他独立绑定不受影响，可继续管理接收频道或重新绑定来源。",
                                markup(
                                    [("📩 返回当前接收频道", f"ch:view:{receiver_id}")],
                                    [("🔗 重新绑定来源", f"ch:pick:{receiver_id}:0")],
                                    [("⬅️ 接收频道列表", "ch:list:receiver:0")],
                                ),
                            )
                        else:
                            await directory(callback, "receivers", notice=notice)
                    else:
                        await card(
                            callback,
                            task_id,
                            notice="✅ 已暂停搬运" if operation == "pause" else "✅ 已开始搬运",
                        )
            elif action in {"accountpreview", "accountdelete"}:
                if not await permitted(callback, admin=True):
                    return
                from relay.authorization_admin import delete_managed_account

                result = await delete_managed_account(
                    database, supervisor, account_login, parts[2], confirm=action == "accountdelete"
                )
                if action == "accountpreview":
                    preview = result["preview"]
                    if not preview["allowed"]:
                        await show(
                            callback,
                            f"这个账号不能删除：{preview['reason']}",
                            markup([("⬅️ 搬运账号", "acct:list:0")]),
                        )
                        await callback.answer()
                        return
                    await show(
                        callback,
                        f"删除账号：{preview['label']}\n{preview['message']}\n"
                        + "\n".join(
                            f"#{item['id']} {item['source']} → {item['target']}"
                            for item in preview["tasks"]
                        ),
                        markup(
                            [("确认删除账号并暂停受影响任务", f"ref:accountdelete:{parts[2]}")],
                            [("取消，返回账号", f"acct:view:{parts[2]}")],
                        ),
                    )
                else:
                    await show(
                        callback,
                        "✅ 账号已删除，受影响任务已暂停。\n"
                        "下一步：检查其他搬运账号权限，再到绑定设置中手动恢复任务。",
                        markup(
                            [("👤 搬运账号", "acct:list:0"), ("🟢 登录新账号", "ref:login")],
                            [("📩 接收频道与绑定", "ref:directory:receivers:0")],
                        ),
                    )
            elif action == "add":
                await begin_owned_add(callback, state)
            elif action == "createmode":
                if not await permitted(callback):
                    return
                data = await state.get_data()
                if "source" not in data:
                    raise ValueError("请先发送来源帖子链接，再选择模式。")
                RelayMode(parts[2])
                await state.update_data(mode=parts[2])
                await state.set_state(ReferenceInput.target)
                await show(
                    callback,
                    "创建独立绑定 · 3/3\n发送接收频道数字 ID，或该频道的一条帖子链接。"
                    "仅使用你输入的频道，不展示其他用户频道。点击“取消创建”可退出。",
                    markup([("取消创建", "ref:directory:receivers:0")]),
                )
            else:
                await callback.answer("功能不存在", show_alert=True)
                return
            await callback.answer()
        except (ValueError, IndexError, KeyError) as exc:
            await callback.answer(str(exc) or "选项已过期，请重新打开页面。", show_alert=True)

    @router.message(ReferenceInput.grant, ~F.text.startswith("/"))
    async def grant_input(message: Message, state: FSMContext) -> None:
        if not await permitted(message, admin=True):
            await state.clear()
            return
        try:
            user_id, label, maximum, daily, expiry = (message.text or "").split()
            item = await authorizer.save_grant(
                {
                    "user_id": user_id,
                    "label": label,
                    "max_tasks": maximum,
                    "daily_post_limit": daily,
                    "expires_at": None if expiry == "-" else expiry,
                    "enabled": True,
                }
            )
        except ValueError as exc:
            await message.answer(
                f"授权输入无效：{exc}\n按“用户ID 名称 任务数 每日帖子数 有效期”重新输入。"
            )
            return
        await state.clear()
        if not item["active"]:
            for task in await authorizer.list_owned_tasks(item["user_id"]):
                if not task.paused:
                    await supervisor.pause_task(task.id)
        await show(
            message,
            "✅ 授权已保存。\n" + grant_text(item),
            markup(
                [("查看此用户授权", f"ref:grant:{item['user_id']}")],
                [("继续添加或修改授权", "ref:grantedit:0")],
                [("🔐 授权管理", "ref:authorization")],
            ),
        )

    @router.message(ReferenceInput.content, ~F.text.startswith("/"))
    async def content_input(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        task_id, section = int(data["task_id"]), str(data["section"])
        if not await permitted(message, task_id):
            await state.clear()
            return
        text = message.text or ""
        try:
            async with database.session() as session:
                policy = await load_content_settings(session, task_id)
                patch: dict[str, Any] = {}
                if section in {"blocked", "trigger"}:
                    words = [word.strip() for word in text.splitlines() if word.strip()]
                    if not words:
                        raise ValueError("词语不能为空")
                    field = "blocked_words" if section == "blocked" else "trigger_words"
                    patch[field] = list(dict.fromkeys([*policy[field], *words]))
                    patch["filter_mode"] = "block" if section == "blocked" else "trigger"
                elif section in {"lines", "text"}:
                    pattern, sep, replacement = text.partition("->")
                    if not sep:
                        pattern, sep, replacement = text.partition(" to ")
                    if not sep or not pattern.strip():
                        raise ValueError("请按“匹配词 -> 替换内容”输入")
                    pattern, replacement = pattern.strip(), replacement.strip()
                    if replacement == "-":
                        replacement = ""
                    if section == "lines":
                        patch["line_rules"] = [
                            *policy["line_rules"],
                            {"pattern": pattern, "replacement": replacement, "enabled": True},
                        ]
                    else:
                        validate_rule(ReplacementRule(RuleKind.PLAIN, pattern, replacement))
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
                                kind=RuleKind.PLAIN,
                                pattern=pattern,
                                replacement=replacement,
                                priority=priority,
                            )
                        )
                elif section == "suffix":
                    entities = suffix_entities(message)
                    if re.search(r"</?[A-Za-z][^>]*>", text):
                        from relay.suffix_html import parse_suffix_html

                        text, parsed = parse_suffix_html(text)
                        entities = [asdict(entity) for entity in parsed]
                    patch.update(
                        suffix_text=text,
                        suffix_entities=entities,
                        suffix_enabled=True,
                    )
                if patch:
                    await save_content_settings(session, task_id, patch)
        except ValueError as exc:
            await message.answer(
                f"保存失败：{exc}\n请重新输入，或点击“取消输入”。",
                reply_markup=markup([("取消输入", f"ref:card:{task_id}")]),
            )
            return
        await state.clear()
        await refresh(task_id)
        notice = "✅ 设置已保存，仅作用于当前独立绑定。\n可继续修改下面的规则或返回绑定。"
        if section == "text":
            await text_page(message, task_id, notice=notice)
        else:
            await content_page(message, section, task_id, notice=notice)

    @router.message(ReferenceInput.source, ~F.text.startswith("/"))
    async def owned_source(message: Message, state: FSMContext) -> None:
        if not await permitted(message):
            await state.clear()
            return
        try:
            async with database.session() as session:
                source = await TaskApplicationService(session, gateway).resolve_start(
                    message.text or ""
                )
        except ValueError as exc:
            await message.answer(f"来源无效：{exc}")
            return
        await state.update_data(source=asdict(source))
        await state.set_state(ReferenceInput.choosing_mode)
        await message.answer(
            f"来源：{source.chat_title}\n创建独立绑定 · 2/3\n选择模式。",
            reply_markup=markup(
                [("历史 + 实时", "ref:createmode:history_and_live")],
                [("仅历史", "ref:createmode:history_only")],
                [("仅实时", "ref:createmode:live_only")],
            ),
        )

    @router.message(ReferenceInput.target, ~F.text.startswith("/"))
    async def owned_target(message: Message, state: FSMContext) -> None:
        if not await permitted(message):
            await state.clear()
            return
        data = await state.get_data()
        if not isinstance(data.get("source"), dict) or "mode" not in data:
            await state.clear()
            await show(
                message,
                "创建输入已过期，请点击按钮重新创建。",
                markup(
                    [("➕ 创建独立绑定", "ref:add")],
                    [("📩 查看已有绑定", "ref:directory:receivers:0")],
                ),
            )
            return
        try:
            text = (message.text or "").strip()
            if text.lstrip("-").isdecimal():
                target_id = int(text)
            else:
                target = await gateway.resolve_message_link(text)
                target_id = target.chat_id
            async with database.session() as session:
                service = TaskApplicationService(
                    session, gateway, admin_ids=settings.admin_user_ids
                )
                draft = await service.prepare_draft(
                    ResolvedMessageLink(**data["source"]), target_id, RelayMode(data["mode"])
                )
                task = await service.create(draft, actor(message))
                task_id = task.id
            await supervisor.activate_task(task_id)
        except IntegrityError:
            await message.answer("这条独立绑定已存在，不能重复创建。请重新选择接收频道。")
            return
        except ValueError as exc:
            await message.answer(
                f"创建失败：{exc}\n可重新输入接收频道，或点击“取消创建”。",
                reply_markup=markup([("取消创建", "ref:directory:receivers:0")]),
            )
            return
        await state.clear()
        await show(
            message,
            f"独立绑定 #{task_id} 已创建。",
            markup(
                [("🔎 检查绑定权限", f"ref:permissions:{task_id}")],
                [("⚙️ 查看绑定与设置", f"ref:card:{task_id}")],
                [("➕ 继续创建绑定", "ref:add")],
            ),
        )

    if bot_menu and hasattr(bot_menu, "reference_renderer"):

        async def render_content(
            section: str, task_id: int, *, actor_id: int | None = None
        ) -> tuple[str, InlineKeyboardMarkup | None]:
            from types import SimpleNamespace

            if actor_id is None or actor_id <= 0:
                return "无法查看这条绑定：无法确认操作用户，请重新打开菜单。", None
            decision = await authorizer.can_manage(actor_id, task_id)
            if not decision.allowed:
                return f"无法查看这条绑定：{decision.reason}", None
            if section == "binding":
                return await binding_details(task_id, admin=actor_id in settings.admin_user_ids)
            captured = ReferenceCapture(SimpleNamespace(id=actor_id))
            await content_page(captured, section, task_id)
            return captured.text, captured.buttons

        bot_menu.reference_renderer = render_content

    return router
