"""Process-local samples. Never perform I/O or change queue state from the send path."""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic


@dataclass(slots=True)
class Trace:
    totals: dict[str, float] = field(default_factory=dict)
    stage: str | None = None
    since: float = 0.0

    def switch(self, stage: str | None) -> None:
        now = monotonic()
        if self.stage:
            self.totals[self.stage] = self.totals.get(self.stage, 0) + now - self.since
        self.stage, self.since = stage, now

    def snapshot(self) -> dict[str, float]:
        result = self.totals.copy()
        if self.stage:
            result[self.stage] = result.get(self.stage, 0) + monotonic() - self.since
        return {name: round(seconds, 3) for name, seconds in result.items()}


_trace: ContextVar[Trace | None] = ContextVar("relay_delivery_trace", default=None)


@contextmanager
def timed_stage(name: str) -> Iterator[None]:
    trace = _trace.get()
    if trace is None:
        yield
        return
    previous = trace.stage
    trace.switch(name)
    try:
        yield
    finally:
        trace.switch(previous)


@dataclass(slots=True, frozen=True)
class Preparing:
    task_id: int
    first: int
    last: int
    stage: str
    since: float


class DeliveryTimings:
    """Owned by one service instance. Only timings and numeric IDs, no message content."""

    def __init__(self, capacity: int = 512) -> None:
        self.capacity = capacity
        self.recent: OrderedDict[tuple[int, int], Trace] = OrderedDict()
        self.active: dict[tuple[int, int], Trace] = {}
        self.preparing: dict[object, Preparing] = {}
        self.prepared: deque[tuple[Preparing, float, bool]] = deque(maxlen=capacity)

    @contextmanager
    def before_queue(self, task_id: int, first: int, last: int, stage: str) -> Iterator[None]:
        if len(self.preparing) >= self.capacity:
            yield
            return
        key = object()
        sample = Preparing(task_id, first, last, stage, monotonic())
        self.preparing[key] = sample
        completed = False
        try:
            yield
            completed = True
        finally:
            self.preparing.pop(key, None)
            if stage != "prepare":
                self.prepared.append((sample, monotonic() - sample.since, completed))

    @contextmanager
    def measure(
        self, task_id: int, batch_id: int, stage: str, *, resume: bool = False
    ) -> Iterator[None]:
        key = task_id, batch_id
        previous = self.recent.pop(key, None)
        trace = previous if previous is not None and resume else Trace()
        token = _trace.set(trace)
        self.active[key] = trace
        try:
            with timed_stage(stage):
                yield
        finally:
            _trace.reset(token)
            self.active.pop(key, None)
            self.recent[key] = trace
            if len(self.recent) > self.capacity:
                self.recent.popitem(last=False)
