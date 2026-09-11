"""Add source-time-aware history pacing.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "relay_tasks",
        sa.Column(
            "history_pacing_mode",
            sa.Enum(
                "source_interval",
                "fixed_interval",
                "immediate",
                name="historypacingmode",
                native_enum=False,
            ),
            server_default="source_interval",
            nullable=False,
        ),
    )
    op.add_column(
        "relay_tasks",
        sa.Column("history_speed_factor", sa.Float(), server_default="1", nullable=False),
    )
    op.add_column(
        "relay_tasks",
        sa.Column("history_min_delay_seconds", sa.Float(), server_default="0", nullable=False),
    )
    op.add_column(
        "relay_tasks",
        sa.Column("history_max_delay_seconds", sa.Float(), server_default="0", nullable=False),
    )
    op.add_column(
        "relay_tasks",
        sa.Column("history_fixed_delay_seconds", sa.Float(), server_default="5", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("relay_tasks", "history_fixed_delay_seconds")
    op.drop_column("relay_tasks", "history_max_delay_seconds")
    op.drop_column("relay_tasks", "history_min_delay_seconds")
    op.drop_column("relay_tasks", "history_speed_factor")
    op.drop_column("relay_tasks", "history_pacing_mode")
