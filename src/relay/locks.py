from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary


class LockRegistry:
    """Single-process locks. Replace with distributed locks before scaling replicas above one."""

    def __init__(self) -> None:
        self._task_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self._album_locks: WeakValueDictionary[tuple[int, int], asyncio.Lock] = (
            WeakValueDictionary()
        )

    @asynccontextmanager
    async def task(self, task_id: int) -> AsyncIterator[None]:
        lock = self._task_locks.setdefault(task_id, asyncio.Lock())
        async with lock:
            yield

    @asynccontextmanager
    async def album(self, task_id: int, grouped_id: int) -> AsyncIterator[None]:
        # Keep a strong reference while holding OR waiting for the lock. Removing a
        # lock immediately after release could let a new caller bypass its waiters.
        lock = self._album_locks.setdefault((task_id, grouped_id), asyncio.Lock())
        async with lock:
            yield
