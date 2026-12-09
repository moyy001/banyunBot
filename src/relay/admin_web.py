# ruff: noqa: E501
from __future__ import annotations

import asyncio
import hmac
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from aiohttp import web
from sqlalchemy import case, func, or_, select
from sqlalchemy.sql.elements import ColumnElement

from relay.account_pool import RouteAssignment, WebAccountLoginService
from relay.audit_labels import (
    audit_issue_payload,
    audit_scope_label,
    audit_status_label,
    localize_audit_issue,
)
from relay.bot_menu import BotMenuService
from relay.config import Settings
from relay.contracts import TelegramGateway
from relay.db import Database
from relay.domain import AuditScope, BatchStatus, TaskStatus
from relay.models import AuditLog, ChannelCatalogEntry, RelayAuditRun, RelayBatch, RelayTask, RunLog
from relay.operator_tools import (
    PreviewNotFound,
    health_payload,
    page_args,
    preview_payload,
    setup_payload,
)
from relay.operator_ui import OPERATOR_HTML
from relay.overview_attention import overview_attention
from relay.queueing import BatchQueueRepository
from relay.reconciliation import RelayReconciler
from relay.repositories import ProcessingRepository
from relay.rules import CustomEmojiInvariantError, InvalidRule
from relay.runtime_health import read_health
from relay.supervisor import RelaySupervisor

log = structlog.get_logger()

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
CSRF_KEY = web.RequestKey("relay_admin_csrf", str)
FRONTEND_DIRECTORY = Path(__file__).parent / "static" / "app"
OVERVIEW_PREMIUM_TIMEOUT_SECONDS = 1.0
ASSIGNMENT_REFRESH_TIMEOUT_SECONDS = 20.0

_TASK_LABELS = {
    "creating": "创建中",
    "backfilling": "历史搬运",
    "catching_up": "追赶中",
    "running": "实时运行",
    "paused": "已暂停",
    "completed": "已完成",
    "error": "失败",
}
_PHASE_LABELS = {"backfill": "历史", "draining": "追赶", "live": "实时"}
_MODE_LABELS = {
    "history_and_live": "历史 + 实时",
    "history_only": "仅历史",
    "live_only": "仅实时",
}


def _enum_value(value: object) -> str:
    raw = getattr(value, "value", value)
    return str(raw)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def _label(mapping: dict[str, str], value: object) -> str:
    raw = _enum_value(value)
    return mapping.get(raw, raw)


class LoginThrottle:
    """Small in-memory limiter that slows repeated token guesses per remote address."""

    def __init__(self, *, maximum: int = 5, window_seconds: float = 300) -> None:
        self.maximum = maximum
        self.window_seconds = window_seconds
        self._failures: dict[str, list[float]] = {}

    def allowed(self, remote: str) -> bool:
        now = time.monotonic()
        if len(self._failures) > 1024:
            self._failures = {
                key: [item for item in values if now - item < self.window_seconds]
                for key, values in self._failures.items()
                if any(now - item < self.window_seconds for item in values)
            }
        recent = [
            item for item in self._failures.get(remote, []) if now - item < self.window_seconds
        ]
        if recent:
            self._failures[remote] = recent
        else:
            self._failures.pop(remote, None)
        return len(recent) < self.maximum

    def failed(self, remote: str) -> None:
        self._failures.setdefault(remote, []).append(time.monotonic())

    def succeeded(self, remote: str) -> None:
        self._failures.pop(remote, None)


