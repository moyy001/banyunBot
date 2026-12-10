from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from relay.config import Settings
from relay.models import AuditLog, RelaySourceExclusion, RelayTask


def test_sqlite_migrations_match_models_and_survive_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real migrated schema must match metadata, including foreign-key types."""
    root = Path(__file__).resolve().parents[1]
    database_path = tmp_path / "migration-test.db"
    settings = Settings(
        _env_file=None,
        telegram_bot_token="123456:TEST_TOKEN",
        database_url=f"sqlite+aiosqlite:///{database_path.as_posix()}",
        admin_user_ids_raw="10001",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("relay.config.get_settings", lambda: settings)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.set_main_option("prepend_sys_path", str(root / "src"))

    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        command.upgrade(config, "0015_snapshot_cleanup")
        with Session(engine) as session:
            now = datetime.now(UTC)
            task = RelayTask(
                source_chat_id=-1001,
                source_title="source",
                target_chat_id=-1002,
                target_title="target",
                start_message_id=1,
                normalized_start_message_id=1,
                created_at=now,
                updated_at=now,
            )
            session.add(task)
            session.flush()
            task_id = task.id
            for first, last in [(1, 5), (1, 5), (True, 8), ("2", 8), (8, 4), (1, 2**40)]:
                session.add(
                    AuditLog(
                        admin_user_id=0,
                        action="relay.live_only_boundary",
                        object_type="relay_task",
                        object_id=str(task_id),
                        after={"excluded_start": first, "excluded_end": last},
                        created_at=now,
                    )
                )
            session.commit()
        command.upgrade(config, "head")
        command.check(config)
        with Session(engine) as session:
            exclusions = list(session.scalars(select(RelaySourceExclusion)))
            assert [
                (row.task_id, row.first_message_id, row.last_message_id) for row in exclusions
            ] == [(task_id, 1, 5)]
        command.downgrade(config, "base")
        assert inspect(engine).get_table_names() == ["alembic_version"]
    finally:
        engine.dispose()
    command.upgrade(config, "head")
    command.check(config)
