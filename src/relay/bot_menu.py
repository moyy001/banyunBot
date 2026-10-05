from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from pathlib import Path
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import (
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonCommands,
    Message,
    ReplyKeyboardMarkup,
)

from relay.bot_commands import command_menu

REPLY_BUTTONS = (
    ("authorization", "🔐 授权管理"),
    ("login", "🟢 登录账号"),
    ("delete_account", "🔴 删除账号"),
    ("sources", "🔎 来源频道"),
    ("receivers", "📩 接收频道"),
    ("lines", "⛔ 删行替换"),
    ("blocked", "🚫 屏蔽词语"),
    ("trigger", "⭕ 触发词语"),
    ("links", "🔗 屏蔽链接"),
    ("suffix", "📝 后缀文案"),
    ("mentions", "🗑 删@用户"),
    ("profile", "👤 个人中心"),
    ("guide", "📖 使用教程"),
)

REPLY_ROWS = (
    ("login", "delete_account", "profile"),
    ("sources", "receivers", "lines"),
    ("blocked", "trigger", "links"),
    ("suffix", "mentions", "guide"),
)
REPLY_POSITIONS = {
    action: (row, column)
    for row, actions in enumerate(REPLY_ROWS)
    for column, action in enumerate(actions)
}
REPLY_POSITIONS["authorization"] = (4, 0)


def reference_keyboard(*, admin: bool = True) -> ReplyKeyboardMarkup:
    labels = dict(REPLY_BUTTONS)
    rows = [
        [
            KeyboardButton(text=labels[key])
            for key in actions
            if admin or key not in {"login", "delete_account"}
        ]
        for actions in REPLY_ROWS
    ]
    return ReplyKeyboardMarkup(
        keyboard=[row for row in rows if row],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="选择频道或内容功能；/start 返回首页",
    )


DEFAULT_MENUS = {
    "home": [
        [("➕ 添加搬运", "home:add"), ("📋 搬运任务", "home:tasks")],
        [("⚙️ 设置中心", "home:config"), ("📈 今日总览", "home:overview")],
        [("🛠 系统运维", "home:operations"), ("🌐 网页后台", "home:web")],
        [("❓ 使用帮助", "home:help")],
    ],
    "config": [
        [("🚚 搬运模式", "pick:mode:0")],
        [("⏱ 历史节奏", "pick:pacing:0"), ("⚡ 实时节奏", "pick:live_pacing:0")],
        [("✍️ 文字替换", "pick:text:0"), ("🖼 图片检测", "pick:image:0")],
        [("⛔ 删行替换", "ref:pick:lines:0"), ("📝 后缀文案", "ref:pick:suffix:0")],
        [("🚫 屏蔽词语", "ref:pick:blocked:0"), ("⭕ 触发词语", "ref:pick:trigger:0")],
        [("🔗 屏蔽链接", "ref:pick:links:0")],
        [("🗑 删@用户", "ref:pick:mentions:0")],
        [("🔔 通知设置", "pick:notify:0"), ("✨ 表情保护", "pick:custom_emoji:0")],
        [("📋 选择任务设置", "pick:settings:0")],
        [("⚙️ 全局运行参数", "home:settings"), ("👤 账号与权限", "home:accounts")],
        [("🌐 网页后台", "home:web"), ("❓ 设置帮助", "home:help")],
        [("⬅️ 返回首页", "home:cancel")],
    ],
    "operations": [
        [("📊 运行状态", "home:status")],
        [("🔎 配置检查", "ops:check"), ("🩺 运行检查", "ops:health")],
        [("⚙️ 全局运行参数", "home:settings")],
        [("🔄 同步按钮与命令", "ops:sync")],
        [("⬅️ 返回首页", "home:cancel")],
    ],
    "task": [
        [("🔄 刷新状态", "task:refresh:{id}"), ("🔎 搬运核对", "task:audit:{id}")],
        [("⚙️ 任务设置", "task:settings:{id}")],
        [("🧰 失败与补搬", "task:retry:{id}"), ("🧾 运行记录", "task:logs:{id}")],
        [("⏸ 暂停", "task:pause:{id}"), ("🗑 删除", "task:delete_confirm:{id}")],
        [("⬅️ 返回任务列表", "home:tasks")],
    ],
    "settings": [
        [("🚚 搬运模式", "task:mode:{id}")],
        [("⏱ 历史节奏", "task:pacing:{id}"), ("⚡ 实时节奏", "task:live_pacing:{id}")],
        [("✍️ 文字替换", "task:text:{id}"), ("🖼 图片检测", "task:image:{id}")],
        [("⛔ 删行替换", "ref:content:lines:{id}"), ("📝 后缀文案", "ref:content:suffix:{id}")],
        [("🚫 屏蔽词语", "ref:content:blocked:{id}"), ("⭕ 触发词语", "ref:content:trigger:{id}")],
        [("🔗 屏蔽链接", "ref:content:links:{id}")],
        [("🗑 删@用户", "ref:content:mentions:{id}")],
        [("🔔 通知设置", "task:notify:{id}"), ("📐 搬运规则", "task:rules:{id}")],
        [("✨ 自定义表情搬运", "task:custom_emoji:{id}")],
        [("⬅️ 返回任务", "task:view:{id}")],
    ],
}