class AdminWebService:
    """Small authenticated operator dashboard served by the relay process."""

    def __init__(
        self,
        database: Database,
        supervisor: RelaySupervisor,
        reconciler: RelayReconciler,
        gateway: TelegramGateway | None = None,
        account_login: WebAccountLoginService | None = None,
        *,
        enabled: bool,
        host: str,
        port: int,
        token: str,
        cookie_secure: bool,
        settings: Settings | None = None,
        bot_probe: Callable[[], Awaitable[object]] | None = None,
        bot_menu: BotMenuService | None = None,
    ) -> None:
        self.enabled = enabled
        self.host = host
        self.port = port
        self.token = token
        self.app = create_admin_app(
            database,
            supervisor,
            reconciler,
            gateway,
            account_login,
            token=token,
            cookie_secure=cookie_secure,
            settings=settings,
            bot_probe=bot_probe,
            bot_menu=bot_menu,
        )
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        if not self.enabled:
            return
        if len(self.token) < 24 or self.token.startswith("replace_"):
            raise RuntimeError(
                "ADMIN_WEB_TOKEN must contain at least 24 non-placeholder characters"
            )
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        await log.ainfo("admin_web_started", host=self.host, port=self.port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None


def create_admin_app(
    database: Database,
    supervisor: RelaySupervisor,
    reconciler: RelayReconciler,
    gateway: TelegramGateway | None = None,
    account_login: WebAccountLoginService | None = None,
    *,
    token: str,
    cookie_secure: bool = False,
    settings: Settings | None = None,
    bot_probe: Callable[[], Awaitable[object]] | None = None,
    bot_menu: BotMenuService | None = None,
) -> web.Application:
    session_ttl_seconds = 12 * 60 * 60
    sessions: dict[str, tuple[float, str]] = {}
    login_throttle = LoginThrottle()
    action_locks: dict[int, asyncio.Lock] = {}
    overview_lock = asyncio.Lock()
    overview_cache: tuple[float, dict[str, object]] | None = None
    preview_lock = asyncio.Lock()
    setup_lock = asyncio.Lock()
    assignment_refresh_lock = asyncio.Lock()
    frontend_directory = FRONTEND_DIRECTORY

    def frontend_page(request: web.Request) -> web.Response | None:
        index = frontend_directory / "index.html"
        if not index.is_file():
            return None
        html = index.read_text(encoding="utf-8")
        csrf = request.get(CSRF_KEY, "")
        # Server-generated URL-safe CSRF value; never embed the access token.
        bootstrap = f"<script>const csrf='{csrf}';window.__RELAY_CSRF__=csrf;</script>"
        return web.Response(
            text=html.replace("</head>", bootstrap + "</head>"), content_type="text/html"
        )

    def add_security_headers(response: web.StreamResponse) -> None:
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "connect-src 'self'; font-src 'self' data:; frame-ancestors 'none'; form-action 'self'"
        )

    @web.middleware
    async def security_headers(request: web.Request, handler: Handler) -> web.StreamResponse:
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            add_security_headers(exc)
            raise
        add_security_headers(response)
        return response

    @web.middleware
    async def authentication(request: web.Request, handler: Handler) -> web.StreamResponse:
        if request.path in {"/admin/login", "/admin/health"} or request.path.startswith(
            "/admin/app/"
        ):
            return await handler(request)
        supplied = request.cookies.get("relay_admin_session", "")
        now = time.monotonic()
        if len(sessions) > 1024:
            sessions_copy = {key: value for key, value in sessions.items() if value[0] > now}
            sessions.clear()
            sessions.update(sessions_copy)
        session = sessions.get(supplied)
        if session is None or session[0] <= now:
            sessions.pop(supplied, None)
            if request.path.startswith("/admin/api/"):
                return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
            raise web.HTTPFound("/admin/login")
        request[CSRF_KEY] = session[1]
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            csrf = request.headers.get("X-Relay-CSRF", "")
            if not csrf and request.content_type == "application/x-www-form-urlencoded":
                form = await request.post()
                csrf = str(form.get("csrf", ""))
            if not hmac.compare_digest(csrf, session[1]):
                return web.json_response({"ok": False, "error": "invalid_csrf"}, status=403)
        return await handler(request)

    @web.middleware
    async def api_errors(request: web.Request, handler: Handler) -> web.StreamResponse:
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except Exception as exc:
            if not request.path.startswith("/admin/api/"):
                raise
            await log.aerror(
                "admin_web_request_failed",
                path=request.path,
                error=type(exc).__name__,
            )
            return web.json_response({"ok": False, "error": "request_failed"}, status=500)

    app = web.Application(
        middlewares=[security_headers, api_errors, authentication],
        client_max_size=15 * 1024 * 1024,
    )

    async def health(_: web.Request) -> web.Response:
        value = (
            read_health(settings.health_file, max(90, settings.maintenance_interval_seconds * 3))
            if settings
            else {"live": True, "ready": False, "state": "http_only"}
        )
        return web.json_response(
            {
                "status": "ok" if value["live"] else "unhealthy",
                "service": "telegram-relay-admin",
                "ready": value["ready"],
                "state": value["state"],
            },
            status=200 if value["live"] else 503,
        )

    async def login_page(request: web.Request) -> web.Response:
        frontend = frontend_page(request)
        if frontend is not None:
            return frontend
        error = request.query.get("error") == "1"
        return web.Response(
            text=_LOGIN_HTML.replace("__ERROR__", "访问令牌不正确，请重新输入。" if error else ""),
            content_type="text/html",
        )

    async def login_submit(request: web.Request) -> web.StreamResponse:
        remote = request.remote or "unknown"
        if not login_throttle.allowed(remote):
            return web.Response(
                text=_LOGIN_HTML.replace("__ERROR__", "尝试次数过多，请五分钟后再试。"),
                content_type="text/html",
                status=429,
                headers={"Retry-After": "300"},
            )
        form = await request.post()
        supplied = str(form.get("token", ""))
        if not hmac.compare_digest(supplied, token):
            login_throttle.failed(remote)
            if "application/json" in request.headers.get("Accept", ""):
                return web.json_response({"ok": False, "error": "invalid_admin_token"}, status=401)
            raise web.HTTPFound("/admin/login?error=1")
        login_throttle.succeeded(remote)
        session_value = secrets.token_urlsafe(32)
        csrf_value = secrets.token_urlsafe(32)
        sessions[session_value] = (time.monotonic() + session_ttl_seconds, csrf_value)
        if "application/json" in request.headers.get("Accept", ""):
            response = web.json_response({"ok": True, "csrf": csrf_value})
        else:
            response = web.Response(status=302, headers={"Location": "/admin/"})
        response.set_cookie(
            "relay_admin_session",
            session_value,
            httponly=True,
            secure=cookie_secure,
            samesite="Strict",
            path="/admin",
            max_age=session_ttl_seconds,
        )
        return response

    async def logout(request: web.Request) -> web.StreamResponse:
        sessions.pop(request.cookies.get("relay_admin_session", ""), None)
        response = web.Response(status=302, headers={"Location": "/admin/login"})
        response.del_cookie("relay_admin_session", path="/admin")
        return response

    async def dashboard(request: web.Request) -> web.Response:
        frontend = frontend_page(request)
        if frontend is not None:
            return frontend
        return web.Response(
            text=_DASHBOARD_HTML.replace("__CSRF__", request[CSRF_KEY]),
            content_type="text/html",
        )

    async def accounts_page(request: web.Request) -> web.Response:
        frontend = frontend_page(request)
        if frontend is not None:
            return frontend
        return web.Response(
            text=_ACCOUNTS_HTML.replace("__CSRF__", request[CSRF_KEY]),
            content_type="text/html",
        )

    def assignment_row(task: RelayTask, assignment: RouteAssignment | None) -> dict[str, object]:
        return {
            "task_id": task.id,
            "source": task.source_title or str(task.source_chat_id),
            "target": task.target_title or str(task.target_chat_id),
            "source_chat_id": task.source_chat_id,
            "target_chat_id": task.target_chat_id,
            "checked_at": assignment.checked_at if assignment else None,
            "stale": bool(assignment and assignment.expires_at <= time.monotonic()),
            "accounts": assignment.accounts if assignment else [],
        }

    async def account_assignments(request: web.Request) -> web.Response:
        if account_login is None:
            return web.json_response({"ok": False, "error": "account_manager_disabled"}, status=503)
        try:
            offset, limit = page_args(request.query)
        except ValueError:
            return web.json_response({"ok": False, "error": "invalid_pagination"}, status=400)
        async with database.session() as session:
            total = await session.scalar(select(func.count()).select_from(RelayTask)) or 0
            tasks = await session.scalars(
                select(RelayTask).order_by(RelayTask.id).offset(offset).limit(limit)
            )
            rows = [
                assignment_row(
                    task,
                    account_login.pool.cached_route_assignment(
                        task.source_chat_id, task.target_chat_id, task_id=task.id
                    ),
                )
                for task in tasks
            ]
        return web.json_response(
            {
                "ok": True,
                "assignments": rows,
                "total": total,
                "offset": offset,
                "limit": limit,
                "rotation_enabled": account_login.pool.rotation_enabled,
            }
        )

    async def accounts_list(_: web.Request) -> web.Response:
        if account_login is None:
            return web.json_response({"ok": False, "error": "account_manager_disabled"}, status=503)
        return web.json_response(
            {
                "ok": True,
                "accounts": await account_login.pool.public_accounts(),
                "rotation_enabled": account_login.pool.rotation_enabled,
            }
        )

    async def account_rotation(request: web.Request) -> web.Response:
        if account_login is None:
            return web.json_response({"ok": False, "error": "account_manager_disabled"}, status=503)
        payload = await account_body(request)
        if not isinstance(payload.get("enabled"), bool):
            return web.json_response({"ok": False, "error": "invalid_enabled"}, status=400)
        await account_login.pool.set_rotation_enabled(payload["enabled"])
        return web.json_response({"ok": True, "enabled": payload["enabled"]})

    async def refresh_account_assignment(request: web.Request) -> web.Response:
        if account_login is None:
            return web.json_response({"ok": False, "error": "account_manager_disabled"}, status=503)
        try:
            payload = await account_body(request)
        except ValueError:
            return web.json_response({"ok": False, "error": "invalid_task_id"}, status=400)
        task_id = payload.get("task_id")
        if type(task_id) is not int or not 1 <= task_id <= 2**63 - 1:
            return web.json_response({"ok": False, "error": "invalid_task_id"}, status=400)
        if assignment_refresh_lock.locked():
            return web.json_response({"ok": False, "error": "assignment_refresh_busy"}, status=409)
        async with assignment_refresh_lock:
            async with database.session() as session:
                task = await session.get(RelayTask, task_id)
            if task is None:
                return web.json_response({"ok": False, "error": "task_not_found"}, status=404)
            try:
                assignment = await asyncio.wait_for(
                    account_login.pool.route_assignment(
                        task.source_chat_id, task.target_chat_id, task_id=task.id, force=True
                    ),
                    timeout=ASSIGNMENT_REFRESH_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                return web.json_response({"ok": False, "error": "assignment_timeout"}, status=504)
            return web.json_response({"ok": True, "assignment": assignment_row(task, assignment)})

    async def account_body(request: web.Request) -> dict[str, Any]:
        try:
            payload = await request.json()
        except (ValueError, TypeError) as exc:
            raise ValueError("请求内容不是有效 JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("请求内容必须为对象")
        return payload

    async def account_login_start(request: web.Request) -> web.Response:
        if account_login is None:
            return web.json_response({"ok": False, "error": "account_manager_disabled"}, status=503)
        payload = await account_body(request)
        try:
            if any(key not in payload for key in ("api_id", "api_hash", "phone")):
                return web.json_response(
                    {"ok": False, "error": "invalid_account_input"}, status=400
                )
            supplied_id = payload.get("api_id")
            if isinstance(supplied_id, bool) or not re.fullmatch(
                r"[1-9][0-9]{0,9}", str(supplied_id)
            ):
                return web.json_response({"ok": False, "error": "invalid_api_id"}, status=400)
            for key, default, error in (
                ("api_hash", None, "invalid_api_hash"),
                ("phone", None, "invalid_phone"),
                ("label", "", "invalid_label"),
            ):
                if not isinstance(payload.get(key, default), str):
                    return web.json_response({"ok": False, "error": error}, status=400)
            expiry = payload.get("premium_expires_at")
            if expiry is not None and not isinstance(expiry, str):
                return web.json_response(
                    {"ok": False, "error": "invalid_premium_expiry"}, status=400
                )
            login_id = await account_login.start(
                int(str(supplied_id)),
                payload["api_hash"].strip(),
                payload["phone"].strip(),
                payload.get("label", "").strip(),
                expiry.strip() or None if expiry is not None else None,
            )
        except (KeyError, TypeError, ValueError) as exc:
            error = str(exc)
            if error not in {
                "invalid_api_id",
                "invalid_api_hash",
                "invalid_phone",
                "invalid_label",
                "invalid_premium_expiry",
                "too_many_pending_logins",
                "login_service_closed",
                "account_already_exists",
                "phone_login_pending",
                "account_verification_unavailable",
            }:
                error = "invalid_account_input"
            return web.json_response({"ok": False, "error": error}, status=400)
        except Exception as exc:
            return web.json_response(
                {"ok": False, "error": f"telegram_login_{type(exc).__name__}"}, status=400
            )
        return web.json_response({"ok": True, "login_id": login_id})

    async def account_login_complete(request: web.Request) -> web.Response:
        if account_login is None:
            return web.json_response({"ok": False, "error": "account_manager_disabled"}, status=503)
        payload = await account_body(request)
        login_id = payload.get("login_id")
        if (
            not isinstance(login_id, str)
            or not login_id
            or len(login_id) > 100
            or not isinstance(payload.get("code", ""), str)
            or not isinstance(payload.get("password", ""), str)
        ):
            return web.json_response({"ok": False, "error": "invalid_login_input"}, status=400)
        try:
            result = await account_login.complete(
                login_id,
                payload.get("code", "").strip(),
                payload.get("password", ""),
            )
        except (KeyError, TypeError, ValueError) as exc:
            error = str(exc)
            if error not in {
                "invalid_code",
                "invalid_password",
                "code_expired",
                "login session expired",
                "login_service_closed",
                "account_already_exists",
                "account_verification_unavailable",
            }:
                error = "invalid_login_input"
            return web.json_response({"ok": False, "error": error}, status=400)
        except Exception as exc:
            return web.json_response(
                {"ok": False, "error": f"telegram_login_{type(exc).__name__}"}, status=400
            )
        return web.json_response({"ok": True, **result})

    async def account_login_cancel(request: web.Request) -> web.Response:
        if account_login is None:
            return web.json_response({"ok": False, "error": "account_manager_disabled"}, status=503)
        payload = await account_body(request)
        login_id = payload.get("login_id")
        if not isinstance(login_id, str) or not login_id or len(login_id) > 100:
            return web.json_response({"ok": False, "error": "invalid_login_input"}, status=400)
        cancelled = await account_login.cancel(login_id)
        return web.json_response({"ok": True, "cancelled": cancelled})

    async def account_toggle(request: web.Request) -> web.Response:
        if account_login is None:
            return web.json_response({"ok": False, "error": "account_manager_disabled"}, status=503)
        payload = await account_body(request)
        if not isinstance(payload.get("enabled"), bool):
            return web.json_response({"ok": False, "error": "invalid_enabled"}, status=400)
        changed = await account_login.pool.set_enabled(
            request.match_info["account_id"], payload["enabled"]
        )
        return web.json_response({"ok": changed}, status=200 if changed else 404)

    async def overview(_: web.Request) -> web.Response:
        nonlocal overview_cache
        async with overview_lock:
            now = time.monotonic()
            if overview_cache is None or now - overview_cache[0] > 3:
                overview_cache = (
                    now,
                    await _overview_payload(database, supervisor, gateway),
                )
            payload = overview_cache[1]
        return web.json_response(payload)

    async def tasks_list(request: web.Request) -> web.Response:
        try:
            offset = int(request.query.get("offset", "0"))
            limit = int(request.query.get("limit", "20"))
            selected_id = int(request.query.get("selected_id", "0"))
            query = request.query.get("q", "").strip()
            status = request.query.get("status", "")
            blocked = request.query.get("blocked", "false")
            if (
                not 0 <= offset <= 10_000_000
                or not 1 <= limit <= 100
                or not 0 <= selected_id <= 9_223_372_036_854_775_807
                or len(query) > 128
                or (status and status not in {item.value for item in TaskStatus})
                or blocked not in {"true", "false"}
            ):
                raise ValueError("invalid pagination")
        except ValueError:
            return web.json_response(
                {
                    "ok": False,
                    "error": "任务分页参数无效，请检查页码、搜索词和状态",
                    "code": "invalid_task_page",
                },
                status=400,
            )
        return web.json_response(
            await _task_page_payload(
                database,
                offset=offset,
                limit=limit,
                query=query,
                status=status,
                selected_id=selected_id,
                blocked_only=blocked == "true",
            )
        )

    async def task_action(request: web.Request) -> web.Response:
        nonlocal overview_cache
        try:
            task_id = int(request.match_info["task_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "invalid_task_id"}, status=400)
        action = request.match_info["action"]
        if action not in {"pause", "resume", "audit", "retry"}:
            return web.json_response({"ok": False, "error": "unknown_action"}, status=404)
        lock = action_locks.setdefault(task_id, asyncio.Lock())
        async with lock:
            async with database.session() as session:
                task = await session.get(RelayTask, task_id)
                if task is None:
                    return web.json_response({"ok": False, "error": "task_not_found"}, status=404)
                before = {"status": _enum_value(task.status), "paused": task.paused}

            result: dict[str, Any] = {"ok": True, "task_id": task_id, "action": action}
            if action in {"resume", "retry"} and not getattr(gateway, "has_reader", True):
                return web.json_response(
                    {"ok": False, "error": "请先登录搬运账号，再开始、恢复或补搬任务"},
                    status=400,
                )
            if action == "pause":
                await supervisor.pause_task(task_id)
            elif action == "resume":
                await supervisor.resume_task(task_id)
            elif action == "audit":
                report = await reconciler.audit_task(task_id, AuditScope.MANUAL)
                result["audit"] = {
                    "status": report.status.value,
                    "status_label": audit_status_label(report.status),
                    "checked_batches": report.checked_batches,
                    "checked_messages": report.checked_messages,
                    "issues": len(report.issues),
                    "issue_details": [audit_issue_payload(item) for item in report.issues],
                }
            else:
                confirmation: dict[str, Any] = {}
                if request.can_read_body:
                    try:
                        value = await request.json()
                        if isinstance(value, dict):
                            confirmation = value
                    except (ValueError, TypeError):
                        return web.json_response(
                            {"ok": False, "error": "请求内容不是有效 JSON"}, status=400
                        )
                async with database.session() as session:
                    legacy = await ProcessingRepository(session).reset_failed(task_id)
                    queued = await BatchQueueRepository(session).retry(
                        task_id,
                        confirmed_not_delivered=confirmation.get("confirmed_not_delivered") is True,
                    )
                    task = await session.get(RelayTask, task_id)
                count = legacy + queued
                if count:
                    if task is not None and not task.paused:
                        await supervisor.wake_task(task_id)
                result["retry_count"] = count
                result["requires_resume"] = bool(task is not None and task.paused)

            async with database.session() as session:
                refreshed = await session.get(RelayTask, task_id)
                after = (
                    {"status": _enum_value(refreshed.status), "paused": refreshed.paused}
                    if refreshed is not None
                    else None
                )
                session.add(
                    AuditLog(
                        admin_user_id=0,
                        action=f"web.{action}",
                        object_type="relay_task",
                        object_id=str(task_id),
                        before=before,
                        after=after,
                    )
                )
            result["task"] = after
            overview_cache = None
            # Control and audit are committed. The supervised periodic menu service
            # refreshes tracked cards; Telegram edits must not hold this response.
            result["bot_sync"] = {"pending": bool(bot_menu)}
        return web.json_response(result)

    async def tools_page(request: web.Request) -> web.Response:
        frontend = frontend_page(request)
        if frontend is not None:
            return frontend
        return web.Response(
            text=OPERATOR_HTML.replace("__CSRF__", request[CSRF_KEY]),
            content_type="text/html",
        )

    async def operations_health(request: web.Request) -> web.Response:
        try:
            offset, limit = page_args(request.query)
        except ValueError:
            return web.json_response({"ok": False, "error": "invalid_pagination"}, status=400)
        return web.json_response(
            await health_payload(database, supervisor, settings, gateway, offset, limit)
        )

    async def operations_setup(request: web.Request) -> web.Response:
        try:
            offset, limit = page_args(request.query)
        except ValueError:
            return web.json_response({"ok": False, "error": "invalid_pagination"}, status=400)
        if setup_lock.locked():
            return web.json_response({"ok": False, "error": "setup_busy"}, status=409)
        async with setup_lock:
            result = await setup_payload(
                database,
                gateway,
                account_login,
                settings,
                bot_probe,
                offset,
                limit,
                force=request.method == "POST",
            )
        return web.json_response(result)

    async def operations_preview(request: web.Request) -> web.Response:
        if preview_lock.locked():
            return web.json_response({"ok": False, "error": "preview_busy"}, status=409)
        async with preview_lock:
            try:
                body = await request.json()
                result = await preview_payload(database, gateway, body)
            except PreviewNotFound as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=404)
            except (InvalidRule, CustomEmojiInvariantError) as exc:
                return web.json_response(
                    {"ok": False, "error": "invalid_rule_or_entity", "detail": str(exc)}, status=400
                )
            except (ValueError, TypeError, UnicodeError):
                return web.json_response(
                    {"ok": False, "error": "invalid_preview_input"}, status=400
                )
            except TimeoutError:
                return web.json_response({"ok": False, "error": "source_read_timeout"}, status=504)
            except Exception:
                return web.json_response({"ok": False, "error": "preview_failed"}, status=500)
        return web.json_response(result)

    async def admin_session(request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "csrf": request[CSRF_KEY], "username": "管理员"})

    if frontend_directory.is_dir():
        app.router.add_static("/admin/app/", frontend_directory, show_index=False)
    app.router.add_get("/admin/api/session", admin_session)
    app.router.add_get("/admin/tools", tools_page)
    app.router.add_get("/admin/api/operations/health", operations_health)
    app.router.add_get("/admin/api/operations/setup", operations_setup)
    app.router.add_post("/admin/api/operations/setup/refresh", operations_setup)
    app.router.add_post("/admin/api/operations/preview", operations_preview)
    app.router.add_get("/admin/health", health)
    app.router.add_get("/admin/login", login_page)
    app.router.add_post("/admin/login", login_submit)
    app.router.add_post("/admin/logout", logout)
    app.router.add_get("/admin/", dashboard)
    app.router.add_get("/admin/accounts", accounts_page)
    app.router.add_get("/admin/api/accounts", accounts_list)
    app.router.add_post("/admin/api/accounts/rotation", account_rotation)
    app.router.add_get("/admin/api/accounts/assignments", account_assignments)
    app.router.add_post("/admin/api/accounts/assignments/refresh", refresh_account_assignment)
    app.router.add_post("/admin/api/accounts/login/start", account_login_start)
    app.router.add_post("/admin/api/accounts/login/complete", account_login_complete)
    app.router.add_post("/admin/api/accounts/login/cancel", account_login_cancel)
    app.router.add_post("/admin/api/accounts/{account_id}/toggle", account_toggle)
    app.router.add_get("/admin/api/overview", overview)
    app.router.add_get("/admin/api/tasks", tasks_list)
    from relay.admin_management import register_management_routes

    def invalidate_overview() -> None:
        nonlocal overview_cache
        overview_cache = None

    register_management_routes(
        app, database, supervisor, gateway, settings, bot_menu, action_locks, invalidate_overview
    )
    from relay.authorization_admin import register_authorization_routes
    from relay.channel_web import register_channel_routes
    from relay.content_admin import register_content_routes
    from relay.image_api_web import register_image_api_routes
    from relay.latency_web import register_latency_routes

    register_latency_routes(app, database, getattr(supervisor, "timings", None))
    register_content_routes(app, database, supervisor, bot_menu, action_locks, invalidate_overview)
    register_image_api_routes(
        app, getattr(getattr(supervisor, "processor", None), "image_api", None)
    )
    register_authorization_routes(
        app, database, settings, supervisor, account_login, invalidate_overview
    )
    register_channel_routes(app, database, gateway, settings, invalidate=invalidate_overview)
    app.router.add_post("/admin/api/tasks/{task_id}/{action}", task_action)
    return app


def _task_item(
    task: RelayTask, counts: dict[str, int], audit: RelayAuditRun | None
) -> dict[str, object]:
    total = sum(counts.values())
    success = counts.get(BatchStatus.SUCCESS.value, 0)
    return {
        "id": task.id,
        "source": task.source_title,
        "target": task.target_title,
        "status": _enum_value(task.status),
        "status_label": _label(_TASK_LABELS, task.status),
        "phase": _enum_value(task.phase),
        "phase_label": _label(_PHASE_LABELS, task.phase),
        "mode": _enum_value(task.relay_mode),
        "mode_label": _label(_MODE_LABELS, task.relay_mode),
        "paused": task.paused,
        "failure_count": task.failure_count,
        "source_cursor": task.delivery_cursor,
        "source_highwater": task.discovered_highwater,
        "batches": {
            "total": total,
            "success": success,
            "pending": counts.get(BatchStatus.QUEUED.value, 0)
            + counts.get(BatchStatus.SENDING.value, 0),
            "failed": counts.get(BatchStatus.FAILED.value, 0)
            + counts.get(BatchStatus.AMBIGUOUS.value, 0)
            + counts.get(BatchStatus.UNSUPPORTED.value, 0),
        },
        "audit": (
            {
                "status": _enum_value(audit.status),
                "status_label": audit_status_label(audit.status),
                "issues": len(audit.issues),
                "completed_at": _iso(audit.completed_at),
            }
            if audit is not None
            else None
        ),
        "updated_at": _iso(task.updated_at),
    }


async def _task_page_payload(
    database: Database,
    *,
    offset: int,
    limit: int,
    query: str = "",
    status: str = "",
    selected_id: int = 0,
    blocked_only: bool = False,
) -> dict[str, object]:
    # The DB filters and slices first; aggregates are bounded to this page (+ one pin).
    criteria: list[ColumnElement[bool]] = []
    if blocked_only:
        criteria.append(
            select(RelayBatch.id)
            .where(
                RelayBatch.task_id == RelayTask.id,
                RelayBatch.status.in_(
                    [BatchStatus.FAILED, BatchStatus.AMBIGUOUS, BatchStatus.UNSUPPORTED]
                ),
            )
            .exists()
        )
    if query:
        matches = [
            RelayTask.source_title.icontains(query, autoescape=True),
            RelayTask.target_title.icontains(query, autoescape=True),
        ]
        if query.isascii() and query.isdecimal() and len(query) <= 19:
            number = int(query)
            if number <= 9_223_372_036_854_775_807:
                matches.append(RelayTask.id == number)
        criteria.append(or_(*matches))
    if status:
        effective_status = case(
            (RelayTask.status.in_([TaskStatus.ERROR, TaskStatus.COMPLETED]), RelayTask.status),
            (RelayTask.paused.is_(True), TaskStatus.PAUSED.value),
            else_=RelayTask.status,
        )
        criteria.append(effective_status == status)
    async with database.session() as session:
        total = int(
            await session.scalar(select(func.count()).select_from(RelayTask).where(*criteria)) or 0
        )
        tasks = list(
            await session.scalars(
                select(RelayTask)
                .where(*criteria)
                .order_by(RelayTask.id.desc())
                .offset(offset)
                .limit(limit)
            )
        )
        selected = await session.get(RelayTask, selected_id) if selected_id else None
        task_ids = [task.id for task in tasks]
        if selected is not None and selected.id not in task_ids:
            task_ids.append(selected.id)
        counts: dict[int, dict[str, int]] = {}
        latest: dict[int, RelayAuditRun] = {}
        if task_ids:
            rows = await session.execute(
                select(RelayBatch.task_id, RelayBatch.status, func.count())
                .where(RelayBatch.task_id.in_(task_ids))
                .group_by(RelayBatch.task_id, RelayBatch.status)
            )
            for task_id, batch_status, count in rows:
                counts.setdefault(int(task_id), {})[_enum_value(batch_status)] = int(count)
            ranked = (
                select(
                    RelayAuditRun.id,
                    func.row_number()
                    .over(
                        partition_by=RelayAuditRun.task_id,
                        order_by=(RelayAuditRun.created_at.desc(), RelayAuditRun.id.desc()),
                    )
                    .label("position"),
                )
                .where(RelayAuditRun.task_id.in_(task_ids))
                .subquery()
            )
            audits = await session.scalars(
                select(RelayAuditRun)
                .join(ranked, RelayAuditRun.id == ranked.c.id)
                .where(ranked.c.position == 1)
            )
            latest = {audit.task_id: audit for audit in audits}
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(tasks) < total,
        "items": [_task_item(task, counts.get(task.id, {}), latest.get(task.id)) for task in tasks],
        "selected": (
            _task_item(selected, counts.get(selected.id, {}), latest.get(selected.id))
            if selected is not None
            else None
        ),
    }


async def _overview_payload(
    database: Database,
    supervisor: RelaySupervisor,
    gateway: TelegramGateway | None = None,
) -> dict[str, object]:
    telegram_premium: bool | None = None
    if gateway is not None:
        try:
            # Optional Telegram metadata must not hold up local task and channel data.
            async with asyncio.timeout(OVERVIEW_PREMIUM_TIMEOUT_SECONDS):
                telegram_premium = await gateway.account_is_premium()
        except Exception as exc:
            await log.awarning("premium_status_unavailable", error=type(exc).__name__)
    active_statuses = [
        TaskStatus.BACKFILLING,
        TaskStatus.CATCHING_UP,
        TaskStatus.RUNNING,
    ]
    blocking_statuses = [
        BatchStatus.FAILED,
        BatchStatus.AMBIGUOUS,
        BatchStatus.UNSUPPORTED,
    ]
    async with database.session() as session:
        channel_counts: dict[str, int] = {
            kind: count
            for kind, count in (
                await session.execute(
                    select(ChannelCatalogEntry.kind, func.count()).group_by(
                        ChannelCatalogEntry.kind
                    )
                )
            ).all()
        }
        tasks = list(
            await session.scalars(select(RelayTask).order_by(RelayTask.id.desc()).limit(200))
        )
        task_ids = [task.id for task in tasks]
        batch_rows = list(
            (
                await session.execute(
                    select(RelayBatch.task_id, RelayBatch.status, func.count())
                    .where(RelayBatch.task_id.in_(task_ids))
                    .group_by(RelayBatch.task_id, RelayBatch.status)
                    .order_by(RelayBatch.task_id)
                )
            ).all()
        )
        total_tasks = int(await session.scalar(select(func.count()).select_from(RelayTask)) or 0)
        active_tasks = int(
            await session.scalar(
                select(func.count())
                .select_from(RelayTask)
                .where(RelayTask.paused.is_(False), RelayTask.status.in_(active_statuses))
            )
            or 0
        )
        paused_tasks = int(
            await session.scalar(
                select(func.count()).select_from(RelayTask).where(RelayTask.paused.is_(True))
            )
            or 0
        )
        total_batches = int(await session.scalar(select(func.count()).select_from(RelayBatch)) or 0)
        successful_batches = int(
            await session.scalar(
                select(func.count())
                .select_from(RelayBatch)
                .where(RelayBatch.status == BatchStatus.SUCCESS)
            )
            or 0
        )
        failed_batches = int(
            await session.scalar(
                select(func.count())
                .select_from(RelayBatch)
                .where(RelayBatch.status.in_(blocking_statuses))
            )
            or 0
        )
        attention = await overview_attention(
            session, getattr(supervisor, "timings", None), tasks, has_blockers=bool(failed_batches)
        )
        audits = list(
            await session.scalars(
                select(RelayAuditRun).order_by(RelayAuditRun.created_at.desc()).limit(20)
            )
        )
        logs = list(
            await session.scalars(select(RunLog).order_by(RunLog.created_at.desc()).limit(12))
        )

    batches: dict[int, dict[str, int]] = {}
    for task_id, status, count in batch_rows:
        batches.setdefault(int(task_id), {})[_enum_value(status)] = int(count)

    latest_audit: dict[int, RelayAuditRun] = {}
    for audit in audits:
        latest_audit.setdefault(audit.task_id, audit)

    task_items: list[dict[str, object]] = []
    for task in tasks:
        counts = batches.get(task.id, {})
        task_items.append(_task_item(task, counts, latest_audit.get(task.id)))

    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "onboarding": {
            "account_ready": gateway is not None and bool(getattr(gateway, "has_reader", True)),
            "source_channels": int(channel_counts.get("source", 0)),
            "receiver_channels": int(channel_counts.get("receiver", 0)),
        },
        "summary": {
            "tasks": total_tasks,
            "active": active_tasks,
            "paused": paused_tasks,
            "runtime_loaded": len(supervisor.runtimes),
            "batches": total_batches,
            "successful_batches": successful_batches,
            "failed_batches": failed_batches,
            "telegram_premium": telegram_premium,
            "custom_emoji_protection": True,
        },
        "attention": attention,
        "tasks": task_items,
        "audits": [
            {
                "id": item.id,
                "task_id": item.task_id,
                "scope": _enum_value(item.scope),
                "scope_label": audit_scope_label(item.scope),
                "status": _enum_value(item.status),
                "status_label": audit_status_label(item.status),
                "checked_batches": item.checked_batches,
                "checked_messages": item.checked_messages,
                "issues": len(item.issues),
                "issue_details": [localize_audit_issue(issue) for issue in item.issues],
                "completed_at": _iso(item.completed_at),
            }
            for item in audits
        ],
        "logs": [
            {
                "id": item.id,
                "task_id": item.task_id,
                "level": item.level,
                "event": item.event,
                "created_at": _iso(item.created_at),
            }
            for item in logs
        ],
    }


