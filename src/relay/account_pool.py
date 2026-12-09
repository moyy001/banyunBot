from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from telethon import TelegramClient
from telethon.errors import (
    ChatAdminRequiredError,
    ChatWriteForbiddenError,
    PasswordHashInvalidError,
    PhoneCodeEmptyError,
    PhoneCodeExpiredError,
    PhoneCodeHashEmptyError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
    UserBannedInChannelError,
)
from telethon.sessions import StringSession

from relay.contracts import ChatAccess, FloodWait, ResolvedChannel
from relay.domain import MessageBatch, SourceMessage
from relay.private_json import write_private_json
from relay.telegram_gateway import TelethonGateway


@dataclass(slots=True)
class TelegramAccountConfig:
    id: str
    label: str
    api_id: int
    api_hash: str
    string_session: str
    phone_hint: str
    enabled: bool = True
    premium_expires_at: str | None = None
    phone_fingerprint: str = field(default="", repr=False)


def phone_fingerprint(phone: str) -> str:
    """Identify a complete international number without persisting its plaintext."""
    canonical = re.sub(r"[\s()+-]", "", phone)
    if re.fullmatch(r"[1-9][0-9]{6,14}", canonical) is None:
        return ""
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


@dataclass(slots=True)
class RouteAssignment:
    task_id: int
    source_chat_id: int
    target_chat_id: int
    accounts: list[dict[str, object]]
    checked_at: str
    expires_at: float


