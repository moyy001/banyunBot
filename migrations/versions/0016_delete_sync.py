"""Opt-in scoped deletion receipts. No historical mapping is backfilled."""

import sqlalchemy as sa
from alembic import op

revision = "0016_delete_sync"
down_revision = "0015_snapshot_cleanup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pk = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    op.add_column("relay_tasks", sa.Column("delete_sync_enabled_at", sa.DateTime(timezone=True)))
    op.create_table(
        "relay_delete_mappings",
        sa.Column(
            "task_id", pk, sa.ForeignKey("relay_tasks.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("source_chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("source_message_id", sa.Integer(), primary_key=True),
        sa.Column(
            "batch_id", pk, sa.ForeignKey("relay_batches.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("target_chat_id", sa.BigInteger(), nullable=False),
        sa.Column("target_message_id", sa.Integer(), nullable=False),
        sa.Column("enabled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("outcome", sa.String(16)),
    )
    op.create_index("ix_delete_mapping_batch", "relay_delete_mappings", ["batch_id"])


def downgrade() -> None:
    op.drop_table("relay_delete_mappings")
    op.drop_column("relay_tasks", "delete_sync_enabled_at")
