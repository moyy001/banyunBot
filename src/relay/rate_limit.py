from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta


class DeliveryPaused(RuntimeError):
    """Stopped at a boundary that is known not to have delivered a message."""


async def wait_or_stop(seconds: float, stop_event: asyncio.Event | None = None) -> None:
    if stop_event is None:
        await asyncio.sleep(seconds)
        return
    if stop_event.is_set():
        raise DeliveryPaused("已在发送前安全停止")
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=max(0.0, seconds))
    except TimeoutError:
        return
    raise DeliveryPaused("已取消发送前的等待，未继续发送")


class AccountRateLimiter:
    """One coordinator shared by every task using the same Telegram user account."""

    def __init__(self, min_interval_seconds: float = 0.0) -> None:
        self.min_interval_seconds = max(0.0, min_interval_seconds)
        self._lock = asyncio.Lock()
        self._next_allowed_at = datetime.min.replace(tzinfo=UTC)

    async def wait(self, stop_event: asyncio.Event | None = None) -> None:
        while True:
            if stop_event is not None and stop_event.is_set():
                raise DeliveryPaused("已在限流等待中安全停止")
            async with self._lock:
                now = datetime.now(UTC)
                delay = max(0.0, (self._next_allowed_at - now).total_seconds())
                if not delay:
                    self._next_allowed_at = now + timedelta(seconds=self.min_interval_seconds)
                    return
            await wait_or_stop(delay, stop_event)

    async def flood_wait(self, seconds: float) -> None:
        async with self._lock:
            blocked_until = datetime.now(UTC) + timedelta(seconds=max(0.0, seconds) + 1)
            self._next_allowed_at = max(self._next_allowed_at, blocked_until)