class AccountStore:
    """Atomic, owner-readable account storage; equivalent in sensitivity to .env."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = asyncio.Lock()

    async def load(self) -> list[TelegramAccountConfig]:
        async with self._lock:
            return await asyncio.to_thread(self._load_sync)

    def _load_sync(self) -> list[TelegramAccountConfig]:
        payload = self._payload_sync()
        return [TelegramAccountConfig(**item) for item in payload.get("accounts", [])]

    def _payload_sync(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}

    async def save(self, accounts: list[TelegramAccountConfig]) -> None:
        async with self._lock:
            await asyncio.to_thread(self._save_sync, accounts)

    def _save_sync(self, accounts: list[TelegramAccountConfig]) -> None:
        payload = self._payload_sync()
        payload["accounts"] = [asdict(item) for item in accounts]
        self._write_payload_sync(payload)

    def _write_payload_sync(self, payload: dict[str, Any]) -> None:
        write_private_json(self.path, payload, indent=2)

    async def upsert(self, account: TelegramAccountConfig) -> None:
        async with self._lock:
            await asyncio.to_thread(self._upsert_sync, account)

    def _upsert_sync(self, account: TelegramAccountConfig) -> None:
        accounts = self._load_sync()
        accounts = [item for item in accounts if item.id != account.id]
        accounts.append(account)
        self._save_sync(accounts)

    async def set_enabled(self, account_id: str, enabled: bool) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self._set_enabled_sync, account_id, enabled)

    def _set_enabled_sync(self, account_id: str, enabled: bool) -> bool:
        accounts = self._load_sync()
        found = False
        for account in accounts:
            if account.id == account_id:
                account.enabled = enabled
                found = True
        if found:
            self._save_sync(accounts)
        return found

    async def remove(self, account_id: str) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self._remove_sync, account_id)

    def _remove_sync(self, account_id: str) -> bool:
        accounts = self._load_sync()
        remaining = [account for account in accounts if account.id != account_id]
        if len(remaining) == len(accounts):
            return False
        self._save_sync(remaining)
        return True

    async def rotation_enabled(self) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self._rotation_enabled_sync)

    def _rotation_enabled_sync(self) -> bool:
        return bool(self._payload_sync().get("rotation_enabled", True))

    async def set_rotation_enabled(self, enabled: bool) -> None:
        async with self._lock:
            await asyncio.to_thread(self._set_rotation_enabled_sync, enabled)

    def _set_rotation_enabled_sync(self, enabled: bool) -> None:
        payload = self._payload_sync()
        payload["rotation_enabled"] = enabled
        self._write_payload_sync(payload)


class MultiAccountGateway:
    """Use one reader for updates and rotate outbound posts across healthy accounts."""

    def __init__(
        self,
        primary: TelethonGateway | None,
        store: AccountStore,
        *,
        assignment_ttl_seconds: float = 300,
    ) -> None:
        self.primary = primary
        self.environment_primary = primary
        self.store = store
        self.gateways: list[tuple[TelegramAccountConfig | None, TelethonGateway]] = (
            [(None, primary)] if primary is not None else []
        )
        self._route_cursors: dict[tuple[int, int, int], int] = {}
        self._assignments: dict[tuple[int, int, int], RouteAssignment] = {}
        self._assignment_locks: dict[tuple[int, int, int], asyncio.Lock] = {}
        self.assignment_ttl_seconds = assignment_ttl_seconds
        self.rotation_enabled = True
        self._lock = asyncio.Lock()
        self._login_registration_lock = asyncio.Lock()
        self._connected = False
        self._live_callback: Callable[[SourceMessage], Awaitable[None]] | None = None
        self._listener_gateway: TelethonGateway | None = None
        self._delete_callback: Callable[[int, list[int]], Awaitable[None]] | None = None
        self._delete_gateway: TelethonGateway | None = None
        self._ready = asyncio.Event()
        if primary is not None:
            self._ready.set()

    def __getattr__(self, name: str) -> Any:
        if self.primary is None:
            raise RuntimeError("no Telegram account is connected; add one in /admin/accounts")
        return getattr(self.primary, name)

    @property
    def has_reader(self) -> bool:
        return self.primary is not None

    async def ops_reader_health(self) -> str:
        """Probe only the selected reader; transport errors aren't session revocations."""
        reader = self.primary
        if reader is None:
            return "missing"
        if not reader.client.is_connected():
            return "offline"
        try:
            async with asyncio.timeout(5):
                me = await reader.client.get_me()
        except Exception as exc:
            name = type(exc).__name__
            if name in {"AuthKeyUnregisteredError", "SessionRevokedError"}:
                return "invalid_session"
            if name in {"UserDeactivatedBanError", "UserDeactivatedError"}:
                return "frozen"
            return "unknown"
        if self.primary is not reader:
            return "unknown"
        if me is None:
            return "invalid_session"
        return "frozen" if bool(getattr(me, "deleted", False)) else "online"

    async def wait_until_ready(self) -> None:
        await self._ready.wait()

    def install_live_handler(self, callback: Callable[[SourceMessage], Awaitable[None]]) -> None:
        if callback != self._live_callback:
            self._listener_gateway = None
        self._live_callback = callback
        self._bind_reader()

    def install_delete_handler(self, callback: Callable[[int, list[int]], Awaitable[None]]) -> None:
        self._delete_callback = callback
        self._bind_reader()

    def _bind_reader(self) -> None:
        if self.primary and self._delete_callback and self.primary is not self._delete_gateway:
            reader = self.primary

            async def scoped(source: int, ids: list[int]) -> None:
                if self.primary is reader and self._delete_callback is not None:
                    await self._delete_callback(source, ids)

            reader.install_delete_handler(scoped)
            self._delete_gateway = reader
        if self.primary is not None and self._live_callback is not None:
            if self._listener_gateway is not self.primary:
                self.primary.install_live_handler(self._live_callback)
                self._listener_gateway = self.primary

    async def connect(self) -> None:
        if self._connected:
            return
        if self.primary is not None:
            await self.primary.connect()
        for config in await self.store.load():
            if config.enabled:
                try:
                    await self.add_account(config, persist=False)
                except Exception:
                    continue
        self.rotation_enabled = await self.store.rotation_enabled()
        self._connected = True

    async def disconnect(self) -> None:
        await asyncio.gather(
            *(gateway.disconnect() for _, gateway in self.gateways), return_exceptions=True
        )

    async def add_account(self, config: TelegramAccountConfig, *, persist: bool = True) -> None:
        gateway = TelethonGateway.from_credentials(
            config.api_id, config.api_hash, config.string_session, label=config.label
        )
        try:
            await gateway.connect()
            if persist:
                await self.store.upsert(config)
        except BaseException:
            await asyncio.gather(gateway.disconnect(), return_exceptions=True)
            raise
        async with self._lock:
            old = [
                (item, client) for item, client in self.gateways if item and item.id == config.id
            ]
            self.gateways = [
                (item, client)
                for item, client in self.gateways
                if item is None or item.id != config.id
            ]
            self.gateways.append((config, gateway))
            if self.primary is None or any(client is self.primary for _, client in old):
                self.primary = gateway
                self._ready.set()
                self._bind_reader()
            self._assignments.clear()
        await asyncio.gather(*(client.disconnect() for _, client in old), return_exceptions=True)

    async def is_existing_account(self, *, account_id: str = "", phone: str = "") -> bool:
        """Check persisted, disabled, live and environment accounts by full identity."""
        stored = await self.store.load()
        fingerprint = phone_fingerprint(phone) if phone else ""
        if any(
            (account_id and config.id == account_id)
            or (fingerprint and config.phone_fingerprint == fingerprint)
            for config in stored
        ):
            return True
        async with self._lock:
            gateways = list(self.gateways)
        live_ids = {config.id for config, _ in gateways if config is not None}
        if account_id in live_ids:
            return True
        if fingerprint and any(
            config is not None and config.phone_fingerprint == fingerprint for config, _ in gateways
        ):
            return True
        for config, gateway in gateways:
            # IDs already prove stored/live membership. Resolve Telegram identity for
            # the external primary and old configurations that lack a phone fingerprint.
            if config is not None and (not phone or config.phone_fingerprint):
                continue
            try:
                me = await gateway.client.get_me()
            except Exception:
                if config is None:
                    raise ValueError("account_verification_unavailable") from None
                continue
            if config is None and (me is None or not getattr(me, "id", None)):
                raise ValueError("account_verification_unavailable")
            if self._identity_matches(me, account_id, fingerprint):
                return True
        if fingerprint:
            for config in stored:
                if config.phone_fingerprint or config.id in live_ids:
                    continue
                # A disabled legacy account may only have its authorized session.
                # Use a separate read-only client, leaving its existing runtime alone.
                client = None
                try:
                    client = TelegramClient(
                        StringSession(config.string_session), config.api_id, config.api_hash
                    )
                    await client.connect()
                    me = await client.get_me()
                    if self._identity_matches(me, "", fingerprint):
                        return True
                except Exception:
                    continue
                finally:
                    if client is not None:
                        await WebAccountLoginService._disconnect(client)
        return False

    @staticmethod
    def _identity_matches(me: Any, account_id: str, fingerprint: str) -> bool:
        return bool(
            me is not None
            and (
                (account_id and str(getattr(me, "id", "")) == account_id)
                or (
                    fingerprint
                    and phone_fingerprint(str(getattr(me, "phone", "") or "")) == fingerprint
                )
            )
        )

    async def resolve_channel(self, ref: str, *, join: bool = True) -> ResolvedChannel:
        if self.primary is None:
            raise ValueError("尚未登录搬运账号，请先点击登录账号完成登录")
        return await self.primary.resolve_channel(ref, join=join)

    async def account_is_premium(self) -> bool:
        states = await asyncio.gather(
            *(gateway.account_is_premium() for _, gateway in self.gateways),
            return_exceptions=True,
        )
        return any(state is True for state in states)

    async def list_writable_targets(self, limit: int = 40) -> list[ChatAccess]:
        """Creation choices include senders other than the primary reader."""
        if limit <= 0:
            return []
        async with self._lock:
            gateways = list(self.gateways)
        results = await asyncio.gather(
            *(gateway.list_writable_targets(limit=limit) for _, gateway in gateways),
            return_exceptions=True,
        )
        targets: dict[int, ChatAccess] = {}
        for result in results:
            if isinstance(result, BaseException):
                continue
            for target in result:
                if target.can_send_messages and target.can_send_media:
                    targets.setdefault(target.chat_id, target)
        if not targets and results and all(isinstance(item, BaseException) for item in results):
            raise RuntimeError("无法读取任何发送账号的接收频道，请检查账号与网络")
        return list(targets.values())[:limit]

    async def send_batch(self, target_chat_id: int, batch: MessageBatch) -> list[int]:
        needs_premium = any(
            entity.kind == "MessageEntityCustomEmoji"
            for message in batch.messages
            for entity in message.entities
        )
        route = (batch.task_id, batch.source_chat_id, target_chat_id)
        candidates = await self._route_candidates(*route)
        async with self._lock:
            if self.rotation_enabled:
                start = self._route_cursors.get(route, 0) % len(candidates)
                self._route_cursors[route] = self._route_cursors.get(route, 0) + 1
            else:
                start = 0
        ordered = candidates[start:] + candidates[:start]
        last_error: BaseException | None = None
        for _, gateway in ordered:
            try:
                if needs_premium and not await gateway.account_is_premium():
                    continue
                return await gateway.send_batch(target_chat_id, batch)
            except FloodWait as exc:
                last_error = exc
            except (
                ChatWriteForbiddenError,
                ChatAdminRequiredError,
                UserBannedInChannelError,
            ) as exc:
                last_error = exc
                self._assignments.pop(route, None)
            except (OSError, TimeoutError, ConnectionError):
                # Delivery outcome is ambiguous after transport errors; do not try another
                # account because that could duplicate a post already accepted by Telegram.
                raise
        if last_error is not None:
            raise last_error
        raise RuntimeError("no eligible Premium account is available for this task")

    async def _route_candidates(
        self, task_id: int, source_chat_id: int, target_chat_id: int
    ) -> list[tuple[TelegramAccountConfig | None, TelethonGateway]]:
        assignment = await self.route_assignment(source_chat_id, target_chat_id, task_id=task_id)
        eligible_ids = {
            str(item["account_id"]) for item in assignment.accounts if item["eligible"] is True
        }
        async with self._lock:
            candidates = [
                (item, gateway)
                for item, gateway in self.gateways
                if self._account_id(item) in eligible_ids
            ]
        if not candidates:
            raise RuntimeError(
                "no account can read the source and send messages/media to the target"
            )
        return candidates

    def cached_route_assignment(
        self, source_chat_id: int, target_chat_id: int, *, task_id: int
    ) -> RouteAssignment | None:
        """Read the last snapshot, even if expired, without contacting Telegram."""
        return self._assignments.get((task_id, source_chat_id, target_chat_id))

    async def route_assignment(
        self,
        source_chat_id: int,
        target_chat_id: int,
        *,
        task_id: int = 0,
        force: bool = False,
    ) -> RouteAssignment:
        route = (task_id, source_chat_id, target_chat_id)
        cached = self._assignments.get(route)
        if not force and cached is not None and cached.expires_at > time.monotonic():
            return cached
        lock = self._assignment_locks.setdefault(route, asyncio.Lock())
        async with lock:
            cached = self._assignments.get(route)
            if not force and cached is not None and cached.expires_at > time.monotonic():
                return cached
            async with self._lock:
                gateways = list(self.gateways)
            results = await asyncio.gather(
                *(
                    self._probe_route(item, gateway, source_chat_id, target_chat_id)
                    for item, gateway in gateways
                )
            )
            assignment = RouteAssignment(
                task_id,
                source_chat_id,
                target_chat_id,
                list(results),
                datetime.now(UTC).isoformat(),
                time.monotonic() + self.assignment_ttl_seconds,
            )
            self._assignments[route] = assignment
            return assignment

    async def _probe_route(
        self,
        item: TelegramAccountConfig | None,
        gateway: TelethonGateway,
        source_chat_id: int,
        target_chat_id: int,
    ) -> dict[str, object]:
        account_id = self._account_id(item)
        label = gateway.label
        try:
            source, target, premium = await asyncio.gather(
                gateway.inspect_chat_access(source_chat_id),
                gateway.inspect_chat_access(target_chat_id),
                gateway.account_is_premium(),
            )
            eligible = bool(source.readable and target.can_send_messages and target.can_send_media)
            reasons: list[str] = []
            if not source.readable:
                reasons.append("source_unreadable")
            if not target.can_send_messages:
                reasons.append("target_messages_forbidden")
            if not target.can_send_media:
                reasons.append("target_media_forbidden")
            return {
                "account_id": account_id,
                "label": label,
                "eligible": eligible,
                "source_readable": source.readable,
                "target_send_messages": target.can_send_messages,
                "target_send_media": target.can_send_media,
                "target_title": target.title,
                "premium": premium,
                "reason": ",".join(reasons),
            }
        except Exception as exc:
            return {
                "account_id": account_id,
                "label": label,
                "eligible": False,
                "source_readable": None,
                "target_send_messages": None,
                "target_send_media": None,
                "premium": None,
                "reason": type(exc).__name__,
            }

    @staticmethod
    def _account_id(item: TelegramAccountConfig | None) -> str:
        return "primary" if item is None else item.id

    async def set_rotation_enabled(self, enabled: bool) -> None:
        await self.store.set_rotation_enabled(enabled)
        async with self._lock:
            self.rotation_enabled = enabled
            self._route_cursors.clear()

    async def public_accounts(self) -> list[dict[str, object]]:
        stored = await self.store.load()
        clients = {item.id: gateway for item, gateway in self.gateways if item is not None}
        environment_entry: list[dict[str, object]] = []
        if self.environment_primary is not None:
            environment_entry.append(
                {
                    "id": "primary",
                    "label": self.environment_primary.label,
                    "phone_hint": "环境变量主账号",
                    "enabled": True,
                    "reader": self.primary is self.environment_primary,
                    "premium_expires_at": None,
                    **(await self._health(self.environment_primary)),
                }
            )
        return [
            *environment_entry,
            *[
                {
                    "id": item.id,
                    "label": item.label,
                    "phone_hint": item.phone_hint,
                    "enabled": item.enabled,
                    "reader": item.id in clients and clients[item.id] is self.primary,
                    "premium_expires_at": item.premium_expires_at,
                    **(
                        await self._health(clients[item.id])
                        if item.id in clients
                        else self._offline_health(item.enabled)
                    ),
                }
                for item in stored
            ],
        ]

    @staticmethod
    def _offline_health(enabled: bool) -> dict[str, object]:
        return {
            "connected": False,
            "status": "offline" if enabled else "disabled",
            "premium": None,
            "frozen": False,
            "receive_restricted": None,
            "send_restricted": None,
            "restriction_reason": "",
            "checked_at": datetime.now(UTC).isoformat(),
        }

    @staticmethod
    async def _health(gateway: TelethonGateway) -> dict[str, object]:
        try:
            if not gateway.client.is_connected():
                return MultiAccountGateway._offline_health(True)
            me = await gateway.client.get_me()
            frozen = bool(getattr(me, "deleted", False))
            restricted = bool(getattr(me, "restricted", False))
            reasons = getattr(me, "restriction_reason", None) or []
            detail = "; ".join(
                str(getattr(item, "text", "") or getattr(item, "reason", "")) for item in reasons
            )
            return {
                "connected": True,
                "status": "frozen" if frozen else "restricted" if restricted else "online",
                "premium": bool(getattr(me, "premium", False)),
                "frozen": frozen,
                "receive_restricted": restricted or frozen,
                "send_restricted": restricted or frozen,
                "restriction_reason": detail,
                "checked_at": datetime.now(UTC).isoformat(),
            }
        except Exception as exc:
            health = MultiAccountGateway._offline_health(True)
            error_name = type(exc).__name__
            frozen = error_name in {"UserDeactivatedBanError", "UserDeactivatedError"}
            invalid_session = error_name in {"AuthKeyUnregisteredError", "SessionRevokedError"}
            health.update(
                {
                    "status": (
                        "frozen" if frozen else "invalid_session" if invalid_session else "error"
                    ),
                    "frozen": frozen,
                    "receive_restricted": True if frozen else None,
                    "send_restricted": True if frozen else None,
                    "restriction_reason": error_name,
                }
            )
            return health

    async def set_enabled(self, account_id: str, enabled: bool) -> bool:
        if account_id == "primary":
            return False
        if enabled:
            async with self._lock:
                if any(
                    item is not None
                    and item.id == account_id
                    and item.enabled
                    and gateway.client.is_connected()
                    for item, gateway in self.gateways
                ):
                    # Repeated UI actions must not interrupt a healthy live reader or sender.
                    return True
        if not enabled and any(
            item is not None and item.id == account_id and gateway is self.primary
            for item, gateway in self.gateways
        ):
            # The live-update handler is bound to the reader for this process lifetime.
            # Keeping it enabled avoids silently losing live posts mid-run.
            return False
        if not await self.store.set_enabled(account_id, enabled):
            return False
        async with self._lock:
            matches = [
                (item, gateway)
                for item, gateway in self.gateways
                if item is not None and item.id == account_id
            ]
            self.gateways = [
                (item, gateway)
                for item, gateway in self.gateways
                if item is None or item.id != account_id
            ]
            if any(gateway is self.primary for _, gateway in matches):
                self.primary = self.gateways[0][1] if self.gateways else None
                if self.primary is None:
                    self._ready.clear()
                    self._listener_gateway = None
                else:
                    self._ready.set()
                    self._bind_reader()
            self._assignments.clear()
            self._route_cursors.clear()
        await asyncio.gather(
            *(gateway.disconnect() for _, gateway in matches), return_exceptions=True
        )
        if enabled:
            config = next(item for item in await self.store.load() if item.id == account_id)
            await self.add_account(config, persist=False)
        return True

    async def delete_preview(self, account_id: str) -> dict[str, object]:
        stored = next((item for item in await self.store.load() if item.id == account_id), None)
        is_reader = account_id == "primary" or any(
            item is not None and item.id == account_id and gateway is self.primary
            for item, gateway in self.gateways
        )
        if account_id == "primary":
            return {
                "allowed": False,
                "account_id": account_id,
                "label": stored.label if stored else "监听主号",
                "reason": (
                    "这是部署配置中的外置监听主号，请先在部署配置中解除 Session 后重启；"
                    "此处不能假删除。"
                ),
            }
        if stored is None:
            return {"allowed": False, "account_id": account_id, "reason": "账号不存在"}
        return {
            "allowed": True,
            "account_id": account_id,
            "label": stored.label,
            "reader": is_reader,
            "reason": "",
        }

    async def delete_account(self, account_id: str) -> bool:
        async with self._lock:
            preview = await self.delete_preview(account_id)
            if preview["allowed"] is not True:
                raise ValueError(str(preview["reason"]))
            if not await self.store.remove(account_id):
                return False
            matches = [
                (item, gateway)
                for item, gateway in self.gateways
                if item is not None and item.id == account_id
            ]
            self.gateways = [
                (item, gateway)
                for item, gateway in self.gateways
                if item is None or item.id != account_id
            ]
            if any(gateway is self.primary for _, gateway in matches):
                self.primary = self.gateways[0][1] if self.gateways else None
                if self.primary is None:
                    self._ready.clear()
                    self._listener_gateway = None
                else:
                    self._ready.set()
                    self._bind_reader()
            self._assignments.clear()
            self._route_cursors.clear()
            await asyncio.gather(
                *(gateway.disconnect() for _, gateway in matches), return_exceptions=True
            )
            return True


