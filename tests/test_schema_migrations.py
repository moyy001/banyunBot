from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from relay.config import Settings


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

    command.upgrade(config, "head")
    command.check(config)
    command.downgrade(config, "base")
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        assert inspect(engine).get_table_names() == ["alembic_version"]
    finally:
        engine.dispose()
    command.upgrade(config, "head")
    command.check(config)


def test_delete_sync_upgrade_preserves_existing_tasks_without_backfill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(__file__).resolve().parents[1]
    database_path = tmp_path / "legacy-tasks.db"
    settings = Settings(
        _env_file=None,
        telegram_bot_token="123456:TEST_TOKEN",
        database_url=f"sqlite+aiosqlite:///{database_path.as_posix()}",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("relay.config.get_settings", lambda: settings)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.set_main_option("prepend_sys_path", str(root / "src"))

    command.upgrade(config, "0015_snapshot_cleanup")
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO relay_tasks (source_chat_id, source_title, target_chat_id, "
                    "target_title, start_message_id, normalized_start_message_id, status, "
                    "paused, failure_count, today_success_count, version, delivery_cursor, "
                    "created_at, updated_at) "
                    "VALUES (-1001, 'source', -2001, 'target', 1, 1, 'running', "
                    "false, 0, 0, 1, 37, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )
        command.upgrade(config, "head")
        with engine.connect() as connection:
            row = connection.execute(
                text("SELECT delete_sync_enabled_at, delivery_cursor FROM relay_tasks")
            ).one()
            assert tuple(row) == (None, 37)
            assert connection.scalar(text("SELECT count(*) FROM relay_delete_mappings")) == 0
    finally:
        engine.dispose()
