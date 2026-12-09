"""Bot account operations backed by the same account pool as the web admin."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from relay.account_pool import MultiAccountGateway, WebAccountLoginService
from relay.bot_pages import (
    BotEvent,
    answer_event,
    button,
    edit_callback_message,
    keyboard,
    show_event,
)
from relay.contracts import TelegramGateway
from relay.models import RelayTask

ACCOUNT_STATUSES = {
    "online": "在线",
    "offline": "离线",
    "disabled": "已停用",
    "restricted": "受限",
    "frozen": "冻结",
    "invalid_session": "登录失效",
    "error": "检测异常",
}
ASSIGNMENT_REASONS = {
    "source_unreadable": "无法读取来源",
    "target_messages_forbidden": "不能发送消息",
    "target_media_forbidden": "不能发送媒体",
}


def _markup(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
            for row in rows
        ]
    )


def _short(value: object, length: int = 40) -> str:
    text = str(value or "")
    return text if len(text) <= length else text[: length - 1] + "…"


async def premium_status_text(gateway: TelegramGateway) -> str:
    if not getattr(gateway, "has_reader", True):
        return "尚未登录搬运账号，请点击“登录账号”"
    try:
        if await gateway.account_is_premium():
            return "已开通，可使用会员专属表情"
        return "未开通，仅保证免费表情"
    except Exception:
        return "检测失败，请检查用户 Session"


async def require_reader(gateway: TelegramGateway, event: BotEvent, *, answer: bool = True) -> bool:
    if getattr(gateway, "has_reader", True):
        return True
    await show_event(
        event,
        "请先登录搬运账号，再开始、恢复、补搬或切换模式。\n"
        "任务进度与待处理批次保留，仍可查看任务、暂停或修改内容规则。",
        keyboard(
            [button("🟢 登录搬运账号", "ref:login")],
            [button("📋 查看任务", "home:tasks")],
        ),
    )
    if answer:
        await answer_event(event)
    return False


class BotAccountManager:
    account_page_size = 8
    assignment_page_size = 10

    def __init__(
        self, settings: Any, database: Any, account_login: WebAccountLoginService | None
    ) -> None:
        self.settings = settings
        self.database = database
        self.account_login = account_login
        self._mutation_lock = asyncio.Lock()

    @property
    def pool(self) -> MultiAccountGateway | None:
        return self.account_login.pool if self.account_login is not None else None

    async def permitted(self, event: Any) -> bool:
        # PageCapture is an internal, read-only renderer used by Bot menu synchronization.
        if (
            not isinstance(event, (Message, CallbackQuery))
            and hasattr(event, "markup")
            and not hasattr(event, "from_user")
        ):
            return True
        user = getattr(event, "from_user", None)
        if user is not None and user.id in self.settings.admin_user_ids:
            return True
        await self._answer(event, "账号管理仅管理员可操作。", alert=True)
        return False

    async def _render(self, event: Any, text: str, rows: list[list[tuple[str, str]]]) -> None:
        if len(text.encode("utf-16-le")) > 7800:
            text = text.encode("utf-16-le")[:7700].decode("utf-16-le", errors="ignore") + "\n…"
        buttons = _markup(rows)
        if not isinstance(event, (Message, CallbackQuery)) and hasattr(event, "markup"):
            event.text, event.markup = text, buttons
        elif isinstance(event, Message):
            await event.answer(text, reply_markup=buttons)
        else:
            await edit_callback_message(event, text, buttons)

    @staticmethod
    async def _answer(event: Any, text: str | None = None, *, alert: bool = False) -> None:
        if isinstance(event, CallbackQuery):
            await event.answer(text, show_alert=alert)
        elif text and isinstance(event, Message):
            await event.answer(text)

    async def _accounts(self) -> list[dict[str, object]]:
        if self.pool is None:
            return []
        return await asyncio.wait_for(self.pool.public_accounts(), timeout=12)

    async def show(self, event: Any, offset: int = 0) -> None:
        if not await self.permitted(event):
            return
        offset = max(0, offset)
        rows: list[list[tuple[str, str]]] = []
        lines = ["👤 搬运账号管理", ""]
        if self.pool is None:
            lines.append("账号服务尚未连接，请检查服务配置。")
        else:
            try:
                accounts = await self._accounts()
            except (OSError, RuntimeError, TimeoutError):
                accounts = []
                lines.append("账号状态读取失败或超时，请点刷新重试。")
            if accounts:
                offset = min(offset, (len(accounts) - 1) // self.account_page_size * 8)
                page = accounts[offset : offset + self.account_page_size]
                lines.append(f"共 {len(accounts)} 个账号，当前第 {offset // 8 + 1} 页。")
                for account in page:
                    label = _short(account.get("label") or "搬运账号", 30)
                    status = ACCOUNT_STATUSES.get(str(account.get("status")), "状态未知")
                    role = "监听主号" if account.get("reader") else "发送账号"
                    premium = "会员" if account.get("premium") else "非会员"
                    if account.get("premium") is None:
                        premium = "会员状态未知"
                    lines.append(f"• {label}：{status} · {role} · {premium}")
                    rows.append([(f"👤 {label}", f"acct:view:{account['id']}")])
                navigation = []
                if offset:
                    navigation.append(("上一页", f"acct:list:{max(0, offset - 8)}"))
                if offset + self.account_page_size < len(accounts):
                    navigation.append(("下一页", f"acct:list:{offset + 8}"))
                if navigation:
                    rows.append(navigation)
            else:
                lines.append("尚未登录搬运账号，点击下面的登录按钮即可在 Bot 内完成。")
            rotation = self.pool.rotation_enabled
            lines.extend(
                [
                    "",
                    f"多账号轮询：{'开启' if rotation else '关闭'}。",
                    "账号是否能参与某项搬运，由该独立任务的来源读取权限和接收发送权限决定。",
                ]
            )
            rows.append(
                [
                    (
                        "关闭多账号轮询" if rotation else "开启多账号轮询",
                        f"acct:rotation:{int(not rotation)}:confirm",
                    ),
                    ("🔎 任务账号分配", "acct:assignments:0"),
                ]
            )
        rows.extend(
            [
                [("🟢 登录搬运账号", "ref:login"), ("🔄 刷新状态", f"acct:list:{offset}")],
                [("⬅️ 设置中心", "home:config")],
            ]
        )
        await self._render(event, "\n".join(lines), rows)

    async def detail(self, event: Any, account_id: str) -> None:
        if not await self.permitted(event):
            return
        account = next((item for item in await self._accounts() if item["id"] == account_id), None)
        if account is None:
            await self._render(event, "账号不存在或已被删除。", [[("⬅️ 账号列表", "acct:list:0")]])
            return
        enabled = account.get("enabled") is True
        premium = (
            "会员"
            if account.get("premium") is True
            else "非会员"
            if account.get("premium") is False
            else "尚未检测"
        )
        phone_hint = str(account.get("phone_hint") or "未记录")
        if account_id != "primary":
            digits = re.sub(r"\D", "", phone_hint)
            phone_hint = "***" + digits[-4:] if digits else "未记录"
        lines = [
            f"👤 {_short(account.get('label') or '搬运账号', 80)}",
            f"账号 ID：{account_id}",
            f"手机号：{phone_hint}",
            f"状态：{ACCOUNT_STATUSES.get(str(account.get('status')), '状态未知')}",
            f"角色：{'监听主号' if account.get('reader') else '发送账号'}",
            f"账号开关：{'启用' if enabled else '停用'}",
            f"Premium：{premium}",
            f"人工记录的到期日：{account.get('premium_expires_at') or '未填写'}",
            f"检测时间：{account.get('checked_at') or '尚未检测'}",
        ]
        if account.get("restriction_reason"):
            lines.append(f"限制说明：{_short(account['restriction_reason'], 200)}")
        rows = []
        if account_id == "primary":
            lines.append("\n此账号来自部署配置，可查看状态；调整或删除需修改部署配置后重启。")
        else:
            rows.append(
                [
                    (
                        "⏸ 停用账号" if enabled else "▶️ 启用账号",
                        f"acct:enabled:{account_id}:{int(enabled)}:{int(not enabled)}:ask",
                    ),
                    ("🔴 删除账号", f"ref:accountpreview:{account_id}"),
                ]
            )
            if account.get("reader"):
                lines.append("\n当前账号承担实时监听，不能直接停用；删除时会确认并处理受影响任务。")
        rows.extend(
            [
                [("🔄 重新检测状态", f"acct:view:{account_id}")],
                [("⬅️ 账号列表", "acct:list:0")],
            ]
        )
        await self._render(event, "\n".join(lines), rows)

    async def set_enabled(
        self, event: CallbackQuery, account_id: str, expected: bool, desired: bool, *, apply: bool
    ) -> None:
        if not await self.permitted(event):
            return
        if self.pool is None:
            await self._answer(event, "账号服务尚未连接。", alert=True)
            return
        async with self._mutation_lock:
            account = next(
                (item for item in await self._accounts() if item["id"] == account_id), None
            )
            if account is None or bool(account.get("enabled")) != expected:
                await self._answer(event, "账号状态已改变，请刷新后重试。", alert=True)
                return
            if account_id == "primary" or (account.get("reader") and not desired):
                await self._answer(
                    event,
                    "监听主号不能直接停用，避免实时同步中断；可通过删除账号的确认流程处理。",
                    alert=True,
                )
                return
            if not apply:
                verb = "启用" if desired else "停用"
                await self._render(
                    event,
                    f"确认{verb}账号“{_short(account.get('label'), 80)}”？\n"
                    + (
                        "停用后该账号将退出发送组。"
                        if not desired
                        else "启用后将重新检测连接与权限。"
                    ),
                    [
                        [
                            (
                                f"确认{verb}",
                                f"acct:enabled:{account_id}:{int(expected)}:{int(desired)}:apply",
                            )
                        ],
                        [("取消", f"acct:view:{account_id}")],
                    ],
                )
                await self._answer(event)
                return
            changed = await self.pool.set_enabled(account_id, desired)
        if not changed:
            await self._answer(
                event, "账号未能切换；监听主号不能停用，或账号已被删除。", alert=True
            )
            return
        await self.detail(event, account_id)
        await self._answer(event, "账号已启用。" if desired else "账号已停用。")

    async def rotation(
        self, event: CallbackQuery, desired: bool, *, expected: bool | None = None
    ) -> None:
        if not await self.permitted(event):
            return
        if self.pool is None:
            await self._answer(event, "账号服务尚未连接。", alert=True)
            return
        async with self._mutation_lock:
            current = self.pool.rotation_enabled
            if expected is not None and current != expected:
                await self._answer(event, "轮询状态已改变，请刷新后重试。", alert=True)
                return
            if current == desired:
                await self._answer(event, "当前已是该轮询状态。", alert=True)
                return
            if expected is None:
                await self._render(
                    event,
                    f"确认{'开启' if desired else '关闭'}多账号轮询？\n"
                    "开启时，每项独立任务在有权限的发送账号之间轮流发送。\n"
                    "关闭时，使用该任务第一个有权限的账号。",
                    [
                        [
                            (
                                "确认修改",
                                f"acct:rotation:{int(current)}:{int(desired)}:apply",
                            )
                        ],
                        [("取消", "acct:list:0")],
                    ],
                )
                await self._answer(event)
                return
            await self.pool.set_rotation_enabled(desired)
        await self.show(event)
        await self._answer(event, "多账号轮询已开启。" if desired else "多账号轮询已关闭。")

    async def assignments(self, event: Any, offset: int = 0, *, force: bool = False) -> None:
        if not await self.permitted(event):
            return
        if self.pool is None:
            await self._render(event, "账号服务尚未连接。", [[("⬅️ 账号列表", "acct:list:0")]])
            return
        async with self.database.session() as session:
            tasks = list(await session.scalars(select(RelayTask).order_by(RelayTask.id)))
        offset = max(0, offset)
        if tasks:
            offset = min(offset, (len(tasks) - 1) // 10 * 10)
        page = tasks[offset : offset + self.assignment_page_size]
        assignments = await asyncio.gather(
            *(
                asyncio.wait_for(
                    self.pool.route_assignment(
                        task.source_chat_id,
                        task.target_chat_id,
                        task_id=task.id,
                        force=force,
                    ),
                    timeout=12,
                )
                for task in page
            ),
            return_exceptions=True,
        )
        lines = [
            "🔎 任务账号分配",
            f"共 {len(tasks)} 项独立任务，当前第 {offset // 10 + 1} 页。",
            "来源和接收频道逐项检测，A → B、C → D 各自独立分配。",
            "",
        ]
        rows: list[list[tuple[str, str]]] = []
        for task, assignment in zip(page, assignments, strict=True):
            lines.append(
                f"#{task.id} {_short(task.source_title, 20)} → {_short(task.target_title, 20)}"
            )
            if isinstance(assignment, BaseException):
                lines.append("检测失败或超时，请重新检测。")
            else:
                eligible = [item for item in assignment.accounts if item.get("eligible") is True]
                labels = "、".join(
                    str(item.get("label") or item["account_id"]) for item in eligible
                )
                lines.append(f"可用账号：{_short(labels, 100) if labels else '暂无'}")
                rejected = [
                    item for item in assignment.accounts if item.get("eligible") is not True
                ]
                for item in rejected[:2]:
                    reason = "、".join(
                        ASSIGNMENT_REASONS.get(part, "连接或权限检测失败")
                        for part in str(item.get("reason") or "").split(",")
                    )
                    lines.append(f"排除 {_short(item.get('label'), 24)}：{_short(reason, 60)}")
                if len(rejected) > 2:
                    lines.append(f"另有 {len(rejected) - 2} 个账号未通过权限检测。")
            lines.append("")
            rows.append([(f"⚙️ 任务 #{task.id}", f"task:settings:{task.id}")])
        if not tasks:
            lines.append("还没有搬运任务，先创建独立来源 → 接收绑定。")
            rows.append([("➕ 创建搬运", "home:add")])
        navigation = []
        if offset:
            navigation.append(("上一页", f"acct:assignments:{max(0, offset - 10)}"))
        if offset + self.assignment_page_size < len(tasks):
            navigation.append(("下一页", f"acct:assignments:{offset + 10}"))
        if navigation:
            rows.append(navigation)
        rows.extend(
            [
                [("🔄 重新检测本页权限", f"acct:assignrefresh:{offset}")],
                [("⬅️ 账号列表", "acct:list:0")],
            ]
        )
        await self._render(event, "\n".join(lines), rows)


def build_bot_accounts_router(manager: BotAccountManager) -> Router:
    router = Router(name="bot-account-management")

    @router.callback_query(F.data.startswith("acct:"))
    async def account_action(callback: CallbackQuery) -> None:
        if not await manager.permitted(callback):
            return
        parts = (callback.data or "").split(":")
        try:
            action = parts[1]
            if action in {"list", "assignments", "assignrefresh"} and len(parts) == 3:
                if re.fullmatch(r"[0-9]{1,8}", parts[2]) is None:
                    raise ValueError("invalid_offset")
                offset = int(parts[2])
                if action == "list":
                    await manager.show(callback, offset)
                else:
                    await manager.assignments(callback, offset, force=action == "assignrefresh")
                await callback.answer()
                return
            if action == "view" and len(parts) == 3:
                if re.fullmatch(r"primary|[1-9][0-9]{0,19}", parts[2]) is None:
                    raise ValueError("invalid_account")
                await manager.detail(callback, parts[2])
                await callback.answer()
                return
            if action == "enabled" and len(parts) == 6:
                if (
                    re.fullmatch(r"primary|[1-9][0-9]{0,19}", parts[2]) is None
                    or parts[3] not in {"0", "1"}
                    or parts[4] not in {"0", "1"}
                    or parts[3] == parts[4]
                    or parts[5] not in {"ask", "apply"}
                ):
                    raise ValueError("invalid_switch")
                await manager.set_enabled(
                    callback,
                    parts[2],
                    parts[3] == "1",
                    parts[4] == "1",
                    apply=parts[5] == "apply",
                )
                return
            if action == "rotation" and len(parts) == 4 and parts[3] == "confirm":
                if parts[2] not in {"0", "1"}:
                    raise ValueError("invalid_rotation")
                await manager.rotation(callback, parts[2] == "1")
                return
            if action == "rotation" and len(parts) == 5 and parts[4] == "apply":
                if parts[2] not in {"0", "1"} or parts[3] not in {"0", "1"}:
                    raise ValueError("invalid_rotation")
                await manager.rotation(callback, parts[3] == "1", expected=parts[2] == "1")
                return
            raise ValueError("unknown_account_action")
        except ValueError:
            await callback.answer("按钮已失效，请重新打开账号管理。", show_alert=True)
        except Exception:
            await callback.answer("账号操作未完成，请刷新状态后重试。", show_alert=True)

    return router
