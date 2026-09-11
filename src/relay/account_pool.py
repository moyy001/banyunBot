from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from telethon import TelegramClient
from telethon.errors import (
    ChatAdminRequiredError,
    ChatWriteForbiddenError,
    SessionPasswordNeededError,
    UserBannedInChannelError,
)
from telethon.sessions import StringSession

from relay.contracts import FloodWait
from relay.domain import MessageBatch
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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if os.name != "nt":
            temporary.chmod(0o600)
        temporary.replace(self.path)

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
        self._connected = False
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

    async def wait_until_ready(self) -> None:
        await self._ready.wait()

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
        await gateway.connect()
        if persist:
            try:
                await self.store.upsert(config)
            except BaseException:
                await gateway.disconnect()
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
            self._assignments.clear()
        await asyncio.gather(*(client.disconnect() for _, client in old), return_exceptions=True)

    async def account_is_premium(self) -> bool:
        states = await asyncio.gather(
            *(gateway.account_is_premium() for _, gateway in self.gateways),
            return_exceptions=True,
        )
        return any(state is True for state in states)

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
            self._assignments.clear()
            self._route_cursors.clear()
        await asyncio.gather(
            *(gateway.disconnect() for _, gateway in matches), return_exceptions=True
        )
        if enabled:
            config = next(item for item in await self.store.load() if item.id == account_id)
            await self.add_account(config, persist=False)
        return True


@dataclass(slots=True)
class PendingLogin:
    client: TelegramClient
    api_id: int
    api_hash: str
    phone: str
    label: str
    premium_expires_at: str | None
    created_at: float
    attempts: int = 0


class WebAccountLoginService:
    login_ttl_seconds = 10 * 60
    maximum_pending = 20

    def __init__(self, pool: MultiAccountGateway) -> None:
        self.pool = pool
        self.pending: dict[str, PendingLogin] = {}

    async def start(
        self,
        api_id: int,
        api_hash: str,
        phone: str,
        label: str,
        premium_expires_at: str | None = None,
    ) -> str:
        await self._expire_pending()
        api_hash = api_hash.strip()
        phone = phone.strip()
        label = label.strip()
        if api_id <= 0:
            raise ValueError("invalid_api_id")
        if re.fullmatch(r"[0-9a-fA-F]{32}", api_hash) is None:
            raise ValueError("invalid_api_hash")
        if re.fullmatch(r"\+[1-9][0-9]{6,14}", phone) is None:
            raise ValueError("invalid_phone")
        if not label or len(label) > 80:
            raise ValueError("invalid_label")
        if premium_expires_at:
            try:
                datetime.strptime(premium_expires_at, "%Y-%m-%d")
            except ValueError as exc:
                raise ValueError("invalid_premium_expiry") from exc
        if len(self.pending) >= self.maximum_pending:
            raise ValueError("too_many_pending_logins")
        client = TelegramClient(StringSession(), api_id, api_hash)
        try:
            await client.connect()
            await client.send_code_request(phone)
        except BaseException:
            await client.disconnect()
            raise
        login_id = secrets.token_urlsafe(24)
        self.pending[login_id] = PendingLogin(
            client, api_id, api_hash, phone, label, premium_expires_at, time.monotonic()
        )
        return login_id

    async def complete(self, login_id: str, code: str, password: str = "") -> dict[str, object]:
        await self._expire_pending()
        pending = self.pending.get(login_id)
        if pending is None:
            raise ValueError("login session expired")
        if re.fullmatch(r"[0-9]{3,10}", code) is None:
            raise ValueError("invalid_code")
        if len(password) > 256:
            raise ValueError("invalid_password")
        try:
            try:
                await pending.client.sign_in(phone=pending.phone, code=code)
            except SessionPasswordNeededError:
                if not password:
                    return {"password_required": True}
                await pending.client.sign_in(password=password)
            me = await pending.client.get_me()
            config = TelegramAccountConfig(
                id=str(int(me.id)),
                label=pending.label or getattr(me, "first_name", None) or str(me.id),
                api_id=pending.api_id,
                api_hash=pending.api_hash,
                string_session=str(pending.client.session.save()),
                phone_hint=("***" + pending.phone[-4:]),
                premium_expires_at=pending.premium_expires_at,
            )
            await pending.client.disconnect()
            self.pending.pop(login_id, None)
            await self.pool.add_account(config)
            return {"password_required": False, "account_id": config.id, "label": config.label}
        except BaseException:
            pending.attempts += 1
            if pending.attempts >= 5:
                await pending.client.disconnect()
                self.pending.pop(login_id, None)
            if not pending.client.is_connected():
                self.pending.pop(login_id, None)
            raise

    async def _expire_pending(self) -> None:
        cutoff = time.monotonic() - self.login_ttl_seconds
        expired = [key for key, value in self.pending.items() if value.created_at < cutoff]
        clients = [self.pending.pop(key).client for key in expired]
        if clients:
            await asyncio.gather(
                *(client.disconnect() for client in clients), return_exceptions=True
            )
