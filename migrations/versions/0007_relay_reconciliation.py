"""Add inline and final relay reconciliation records.

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    audit_status = sa.Enum(
        "passed", "warning", "failed", name="auditstatus", native_enum=False
    )
    op.add_column("relay_batches", sa.Column("audit_status", audit_status))
    op.add_column("relay_batches", sa.Column("audit_issues", sa.JSON()))
    op.add_column("relay_batches", sa.Column("audited_at", sa.DateTime(timezone=True)))
    op.add_column(
        "notification_settings",
        sa.Column("notify_audit_anomaly", sa.Boolean(), server_default="true", nullable=False),
    )
    op.add_column(
        "notification_settings",
        sa.Column("notify_audit_summary", sa.Boolean(), server_default="true", nullable=False),
    )

    bigint_pk = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    op.create_table(
        "relay_audit_runs",
        sa.Column("id", bigint_pk, autoincrement=True, nullable=False),
        sa.Column("task_id", bigint_pk, nullable=False),
        sa.Column(
            "scope",
            sa.Enum("inline", "final", "manual", name="auditscope", native_enum=False),
            nullable=False,
        ),
        sa.Column("status", audit_status, nullable=False),
        sa.Column("checked_batches", sa.Integer(), nullable=False),
        sa.Column("checked_messages", sa.Integer(), nullable=False),
        sa.Column("issues", sa.JSON(), nullable=False),
        sa.Column("metrics", sa.JSON(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["task_id"], ["relay_tasks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_relay_audit_task_created", "relay_audit_runs", ["task_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_relay_audit_task_created", table_name="relay_audit_runs")
    op.drop_table("relay_audit_runs")
    op.drop_column("notification_settings", "notify_audit_summary")
    op.drop_column("notification_settings", "notify_audit_anomaly")
    op.drop_column("relay_batches", "audited_at")
    op.drop_column("relay_batches", "audit_issues")
    op.drop_column("relay_batches", "audit_status")
