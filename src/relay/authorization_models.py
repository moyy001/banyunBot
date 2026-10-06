from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from relay.models import BIGINT_PK, Base, TimestampMixin


class CommercialGrant(TimestampMixin, Base):
    __tablename__ = "commercial_grants"
    __table_args__ = (
        CheckConstraint("max_tasks >= 0", name="ck_grant_max_tasks"),
        CheckConstraint("daily_post_limit >= 0", name="ck_grant_daily_posts"),
    )

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    label: Mapped[str] = mapped_column(String(80), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    max_tasks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    daily_post_limit: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class TaskOwnership(TimestampMixin, Base):
    __tablename__ = "task_ownerships"

    task_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("relay_tasks.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)


class DailyPostUsage(Base):
    __tablename__ = "daily_post_usage"
    __table_args__ = (
        CheckConstraint("successful_posts >= 0", name="ck_usage_successful"),
        CheckConstraint("reserved_posts >= 0", name="ck_usage_reserved"),
    )

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    successful_posts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reserved_posts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class DeliveryQuotaReservation(TimestampMixin, Base):
    __tablename__ = "delivery_quota_reservations"
    __table_args__ = (UniqueConstraint("task_id", "delivery_key", name="uq_delivery_quota_key"),)

    id: Mapped[int] = mapped_column(BIGINT_PK, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("relay_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    delivery_key: Mapped[str] = mapped_column(String(160), nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="reserved", nullable=False)
