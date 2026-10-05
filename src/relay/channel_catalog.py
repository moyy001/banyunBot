"""A shared channel directory for Bot and web; relay edges remain independent tasks."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from relay.db import Database
from relay.models import ChannelCatalogEntry, RelayTask


@dataclass(slots=True, frozen=True)
class CatalogItem:
    id: int
    kind: str
    chat_id: int
    title: str
    username: str | None
    binding_count: int


class ChannelCatalogService:
    """All callers authenticate administrators before accessing this shared service."""

    def __init__(self, database: Database, gateway: Any) -> None:
        self.database = database
        self.gateway = gateway
        self._lock = asyncio.Lock()

    @staticmethod
    def _kind(kind: str) -> str:
        if kind not in {"source", "receiver"}:
            raise ValueError("频道类型应为 source 或 receiver")
        return kind

    async def seed_existing(self) -> int:
        """Import only the channel IDs already known by original relay tasks."""
        async with self._lock, self.database.session() as session:
            existing = {
                (entry.kind, entry.chat_id)
                for entry in await session.scalars(select(ChannelCatalogEntry))
            }
            count = 0
            for task in await session.scalars(select(RelayTask).order_by(RelayTask.id)):
                for kind, chat_id, title in (
                    ("source", task.source_chat_id, task.source_title),
                    ("receiver", task.target_chat_id, task.target_title),
                ):
                    if (kind, chat_id) not in existing:
                        # Web and Bot may instantiate separate service objects. The database
                        # uniqueness constraint, not just this instance's lock, arbitrates.
                        try:
                            async with session.begin_nested():
                                session.add(
                                    ChannelCatalogEntry(kind=kind, chat_id=chat_id, title=title)
                                )
                                await session.flush()
                            count += 1
                        except IntegrityError:
                            pass
                        existing.add((kind, chat_id))
            return count

    async def _item(self, session: Any, entry: ChannelCatalogEntry) -> CatalogItem:
        column = RelayTask.source_chat_id if entry.kind == "source" else RelayTask.target_chat_id
        count = await session.scalar(
            select(func.count(RelayTask.id)).where(column == entry.chat_id)
        )
        return CatalogItem(
            entry.id, entry.kind, entry.chat_id, entry.title, entry.username, int(count or 0)
        )

    async def list(self, kind: str, offset: int = 0, limit: int = 20) -> list[CatalogItem]:
        kind = self._kind(kind)
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("分页参数不正确，每页最多 100 个频道")
        await self.seed_existing()
        async with self.database.session() as session:
            entries = await session.scalars(
                select(ChannelCatalogEntry)
                .where(ChannelCatalogEntry.kind == kind)
                .order_by(ChannelCatalogEntry.id)
                .offset(offset)
                .limit(limit)
            )
            return [await self._item(session, entry) for entry in entries]

    async def get(self, entry_id: int) -> CatalogItem | None:
        async with self.database.session() as session:
            entry = await session.get(ChannelCatalogEntry, entry_id)
            return await self._item(session, entry) if entry else None

    async def add(self, kind: str, ref: str) -> CatalogItem:
        kind = self._kind(kind)
        if not ref.strip():
            raise ValueError("请发送频道用户名、链接或频道 ID")
        resolved = await self.gateway.resolve_channel(ref.strip(), join=True)
        # A cached peer alone does not prove membership or readable history.
        access = await self.gateway.inspect_chat_access(resolved.chat_id)
        if not access.readable:
            raise ValueError("搬运账号无法读取该频道，请先检查加入状态与权限")
        async with self._lock, self.database.session() as session:
            entry = await session.scalar(
                select(ChannelCatalogEntry).where(
                    ChannelCatalogEntry.kind == kind,
                    ChannelCatalogEntry.chat_id == resolved.chat_id,
                )
            )
            if entry is None:
                try:
                    async with session.begin_nested():
                        entry = ChannelCatalogEntry(
                            kind=kind,
                            chat_id=resolved.chat_id,
                            title=resolved.title[:255],
                            username=resolved.username,
                        )
                        session.add(entry)
                        await session.flush()
                except IntegrityError:
                    entry = await session.scalar(
                        select(ChannelCatalogEntry).where(
                            ChannelCatalogEntry.kind == kind,
                            ChannelCatalogEntry.chat_id == resolved.chat_id,
                        )
                    )
                    if entry is None:
                        raise
            entry.title = resolved.title[:255]
            entry.username = resolved.username
            await session.flush()
            return await self._item(session, entry)

    async def remove(self, entry_id: int) -> bool:
        async with self._lock, self.database.session() as session:
            entry = await session.get(ChannelCatalogEntry, entry_id)
            if entry is None:
                return False
            item = await self._item(session, entry)
            if item.binding_count:
                raise ValueError(f"该频道仍有 {item.binding_count} 条绑定，请先删除频道绑定")
            await session.delete(entry)
            return True
