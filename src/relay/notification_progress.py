from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import structlog
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from sqlalchemy import select

from relay.db import Database
from relay.models import NotificationProgress

log = structlog.get_logger()
ProgressKey = tuple[int, int, int]
ProgressAllowed = Callable[[int, int, int, str | None], Awaitable[bool]]


class ProgressPublisher:
    """Persist the latest state, coalesce edits, and reuse messages across restarts."""

    def __init__(
        self,
        bot: Bot,
        database: Database,
        *,
        interval_seconds: float = 15,
        allowed: ProgressAllowed | None = None,
    ) -> None:
        self.bot = bot
        self.database = database
        self.interval_seconds = interval_seconds
        self.allowed = allowed
        self._locks: dict[ProgressKey, asyncio.Lock] = {}
        self._workers: dict[ProgressKey, asyncio.Task[None]] = {}
        self._closed = False

    async def start(self) -> None:
        async with self.database.session() as session:
            records = list(await session.scalars(select(NotificationProgress)))
        for record in records:
            if record.desired_text != record.rendered_text:
                key = self._key(record)
                async with self._lock(key):
                    if not await self._cancel_if_disallowed(key, record):
                        self._schedule(key)

    async def close(self) -> None:
        self._closed = True
        workers = tuple(self._workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        self._workers.clear()

    async def publish(
        self,
        task_id: int,
        destination_id: int,
        thread_id: int | None,
        text: str,
        *,
        force: bool = False,
        event: str | None = None,
    ) -> int:
        key = (task_id, destination_id, thread_id or 0)
        async with self._lock(key):
            async with self.database.session() as session:
                record = await session.get(NotificationProgress, key)
                if record is None:
                    record = NotificationProgress(
                        task_id=task_id,
                        destination_id=destination_id,
                        message_thread_id=thread_id or 0,
                        desired_text=text,
                        event=event,
                    )
                    session.add(record)
                else:
                    record.desired_text = text
                    record.event = event
            changed = await self._flush(key, force=force)
            self._schedule(key)
        return int(changed)

    def _lock(self, key: ProgressKey) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    def _schedule(self, key: ProgressKey) -> None:
        if self._closed or key in self._workers:
            return
        self._workers[key] = asyncio.create_task(
            self._run(key), name=f"relay-progress-{key[0]}-{key[1]}-{key[2]}"
        )

    async def _run(self, key: ProgressKey) -> None:
        try:
            while not self._closed:
                async with self._lock(key):
                    async with self.database.session() as session:
                        record = await session.get(NotificationProgress, key)
                    if record is None or record.desired_text == record.rendered_text:
                        # Retire while holding the publishing lock. A later publish must
                        # be able to create a new worker before this coroutine cleans up.
                        self._workers.pop(key, None)
                        return
                    if await self._cancel_if_disallowed(key, record):
                        self._workers.pop(key, None)
                        return
                    delay = self._wait_seconds(record)
                    if delay <= 0:
                        await self._flush(key)
                        continue
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await log.aerror("progress_worker_failed", task_id=key[0], error=type(exc).__name__)
        finally:
            if self._workers.get(key) is asyncio.current_task():
                self._workers.pop(key, None)

    async def _flush(self, key: ProgressKey, *, force: bool = False) -> bool:
        async with self.database.session() as session:
            record = await session.get(NotificationProgress, key)
        if record is None or record.desired_text == record.rendered_text:
            return False
        if await self._cancel_if_disallowed(key, record):
            return False
        # Completion can bypass our edit cadence, but never Telegram's FloodWait.
        now = datetime.now(UTC)
        if record.retry_after is not None and self._utc(record.retry_after) > now:
            return False
        if not force and self._wait_seconds(record) > 0:
            return False
        text = record.desired_text
        message_id = record.message_id
        try:
            if message_id is not None:
                try:
                    await self.bot.edit_message_text(text, chat_id=key[1], message_id=message_id)
                except TelegramBadRequest as exc:
                    detail = str(exc).lower()
                    if "message is not modified" in detail:
                        pass
                    elif (
                        "message to edit not found" in detail or "message can't be edited" in detail
                    ):
                        message_id = await self._send(key, text)
                    else:
                        raise
            else:
                message_id = await self._send(key, text)
        except TelegramRetryAfter as exc:
            await self._defer(key, max(1.0, float(exc.retry_after)))
            await log.awarning("progress_rate_limited", task_id=key[0], retry_after=exc.retry_after)
            return False
        except Exception as exc:
            await self._defer(key, max(15.0, self.interval_seconds))
            await log.aerror("progress_update_failed", task_id=key[0], error=type(exc).__name__)
            return False
        async with self.database.session() as session:
            persisted = await session.get(NotificationProgress, key)
            if persisted is not None:
                persisted.message_id = message_id
                persisted.rendered_text = text
                persisted.updated_at = now
                persisted.retry_after = None
        return True

    async def _cancel_if_disallowed(self, key: ProgressKey, record: NotificationProgress) -> bool:
        if self.allowed is None or await self.allowed(*key, record.event):
            return False
        # Keep an already published message ID for future updates, but withdraw
        # deferred content after a recipient or notification setting changes.
        async with self.database.session() as session:
            persisted = await session.get(NotificationProgress, key)
            if persisted is not None:
                if persisted.rendered_text is None:
                    await session.delete(persisted)
                else:
                    persisted.desired_text = persisted.rendered_text
                    persisted.retry_after = None
        return True

    async def _send(self, key: ProgressKey, text: str) -> int:
        if key[2]:
            message = await self.bot.send_message(key[1], text, message_thread_id=key[2])
        else:
            message = await self.bot.send_message(key[1], text)
        return message.message_id

    async def _defer(self, key: ProgressKey, seconds: float) -> None:
        async with self.database.session() as session:
            record = await session.get(NotificationProgress, key)
            if record is not None:
                record.retry_after = datetime.now(UTC) + timedelta(seconds=seconds)

    def _wait_seconds(self, record: NotificationProgress) -> float:
        now = datetime.now(UTC)
        due = now
        if record.updated_at is not None:
            due = max(due, self._utc(record.updated_at) + timedelta(seconds=self.interval_seconds))
        if record.retry_after is not None:
            due = max(due, self._utc(record.retry_after))
        return max(0.0, (due - now).total_seconds())

    @staticmethod
    def _utc(value: datetime) -> datetime:
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

    @staticmethod
    def _key(record: NotificationProgress) -> ProgressKey:
        return record.task_id, record.destination_id, record.message_thread_id
