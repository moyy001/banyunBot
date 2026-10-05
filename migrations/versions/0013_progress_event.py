"""Revalidate deferred progress against the current notification settings."""

import sqlalchemy as sa
from alembic import op

revision = "0013_progress_event"
down_revision = "0012_notification_progress"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("notification_progress", sa.Column("event", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("notification_progress", "event")
