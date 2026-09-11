from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, StorageKey

from relay.db import Database
from relay.models import BotConversation


class SqlAlchemyFsmStorage(BaseStorage):
    """Persistent private-admin FSM storage backed by bot_conversations."""

    def __init__(self, database: Database, ttl: timedelta = timedelta(hours=2)) -> None:
        self.database = database
        self.ttl = ttl

    @staticmethod
    def _owner(key: StorageKey) -> int:
        return int(key.user_id)

    async def set_state(self, key: StorageKey, state: State | str | None = None) -> None:
        owner = self._owner(key)
        async with self.database.session() as session:
            row = await session.get(BotConversation, owner)
            if state is None:
                if row is not None:
                    await session.delete(row)
                return
            raw_value = state.state if isinstance(state, State) else state
            if raw_value is None:
                if row is not None:
                    await session.delete(row)
                return
            value = str(raw_value)
            if row is None:
                session.add(
                    BotConversation(
                        admin_user_id=owner,
                        state=value,
                        payload={},
                        expires_at=datetime.now(UTC) + self.ttl,
                    )
                )
            else:
                row.state = value
                row.expires_at = datetime.now(UTC) + self.ttl

    async def get_state(self, key: StorageKey) -> str | None:
        async with self.database.session() as session:
            row = await session.get(BotConversation, self._owner(key))
            if row is None or row.expires_at <= datetime.now(UTC):
                return None
            return row.state or None

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        owner = self._owner(key)
        payload = dict(data)
        async with self.database.session() as session:
            row = await session.get(BotConversation, owner)
            if row is None:
                if not payload:
                    return
                session.add(
                    BotConversation(
                        admin_user_id=owner,
                        state="",
                        payload=payload,
                        expires_at=datetime.now(UTC) + self.ttl,
                    )
                )
            else:
                row.payload = payload
                row.expires_at = datetime.now(UTC) + self.ttl

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        async with self.database.session() as session:
            row = await session.get(BotConversation, self._owner(key))
            if row is None or row.expires_at <= datetime.now(UTC):
                return {}
            return dict(row.payload)

    async def close(self) -> None:
        return None
