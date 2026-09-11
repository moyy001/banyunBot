"""Add selectable history/live relay mode.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "relay_tasks",
        sa.Column(
            "relay_mode",
            sa.Enum(
                "history_and_live",
                "history_only",
                "live_only",
                name="relaymode",
                native_enum=False,
            ),
            server_default="history_and_live",
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("relay_tasks", "relay_mode")
