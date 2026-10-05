"""Persist channels independently of one-to-one relay task bindings."""

import sqlalchemy as sa
from alembic import op

revision = "0011_channel_catalog"
down_revision = "0010_mention_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "channel_catalog_entries",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("username", sa.String(64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("kind", "chat_id", name="uq_channel_catalog_kind_chat"),
        sa.CheckConstraint("kind IN ('source', 'receiver')", name="ck_channel_catalog_kind"),
    )
    op.create_index("ix_channel_catalog_entries_kind", "channel_catalog_entries", ["kind"])


def downgrade() -> None:
    op.drop_index("ix_channel_catalog_entries_kind", table_name="channel_catalog_entries")
    op.drop_table("channel_catalog_entries")
