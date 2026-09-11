"""Add frozen endpoints, durable batch queue, delivery operations and phase pacing.

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("relay_tasks", sa.Column("history_end_message_id", sa.Integer()))
    op.add_column("relay_tasks", sa.Column("normalized_end_message_id", sa.Integer()))
    op.add_column(
        "relay_tasks",
        sa.Column(
            "phase",
            sa.Enum("backfill", "draining", "live", name="taskphase", native_enum=False),
            server_default="backfill",
            nullable=False,
        ),
    )
    op.add_column(
        "relay_tasks",
        sa.Column(
            "live_pacing_mode",
            sa.Enum(
                "source_interval",
                "fixed_interval",
                "random_interval",
                "immediate",
                name="historypacingmode",
                native_enum=False,
            ),
            server_default="immediate",
            nullable=False,
        ),
    )
    op.add_column(
        "relay_tasks",
        sa.Column("live_fixed_delay_seconds", sa.Float(), server_default="0", nullable=False),
    )
    op.add_column(
        "relay_tasks",
        sa.Column("live_random_min_seconds", sa.Float(), server_default="0", nullable=False),
    )
    op.add_column(
        "relay_tasks",
        sa.Column("live_random_max_seconds", sa.Float(), server_default="0", nullable=False),
    )
    op.add_column("relay_tasks", sa.Column("discovered_highwater", sa.Integer()))
    op.add_column("relay_tasks", sa.Column("delivery_cursor", sa.Integer()))
    op.add_column(
        "relay_tasks", sa.Column("last_delivery_succeeded_at", sa.DateTime(timezone=True))
    )
    bigint_pk = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    op.add_column("relay_tasks", sa.Column("blocked_batch_id", bigint_pk))
    op.create_table(
        "relay_batches",
        sa.Column("id", bigint_pk, autoincrement=True, nullable=False),
        sa.Column("task_id", bigint_pk, nullable=False),
        sa.Column("source_chat_id", sa.BigInteger(), nullable=False),
        sa.Column("batch_key", sa.String(length=128), nullable=False),
        sa.Column("grouped_id", sa.BigInteger()),
        sa.Column("source_first_message_id", sa.Integer(), nullable=False),
        sa.Column("source_last_message_id", sa.Integer(), nullable=False),
        sa.Column("source_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("member_message_ids", sa.JSON(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column(
            "phase",
            sa.Enum("backfill", "live", name="batchphase", native_enum=False),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "queued",
                "sending",
                "success",
                "failed",
                "ambiguous",
                "unsupported",
                "skipped",
                name="batchstatus",
                native_enum=False,
            ),
            nullable=False,
        ),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("planned_delay_seconds", sa.Float()),
        sa.Column("due_at", sa.DateTime(timezone=True)),
        sa.Column("target_message_ids", sa.JSON()),
        sa.Column("error_code", sa.String(length=100)),
        sa.Column("error_detail", sa.Text()),
        sa.Column("operation_key", sa.String(length=180), nullable=False),
        sa.Column("sending_started_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["task_id"], ["relay_tasks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("task_id", "batch_key", name="uq_relay_batch_key"),
        sa.UniqueConstraint("operation_key"),
    )
    op.create_index(
        "ix_relay_batch_order",
        "relay_batches",
        ["task_id", "source_first_message_id"],
    )
    op.create_index("ix_relay_batch_status", "relay_batches", ["task_id", "status"])
    op.create_table(
        "delivery_operations",
        sa.Column("id", bigint_pk, autoincrement=True, nullable=False),
        sa.Column("batch_id", bigint_pk, nullable=False),
        sa.Column("operation_key", sa.String(length=180), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "started",
                "confirmed",
                "failed",
                "ambiguous",
                name="deliveryoperationstatus",
                native_enum=False,
            ),
            nullable=False,
        ),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("target_message_ids", sa.JSON()),
        sa.Column("error_detail", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["batch_id"], ["relay_batches.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("batch_id"),
        sa.UniqueConstraint("operation_key"),
    )

    op.execute(
        "UPDATE relay_tasks SET "
        "history_end_message_id = COALESCE(high_water_message_id, latest_processed_message_id), "
        "normalized_end_message_id = COALESCE(high_water_message_id, latest_processed_message_id), "
        "discovered_highwater = high_water_message_id, "
        "delivery_cursor = latest_processed_message_id"
    )
    op.execute("UPDATE relay_tasks SET phase = 'live' WHERE status = 'running'")
    op.execute("UPDATE relay_tasks SET phase = 'draining' WHERE status = 'catching_up'")


def downgrade() -> None:
    op.drop_table("delivery_operations")
    op.drop_index("ix_relay_batch_status", table_name="relay_batches")
    op.drop_index("ix_relay_batch_order", table_name="relay_batches")
    op.drop_table("relay_batches")
    op.drop_column("relay_tasks", "blocked_batch_id")
    op.drop_column("relay_tasks", "last_delivery_succeeded_at")
    op.drop_column("relay_tasks", "delivery_cursor")
    op.drop_column("relay_tasks", "discovered_highwater")
    op.drop_column("relay_tasks", "live_random_max_seconds")
    op.drop_column("relay_tasks", "live_random_min_seconds")
    op.drop_column("relay_tasks", "live_fixed_delay_seconds")
    op.drop_column("relay_tasks", "live_pacing_mode")
    op.drop_column("relay_tasks", "phase")
    op.drop_column("relay_tasks", "normalized_end_message_id")
    op.drop_column("relay_tasks", "history_end_message_id")