NOTIFICATION_LABELS = {
    "notify_history_progress": "历史进度",
    "notify_history_complete": "历史完成",
    "notify_live_discovered": "来源新帖",
    "notify_live_delivered": "实时送达",
    "notify_audit_anomaly": "核对异常",
    "notify_audit_summary": "核对摘要",
    "notify_failure": "失败",
    "notify_detection": "检测",
    "notify_album_anomaly": "相册",
}
DEFAULT_MENUS["notifications"] = [
    [
        ("精简预设", "notify:preset:{id}:essential"),
        ("标准预设", "notify:preset:{id}:standard"),
        ("全部开启", "notify:preset:{id}:all"),
    ],
    [
        ("Bot 私聊", "notify:mode:{id}:private"),
        ("群/频道", "notify:mode:{id}:channel"),
        ("两者", "notify:mode:{id}:both"),
    ],
    *[[(label, f"notify:toggle:{{id}}:{field}")] for field, label in NOTIFICATION_LABELS.items()],
    [(f"摘要 {every} 批", f"notify:digest:{{id}}:{every}") for every in (10, 20, 50)],
    [("手动设置群/频道 ID", "notify:channel:{id}")],
    [("🧪 测试提醒", "notify:test:{id}")],
    [("⬅️ 返回任务", "task:view:{id}")],
]


def default_markup(section: str, task_id: int = 0, *, paused: bool = False) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="▶️ 恢复" if paused and data.startswith("task:pause:") else text,
                    callback_data=(
                        data.replace(
                            "task:pause:",
                            "task:resume_confirm:" if paused else "task:pause_confirm:",
                        )
                        if section == "task"
                        else data
                    ).format(id=task_id),
                )
                for text, data in row
            ]
            for row in DEFAULT_MENUS[section]
        ]
    )


def _key(data: str) -> str:
    # Only task/rule/batch identities vary; numeric pacing and digest choices are fixed actions.
    parts = data.split(":")
    if parts[0] == "ref":
        index = (
            3
            if len(parts) > 3 and parts[1] in {"content", "input", "case", "confirm", "apply"}
            else 2
        )
        if len(parts) > index and parts[index].isdigit():
            parts[index] = "{id}"
    if len(parts) > 2 and parts[0] in {"task", "text", "image", "notify"} and parts[2].isdigit():
        parts[2] = "{id}"
    if len(parts) > 3 and parts[0] in {"task", "text", "image"} and parts[3].isdigit():
        parts[3] = "{id}"
    return ":".join(parts)


