"""Track completed snapshot cleanup without deleting relay deduplication records."""

import sqlalchemy as sa
from alembic import op

revision = "0015_snapshot_cleanup"
down_revision = "0014_history_finalizations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "relay_batches", sa.Column("snapshots_purged_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_index(
        "ix_relay_batch_snapshot_cleanup",
        "relay_batches",
        ["snapshots_purged_at", "completed_at", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_relay_batch_snapshot_cleanup", table_name="relay_batches")
    op.drop_column("relay_batches", "snapshots_purged_at")
