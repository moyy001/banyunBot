from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any


class TaskStatus(StrEnum):
    CREATING = "creating"
    BACKFILLING = "backfilling"
    CATCHING_UP = "catching_up"
    RUNNING = "running"
    COMPLETED = "completed"
    PAUSED = "paused"
    ERROR = "error"
    DELETING = "deleting"


class RelayMode(StrEnum):
    HISTORY_AND_LIVE = "history_and_live"
    HISTORY_ONLY = "history_only"
    LIVE_ONLY = "live_only"


class HistoryPacingMode(StrEnum):
    SOURCE_INTERVAL = "source_interval"
    FIXED_INTERVAL = "fixed_interval"
    RANDOM_INTERVAL = "random_interval"
    IMMEDIATE = "immediate"


class TaskPhase(StrEnum):
    BACKFILL = "backfill"
    DRAINING = "draining"
    LIVE = "live"


class BatchPhase(StrEnum):
    BACKFILL = "backfill"
    LIVE = "live"


class BatchStatus(StrEnum):
    QUEUED = "queued"
    SENDING = "sending"
    SUCCESS = "success"
    FAILED = "failed"
    AMBIGUOUS = "ambiguous"
    UNSUPPORTED = "unsupported"
    SKIPPED = "skipped"


class DeliveryOperationStatus(StrEnum):
    STARTED = "started"
    CONFIRMED = "confirmed"
    FAILED = "failed"
    AMBIGUOUS = "ambiguous"


class ItemStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    SUCCESS = "success"
    FAILED = "failed"


class RuleKind(StrEnum):
    PLAIN = "plain"
    REGEX = "regex"


class NotificationMode(StrEnum):
    PRIVATE = "private"
    CHANNEL = "channel"
    BOTH = "both"


class AuditStatus(StrEnum):
    PASSED = "passed"
    WARNING = "warning"
    FAILED = "failed"


class AuditScope(StrEnum):
    INLINE = "inline"
    FINAL = "final"
    MANUAL = "manual"


@dataclass(slots=True, frozen=True)
class AuditIssue:
    code: str
    severity: AuditStatus
    detail: str
    batch_id: int | None = None


@dataclass(slots=True, frozen=True)
class AuditReport:
    task_id: int
    scope: AuditScope
    status: AuditStatus
    checked_batches: int
    checked_messages: int
    issues: tuple[AuditIssue, ...]
    metrics: dict[str, object]


@dataclass(slots=True, frozen=True)
class SourceKey:
    chat_id: int
    message_id: int


@dataclass(slots=True)
class MediaRef:
    kind: str
    value: Any
    mime_type: str | None = None
    size_bytes: int | None = None
    attributes: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class TextEntity:
    """Telegram formatting entity; offset/length are UTF-16 code units."""

    kind: str
    offset: int
    length: int
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class SourceMessage:
    chat_id: int
    message_id: int
    date: datetime
    text: str | None = None
    media: MediaRef | None = None
    grouped_id: int | None = None
    reply_to_message_id: int | None = None
    entities: list[TextEntity] = field(default_factory=list)
    supported: bool = True
    unsupported_reason: str | None = None


@dataclass(slots=True)
class MessageBatch:
    task_id: int
    source_chat_id: int
    messages: list[SourceMessage] = field(default_factory=list)

    def ordered(self) -> MessageBatch:
        self.messages.sort(key=lambda message: message.message_id)
        return self

    @property
    def grouped_id(self) -> int | None:
        ids = {message.grouped_id for message in self.messages}
        return ids.pop() if len(ids) == 1 else None

    @property
    def first_message_id(self) -> int:
        return min(message.message_id for message in self.messages)

    @property
    def last_message_id(self) -> int:
        return max(message.message_id for message in self.messages)


@dataclass(slots=True, frozen=True)
class DetectionHit:
    detector: str
    rule: str
    detail: str
    message_id: int
