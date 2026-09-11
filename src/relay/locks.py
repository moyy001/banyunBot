from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class LockRegistry:
    """Single-process locks. Replace with distributed locks before scaling replicas above one."""

    def __init__(self) -> None:
        self._task_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._album_locks: defaultdict[tuple[int, int], asyncio.Lock] = defaultdict(asyncio.Lock)

    @asynccontextmanager
    async def task(self, task_id: int) -> AsyncIterator[None]:
        async with self._task_locks[task_id]:
            yield

    @asynccontextmanager
    async def album(self, task_id: int, grouped_id: int) -> AsyncIterator[None]:
        async with self._album_locks[(task_id, grouped_id)]:
            yield
