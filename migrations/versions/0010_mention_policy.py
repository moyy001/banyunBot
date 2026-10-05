"""Add independently persisted username removal to task content policies."""

import sqlalchemy as sa
from alembic import op

revision = "0010_mention_policy"
down_revision = "0009_commercial_authorization"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("task_content_settings") as batch_op:
        batch_op.add_column(
            sa.Column("remove_mentions", sa.Boolean(), nullable=False, server_default=sa.false())
        )


def downgrade() -> None:
    with op.batch_alter_table("task_content_settings") as batch_op:
        batch_op.drop_column("remove_mentions")
