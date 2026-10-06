from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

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
