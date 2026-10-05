"""Recover explicitly scheduled history readback after a process restart."""

import sqlalchemy as sa
from alembic import op

revision = "0014_history_finalizations"
down_revision = "0013_progress_event"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "history_finalizations",
        sa.Column("task_id", sa.BigInteger(), nullable=False, primary_key=True),
        sa.Column("end_message_id", sa.Integer(), nullable=False, primary_key=True),
        sa.Column("generation", sa.Integer(), server_default="1", nullable=False),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(100), nullable=True),
        sa.ForeignKeyConstraint(["task_id"], ["relay_tasks.id"], ondelete="CASCADE"),
    )


def downgrade() -> None:
    op.drop_table("history_finalizations")