def _context(markup: InlineKeyboardMarkup) -> tuple[str, int | None]:
    callbacks = [button.callback_data or "" for row in markup.inline_keyboard for button in row]
    bound_card = next((data for data in callbacks if data.startswith("ref:card:")), None)
    if (
        bound_card is not None
        and any(data in {"home:add", "ref:add"} for data in callbacks)
        and "ref:directory:receivers:0" in callbacks
    ):
        return "content_binding", int(bound_card.split(":")[2])
    for callback in callbacks:
        if callback.startswith("ref:input:") and callback.split(":")[2] != "text":
            parts = callback.split(":")
            return f"content_{parts[2]}", int(parts[3])
        if callback.startswith("ref:links:"):
            return "content_links", int(callback.split(":")[2])
        if callback.startswith("ref:mentions:"):
            return "content_mentions", int(callback.split(":")[2])
    for prefix, section in (
        ("task:refresh:", "task"),
        ("task:mode:", "settings"),
        ("notify:preset:", "notifications"),
        ("task:mode_set:", "mode"),
        ("task:pacing_set:", "pacing"),
        ("task:live_pacing_set:", "live_pacing"),
        ("text:add:", "text"),
        ("image:add:", "image"),
        ("task:retry_all:", "retry"),
    ):
        for callback in callbacks:
            if callback.startswith(prefix):
                return section, int(callback.split(":")[2])
    if "home:add" in callbacks and "home:overview" in callbacks:
        return "home", None
    if "pick:settings:0" in callbacks and "pick:mode:0" in callbacks:
        return "config", None
    if "ops:check" in callbacks and "ops:health" in callbacks:
        return "operations", None
    return "other", None


