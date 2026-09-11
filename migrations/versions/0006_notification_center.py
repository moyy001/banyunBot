"""Add relay notification center fields and durable per-batch notification markers.

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("notification_settings", sa.Column("message_thread_id", sa.Integer()))
    op.add_column(
        "notification_settings",
        sa.Column("notify_history_progress", sa.Boolean(), server_default="true", nullable=False),
    )
    op.add_column(
        "notification_settings",
        sa.Column("notify_history_complete", sa.Boolean(), server_default="true", nullable=False),
    )
    op.add_column(
        "notification_settings",
        sa.Column("notify_live_discovered", sa.Boolean(), server_default="true", nullable=False),
    )
    op.add_column(
        "notification_settings",
        sa.Column("notify_live_delivered", sa.Boolean(), server_default="true", nullable=False),
    )
    op.add_column(
        "notification_settings",
        sa.Column("history_digest_every", sa.Integer(), server_default="20", nullable=False),
    )
    op.add_column(
        "relay_batches", sa.Column("notified_discovered_at", sa.DateTime(timezone=True))
    )
    op.add_column(
        "relay_batches", sa.Column("notified_delivered_at", sa.DateTime(timezone=True))
    )


def downgrade() -> None:
    op.drop_column("relay_batches", "notified_delivered_at")
    op.drop_column("relay_batches", "notified_discovered_at")
    op.drop_column("notification_settings", "history_digest_every")
    op.drop_column("notification_settings", "notify_live_delivered")
    op.drop_column("notification_settings", "notify_live_discovered")
    op.drop_column("notification_settings", "notify_history_complete")
    op.drop_column("notification_settings", "notify_history_progress")
    op.drop_column("notification_settings", "message_thread_id")
