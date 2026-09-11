from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass

from relay.contracts import Notifier, TelegramGateway
from relay.domain import MessageBatch, SourceMessage
from relay.locks import LockRegistry


@dataclass(slots=True, frozen=True)
class AlbumAssembly:
    batch: MessageBatch
    complete: bool
    detail: str | None = None


class BatchAssembler:
    def __init__(
        self,
        gateway: TelegramGateway,
        notifier: Notifier,
        locks: LockRegistry,
        *,
        settle_ms: int,
        recheck_ms: int,
    ) -> None:
        self.gateway = gateway
        self.notifier = notifier
        self.locks = locks
        self.settle_ms = settle_ms
        self.recheck_ms = recheck_ms

    async def from_message(self, task_id: int, message: SourceMessage) -> MessageBatch:
        if message.grouped_id is None:
            return MessageBatch(task_id, message.chat_id, [message])

        async with self.locks.album(task_id, message.grouped_id):
            await asyncio.sleep(self.settle_ms / 1000)
            first = await self.gateway.fetch_album(
                message.chat_id, message.grouped_id, message.message_id
            )
            await asyncio.sleep(self.recheck_ms / 1000)
            second = await self.gateway.fetch_album(
                message.chat_id, message.grouped_id, message.message_id
            )

            first_ids = [item.message_id for item in first]
            second_ids = [item.message_id for item in second]
            messages = second or first or [message]
            batch = MessageBatch(task_id, message.chat_id, messages).ordered()
            if first_ids != second_ids:
                detail = f"相册二次校验成员变化: first={first_ids}, second={second_ids}"
                try:
                    await self.notifier.album_anomaly(task_id, batch, detail)
                except Exception:
                    # Reminder delivery is best-effort and must not block the required relay.
                    pass
            return batch


async def group_history(
    task_id: int,
    messages: list[SourceMessage],
) -> list[MessageBatch]:
    """Group a sorted history page while preserving source message order."""
    batches: list[MessageBatch] = []
    albums: dict[int, MessageBatch] = {}
    for message in sorted(messages, key=lambda item: item.message_id):
        if message.grouped_id is None:
            batches.append(MessageBatch(task_id, message.chat_id, [message]))
            continue
        batch = albums.get(message.grouped_id)
        if batch is None:
            batch = MessageBatch(task_id, message.chat_id, [])
            albums[message.grouped_id] = batch
            batches.append(batch)
        batch.messages.append(message)
    for batch in batches:
        batch.ordered()
    return batches


async def iter_history_batches(
    task_id: int, messages: AsyncIterator[SourceMessage]
) -> AsyncIterator[MessageBatch]:
    """Stream history without loading the full channel range into memory.

    Telegram album members are adjacent in message-id order. The iterator keeps only the current
    album in memory and emits normal messages immediately.
    """
    pending: MessageBatch | None = None
    async for message in messages:
        if message.grouped_id is None:
            if pending is not None:
                yield pending.ordered()
                pending = None
            yield MessageBatch(task_id, message.chat_id, [message])
            continue
        if pending is None or pending.grouped_id != message.grouped_id:
            if pending is not None:
                yield pending.ordered()
            pending = MessageBatch(task_id, message.chat_id, [message])
        else:
            pending.messages.append(message)
    if pending is not None:
        yield pending.ordered()