class BotMenuService:
    """One callback catalogue, persistent overrides, and bounded tracked menu messages."""

    def __init__(
        self,
        path: Path,
        bot: Bot | None = None,
        database: Any = None,
        *,
        sync_interval: float = 1.05,
    ) -> None:
        self.path, self.bot, self.database = path, bot, database
        self.lock = asyncio.Lock()
        self.buttons: dict[str, dict[str, Any]] = {}
        self.messages: dict[str, dict[str, Any]] = {}
        self.last_sync: dict[str, Any] = {"updated": 0, "failed": 0, "commands": False}
        self.admin_ids: frozenset[int] = frozenset()
        self.commands_ready = False
        self.supervisor: Any = None
        self.page_renderer: Any = None
        self.reference_renderer: Any = None
        self.workflow_guard: Any = None
        self.reply_chats: dict[str, dict[str, Any]] = {}
        self.reply_dirty = False
        self.retry_until = 0.0
        self.sync_interval = max(0.0, sync_interval)
        self.last_chat_request: dict[int, float] = {}
        for section in DEFAULT_MENUS:
            self.decorate(default_markup(section), section=section)
        for action, label in REPLY_BUTTONS:
            row, order = REPLY_POSITIONS[action]
            enabled = action != "authorization"
            self.buttons[f"reply:{action}"] = {
                "key": f"reply:{action}",
                "default_label": label,
                "label": "",
                "enabled": enabled,
                "default_enabled": enabled,
                "row": row,
                "order": order,
                "default_row": row,
                "default_order": order,
                "section": "reply",
                "required": action == "receivers",
            }
        if path.is_file():
            saved = json.loads(path.read_text(encoding="utf-8"))
            previous_buttons = {key: value.copy() for key, value in self.buttons.items()}
            for key, value in saved.get("buttons", {}).items():
                if key in previous_buttons:
                    previous_buttons[key].update(value)
                if key in self.buttons:
                    if key.startswith("reply:") and (
                        not value.get("label")
                        and not value.get("custom_order")
                        and value.get("enabled", True) == value.get("default_enabled", True)
                        and value.get("row") == value.get("default_row", value.get("row"))
                        and value.get("order") == value.get("default_order", value.get("order"))
                    ):
                        # Move only untouched earlier default keyboards to the video layout.
                        continue
                    self.buttons[key].update(
                        {
                            field: value[field]
                            for field in ("label", "enabled", "row", "order", "custom_order")
                            if field in value
                        }
                    )
                else:
                    self.buttons[key] = value
            self.messages = saved.get("messages", {})
            self.reply_chats = saved.get("reply_chats", {})
            self.retry_until = float(saved.get("retry_until", 0))
            self._migrate_reply_chats(previous_buttons)

    def _migrate_reply_chats(self, previous_buttons: dict[str, dict[str, Any]]) -> None:
        labels = dict(REPLY_BUTTONS)
        for item in self.reply_chats.values():
            markup = ReplyKeyboardMarkup.model_validate(item["markup"])
            old_labels = {button.text for row in markup.keyboard for button in row}
            if not old_labels or not old_labels.issubset(labels.values()):
                continue
            admin = bool(old_labels.intersection({labels["login"], labels["delete_account"]}))
            canonical = markup.model_copy(
                update={"keyboard": reference_keyboard(admin=admin).keyboard}
            )
            previous = self._decorate_reply(markup, previous_buttons)
            current = self.decorate_reply(canonical)
            if previous.keyboard != current.keyboard:
                self.reply_dirty = True
            if item.get("last_markup_hash") and item["last_markup_hash"] != self._hash_markup(
                current
            ):
                self.reply_dirty = True
            # Stored menus contain default labels, so later overrides and new defaults both apply.
            item["markup"] = canonical.model_dump(mode="json", exclude_none=True)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "buttons": self.buttons,
                    "messages": self.messages,
                    "reply_chats": self.reply_chats,
                    "retry_until": self.retry_until,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        temporary.replace(self.path)

    def reply_action(self, text: str | None) -> str | None:
        for action, label in REPLY_BUTTONS:
            value = self.buttons[f"reply:{action}"]
            if text in {label, value.get("label") or label} and value["enabled"]:
                return action
        return None

    def decorate_reply(self, markup: ReplyKeyboardMarkup) -> ReplyKeyboardMarkup:
        return self._decorate_reply(markup, self.buttons)

    @staticmethod
    def _decorate_reply(
        markup: ReplyKeyboardMarkup, buttons: dict[str, dict[str, Any]]
    ) -> ReplyKeyboardMarkup:
        rows: dict[int, list[tuple[int, KeyboardButton]]] = {}
        for row in markup.keyboard:
            for entry in row:
                action = next((key for key, label in REPLY_BUTTONS if label == entry.text), None)
                if action is None:
                    continue
                config = buttons[f"reply:{action}"]
                if not config["enabled"] and not config["required"]:
                    continue
                rows.setdefault(config["row"], []).append(
                    (
                        config["order"],
                        entry.model_copy(update={"text": config["label"] or entry.text}),
                    )
                )
        authorization = buttons["reply:authorization"]
        if authorization["enabled"] and not any(
            entry.text == dict(REPLY_BUTTONS)["authorization"]
            for row in markup.keyboard
            for entry in row
        ):
            rows.setdefault(authorization["row"], []).append(
                (
                    authorization["order"],
                    KeyboardButton(text=authorization["label"] or authorization["default_label"]),
                )
            )
        return markup.model_copy(
            update={
                "keyboard": [
                    [button for _, button in sorted(row, key=lambda item: item[0])]
                    for _, row in sorted(rows.items())
                ]
            }
        )

    def decorate(
        self, markup: InlineKeyboardMarkup, *, section: str = "other"
    ) -> InlineKeyboardMarkup:
        rows: dict[int, list[tuple[int, Any]]] = {}
        for row_number, row in enumerate(markup.inline_keyboard):
            for column, button in enumerate(row):
                if not button.callback_data:
                    rows.setdefault(row_number, []).append((column, button))
                    continue
                # Task-picker labels contain live channel titles, not configurable actions.
                if button.callback_data.startswith(
                    (
                        "choose:",
                        "ref:card:",
                        "ref:grant:",
                        "ref:accountpreview:",
                        "ref:worddel:",
                        "ref:linedel:",
                        "ref:textdelete:",
                        "text:view:",
                        "ref:textview:",
                    )
                ):
                    rows.setdefault(row_number, []).append((column, button))
                    continue
                key = _key(button.callback_data)
                config = self.buttons.setdefault(
                    key,
                    {
                        "key": key,
                        "default_label": button.text,
                        "label": "",
                        "enabled": True,
                        "row": row_number,
                        "order": column,
                        "default_row": row_number,
                        "default_order": column,
                        "section": section,
                        "required": key
                        in {"home:tasks", "task:view:{id}", "home:cancel", "ref:menu"},
                    },
                )
                if key == "ref:menu":
                    config["required"] = True
                    config["enabled"] = True
                if section != "other" and config["section"] == "other":
                    config["section"] = section
                if not config["enabled"] and not config["required"]:
                    continue
                # Unmodified layouts retain their contextual position (e.g. Back buttons).
                reorder = config.get("custom_order") and config["section"] == section
                target_row = config["row"] if reorder else row_number
                order = config["order"] if reorder else column
                rows.setdefault(target_row, []).append(
                    (order, button.model_copy(update={"text": config["label"] or button.text}))
                )
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [button for _, button in sorted(row, key=lambda item: item[0])]
                for _, row in sorted(rows.items())
            ]
        )

    def payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "buttons": list(self.buttons.values()),
            "tracked_messages": len(self.messages),
            "reply_chats": len(self.reply_chats),
            "reply_sync_note": "常驻键盘更新以新消息发送；也可 /start 获取最新按钮。",
            "sync": self.last_sync,
        }

    def update(self, values: object, *, reset: bool = False) -> None:
        # Preserve the last displayed keyboard when upgrading older tracked chats.
        for item in self.reply_chats.values():
            item.setdefault(
                "last_markup_hash",
                self._hash_markup(
                    self.decorate_reply(ReplyKeyboardMarkup.model_validate(item["markup"]))
                ),
            )
        if reset:
            for value in self.buttons.values():
                value.update(
                    label="",
                    enabled=value.get("default_enabled", True),
                    custom_order=False,
                    row=value.get("default_row", value["row"]),
                    order=value.get("default_order", value["order"]),
                )
        else:
            if not isinstance(values, list) or len(values) > 300:
                raise ValueError("按钮配置格式不正确")
            checked = []
            for item in values:
                if not isinstance(item, dict) or item.get("key") not in self.buttons:
                    raise ValueError("只能编辑已注册的项目按钮")
                label = item.get("label", "")
                row, order = item.get("row"), item.get("order")
                if not isinstance(label, str) or len(label.strip()) > 40:
                    raise ValueError("按钮名称最多 40 个字符")
                if (
                    type(row) is not int
                    or type(order) is not int
                    or not 0 <= row <= 50
                    or not 0 <= order <= 50
                ):
                    raise ValueError("按钮行号和顺序必须在 0–50 之间")
                if type(item.get("enabled")) is not bool:
                    raise ValueError("按钮显示状态无效")
                checked.append((item, label.strip()))
            for item, label in checked:
                if item["key"].startswith("reply:"):
                    effective = label or self.buttons[item["key"]]["default_label"]
                    if any(
                        effective == default and item["key"] != f"reply:{action}"
                        for action, default in REPLY_BUTTONS
                    ):
                        raise ValueError("常驻按钮名称不能与其他功能默认名称重复")
            effective_replies = {
                key: value.get("label") or value["default_label"]
                for key, value in self.buttons.items()
                if key.startswith("reply:")
            }
            for item, label in checked:
                if item["key"].startswith("reply:"):
                    effective_replies[item["key"]] = (
                        label or self.buttons[item["key"]]["default_label"]
                    )
            if len(set(effective_replies.values())) != len(effective_replies):
                raise ValueError("常驻按钮名称不能重复，否则无法识别功能")
            for item, label in checked:
                value = self.buttons[item["key"]]
                reordered = (
                    bool(value.get("custom_order"))
                    or value["row"] != item["row"]
                    or value["order"] != item["order"]
                )
                value.update(
                    label=label,
                    enabled=item["enabled"] or value["required"],
                    row=item["row"],
                    order=item["order"],
                    custom_order=reordered,
                )
        self._save()
        self.reply_dirty = True

    async def middleware(self, make_request: Any, bot: Bot, method: Any) -> Any:
        if self.workflow_guard is not None and await self.workflow_guard.is_active_request():
            result = await make_request(bot, method)
            if isinstance(result, Message):
                if self.messages.pop(f"{result.chat.id}:{result.message_id}", None) is not None:
                    self._save()
            return result
        markup = getattr(method, "reply_markup", None)
        # Group navigation is built from the shared reply:* configuration. Its callbacks
        # remain fixed and must not create a competing inline-button catalogue. Detect it
        # before transient menuset controls because administrator menus include that footer.
        if isinstance(markup, InlineKeyboardMarkup) and any(
            (button.callback_data or "").startswith("ref:nav:")
            for row in markup.inline_keyboard
            for button in row
        ):
            result = await make_request(bot, method)
            if isinstance(result, Message) and result.chat.type in {"group", "supergroup"}:
                callbacks = [
                    button.callback_data or "" for row in markup.inline_keyboard for button in row
                ]
                key = f"{result.chat.id}:{result.message_id}"
                previous = self.messages.pop(key, {})
                self.messages[key] = {
                    "chat_id": result.chat.id,
                    "message_id": result.message_id,
                    "section": "reply_group",
                    "task_id": None,
                    "group_admin": any(
                        data
                        in {
                            "home:tasks",
                            "home:config",
                            "home:operations",
                            "ref:nav:login",
                            "ref:nav:delete_account",
                            "ref:nav:authorization",
                        }
                        or data.startswith("menuset:")
                        for data in callbacks
                    ),
                    "markup": markup.model_dump(mode="json", exclude_none=True),
                    "last_markup_hash": self._hash_markup(markup),
                }
                if getattr(method, "text", None) is not None:
                    self.messages[key]["last_text_hash"] = self._hash_text(str(method.text))
                elif "last_text_hash" in previous:
                    self.messages[key]["last_text_hash"] = previous["last_text_hash"]
                while len(self.messages) > 500:
                    self.messages.pop(next(iter(self.messages)))
                self._save()
            return result
        # Login controls contain short-lived nonces. Never save, rename, reorder or
        # synchronize those messages; replaying them can disturb an active login.
        if isinstance(markup, InlineKeyboardMarkup) and any(
            (item.callback_data or "").startswith(
                ("acctlogin:", "workflow:", "menuset:", "ch:", "acct:")
            )
            for row in markup.inline_keyboard
            for item in row
        ):
            result = await make_request(bot, method)
            if isinstance(result, Message):
                if self.messages.pop(f"{result.chat.id}:{result.message_id}", None) is not None:
                    self._save()
            return result
        canonical = markup if isinstance(markup, InlineKeyboardMarkup) else None
        reply_canonical = markup if isinstance(markup, ReplyKeyboardMarkup) else None
        if reply_canonical is not None:
            method = method.model_copy(
                update={"reply_markup": self.decorate_reply(reply_canonical)}
            )
        if canonical is not None:
            section, task_id = _context(canonical)
            method = method.model_copy(
                update={"reply_markup": self.decorate(canonical, section=section)}
            )
        result = await make_request(bot, method)
        if isinstance(result, Message):
            if reply_canonical is not None:
                self.reply_chats[str(result.chat.id)] = {
                    "chat_id": result.chat.id,
                    "markup": reply_canonical.model_dump(mode="json", exclude_none=True),
                    "last_markup_hash": self._hash_markup(method.reply_markup),
                }
                while len(self.reply_chats) > 500:
                    self.reply_chats.pop(next(iter(self.reply_chats)))
                self._save()
            key = f"{result.chat.id}:{result.message_id}"
            if canonical is not None:
                previous = self.messages.pop(key, {})
                self.messages[key] = {
                    **previous,
                    "chat_id": result.chat.id,
                    "message_id": result.message_id,
                    "section": section,
                    "task_id": task_id,
                    "markup": canonical.model_dump(mode="json", exclude_none=True),
                }
                self.messages[key]["last_markup_hash"] = self._hash_markup(method.reply_markup)
                if getattr(method, "text", None) is not None:
                    self.messages[key]["last_text_hash"] = self._hash_text(str(method.text))
                while len(self.messages) > 500:
                    self.messages.pop(next(iter(self.messages)))
                self._save()
            elif type(method).__name__ == "EditMessageText" and key in self.messages:
                self.messages.pop(key, None)
                self._save()
        return result

    @staticmethod
    def _hash_text(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @classmethod
    def _hash_markup(cls, markup: InlineKeyboardMarkup | ReplyKeyboardMarkup | None) -> str:
        return cls._hash_text(
            json.dumps(
                markup.model_dump(mode="json", exclude_none=True) if markup else None,
                sort_keys=True,
                ensure_ascii=False,
            )
        )

    def _defer_sync(self, error: TelegramRetryAfter) -> None:
        self.retry_until = max(self.retry_until, time.time() + error.retry_after + 1)

    async def _pace_chat(self, chat_id: int) -> None:
        remaining = self.last_chat_request.get(chat_id, 0) + self.sync_interval - time.monotonic()
        if remaining > 0:
            await asyncio.sleep(remaining)
        self.last_chat_request[chat_id] = time.monotonic()

    async def _edit_tracked(
        self, item: dict[str, Any], markup: InlineKeyboardMarkup | None, text: str | None = None
    ) -> bool:
        if self.bot is None:
            return False
        effective = (
            markup
            if item["section"] == "reply_group"
            else self.decorate(markup, section=item["section"])
            if markup
            else None
        )
        hashes = {"last_markup_hash": self._hash_markup(effective)}
        if text is not None:
            hashes["last_text_hash"] = self._hash_text(text)
        if all(item.get(key) == value for key, value in hashes.items()):
            return False
        await self._pace_chat(item["chat_id"])
        try:
            if text is None:
                await self.bot.edit_message_reply_markup(
                    chat_id=item["chat_id"], message_id=item["message_id"], reply_markup=markup
                )
            else:
                await self.bot.edit_message_text(
                    text,
                    chat_id=item["chat_id"],
                    message_id=item["message_id"],
                    reply_markup=markup,
                )
        except TelegramBadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise
        key = f"{item['chat_id']}:{item['message_id']}"
        self.messages.get(key, item).update(hashes)
        return True

    async def synchronize(
        self, admin_ids: frozenset[int] = frozenset(), *, task_id: int | None = None
    ) -> dict[str, Any]:
        if self.bot is None:
            self.last_sync = {"updated": 0, "failed": 0, "commands": False, "available": False}
            return self.last_sync
        async with self.lock:
            admins_changed = bool(admin_ids and admin_ids != self.admin_ids)
            if admin_ids:
                self.admin_ids = admin_ids
            remaining = max(0, self.retry_until - time.time())
            if remaining:
                self.last_sync = {
                    "updated": 0,
                    "failed": 0,
                    "commands": self.commands_ready,
                    "reply_updated": 0,
                    "available": True,
                    "retry_after": math.ceil(remaining),
                }
                return self.last_sync
            updated = failed = 0
            reply_updated = 0
            if self.reply_dirty:
                pending_replies = list(self.reply_chats.values())
                self.reply_dirty = False
                for item in pending_replies:
                    reply_markup = ReplyKeyboardMarkup.model_validate(item["markup"])
                    current_hash = self._hash_markup(self.decorate_reply(reply_markup))
                    if item.get("last_markup_hash") == current_hash:
                        continue
                    try:
                        await self._pace_chat(item["chat_id"])
                        await self.bot.send_message(
                            item["chat_id"],
                            "常驻功能按钮已更新。",
                            reply_markup=reply_markup,
                        )
                        self.reply_chats[str(item["chat_id"])]["last_markup_hash"] = current_hash
                        reply_updated += 1
                    except TelegramRetryAfter as exc:
                        self._defer_sync(exc)
                        self.reply_dirty = True
                        break
                    except Exception:
                        failed += 1
                        self.reply_dirty = True
            commands = self.commands_ready
            if (
                self.admin_ids
                and (admins_changed or not self.commands_ready)
                and self.retry_until <= time.time()
            ):
                try:
                    for admin_id in self.admin_ids:
                        await self.bot.set_my_commands(
                            command_menu(),
                            scope=BotCommandScopeChat(chat_id=admin_id),
                        )
                        await self.bot.set_chat_menu_button(
                            chat_id=admin_id, menu_button=MenuButtonCommands()
                        )
                    commands = True
                    self.commands_ready = True
                except TelegramRetryAfter as exc:
                    self._defer_sync(exc)
                except Exception:
                    failed += 1
            for key, item in list(self.messages.items()):
                if self.workflow_guard is not None and self.workflow_guard.owns_message(
                    item["chat_id"], item["message_id"]
                ):
                    continue
                if self.retry_until > time.time():
                    break
                if task_id is not None and item["task_id"] != task_id:
                    continue
                try:
                    section = item["section"]
                    markup = InlineKeyboardMarkup.model_validate(item["markup"])
                    if section == "reply_group":
                        from relay.bot_group_menu import group_keyboard

                        rendered = group_keyboard(
                            admin=bool(item.get("group_admin", False)), bot_menu=self
                        )
                        updated += await self._edit_tracked(item, rendered)
                    elif section.startswith("content_") and self.reference_renderer is not None:
                        text, rendered = await self.reference_renderer(
                            section[8:],
                            item["task_id"],
                            actor_id=item.get("actor_id", item["chat_id"]),
                        )
                        updated += await self._edit_tracked(item, rendered, text)
                    elif (
                        section
                        in {"settings", "mode", "pacing", "live_pacing", "text", "image", "retry"}
                        and self.page_renderer is not None
                    ):
                        text, rendered = await self.page_renderer(section, item["task_id"])
                        if text:
                            updated += await self._edit_tracked(item, rendered, text)
                    elif section in {"task", "settings"} and self.database is not None:
                        from relay.bot_ui import task_card

                        card = await task_card(self.database, item["task_id"])
                        if card is None:
                            updated += await self._edit_tracked(
                                item, default_markup("home"), "该任务已删除。"
                            )
                            self.messages.pop(key, None)
                            continue
                        text, task = card
                        if section == "settings":
                            from relay.bot_ui import task_settings_text

                            text = task_settings_text(task)
                        updated += await self._edit_tracked(
                            item, default_markup(section, task.id, paused=task.paused), text
                        )
                    elif section == "notifications" and self.database is not None:
                        from relay.models import NotificationSetting

                        async with self.database.session() as session:
                            setting = await session.get(NotificationSetting, item["task_id"])
                        if setting is None:
                            self.messages.pop(key, None)
                            continue
                        text = (
                            f"🔔 提醒设置 · 任务 #{item['task_id']}\n"
                            f"投递方式：{setting.mode.value}\n"
                            f"群/频道：{setting.channel_id or '-'}\n"
                            f"话题：{setting.message_thread_id or '-'}\n"
                            f"历史摘要：每 {setting.history_digest_every} 批\n\n"
                        )
                        text += "\n".join(
                            f"{'✅' if getattr(setting, field) else '▫️'} {label}"
                            for field, label in NOTIFICATION_LABELS.items()
                        )
                        updated += await self._edit_tracked(
                            item, default_markup(section, item["task_id"]), text
                        )
                    elif (
                        section == "home"
                        and self.database is not None
                        and self.supervisor is not None
                    ):
                        from relay.bot_ui import home_summary

                        updated += await self._edit_tracked(
                            item,
                            default_markup("home"),
                            await home_summary(self.database, self.supervisor),
                        )
                    else:
                        if section in DEFAULT_MENUS:
                            markup = default_markup(section, item["task_id"] or 0)
                        updated += await self._edit_tracked(item, markup)
                except TelegramRetryAfter as exc:
                    self._defer_sync(exc)
                    break
                except TelegramBadRequest as exc:
                    if "not modified" in str(exc).lower():
                        updated += 1
                    elif "not found" in str(exc).lower() or "can't be edited" in str(exc).lower():
                        self.messages.pop(key, None)
                    else:
                        failed += 1
                except Exception:
                    failed += 1
            self._save()
            self.last_sync = {
                "updated": updated,
                "failed": failed,
                "commands": commands,
                "reply_updated": reply_updated,
                "available": True,
                "retry_after": math.ceil(max(0, self.retry_until - time.time())),
            }
            return self.last_sync

    async def run(self) -> None:
        # Refresh task state while idle; recover pending Telegram updates after network failures.
        while True:
            await asyncio.sleep(30)
            if self.messages or self.reply_dirty or not self.commands_ready:
                await self.synchronize()
