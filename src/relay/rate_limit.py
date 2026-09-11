from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta


class AccountRateLimiter:
    """One coordinator shared by every task using the same Telegram user account."""

    def __init__(self, min_interval_seconds: float = 0.0) -> None:
        self.min_interval_seconds = max(0.0, min_interval_seconds)
        self._lock = asyncio.Lock()
        self._next_allowed_at = datetime.min.replace(tzinfo=UTC)

    async def wait(self) -> None:
        async with self._lock:
            now = datetime.now(UTC)
            delay = max(0.0, (self._next_allowed_at - now).total_seconds())
            if delay:
                await asyncio.sleep(delay)
            self._next_allowed_at = datetime.now(UTC) + timedelta(seconds=self.min_interval_seconds)

    async def flood_wait(self, seconds: float) -> None:
        async with self._lock:
            blocked_until = datetime.now(UTC) + timedelta(seconds=max(0.0, seconds) + 1)
            self._next_allowed_at = max(self._next_allowed_at, blocked_until)
