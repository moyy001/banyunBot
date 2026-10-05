"""Add per-task content policies and normal filtering evidence."""

import sqlalchemy as sa
from alembic import op

revision = "0008_content_policy"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bigint_pk = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    op.create_table(
        "task_content_settings",
        sa.Column("task_id", bigint_pk, nullable=False),
        sa.Column("filter_mode", sa.String(16), server_default="off", nullable=False),
        sa.Column("blocked_words", sa.JSON(), nullable=False),
        sa.Column("trigger_words", sa.JSON(), nullable=False),
        sa.Column("ignore_case", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("block_links", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("line_rules", sa.JSON(), nullable=False),
        sa.Column("suffix_text", sa.Text(), server_default="", nullable=False),
        sa.Column("suffix_entities", sa.JSON(), nullable=False),
        sa.Column("suffix_enabled", sa.Boolean(), server_default="false", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "filter_mode IN ('off', 'block', 'trigger')", name="ck_content_filter_mode"
        ),
        sa.ForeignKeyConstraint(["task_id"], ["relay_tasks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("task_id"),
    )
    op.add_column("relay_batches", sa.Column("filter_reason", sa.String(500)))
    op.add_column("relay_batches", sa.Column("delivered_payload", sa.JSON()))


def downgrade() -> None:
    op.drop_column("relay_batches", "delivered_payload")
    op.drop_column("relay_batches", "filter_reason")
    op.drop_table("task_content_settings")
