from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from relay.config import Settings
from relay.startup import StartupChecker, StartupCheckError


def settings_env() -> dict[str, object]:
    return {
        "TELEGRAM_API_ID": 123,
        "TELEGRAM_API_HASH": "hash",
        "TELEGRAM_BOT_TOKEN": "123:token",
        "TELEGRAM_USER_SESSION": "session",
        "ADMIN_USER_IDS": "42,77",
        "DATABASE_URL": "postgresql+asyncpg://u:p@db/db",
        "DEFAULT_NOTIFICATION_CHANNEL_ID": "",
    }


def test_settings_parse_admins_and_empty_optional_channel() -> None:
    settings = Settings(**settings_env())
    assert settings.admin_user_ids == frozenset({42, 77})
    assert settings.default_notification_channel_id is None


def test_invalid_notification_mode_is_rejected() -> None:
    values = settings_env()
    values["DEFAULT_NOTIFICATION_MODE"] = "nowhere"
    with pytest.raises(ValidationError):
        Settings(**values)


def edge(source: int, target: int):
    return SimpleNamespace(source_chat_id=source, target_chat_id=target)


def test_mapping_cycle_detection() -> None:
    StartupChecker._validate_mapping_graph([edge(1, 2), edge(2, 3)])
    with pytest.raises(StartupCheckError):
        StartupChecker._validate_mapping_graph([edge(1, 2), edge(2, 3), edge(3, 1)])
