from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from relay.domain import HistoryPacingMode


@dataclass(slots=True, frozen=True)
class HistoryPacing:
    mode: HistoryPacingMode
    speed_factor: float = 60.0
    min_delay_seconds: float = 1.0
    max_delay_seconds: float = 300.0
    fixed_delay_seconds: float = 5.0

    def validated(self) -> HistoryPacing:
        if self.speed_factor <= 0:
            raise ValueError("时间倍率必须大于 0")
        if self.min_delay_seconds < 0:
            raise ValueError("最小等待不能小于 0")
        if (
            self.mode is HistoryPacingMode.RANDOM_INTERVAL or self.max_delay_seconds != 0
        ) and self.max_delay_seconds < self.min_delay_seconds:
            raise ValueError("最大等待不能小于最小等待")
        if self.fixed_delay_seconds < 0:
            raise ValueError("固定等待不能小于 0")
        return self


class HistoryPacingSource(Protocol):
    history_pacing_mode: HistoryPacingMode
    history_speed_factor: float
    history_min_delay_seconds: float
    history_max_delay_seconds: float
    history_fixed_delay_seconds: float


class LivePacingSource(Protocol):
    live_pacing_mode: HistoryPacingMode
    live_fixed_delay_seconds: float
    live_random_min_seconds: float
    live_random_max_seconds: float


SMART_PACING = HistoryPacing(HistoryPacingMode.SOURCE_INTERVAL)
ORIGINAL_PACING = HistoryPacing(
    HistoryPacingMode.SOURCE_INTERVAL,
    speed_factor=1.0,
    min_delay_seconds=0.0,
    max_delay_seconds=0.0,
)
FIXED_5_SECONDS = HistoryPacing(HistoryPacingMode.FIXED_INTERVAL, fixed_delay_seconds=5.0)
FIXED_30_SECONDS = HistoryPacing(HistoryPacingMode.FIXED_INTERVAL, fixed_delay_seconds=30.0)
IMMEDIATE_PACING = HistoryPacing(
    HistoryPacingMode.IMMEDIATE,
    min_delay_seconds=0.0,
    max_delay_seconds=0.0,
    fixed_delay_seconds=0.0,
)
RANDOM_5_TO_30_SECONDS = HistoryPacing(
    HistoryPacingMode.RANDOM_INTERVAL,
    min_delay_seconds=5.0,
    max_delay_seconds=30.0,
)


def calculate_history_delay(
    pacing: HistoryPacing,
    previous_source_time: datetime | None,
    current_source_time: datetime,
    previous_target_time: datetime | None = None,
    now: datetime | None = None,
) -> float:
    pacing.validated()
    if previous_source_time is None or pacing.mode is HistoryPacingMode.IMMEDIATE:
        return 0.0
    if pacing.mode is HistoryPacingMode.FIXED_INTERVAL:
        interval = pacing.fixed_delay_seconds
    else:
        previous_source = _as_utc(previous_source_time)
        current_source = _as_utc(current_source_time)
        source_gap = max(0.0, (current_source - previous_source).total_seconds())
        scaled = source_gap / pacing.speed_factor
        interval = max(pacing.min_delay_seconds, scaled)
        if pacing.max_delay_seconds > 0:
            interval = min(pacing.max_delay_seconds, interval)
    if previous_target_time is None:
        return interval
    current_time = _as_utc(now or datetime.now(UTC))
    due_at = _as_utc(previous_target_time) + timedelta(seconds=interval)
    return max(0.0, (due_at - current_time).total_seconds())


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def pacing_from_task(task: HistoryPacingSource) -> HistoryPacing:
    return HistoryPacing(
        mode=HistoryPacingMode(task.history_pacing_mode),
        speed_factor=float(task.history_speed_factor),
        min_delay_seconds=float(task.history_min_delay_seconds),
        max_delay_seconds=float(task.history_max_delay_seconds),
        fixed_delay_seconds=float(task.history_fixed_delay_seconds),
    ).validated()


def pacing_from_live_task(task: LivePacingSource) -> HistoryPacing:
    return HistoryPacing(
        mode=HistoryPacingMode(task.live_pacing_mode),
        min_delay_seconds=float(task.live_random_min_seconds),
        max_delay_seconds=float(task.live_random_max_seconds),
        fixed_delay_seconds=float(task.live_fixed_delay_seconds),
    ).validated()


def pacing_payload(pacing: HistoryPacing) -> dict[str, float | str]:
    return {
        "mode": pacing.mode.value,
        "speed_factor": pacing.speed_factor,
        "min_delay_seconds": pacing.min_delay_seconds,
        "max_delay_seconds": pacing.max_delay_seconds,
        "fixed_delay_seconds": pacing.fixed_delay_seconds,
    }


def pacing_from_payload(payload: object) -> HistoryPacing:
    if not isinstance(payload, dict):
        raise ValueError("历史节奏配置已过期")
    return HistoryPacing(
        mode=HistoryPacingMode(str(payload["mode"])),
        speed_factor=float(payload["speed_factor"]),
        min_delay_seconds=float(payload["min_delay_seconds"]),
        max_delay_seconds=float(payload["max_delay_seconds"]),
        fixed_delay_seconds=float(payload["fixed_delay_seconds"]),
    ).validated()
