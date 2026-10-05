from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from weakref import WeakKeyDictionary, WeakValueDictionary

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, StorageKey
from sqlalchemy.ext.asyncio import AsyncSession

from relay.db import Database
from relay.models import BotConversation

_MARKER = "scopes-v1"
_LOCKS: WeakKeyDictionary[Database, WeakValueDictionary[int, asyncio.Lock]] = WeakKeyDictionary()


def _now() -> datetime:
    return datetime.now(UTC)


def _utc(value: datetime) -> datetime:
    # SQLite returns naive values even for DateTime(timezone=True).
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass
class _Scope:
    state: str | None
    data: dict[str, Any]
    expires_at: datetime

    def encoded(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "data": self.data,
            "expires_at": self.expires_at.isoformat(),
        }


@dataclass
class _Envelope:
    scopes: dict[str, _Scope] = field(default_factory=dict)
    legacy_private: _Scope | None = None


def _decode_scope(value: object, now: datetime) -> _Scope | None:
    if not isinstance(value, dict):
        return None
    state, data, expiry = value.get("state"), value.get("data"), value.get("expires_at")
    if (state is not None and not isinstance(state, str)) or not isinstance(data, dict):
        return None
    if not isinstance(expiry, str):
        return None
    try:
        expires_at = _utc(datetime.fromisoformat(expiry))
    except ValueError:
        return None
    if expires_at <= now or (not state and not data):
        return None
    return _Scope(state or None, dict(data), expires_at)


class SqlAlchemyFsmStorage(BaseStorage):
    """Persist independent Bot, chat, user, topic and business FSM scopes."""

    def __init__(self, database: Database, ttl: timedelta = timedelta(hours=2)) -> None:
        self.database = database
        self.ttl = ttl
        self._locks = _LOCKS.setdefault(database, WeakValueDictionary())

    @staticmethod
    def _owner(key: StorageKey) -> int:
        return int(key.user_id)

    @staticmethod
    def _scope_key(key: StorageKey) -> str:
        return json.dumps(
            [
                key.bot_id,
                key.chat_id,
                key.user_id,
                key.thread_id,
                key.business_connection_id,
                key.destiny,
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def _lock(self, owner: int) -> asyncio.Lock:
        lock = self._locks.get(owner)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[owner] = lock
        return lock

    @staticmethod
    def _load(row: BotConversation | None, now: datetime) -> _Envelope:
        envelope = _Envelope()
        if row is None:
            return envelope
        payload = row.payload
        if payload.get("_fsm_storage") == _MARKER:
            scopes = payload.get("scopes")
            if isinstance(scopes, dict):
                for key, value in scopes.items():
                    scope = _decode_scope(value, now)
                    if isinstance(key, str) and scope is not None:
                        envelope.scopes[key] = scope
            envelope.legacy_private = _decode_scope(payload.get("legacy_private"), now)
        elif _utc(row.expires_at) > now and (row.state or payload):
            # The old schema only identified a user and was documented as private-only.
            # Keep its draft unclaimed when a group is the first request after upgrading.
            envelope.legacy_private = _Scope(row.state or None, dict(payload), _utc(row.expires_at))
        return envelope

    @staticmethod
    async def _persist(
        session: AsyncSession, owner: int, row: BotConversation | None, envelope: _Envelope
    ) -> None:
        envelope.scopes = {
            key: scope
            for key, scope in envelope.scopes.items()
            if scope.state is not None or scope.data
        }
        all_scopes = list(envelope.scopes.values())
        if envelope.legacy_private is not None:
            all_scopes.append(envelope.legacy_private)
        if not all_scopes:
            if row is not None:
                await session.delete(row)
            return
        payload: dict[str, object] = {
            "_fsm_storage": _MARKER,
            "scopes": {key: scope.encoded() for key, scope in envelope.scopes.items()},
        }
        if envelope.legacy_private is not None:
            payload["legacy_private"] = envelope.legacy_private.encoded()
        expires_at = max(scope.expires_at for scope in all_scopes)
        if row is None:
            session.add(
                BotConversation(
                    admin_user_id=owner,
                    state=_MARKER,
                    payload=payload,
                    expires_at=expires_at,
                )
            )
        else:
            if row.payload != payload:
                row.payload = payload
            if row.state != _MARKER:
                row.state = _MARKER
            if _utc(row.expires_at) != expires_at:
                row.expires_at = expires_at

    @asynccontextmanager
    async def _access(self, key: StorageKey) -> AsyncIterator[tuple[_Envelope, str, datetime]]:
        owner, scope_key = self._owner(key), self._scope_key(key)
        async with self._lock(owner), self.database.session() as session:
            row = await session.get(BotConversation, owner, with_for_update=True)
            now = _now()
            envelope = self._load(row, now)
            if (
                envelope.legacy_private is not None
                and key.chat_id == key.user_id
                and key.thread_id is None
                and key.business_connection_id is None
                and key.destiny == "default"
                and scope_key not in envelope.scopes
            ):
                envelope.scopes[scope_key] = envelope.legacy_private
                envelope.legacy_private = None
            yield envelope, scope_key, now
            await self._persist(session, owner, row, envelope)

    async def set_state(self, key: StorageKey, state: State | str | None = None) -> None:
        value = state.state if isinstance(state, State) else state
        async with self._access(key) as (envelope, scope_key, now):
            scope = envelope.scopes.get(scope_key)
            if scope is None:
                if value is None:
                    return
                scope = envelope.scopes[scope_key] = _Scope(None, {}, now + self.ttl)
            scope.state = str(value) if value is not None else None
            scope.expires_at = now + self.ttl

    async def get_state(self, key: StorageKey) -> str | None:
        async with self._access(key) as (envelope, scope_key, _):
            scope = envelope.scopes.get(scope_key)
            return scope.state if scope is not None else None

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        payload = dict(data)
        async with self._access(key) as (envelope, scope_key, now):
            scope = envelope.scopes.get(scope_key)
            if scope is None:
                if not payload:
                    return
                scope = envelope.scopes[scope_key] = _Scope(None, {}, now + self.ttl)
            scope.data = payload
            scope.expires_at = now + self.ttl

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        async with self._access(key) as (envelope, scope_key, _):
            scope = envelope.scopes.get(scope_key)
            return dict(scope.data) if scope is not None else {}

    async def update_data(self, key: StorageKey, data: Mapping[str, Any]) -> dict[str, Any]:
        # BaseStorage splits its read and write; merge while holding the same owner lock.
        async with self._access(key) as (envelope, scope_key, now):
            scope = envelope.scopes.get(scope_key)
            if scope is None:
                if not data:
                    return {}
                scope = envelope.scopes[scope_key] = _Scope(None, {}, now + self.ttl)
            scope.data = {**scope.data, **data}
            scope.expires_at = now + self.ttl
            return dict(scope.data)

    async def close(self) -> None:
        return None
