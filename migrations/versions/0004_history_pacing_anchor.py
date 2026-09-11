"""Persist history pacing anchors across restarts.

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "relay_tasks",
        sa.Column("history_last_source_time", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "relay_tasks",
        sa.Column("history_last_target_time", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("relay_tasks", "history_last_target_time")
    op.drop_column("relay_tasks", "history_last_source_time")
