from datetime import UTC, datetime, timedelta

import pytest

from relay.domain import HistoryPacingMode, RelayMode, SourceMessage, TaskStatus
from relay.locks import LockRegistry
from relay.models import RelayTask
from relay.pacing import (
    FIXED_5_SECONDS,
    ORIGINAL_PACING,
    SMART_PACING,
    HistoryPacing,
    calculate_history_delay,
)
from relay.supervisor import RelaySupervisor, TaskRuntime

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def test_random_zero_maximum_is_not_an_unlimited_upper_bound() -> None:
    with pytest.raises(ValueError, match="最大等待不能小于最小等待"):
        HistoryPacing(
            HistoryPacingMode.RANDOM_INTERVAL, min_delay_seconds=10, max_delay_seconds=0
        ).validated()
    assert (
        HistoryPacing(HistoryPacingMode.RANDOM_INTERVAL, min_delay_seconds=0, max_delay_seconds=0)
        .validated()
        .max_delay_seconds
        == 0
    )
    unlimited = HistoryPacing(
        HistoryPacingMode.SOURCE_INTERVAL,
        speed_factor=1,
        min_delay_seconds=10,
        max_delay_seconds=0,
    )
    assert calculate_history_delay(unlimited, NOW, NOW + timedelta(hours=1)) == 3600


def test_source_interval_uses_adjacent_message_timestamps() -> None:
    assert calculate_history_delay(SMART_PACING, NOW, NOW + timedelta(minutes=10)) == 10


def test_source_interval_is_clamped_by_configured_minimum_and_maximum() -> None:
    pacing = HistoryPacing(
        HistoryPacingMode.SOURCE_INTERVAL,
        speed_factor=1,
        min_delay_seconds=2,
        max_delay_seconds=30,
    )
    assert calculate_history_delay(pacing, NOW, NOW) == 2
    assert calculate_history_delay(pacing, NOW, NOW + timedelta(hours=1)) == 30


def test_original_and_fixed_presets() -> None:
    assert calculate_history_delay(ORIGINAL_PACING, NOW, NOW + timedelta(seconds=45)) == 45
    assert calculate_history_delay(FIXED_5_SECONDS, NOW, NOW + timedelta(days=30)) == 5
    assert calculate_history_delay(SMART_PACING, None, NOW) == 0


def test_exact_example_preserves_days_hours_and_minutes() -> None:
    first = datetime(2026, 8, 23, 7, 12, tzinfo=UTC)
    second = datetime(2026, 8, 25, 8, 20, tzinfo=UTC)
    third = datetime(2026, 8, 26, 9, 23, tzinfo=UTC)
    assert calculate_history_delay(ORIGINAL_PACING, first, second) == 49 * 3600 + 8 * 60
    assert calculate_history_delay(ORIGINAL_PACING, second, third) == 25 * 3600 + 3 * 60


def test_restart_uses_persisted_target_anchor_and_waits_only_remaining_time() -> None:
    source_first = datetime(2026, 8, 23, 7, 12, tzinfo=UTC)
    source_second = datetime(2026, 8, 25, 8, 20, tzinfo=UTC)
    target_first = datetime(2026, 8, 30, 10, 0, tzinfo=UTC)
    restarted_at = datetime(2026, 8, 31, 10, 0, tzinfo=UTC)
    remaining = calculate_history_delay(
        ORIGINAL_PACING,
        source_first,
        source_second,
        previous_target_time=target_first,
        now=restarted_at,
    )
    assert remaining == 25 * 3600 + 8 * 60


class FakeGateway:
    def __init__(self, messages: list[SourceMessage]) -> None:
        self.messages = messages

    async def iter_history(self, _chat_id: int, *, min_message_id: int, max_message_id: int):
        for message in self.messages:
            if min_message_id <= message.message_id <= max_message_id:
                yield message


class RecordingProcessor:
    def __init__(self) -> None:
        self.batches: list[list[int]] = []

    async def process(self, _task, batch, _replacement_rules, _detector_rules) -> bool:
        self.batches.append([message.message_id for message in batch.messages])
        return True


class RecordingSupervisor(RelaySupervisor):
    def __init__(self, gateway: FakeGateway, processor: RecordingProcessor) -> None:
        super().__init__(
            database=None,
            gateway=gateway,
            processor=processor,
            assembler=None,
            locks=LockRegistry(),
            max_task_concurrency=1,
        )
        self.latest: list[int] = []
        self.anchors: list[tuple[datetime, datetime]] = []

    async def _set_latest(self, _task_id: int, message_id: int) -> None:
        self.latest.append(message_id)

    async def _set_history_anchor(
        self, _task_id: int, source_time: datetime, target_time: datetime
    ) -> None:
        self.anchors.append((source_time, target_time))


def relay_task() -> RelayTask:
    return RelayTask(
        id=1,
        source_chat_id=-1001,
        source_title="source",
        target_chat_id=-1002,
        target_title="target",
        start_message_id=1,
        normalized_start_message_id=1,
        relay_mode=RelayMode.HISTORY_AND_LIVE,
        history_pacing_mode=HistoryPacingMode.SOURCE_INTERVAL,
        history_speed_factor=60,
        history_min_delay_seconds=1,
        history_max_delay_seconds=300,
        history_fixed_delay_seconds=5,
        status=TaskStatus.BACKFILLING,
    )


@pytest.mark.asyncio
async def test_long_history_wait_is_immediately_interruptible() -> None:
    runtime = TaskRuntime(relay_task(), [], {})
    runtime.stop_event.set()
    assert await RelaySupervisor._wait_history_delay(runtime, 172_800) is False


@pytest.mark.asyncio
async def test_history_batches_wait_in_order_and_album_remains_one_batch(monkeypatch) -> None:
    messages = [
        SourceMessage(-1001, 1, NOW, grouped_id=99),
        SourceMessage(-1001, 2, NOW + timedelta(seconds=1), grouped_id=99),
        SourceMessage(-1001, 3, NOW + timedelta(seconds=121)),
        SourceMessage(-1001, 4, NOW + timedelta(seconds=181)),
    ]
    processor = RecordingProcessor()
    supervisor = RecordingSupervisor(FakeGateway(messages), processor)
    runtime = TaskRuntime(relay_task(), [], {})
    waits: list[float] = []

    async def record_wait(_runtime: TaskRuntime, seconds: float) -> bool:
        waits.append(seconds)
        return True

    monkeypatch.setattr(supervisor, "_wait_history_delay", record_wait)
    assert await supervisor._process_range(runtime, 1, 4) is True

    assert processor.batches == [[1, 2], [3], [4]]
    assert waits == [pytest.approx(121 / 60, abs=0.02), pytest.approx(1, abs=0.02)]
    assert supervisor.latest == [2, 3, 4]