@dataclass(slots=True)
class PendingLogin:
    client: TelegramClient = field(repr=False)
    api_id: int
    api_hash: str = field(repr=False)
    phone: str = field(repr=False)
    label: str
    premium_expires_at: str | None
    created_at: float
    attempts: int = 0
    phone_code_hash: str = field(default="", repr=False)
    password_required: bool = False
    authenticated: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


class WebAccountLoginService:
    """Shared web/Bot login state; credentials never enter the persisted pending state."""

    login_ttl_seconds = 10 * 60
    maximum_pending = 20
    maximum_attempts = 5

    def __init__(self, pool: MultiAccountGateway) -> None:
        self.pool = pool
        self.pending: dict[str, PendingLogin] = {}
        self._start_lock = asyncio.Lock()
        self._registration_lock = vars(pool).setdefault("_login_registration_lock", asyncio.Lock())
        self._expiry_tasks: dict[str, asyncio.Task[None]] = {}
        self._closed = False

    async def _is_existing_account(self, *, account_id: str = "", phone: str = "") -> bool:
        checker = getattr(type(self.pool), "is_existing_account", None)
        if callable(checker):
            return bool(await checker(self.pool, account_id=account_id, phone=phone))
        # Minimal pool adapters used by embedders can expose only a store/accounts list.
        # The application pool uses the complete identity check above.
        store = vars(self.pool).get("store")
        accounts = await store.load() if store is not None else vars(self.pool).get("accounts", [])
        fingerprint = phone_fingerprint(phone) if phone else ""
        for config in accounts:
            config_id = config.get("id", "") if isinstance(config, dict) else config.id
            config_fingerprint = (
                config.get("phone_fingerprint", "")
                if isinstance(config, dict)
                else getattr(config, "phone_fingerprint", "")
            )
            if (account_id and str(config_id) == account_id) or (
                fingerprint and config_fingerprint == fingerprint
            ):
                return True
        return False

    async def delete_account(self, account_id: str) -> bool:
        return await self.pool.delete_account(account_id)

    async def start(
        self,
        api_id: int,
        api_hash: str,
        phone: str,
        label: str,
        premium_expires_at: str | None = None,
    ) -> str:
        api_hash = api_hash.strip()
        phone = phone.strip()
        label = label.strip()
        if not isinstance(api_id, int) or isinstance(api_id, bool) or not 0 < api_id <= 2**31 - 1:
            raise ValueError("invalid_api_id")
        if re.fullmatch(r"[0-9a-fA-F]{32}", api_hash) is None:
            raise ValueError("invalid_api_hash")
        if re.fullmatch(r"\+[1-9][0-9]{6,14}", phone) is None:
            raise ValueError("invalid_phone")
        if len(label) > 80:
            raise ValueError("invalid_label")
        if premium_expires_at:
            try:
                datetime.strptime(premium_expires_at, "%Y-%m-%d")
            except ValueError as exc:
                raise ValueError("invalid_premium_expiry") from exc
        async with self._start_lock:
            if self._closed:
                raise ValueError("login_service_closed")
            await self._expire_pending()
            if await self._is_existing_account(phone=phone):
                raise ValueError("account_already_exists")
            if any(
                phone_fingerprint(item.phone) == phone_fingerprint(phone)
                for item in self.pending.values()
            ):
                raise ValueError("phone_login_pending")
            if len(self.pending) >= self.maximum_pending:
                raise ValueError("too_many_pending_logins")
            client = TelegramClient(StringSession(), api_id, api_hash)
            try:
                await client.connect()
                sent_code = await client.send_code_request(phone)
                if self._closed:
                    raise ValueError("login_service_closed")
            except BaseException:
                await self._disconnect(client)
                raise
            login_id = secrets.token_urlsafe(24)
            pending = PendingLogin(
                client,
                api_id,
                api_hash,
                phone,
                label,
                premium_expires_at,
                time.monotonic(),
                phone_code_hash=str(getattr(sent_code, "phone_code_hash", "") or ""),
            )
            self.pending[login_id] = pending
            self._expiry_tasks[login_id] = asyncio.create_task(
                self._expire_after(login_id, pending), name="telegram-account-login-expiry"
            )
            return login_id

    async def complete(
        self, login_id: str, code: str = "", password: str = ""
    ) -> dict[str, object]:
        await self._expire_pending()
        pending = self.pending.get(login_id)
        if pending is None:
            raise ValueError("login session expired")
        async with pending.lock:
            if self.pending.get(login_id) is not pending or self._expired(pending):
                await self._discard(login_id, pending)
                raise ValueError("login session expired")
            if not pending.authenticated:
                if not pending.password_required and re.fullmatch(r"[0-9]{3,10}", code) is None:
                    await self._failed_attempt(login_id, pending)
                    raise ValueError("invalid_code")
                if len(password) > 256:
                    await self._failed_attempt(login_id, pending)
                    raise ValueError("invalid_password")
            try:
                if not pending.authenticated:
                    if not pending.password_required:
                        try:
                            await pending.client.sign_in(
                                phone=pending.phone,
                                code=code,
                                phone_code_hash=pending.phone_code_hash or None,
                            )
                        except SessionPasswordNeededError:
                            pending.password_required = True
                    if pending.password_required:
                        if not password:
                            return {"password_required": True}
                        await pending.client.sign_in(password=password)
                    pending.authenticated = True
                me = await pending.client.get_me()
                if me is None:
                    raise ValueError("login_not_authorized")
                config = TelegramAccountConfig(
                    id=str(int(me.id)),
                    label=(
                        pending.label
                        or getattr(me, "first_name", None)
                        or getattr(me, "username", None)
                        or str(me.id)
                    ),
                    api_id=pending.api_id,
                    api_hash=pending.api_hash,
                    string_session=str(pending.client.session.save()),
                    phone_hint=("***" + pending.phone[-4:]),
                    premium_expires_at=pending.premium_expires_at,
                    phone_fingerprint=phone_fingerprint(pending.phone),
                )
                async with self._registration_lock:
                    if await self._is_existing_account(account_id=config.id):
                        await self._discard(login_id, pending)
                        raise ValueError("account_already_exists")
                    await self.pool.add_account(config)
                await self._discard(login_id, pending)
                return {"password_required": False, "account_id": config.id, "label": config.label}
            except (PhoneCodeExpiredError, PhoneCodeHashEmptyError):
                await self._discard(login_id, pending)
                raise ValueError("code_expired") from None
            except (PhoneCodeInvalidError, PhoneCodeEmptyError):
                await self._failed_attempt(login_id, pending)
                raise ValueError("invalid_code") from None
            except PasswordHashInvalidError:
                await self._failed_attempt(login_id, pending)
                raise ValueError("invalid_password") from None
            except asyncio.CancelledError:
                await self._discard(login_id, pending)
                raise
            except Exception:
                await self._failed_attempt(login_id, pending)
                if not pending.client.is_connected():
                    await self._discard(login_id, pending)
                raise

    async def cancel(self, login_id: str) -> bool:
        pending = self.pending.get(login_id)
        if pending is None:
            return False
        async with pending.lock:
            if self.pending.get(login_id) is not pending:
                return False
            await self._discard(login_id, pending)
            return True

    async def close(self) -> None:
        self._closed = True
        async with self._start_lock:
            await asyncio.gather(*(self.cancel(key) for key in list(self.pending)))

    def _expired(self, pending: PendingLogin) -> bool:
        return time.monotonic() - pending.created_at >= self.login_ttl_seconds

    async def _failed_attempt(self, login_id: str, pending: PendingLogin) -> None:
        pending.attempts += 1
        if pending.attempts >= self.maximum_attempts:
            await self._discard(login_id, pending)

    async def _discard(self, login_id: str, pending: PendingLogin) -> None:
        if self.pending.get(login_id) is not pending:
            return
        self.pending.pop(login_id)
        expiry_task = self._expiry_tasks.pop(login_id, None)
        if expiry_task is not None and expiry_task is not asyncio.current_task():
            expiry_task.cancel()
            await asyncio.gather(expiry_task, return_exceptions=True)
        await self._disconnect(pending.client)

    @staticmethod
    async def _disconnect(client: TelegramClient) -> None:
        try:
            await client.disconnect()
        except Exception:
            pass

    async def _expire_after(self, login_id: str, pending: PendingLogin) -> None:
        await asyncio.sleep(self.login_ttl_seconds)
        async with pending.lock:
            if self.pending.get(login_id) is pending:
                await self._discard(login_id, pending)

    async def _expire_pending(self) -> None:
        expired = [key for key, value in self.pending.items() if self._expired(value)]
        await asyncio.gather(*(self.cancel(key) for key in expired))
