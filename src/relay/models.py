from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from relay.domain import (
    AuditScope,
    AuditStatus,
    BatchPhase,
    BatchStatus,
    DeliveryOperationStatus,
    HistoryPacingMode,
    ItemStatus,
    NotificationMode,
    RelayMode,
    RuleKind,
    TaskPhase,
    TaskStatus,
)

BIGINT_PK = BigInteger().with_variant(Integer, "sqlite")


def enum_values(enum_class: type) -> Enum:
    return Enum(
        enum_class,
        native_enum=False,
        values_callable=lambda members: [member.value for member in members],
    )


class Base(DeclarativeBase):
    # Keep the schema aligned with existing Float migrations across SQLAlchemy versions.
    type_annotation_map = {float: Float}


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ChannelCatalogEntry(TimestampMixin, Base):
    __tablename__ = "channel_catalog_entries"
    __table_args__ = (
        UniqueConstraint("kind", "chat_id", name="uq_channel_catalog_kind_chat"),
        CheckConstraint("kind IN ('source', 'receiver')", name="ck_channel_catalog_kind"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(12), nullable=False, index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    username: Mapped[str | None] = mapped_column(String(64))


class RelayTask(TimestampMixin, Base):
    __tablename__ = "relay_tasks"
    __table_args__ = (
        UniqueConstraint("source_chat_id", "target_chat_id", name="uq_task_mapping"),
        CheckConstraint("source_chat_id <> target_chat_id", name="ck_task_not_self_loop"),
        Index("ix_task_status", "status"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK, primary_key=True, autoincrement=True)
    source_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    source_title: Mapped[str] = mapped_column(String(255), nullable=False)
    target_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    target_title: Mapped[str] = mapped_column(String(255), nullable=False)
    start_message_id: Mapped[int] = mapped_column(Integer, nullable=False)
    normalized_start_message_id: Mapped[int] = mapped_column(Integer, nullable=False)
    relay_mode: Mapped[RelayMode] = mapped_column(
        enum_values(RelayMode),
        default=RelayMode.HISTORY_AND_LIVE,
        server_default=RelayMode.HISTORY_AND_LIVE.value,
        nullable=False,
    )
    history_pacing_mode: Mapped[HistoryPacingMode] = mapped_column(
        enum_values(HistoryPacingMode),
        default=HistoryPacingMode.SOURCE_INTERVAL,
        server_default=HistoryPacingMode.SOURCE_INTERVAL.value,
        nullable=False,
    )
    history_speed_factor: Mapped[float] = mapped_column(
        default=1.0, server_default="1", nullable=False
    )
    history_min_delay_seconds: Mapped[float] = mapped_column(
        default=0.0, server_default="0", nullable=False
    )
    history_max_delay_seconds: Mapped[float] = mapped_column(
        default=0.0, server_default="0", nullable=False
    )
    history_fixed_delay_seconds: Mapped[float] = mapped_column(
        default=5.0, server_default="5", nullable=False
    )
    history_last_source_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    history_last_target_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    history_end_message_id: Mapped[int | None] = mapped_column(Integer)
    normalized_end_message_id: Mapped[int | None] = mapped_column(Integer)
    phase: Mapped[TaskPhase] = mapped_column(
        enum_values(TaskPhase),
        default=TaskPhase.BACKFILL,
        server_default="backfill",
        nullable=False,
    )
    live_pacing_mode: Mapped[HistoryPacingMode] = mapped_column(
        enum_values(HistoryPacingMode),
        default=HistoryPacingMode.IMMEDIATE,
        server_default="immediate",
        nullable=False,
    )
    live_fixed_delay_seconds: Mapped[float] = mapped_column(
        default=0.0, server_default="0", nullable=False
    )
    live_random_min_seconds: Mapped[float] = mapped_column(
        default=0.0, server_default="0", nullable=False
    )
    live_random_max_seconds: Mapped[float] = mapped_column(
        default=0.0, server_default="0", nullable=False
    )
    discovered_highwater: Mapped[int | None] = mapped_column(Integer)
    delivery_cursor: Mapped[int | None] = mapped_column(Integer)
    last_delivery_succeeded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delete_sync_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    blocked_batch_id: Mapped[int | None] = mapped_column(BIGINT_PK)
    high_water_message_id: Mapped[int | None] = mapped_column(Integer)
    latest_processed_message_id: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[TaskStatus] = mapped_column(
        enum_values(TaskStatus), default=TaskStatus.CREATING, nullable=False
    )
    paused: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    failure_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    today_success_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    stats_day: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)

    rules: Mapped[list[TextRule]] = relationship(
        back_populates="task", cascade="all, delete-orphan"
    )
    detector_rules: Mapped[list[DetectorRule]] = relationship(
        back_populates="task", cascade="all, delete-orphan"
    )


class TextRule(TimestampMixin, Base):
    __tablename__ = "text_rules"
    __table_args__ = (
        UniqueConstraint("task_id", "priority", name="uq_text_rule_priority"),
        CheckConstraint("priority >= 0", name="ck_text_rule_priority"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("relay_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[RuleKind] = mapped_column(enum_values(RuleKind), nullable=False)
    pattern: Mapped[str] = mapped_column(Text, nullable=False)
    replacement: Mapped[str] = mapped_column(Text, nullable=False, default="")
    ignore_case: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False)

    task: Mapped[RelayTask] = relationship(back_populates="rules")


class TaskContentSetting(TimestampMixin, Base):
    __tablename__ = "task_content_settings"
    __table_args__ = (
        CheckConstraint(
            "filter_mode IN ('off', 'block', 'trigger')", name="ck_content_filter_mode"
        ),
    )

    task_id: Mapped[int] = mapped_column(
        ForeignKey("relay_tasks.id", ondelete="CASCADE"), primary_key=True
    )
    filter_mode: Mapped[str] = mapped_column(String(16), default="off", nullable=False)
    blocked_words: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    trigger_words: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    ignore_case: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    block_links: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    remove_mentions: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    line_rules: Mapped[list[dict[str, object]]] = mapped_column(JSON, default=list, nullable=False)
    suffix_text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    suffix_entities: Mapped[list[dict[str, object]]] = mapped_column(
        JSON, default=list, nullable=False
    )
    suffix_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class DetectorRule(TimestampMixin, Base):
    __tablename__ = "detector_rules"
    __table_args__ = (UniqueConstraint("task_id", "detector", "pattern", name="uq_detector_rule"),)

    id: Mapped[int] = mapped_column(BIGINT_PK, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("relay_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    detector: Mapped[str] = mapped_column(String(32), nullable=False)
    pattern: Mapped[str] = mapped_column(Text, nullable=False)
    options: Mapped[dict[str, object]] = mapped_column(JSON, default=dict, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    task: Mapped[RelayTask] = relationship(back_populates="detector_rules")


class NotificationSetting(TimestampMixin, Base):
    __tablename__ = "notification_settings"

    task_id: Mapped[int] = mapped_column(
        ForeignKey("relay_tasks.id", ondelete="CASCADE"), primary_key=True
    )
    mode: Mapped[NotificationMode] = mapped_column(
        enum_values(NotificationMode), default=NotificationMode.PRIVATE, nullable=False
    )
    private_user_id: Mapped[int | None] = mapped_column(BigInteger)
    channel_id: Mapped[int | None] = mapped_column(BigInteger)
    message_thread_id: Mapped[int | None] = mapped_column(Integer)
    notify_detection: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notify_failure: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notify_album_anomaly: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notify_history_progress: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    notify_history_complete: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    notify_live_discovered: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    notify_live_delivered: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    notify_audit_anomaly: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    notify_audit_summary: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    history_digest_every: Mapped[int] = mapped_column(
        Integer, default=20, server_default="20", nullable=False
    )


class NotificationProgress(Base):
    """One editable relay progress message per task and Telegram destination."""

    __tablename__ = "notification_progress"

    task_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("relay_tasks.id", ondelete="CASCADE"), primary_key=True
    )
    destination_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # Zero denotes a private chat / non-topic destination; composite keys cannot be NULL.
    message_thread_id: Mapped[int] = mapped_column(Integer, primary_key=True, default=0)
    message_id: Mapped[int | None] = mapped_column(Integer)
    desired_text: Mapped[str] = mapped_column(Text, nullable=False)
    event: Mapped[str | None] = mapped_column(String(32))
    rendered_text: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class HistoryFinalization(Base):
    """Durable history readback work, independent of relay runtime lifetime."""

    __tablename__ = "history_finalizations"

    task_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("relay_tasks.id", ondelete="CASCADE"), primary_key=True
    )
    end_message_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    attempt_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(100))


class ProcessingItem(TimestampMixin, Base):
    __tablename__ = "processing_items"
    __table_args__ = (
        UniqueConstraint("task_id", "source_chat_id", "source_message_id", name="uq_item_dedupe"),
        Index("ix_item_task_status", "task_id", "status"),
        Index("ix_item_retry", "status", "next_retry_at"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("relay_tasks.id", ondelete="CASCADE"), nullable=False
    )
    source_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_message_id: Mapped[int] = mapped_column(Integer, nullable=False)
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[ItemStatus] = mapped_column(
        enum_values(ItemStatus), default=ItemStatus.PENDING, nullable=False
    )
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    retry_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    target_message_ids: Mapped[list[int] | None] = mapped_column(JSON)
    error_code: Mapped[str | None] = mapped_column(String(100))
    error_detail: Mapped[str | None] = mapped_column(Text)
    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RelayBatch(TimestampMixin, Base):
    __tablename__ = "relay_batches"
    __table_args__ = (
        UniqueConstraint("task_id", "batch_key", name="uq_relay_batch_key"),
        Index("ix_relay_batch_order", "task_id", "source_first_message_id"),
        Index("ix_relay_batch_status", "task_id", "status"),
        Index("ix_relay_batch_snapshot_cleanup", "snapshots_purged_at", "completed_at", "id"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("relay_tasks.id", ondelete="CASCADE"), nullable=False
    )
    source_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    batch_key: Mapped[str] = mapped_column(String(128), nullable=False)
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    source_first_message_id: Mapped[int] = mapped_column(Integer, nullable=False)
    source_last_message_id: Mapped[int] = mapped_column(Integer, nullable=False)
    source_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    member_message_ids: Mapped[list[int]] = mapped_column(JSON, nullable=False)
    payload: Mapped[list[dict[str, object]]] = mapped_column(JSON, nullable=False)
    delivered_payload: Mapped[list[dict[str, object]] | None] = mapped_column(JSON)
    snapshots_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    filter_reason: Mapped[str | None] = mapped_column(String(500))
    phase: Mapped[BatchPhase] = mapped_column(enum_values(BatchPhase), nullable=False)
    status: Mapped[BatchStatus] = mapped_column(
        enum_values(BatchStatus), default=BatchStatus.QUEUED, nullable=False
    )
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    planned_delay_seconds: Mapped[float | None] = mapped_column()
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    target_message_ids: Mapped[list[int] | None] = mapped_column(JSON)
    error_code: Mapped[str | None] = mapped_column(String(100))
    error_detail: Mapped[str | None] = mapped_column(Text)
    operation_key: Mapped[str] = mapped_column(String(180), nullable=False, unique=True)
    sending_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notified_discovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notified_delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    audit_status: Mapped[AuditStatus | None] = mapped_column(enum_values(AuditStatus))
    audit_issues: Mapped[list[dict[str, object]] | None] = mapped_column(JSON)
    audited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RelayDeleteMapping(Base):
    """Exact per-member receipt, bound to the original route and opt-in generation."""

    __tablename__ = "relay_delete_mappings"
    __table_args__ = (Index("ix_delete_mapping_batch", "batch_id"),)

    task_id: Mapped[int] = mapped_column(
        ForeignKey("relay_tasks.id", ondelete="CASCADE"), primary_key=True
    )
    source_chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_message_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("relay_batches.id", ondelete="CASCADE"))
    target_chat_id: Mapped[int] = mapped_column(BigInteger)
    target_message_id: Mapped[int] = mapped_column(Integer)
    enabled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str | None] = mapped_column(String(16))


class RelayAuditRun(TimestampMixin, Base):
    __tablename__ = "relay_audit_runs"
    __table_args__ = (Index("ix_relay_audit_task_created", "task_id", "created_at"),)

    id: Mapped[int] = mapped_column(BIGINT_PK, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("relay_tasks.id", ondelete="CASCADE"), nullable=False
    )
    scope: Mapped[AuditScope] = mapped_column(enum_values(AuditScope), nullable=False)
    status: Mapped[AuditStatus] = mapped_column(enum_values(AuditStatus), nullable=False)
    checked_batches: Mapped[int] = mapped_column(Integer, nullable=False)
    checked_messages: Mapped[int] = mapped_column(Integer, nullable=False)
    issues: Mapped[list[dict[str, object]]] = mapped_column(JSON, nullable=False)
    metrics: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DeliveryOperation(TimestampMixin, Base):
    __tablename__ = "delivery_operations"

    id: Mapped[int] = mapped_column(BIGINT_PK, primary_key=True, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("relay_batches.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    operation_key: Mapped[str] = mapped_column(String(180), nullable=False, unique=True)
    status: Mapped[DeliveryOperationStatus] = mapped_column(
        enum_values(DeliveryOperationStatus), nullable=False
    )
    attempt_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    target_message_ids: Mapped[list[int] | None] = mapped_column(JSON)
    error_detail: Mapped[str | None] = mapped_column(Text)


class Album(TimestampMixin, Base):
    __tablename__ = "albums"
    __table_args__ = (
        UniqueConstraint("task_id", "source_chat_id", "grouped_id", name="uq_album_dedupe"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("relay_tasks.id", ondelete="CASCADE"), nullable=False
    )
    source_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    grouped_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    member_message_ids: Mapped[list[int]] = mapped_column(JSON, nullable=False)
    first_message_id: Mapped[int] = mapped_column(Integer, nullable=False)
    last_message_id: Mapped[int] = mapped_column(Integer, nullable=False)
    member_count: Mapped[int] = mapped_column(Integer, nullable=False)
    complete: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    anomaly_detail: Mapped[str | None] = mapped_column(Text)


class DetectionEvent(TimestampMixin, Base):
    __tablename__ = "detection_events"
    __table_args__ = (Index("ix_detection_task_created", "task_id", "created_at"),)

    id: Mapped[int] = mapped_column(BIGINT_PK, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("relay_tasks.id", ondelete="CASCADE"), nullable=False
    )
    source_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_message_id: Mapped[int] = mapped_column(Integer, nullable=False)
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    detector: Mapped[str] = mapped_column(String(32), nullable=False)
    rule: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False)
    notification_sent: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class RunLog(Base):
    __tablename__ = "run_logs"
    __table_args__ = (Index("ix_run_log_task_created", "task_id", "created_at"),)

    id: Mapped[int] = mapped_column(BIGINT_PK, primary_key=True, autoincrement=True)
    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("relay_tasks.id", ondelete="CASCADE"), index=True
    )
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    event: Mapped[str] = mapped_column(String(100), nullable=False)
    detail: Mapped[dict[str, object]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BotConversation(Base):
    __tablename__ = "bot_conversations"

    admin_user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    state: Mapped[str] = mapped_column(String(100), nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(JSON, default=dict, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(BIGINT_PK, primary_key=True, autoincrement=True)
    admin_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    object_type: Mapped[str] = mapped_column(String(50), nullable=False)
    object_id: Mapped[str | None] = mapped_column(String(100))
    before: Mapped[dict[str, object] | None] = mapped_column(JSON)
    after: Mapped[dict[str, object] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# Register extension tables for metadata.create_all and Alembic even when callers
# only import Base. A module import also permits the extension to import this Base.
import relay.authorization_models  # noqa: E402,F401
