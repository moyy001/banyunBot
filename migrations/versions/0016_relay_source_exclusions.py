"""Keep source exclusions for the lifetime of the task."""

import sqlalchemy as sa
from alembic import op

revision = "0016_relay_source_exclusions"
down_revision = "0015_snapshot_cleanup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    exclusions = op.create_table(
        "relay_source_exclusions",
        sa.Column("task_id", sa.BigInteger(), primary_key=True),
        sa.Column("first_message_id", sa.Integer(), primary_key=True),
        sa.Column("last_message_id", sa.Integer(), primary_key=True),
        sa.ForeignKeyConstraint(["task_id"], ["relay_tasks.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "first_message_id > 0 AND first_message_id <= last_message_id",
            name="ck_relay_source_exclusion_range",
        ),
    )
    tasks = sa.table("relay_tasks", sa.column("id", sa.BigInteger()))
    logs = sa.table(
        "audit_logs",
        sa.column("action", sa.String()),
        sa.column("object_type", sa.String()),
        sa.column("object_id", sa.String()),
        sa.column("after", sa.JSON()),
    )

    def message_id(key: str) -> sa.ColumnElement[int]:
        value = logs.c.after[key]
        if op.get_context().dialect.name == "postgresql":
            raw = value.as_string()
            is_integer = (sa.func.json_typeof(value) == "number") & raw.op("~")(r"^[0-9]{1,10}$")
        else:
            raw = value.as_integer()
            is_integer = sa.func.json_type(logs.c.after, f"$.{key}") == "integer"
        return sa.case((is_integer, sa.cast(raw, sa.BigInteger())))

    first = message_id("excluded_start")
    last = message_id("excluded_end")
    surviving_ranges = (
        sa.select(tasks.c.id, first, last)
        .select_from(tasks.join(logs, logs.c.object_id == sa.cast(tasks.c.id, sa.String())))
        .where(
            logs.c.action == "relay.live_only_boundary",
            logs.c.object_type == "relay_task",
            first > 0,
            first <= last,
            last <= 2_147_483_647,
        )
        .distinct()
    )
    op.execute(
        exclusions.insert().from_select(
            ["task_id", "first_message_id", "last_message_id"], surviving_ranges
        )
    )


def downgrade() -> None:
    op.drop_table("relay_source_exclusions")
