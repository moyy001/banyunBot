"""Persist customer grants, task ownership and daily delivery reservations."""

import sqlalchemy as sa
from alembic import op

revision = "0009_commercial_authorization"
down_revision = "0008_content_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "commercial_grants",
        sa.Column("user_id", sa.BigInteger(), primary_key=True),
        sa.Column("label", sa.String(80), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("max_tasks", sa.Integer(), server_default="0", nullable=False),
        sa.Column("daily_post_limit", sa.Integer(), server_default="0", nullable=False),
        sa.Column("version", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("max_tasks >= 0", name="ck_grant_max_tasks"),
        sa.CheckConstraint("daily_post_limit >= 0", name="ck_grant_daily_posts"),
    )
    op.create_table(
        "task_ownerships",
        sa.Column(
            "task_id",
            sa.BigInteger(),
            sa.ForeignKey("relay_tasks.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_task_ownerships_user_id", "task_ownerships", ["user_id"])
    op.create_table(
        "daily_post_usage",
        sa.Column("user_id", sa.BigInteger(), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("successful_posts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("reserved_posts", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("successful_posts >= 0", name="ck_usage_successful"),
        sa.CheckConstraint("reserved_posts >= 0", name="ck_usage_reserved"),
    )
    op.create_table(
        "delivery_quota_reservations",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            primary_key=True,
            autoincrement=True,
        ),
        sa.Column(
            "task_id",
            sa.BigInteger(),
            sa.ForeignKey("relay_tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("delivery_key", sa.String(160), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("state", sa.String(16), server_default="reserved", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("task_id", "delivery_key", name="uq_delivery_quota_key"),
    )
    op.create_index(
        "ix_delivery_quota_reservations_task_id", "delivery_quota_reservations", ["task_id"]
    )
    op.create_index(
        "ix_delivery_quota_reservations_user_id", "delivery_quota_reservations", ["user_id"]
    )


def downgrade() -> None:
    op.drop_table("delivery_quota_reservations")
    op.drop_table("daily_post_usage")
    op.drop_table("task_ownerships")
    op.drop_table("commercial_grants")
