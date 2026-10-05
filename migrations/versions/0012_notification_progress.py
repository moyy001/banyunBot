"""Reuse durable progress messages instead of publishing per-post notifications."""

import sqlalchemy as sa
from alembic import op

revision = "0012_notification_progress"
down_revision = "0011_channel_catalog"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "notification_progress",
        sa.Column("task_id", sa.BigInteger(), nullable=False, primary_key=True),
        sa.Column("destination_id", sa.BigInteger(), nullable=False, primary_key=True),
        sa.Column("message_thread_id", sa.Integer(), nullable=False, primary_key=True),
        sa.Column("message_id", sa.Integer(), nullable=True),
        sa.Column("desired_text", sa.Text(), nullable=False),
        sa.Column("rendered_text", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retry_after", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["task_id"], ["relay_tasks.id"], ondelete="CASCADE"),
    )
    # Existing choices remain untouched. Only newly created settings become quieter.
    with op.batch_alter_table("notification_settings") as batch_op:
        batch_op.alter_column(
            "notify_live_discovered", existing_type=sa.Boolean(), server_default="false"
        )


def downgrade() -> None:
    with op.batch_alter_table("notification_settings") as batch_op:
        batch_op.alter_column(
            "notify_live_discovered", existing_type=sa.Boolean(), server_default="true"
        )
    op.drop_table("notification_progress")