_ACCOUNTS_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Telegram 账号与任务轮询</title><style>
:root{color-scheme:dark;--bg:#090d14;--panel:#121a27;--line:#2b3749;--ink:#edf2fa;--muted:#93a0b4;--accent:#ff7657;--ok:#58d6af;--bad:#ff8ca1;--warn:#f3bd63}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:"Microsoft YaHei",sans-serif}.shell{display:grid;grid-template-columns:238px minmax(0,1fr);min-height:100vh}.side{background:#0d131d;border-right:1px solid var(--line);padding:26px 18px;position:sticky;top:0;height:100vh}.brand{font-size:20px;font-weight:900}.brand small{display:block;color:var(--accent);font-size:10px;letter-spacing:.18em;margin-bottom:7px}.nav{display:grid;gap:7px;margin-top:30px}.nav a{color:var(--muted);text-decoration:none;padding:11px 12px;border-radius:9px}.nav a:hover,.nav a.active{background:#192334;color:var(--ink)}.side-note{position:absolute;left:18px;right:18px;bottom:24px;border:1px solid var(--line);border-radius:12px;padding:12px;font-size:12px;color:var(--muted)}.wrap{width:100%;max-width:1180px;margin:auto;padding:30px 28px 48px}a{color:var(--accent)}h1{font-size:36px;margin-bottom:8px}.eyebrow{font-size:11px;letter-spacing:.16em;color:var(--accent);text-transform:uppercase}.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:24px 0}.stat{border:1px solid var(--line);border-radius:14px;background:linear-gradient(145deg,#172131,var(--panel));padding:16px}.stat span{font-size:11px;color:var(--muted)}.stat b{display:block;font-size:28px;margin-top:7px}.grid{display:grid;grid-template-columns:minmax(300px,.8fr) minmax(420px,1.2fr);gap:18px}.card{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:20px}.wide{margin-top:18px}.headrow{display:flex;justify-content:space-between;align-items:center;gap:12px}.controls{display:flex;gap:8px;flex-wrap:wrap}.recommend-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-top:14px}.recommend{padding:15px;border:1px solid var(--line);border-radius:12px;background:#0d1420}.recommend b{display:block;margin-bottom:7px}.recommend p{margin:5px 0;color:var(--muted);font-size:12px;line-height:1.65}.recommend-note{margin:14px 0 0;padding:12px;border-left:3px solid var(--warn);background:#1b1b1a;color:var(--muted);font-size:12px;line-height:1.7}label{display:block;color:var(--muted);font-size:12px;margin:12px 0 5px}input{width:100%;padding:11px;border-radius:9px;border:1px solid var(--line);background:#0d1420;color:var(--ink)}button{padding:9px 12px;border:0;border-radius:9px;background:var(--accent);font-weight:800;cursor:pointer}button:disabled{opacity:.45;cursor:not-allowed}.submit{margin-top:14px}.secondary{background:#243044;color:var(--ink)}.account{padding:14px 0;border-bottom:1px solid var(--line);display:flex;justify-content:space-between;align-items:center;gap:14px}.account:last-child{border-bottom:0}.account small{line-height:1.75}.right{text-align:right;min-width:82px}.right button{margin-top:7px;font-size:11px}.assignment{padding:16px 0;border-bottom:1px solid var(--line)}.assignment:last-child{border-bottom:0}.route{font-weight:800;margin-bottom:10px}.chips{display:flex;gap:8px;flex-wrap:wrap}.chip{border:1px solid var(--line);padding:7px 9px;border-radius:9px;font-size:12px}.chip.ok{border-color:#2f806a}.chip.bad{border-color:#783848}.ok{color:var(--ok)}.bad{color:var(--bad)}.warn{color:var(--warn)}.muted{color:var(--muted)}#step2{display:none}@media(max-width:900px){.shell{grid-template-columns:1fr}.side{position:static;height:auto;display:flex;justify-content:space-between;align-items:center;padding:16px 20px}.nav{display:none}.side-note{position:static}.stats{grid-template-columns:repeat(2,1fr)}.recommend-grid{grid-template-columns:1fr}}@media(max-width:760px){.wrap{padding:22px 14px}.grid{grid-template-columns:1fr}.account{align-items:flex-start;flex-direction:column}.right{text-align:left}.headrow{align-items:flex-start;flex-direction:column}}
</style></head><body><div class="shell"><aside class="side"><div><div class="brand"><small>TELEGRAM RELAY</small>Control Room</div><nav class="nav"><a href="/admin/">运行总览</a><a class="active" href="/admin/accounts">账号与轮询</a><a href="/admin/tools">配置与健康中心</a><a href="/admin/#tasks">搬运任务</a><a href="/admin/#audits">核对记录</a><a href="/admin/#events">系统事件</a></nav></div><div class="side-note">自动分配引擎<br><b class="ok">权限感知 · 已启用</b></div></aside><main class="wrap"><div class="eyebrow">Account orchestration</div><h1>账号与任务轮询</h1><p class="muted">账号加入来源和目标频道后，系统按任务检测权限并自动建立独立账号组。普通帖子在任务组内轮询；自定义表情只选择组内 Premium 账号。</p><section class="stats"><article class="stat"><span>已添加账号</span><b id="statsAccounts">—</b></article><article class="stat"><span>Premium 账号</span><b id="statsPremium">—</b></article><article class="stat"><span>搬运任务</span><b id="statsTasks">—</b></article><article class="stat"><span>本页可用分配（含缓存）</span><b id="statsEligible">—</b></article></section><section class="card"><div class="headrow"><div><h2>部署推荐</h2><p class="muted">按任务数、媒体量和自定义表情需求选择，先小规格上线，再根据 CPU、内存和 FloodWait 扩容账号或服务器。</p></div></div><div class="recommend-grid"><article class="recommend"><b>轻量 · 1–2 个任务</b><p>账号：2 个（1 主用 + 1 备用）</p><p>服务器：2 核 / 4 GB / 20 GB SSD</p><p>地区：香港、新加坡或日本</p></article><article class="recommend"><b>标准 · 3–10 个任务</b><p>账号：3–5 个，至少 2 个 Premium</p><p>服务器：4 核 / 8 GB / 40 GB SSD</p><p>地区：选择到 Telegram 延迟低且网络稳定的区域</p></article><article class="recommend"><b>高负载 · 10 个以上任务</b><p>账号：6 个以上，按实际限流继续增加</p><p>服务器：8 核 / 16 GB / 80 GB SSD</p><p>地区：优先稳定线路；媒体多时提高带宽和磁盘</p></article></div><p class="recommend-note"><b>账号要求：</b>参与某个任务轮询的账号都必须加入该任务的来源频道和目标频道，并具备目标发帖/媒体权限；搬运自定义表情的候选账号需要 Premium。账号手机号地区不必与服务器地区一致，但应避免频繁切换登录国家或 IP。</p></section><div class="grid wide"><section class="card"><h2>添加账号</h2><div id="step1"><label>账号名称</label><input id="label" maxlength="80" placeholder="例如：会员账号 1"><label>API ID</label><input id="apiId" inputmode="numeric"><label>API Hash</label><input id="apiHash" type="password" maxlength="32"><label>手机号（含国家区号）</label><input id="phone" placeholder="+8613800000000"><label>Premium 到期日（Telegram API 不提供，选填）</label><input id="premiumExpiry" type="date"><button class="submit" onclick="sendCode()">发送验证码</button></div><div id="step2"><label>Telegram 验证码</label><input id="code" inputmode="numeric" autocomplete="one-time-code"><label>两步验证密码（没有可留空）</label><input id="password" type="password" maxlength="256"><button class="submit" onclick="completeLogin()">完成登录</button></div><p id="message" class="muted"></p></section><section class="card"><div class="headrow"><h2>账号状态</h2><button id="rotation" class="secondary" onclick="toggleRotation()">读取中…</button></div><div id="accounts">正在读取…</div></section></div><section class="card wide"><div class="headrow"><div><h2>任务自动分配</h2><p class="muted">合格条件：能读取来源频道，同时能向目标频道发送消息和媒体。</p></div><div class="controls"><button class="secondary" onclick="loadAssignments(0)">查看缓存</button><button id="assignPrev" class="secondary" disabled onclick="loadAssignments(assignOffset-10)">上一页</button><button id="assignNext" class="secondary" disabled onclick="loadAssignments(assignOffset+10)">下一页</button></div></div><div id="assignments">点击“查看缓存”浏览任务；仅手动检测单项时查询 Telegram。</div></section></main></div><script>
const csrf='__CSRF__';let loginId='',rotationEnabled=true;const $=id=>document.getElementById(id);const esc=s=>String(s??'').replace(/[&<>'"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
async function api(url,body={}){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json','X-Relay-CSRF':csrf},body:JSON.stringify(body)});const d=await r.json();if(!r.ok||!d.ok)throw new Error(d.error||`HTTP ${r.status}`);return d}
const limit=v=>v===true?'受限':v===false?'正常':'未知';const status={online:'在线',restricted:'受限',frozen:'冻结',offline:'离线',disabled:'已停用',invalid_session:'登录失效',error:'检测失败'};const reason={source_unreadable:'来源不可读',target_messages_forbidden:'目标禁止发消息',target_media_forbidden:'目标禁止发媒体'};
function renderAccounts(items){$('accounts').innerHTML=items.map(a=>`<div class="account"><span><b>${esc(a.label)}</b><br><small class="muted">${esc(a.phone_hint)} · 状态 ${esc(status[a.status]||a.status)} · Premium ${a.premium===true?'是':a.premium===false?'否':'未知'}${a.premium_expires_at?' · 到期 '+esc(a.premium_expires_at):''}${a.reader?' · 监听主号':''}<br>冻结 ${a.frozen?'是':'否'} · 收取 ${limit(a.receive_restricted)} · 发送 ${limit(a.send_restricted)}${a.restriction_reason?' · '+esc(a.restriction_reason):''}</small></span><span class="right ${a.connected?'ok':a.enabled?'bad':'muted'}">${a.connected?'已连接':a.enabled?'未连接':'已停用'}${a.id==='primary'||a.reader?'':`<br><button class="secondary" onclick="toggleAccount('${encodeURIComponent(a.id)}',${!a.enabled})">${a.enabled?'停用':'启用'}</button>`}</span></div>`).join('')||'暂无账号'}
let assignOffset=0,assignSeq=0,checking=false;
function renderAssignments(items){$('assignments').innerHTML=items.map(t=>{const eligible=t.accounts.filter(a=>a.eligible);return `<div class="assignment"><div class="route">任务 #${t.task_id}　${esc(t.source)} → ${esc(t.target)}　<span class="${eligible.length?'ok':'bad'}">${t.checked_at?eligible.length+' 个可用账号':'尚未检测'}</span></div><div class="chips">${t.accounts.map(a=>`<span class="chip ${a.eligible?'ok':'bad'}"><b>${esc(a.label)}</b> · ${a.eligible?'已分配':'未分配'}${a.premium===true?' · Premium':''}${a.reason?' · '+esc(a.reason.split(',').map(x=>reason[x]||x).join('、')):''}</span>`).join('')||''}</div><small class="muted">${t.checked_at?'最近检测 '+esc(t.checked_at)+(t.stale?'（已过期）':''):'无缓存'}</small> <button class="secondary" onclick="refreshAssignment(${t.task_id})">检测此任务</button></div>`}).join('')||'<span class="muted">暂无搬运任务；创建任务后会自动检测和分配。</span>'}
async function load(){try{const r=await fetch('/admin/api/accounts',{cache:'no-store'});const d=await r.json();if(!r.ok||!d.ok)throw new Error(d.error||`HTTP ${r.status}`);rotationEnabled=d.rotation_enabled!==false;$('rotation').textContent=rotationEnabled?'轮询：已开启':'轮询：已关闭';const accounts=d.accounts||[];$('statsAccounts').textContent=accounts.length;$('statsPremium').textContent=accounts.filter(a=>a.premium===true).length;renderAccounts(accounts)}catch(e){$('message').textContent='读取失败：'+e.message}}
async function toggleRotation(){try{await api('/admin/api/accounts/rotation',{enabled:!rotationEnabled});await load()}catch(e){$('message').textContent='设置失败：'+e.message}}
async function loadAssignments(offset){const seq=++assignSeq;try{const r=await fetch('/admin/api/accounts/assignments?limit=10&offset='+offset,{cache:'no-store'});const d=await r.json();if(!r.ok||!d.ok)throw new Error(d.error||`HTTP ${r.status}`);if(seq!==assignSeq)return;assignOffset=offset;renderAssignments(d.assignments);$('statsTasks').textContent=d.total;$('statsEligible').textContent=d.assignments.reduce((n,t)=>n+t.accounts.filter(a=>a.eligible).length,0);$('assignPrev').disabled=offset===0;$('assignNext').disabled=offset+10>=d.total}catch(e){$('message').textContent='读取失败：'+e.message}}
async function refreshAssignment(id){if(checking)return;checking=true;try{await api('/admin/api/accounts/assignments/refresh',{task_id:id});await loadAssignments(assignOffset);$('message').textContent='任务 #'+id+' 权限已检测。'}catch(e){$('message').textContent='检测失败：'+e.message}finally{checking=false}}
async function toggleAccount(id,enabled){try{await api('/admin/api/accounts/'+id+'/toggle',{enabled});await load()}catch(e){$('message').textContent='操作失败：'+e.message}}
async function sendCode(){try{const d=await api('/admin/api/accounts/login/start',{label:$('label').value,api_id:$('apiId').value,api_hash:$('apiHash').value,phone:$('phone').value,premium_expires_at:$('premiumExpiry').value});loginId=d.login_id;$('step1').style.display='none';$('step2').style.display='block';$('message').textContent='验证码已发送到 Telegram。'}catch(e){$('message').textContent='发送失败：'+e.message}}
async function completeLogin(){try{const d=await api('/admin/api/accounts/login/complete',{login_id:loginId,code:$('code').value,password:$('password').value});if(d.password_required){$('message').textContent='此账号需要填写两步验证密码。';return}$('message').textContent='账号登录成功，可在任务分配中手动检测权限。';$('password').value='';$('code').value='';$('step2').style.display='none';await load()}catch(e){$('message').textContent='登录失败：'+e.message}}
load();setInterval(load,30000);
</script></body></html>"""

_LOGIN_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Relay Control · 登录</title><style>
:root{color-scheme:dark;--ink:#e8edf6;--muted:#8d99ad;--panel:#111824;--line:#263142;--accent:#ff7657}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:radial-gradient(circle at 20% 10%,#263653 0,transparent 35%),#090d14;color:var(--ink);font-family:Inter,"PingFang SC","Microsoft YaHei",sans-serif}
.card{width:min(420px,calc(100vw - 32px));padding:34px;border:1px solid var(--line);border-radius:22px;background:rgba(17,24,36,.94);box-shadow:0 30px 80px #0008}.mark{font-size:12px;letter-spacing:.18em;color:var(--accent);text-transform:uppercase}.title{font-size:30px;margin:12px 0 8px}.desc{color:var(--muted);line-height:1.7;margin:0 0 26px}.error{min-height:22px;color:#ff9a88;font-size:14px;margin-bottom:8px}label{display:block;font-size:13px;color:var(--muted);margin-bottom:8px}input{width:100%;border:1px solid var(--line);border-radius:12px;padding:14px;background:#090e17;color:var(--ink);outline:none}input:focus{border-color:var(--accent);box-shadow:0 0 0 3px #ff765722}button{width:100%;margin-top:14px;border:0;border-radius:12px;padding:14px;background:var(--accent);color:#170c08;font-weight:800;cursor:pointer}
</style></head><body><main class="card"><div class="mark">Telegram Relay</div><h1 class="title">运营控制台</h1><p class="desc">输入部署配置中的后台访问令牌。凭据只用于建立本机管理会话。</p><div class="error">__ERROR__</div><form method="post" action="/admin/login"><label for="token">后台访问令牌</label><input id="token" name="token" type="password" autocomplete="current-password" autofocus required><button type="submit">进入控制台</button></form></main></body></html>"""


_DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Relay Control</title><style>
:root{color-scheme:dark;--bg:#090d14;--panel:#111824;--panel2:#151e2c;--line:#263142;--ink:#e8edf6;--muted:#8d99ad;--accent:#ff7657;--mint:#58d6af;--amber:#f3bd63;--red:#ff6b78}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:Inter,"PingFang SC","Microsoft YaHei",sans-serif}.shell{display:grid;grid-template-columns:240px 1fr;min-height:100vh}.side{border-right:1px solid var(--line);padding:26px 20px;position:sticky;top:0;height:100vh;background:#0c111a}.brand{font-weight:900;font-size:20px}.brand small{display:block;color:var(--accent);font-size:10px;letter-spacing:.17em;margin-bottom:8px}.nav{margin-top:34px;display:grid;gap:8px}.nav a{padding:11px 12px;border-radius:10px;color:var(--muted);text-decoration:none}.nav a:hover,.nav a.active{background:var(--panel2);color:var(--ink)}.logout{position:absolute;left:20px;right:20px;bottom:24px}.ghost{border:1px solid var(--line);background:transparent;color:var(--muted);padding:10px 12px;border-radius:10px;cursor:pointer;width:100%}.main{padding:30px clamp(20px,4vw,56px);min-width:0}.head{display:flex;justify-content:space-between;gap:18px;align-items:end}.eyebrow{color:var(--accent);font-size:11px;letter-spacing:.16em;text-transform:uppercase}.head h1{font-size:clamp(28px,4vw,46px);line-height:1;margin:10px 0 0}.sync{color:var(--muted);font-size:12px}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:14px;margin:30px 0}.metric{padding:18px;border:1px solid var(--line);border-radius:16px;background:linear-gradient(145deg,var(--panel2),var(--panel))}.metric span{font-size:12px;color:var(--muted)}.metric strong{display:block;font-size:30px;margin-top:8px}.section{margin-top:34px}.section-head{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:14px}.section h2{font-size:18px;margin:0}.tools{display:flex;gap:8px}.search{border:1px solid var(--line);background:var(--panel);color:var(--ink);padding:10px 12px;border-radius:10px;min-width:230px}.task-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}.task{border:1px solid var(--line);background:var(--panel);border-radius:16px;padding:18px}.task-top{display:flex;justify-content:space-between;gap:12px}.task h3{font-size:16px;margin:0}.route{color:var(--muted);font-size:13px;margin:6px 0 14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.badge{font-size:11px;padding:5px 8px;border-radius:999px;background:#233043;color:var(--muted);height:max-content}.badge.ok{background:#173b32;color:var(--mint)}.badge.bad{background:#451f29;color:#ff9caa}.progress{height:6px;background:#202b3b;border-radius:99px;overflow:hidden}.progress i{display:block;height:100%;background:var(--accent)}.facts{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin:14px 0}.fact span{display:block;font-size:10px;color:var(--muted)}.fact b{font-size:14px}.actions{display:flex;flex-wrap:wrap;gap:8px}.actions button{border:1px solid var(--line);background:var(--panel2);color:var(--ink);border-radius:9px;padding:8px 10px;cursor:pointer}.actions button:hover{border-color:var(--accent)}.actions .primary{background:var(--accent);color:#1a0d09;border-color:var(--accent);font-weight:800}.list{border:1px solid var(--line);border-radius:16px;overflow:hidden;background:var(--panel)}.row{display:grid;grid-template-columns:90px 90px 1fr 150px;gap:12px;padding:13px 16px;border-bottom:1px solid var(--line);font-size:13px}.row:last-child{border-bottom:0}.muted{color:var(--muted)}.empty{padding:34px;text-align:center;color:var(--muted)}.toast{position:fixed;right:24px;bottom:24px;max-width:360px;padding:13px 16px;border-radius:12px;background:#202c3d;border:1px solid var(--line);box-shadow:0 20px 50px #0008;display:none}.toast.show{display:block}.toast.bad{border-color:var(--red)}
@media(max-width:950px){.shell{grid-template-columns:1fr}.side{height:auto;position:static;border-right:0;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;padding:16px 20px}.nav{display:none}.logout{position:static}.logout .ghost{width:auto}.cards{grid-template-columns:repeat(2,1fr)}.task-grid{grid-template-columns:1fr}}@media(max-width:560px){.main{padding:22px 14px}.head{align-items:start;flex-direction:column}.cards{grid-template-columns:1fr 1fr}.metric strong{font-size:24px}.facts{grid-template-columns:1fr 1fr}.search{min-width:0;width:100%}.section-head{align-items:stretch;flex-direction:column}.row{grid-template-columns:60px 72px 1fr}.row .time{display:none}}
</style></head><body><div class="shell"><aside class="side"><div class="brand"><small>TELEGRAM RELAY</small>Control Room</div><nav class="nav"><a class="active" href="#overview">运行总览</a><a href="/admin/accounts">账号中心</a><a href="/admin/tools">配置与健康中心</a><a href="#tasks">搬运任务</a><a href="#audits">核对记录</a><a href="#events">最近事件</a></nav><form class="logout" method="post" action="/admin/logout"><input type="hidden" name="csrf" value="__CSRF__"><button class="ghost" type="submit">退出后台</button></form></aside><main class="main"><header class="head" id="overview"><div><div class="eyebrow">Operations dashboard</div><h1>搬运系统总览</h1></div><div class="sync" id="sync">正在读取…</div></header><section class="cards"><article class="metric"><span>任务总数</span><strong id="mTasks">—</strong></article><article class="metric"><span>活跃任务</span><strong id="mActive">—</strong></article><article class="metric"><span>成功批次</span><strong id="mSuccess">—</strong></article><article class="metric"><span>异常批次</span><strong id="mFailed">—</strong></article><article class="metric"><span>搬运账号会员</span><strong id="mPremium">—</strong></article></section><section class="section" id="tasks"><div class="section-head"><h2>搬运任务</h2><div class="tools"><input class="search" id="search" placeholder="搜索来源、目标或任务 ID"><button class="ghost" id="refresh">立即刷新</button></div></div><div class="task-grid" id="taskGrid"></div></section><section class="section" id="audits"><div class="section-head"><h2>最近核对</h2></div><div class="list" id="auditList"></div></section><section class="section" id="events"><div class="section-head"><h2>最近事件</h2></div><div class="list" id="eventList"></div></section></main></div><div class="toast" id="toast"></div><script>
const csrf='__CSRF__';let snapshot=null;const $=id=>document.getElementById(id);const esc=s=>String(s??'').replace(/[&<>'"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));const fmt=t=>t?new Date(t).toLocaleString('zh-CN',{hour12:false}):'—';
function toast(message,bad=false){const el=$('toast');el.textContent=message;el.className='toast show'+(bad?' bad':'');setTimeout(()=>el.className='toast',3200)}
function badge(status,paused,label){const bad=['error','failed','ambiguous','unsupported'].includes(status);const ok=['running','completed'].includes(status)&&!paused;return `<span class="badge ${bad?'bad':ok?'ok':''}">${paused?'已暂停':esc(label||status)}</span>`}
function renderTasks(){const q=$('search').value.trim().toLowerCase();const tasks=(snapshot?.tasks||[]).filter(t=>!q||`${t.id} ${t.source} ${t.target}`.toLowerCase().includes(q));$('taskGrid').innerHTML=tasks.map(t=>{const total=t.batches.total||0,success=t.batches.success||0,pct=total?Math.round(success*100/total):0;return `<article class="task"><div class="task-top"><div><h3>#${t.id} ${esc(t.source)}</h3><div class="route">→ ${esc(t.target)}</div></div>${badge(t.status,t.paused,t.status_label)}</div><div class="progress"><i style="width:${pct}%"></i></div><div class="facts"><div class="fact"><span>阶段</span><b>${esc(t.phase_label)}</b></div><div class="fact"><span>进度</span><b>${success}/${total}</b></div><div class="fact"><span>异常</span><b>${t.batches.failed}</b></div><div class="fact"><span>核对</span><b>${esc(t.audit?.status_label||'未核对')}</b></div><div class="fact"><span>自定义表情</span><b>保护开启</b></div></div><div class="actions"><a href="/admin/tasks/${t.id}/latency">投递延迟</a><button class="primary" data-id="${t.id}" data-action="audit">重新核对</button><button data-id="${t.id}" data-action="${t.paused?'resume':'pause'}">${t.paused?'恢复':'暂停'}</button><button data-id="${t.id}" data-action="retry">补搬失败</button></div></article>`}).join('')||'<div class="empty">没有匹配的任务</div>';document.querySelectorAll('[data-action]').forEach(b=>b.onclick=()=>action(b.dataset.id,b.dataset.action,b))}
function renderList(id,items,kind){$(id).innerHTML=items.map(x=>kind==='audit'?`<div class="row"><b>#${x.task_id}</b><span class="badge ${x.status==='passed'?'ok':x.status==='failed'?'bad':''}">${esc(x.status_label)}</span><span>${esc(x.scope_label)} · ${x.checked_batches} 批 / ${x.checked_messages} 条 · ${x.issues} 个问题</span><span class="muted time">${fmt(x.completed_at)}</span></div>`:`<div class="row"><b>${x.task_id?'#'+x.task_id:'系统'}</b><span class="badge ${x.level==='ERROR'?'bad':''}">${esc(x.level)}</span><span>${esc(x.event)}</span><span class="muted time">${fmt(x.created_at)}</span></div>`).join('')||'<div class="empty">暂无记录</div>'}
async function load(){try{const r=await fetch('/admin/api/overview',{cache:'no-store'});if(!r.ok)throw new Error(`HTTP ${r.status}`);snapshot=await r.json();$('mTasks').textContent=snapshot.summary.tasks;$('mActive').textContent=snapshot.summary.active;$('mSuccess').textContent=snapshot.summary.successful_batches;$('mFailed').textContent=snapshot.summary.failed_batches;$('mPremium').textContent=snapshot.summary.telegram_premium===true?'已开通':snapshot.summary.telegram_premium===false?'未开通':'未知';$('sync').textContent='最近同步 '+fmt(snapshot.generated_at)+' · 已加载 '+snapshot.summary.runtime_loaded+' 个运行实例';renderTasks();renderList('auditList',snapshot.audits,'audit');renderList('eventList',snapshot.logs,'log')}catch(e){toast('读取后台数据失败：'+e.message,true)}}
async function action(id,name,button){const old=button.textContent;button.disabled=true;button.textContent='处理中…';try{const r=await fetch(`/admin/api/tasks/${id}/${name}`,{method:'POST',headers:{'X-Relay-CSRF':csrf}});const data=await r.json();if(!r.ok||!data.ok)throw new Error(data.error||`HTTP ${r.status}`);toast(name==='audit'?`任务 #${id} 核对完成：${data.audit.status_label}，${data.audit.issues} 个问题`:name==='retry'?`任务 #${id} 已请求补搬 ${data.retry_count} 条`:`任务 #${id} 操作成功`);await load()}catch(e){toast('操作失败：'+e.message,true)}finally{button.disabled=false;button.textContent=old}}
$('search').addEventListener('input',renderTasks);$('refresh').onclick=load;load();setInterval(load,15000);
</script></body></html>"""
