"""Compatibility contracts spanning the task feature routers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from relay.bot_ui import (
    AddRelay,
    EditDetectorRule,
    EditHistoryPacing,
    EditLivePacing,
    EditNotification,
    EditTextRule,
    build_router,
)


@pytest.mark.parametrize(
    ("group", "saved_key"),
    [
        (AddRelay, "AddRelay:choosing_target"),
        (EditTextRule, "EditTextRule:waiting_pattern"),
        (EditDetectorRule, "EditDetectorRule:waiting_preview"),
        (EditNotification, "EditNotification:waiting_channel"),
        (EditHistoryPacing, "EditHistoryPacing:waiting_custom"),
        (EditLivePacing, "EditLivePacing:waiting_custom"),
    ],
)
def test_saved_workflow_keys_remain_recognized(group, saved_key):
    assert saved_key in group.__all_states_names__


async def test_captured_task_pages_are_scoped_to_their_own_router():
    def make_capture(pattern):
        database = MagicMock()
        session = database.session.return_value.__aenter__.return_value
        session.get = AsyncMock(return_value=SimpleNamespace(id=7))
        session.scalars = AsyncMock(
            return_value=[SimpleNamespace(id=9, kind="plain", pattern=pattern, replacement="")]
        )
        menu = SimpleNamespace()
        settings = SimpleNamespace(admin_user_ids=frozenset({1}))
        build_router(settings, database, MagicMock(), MagicMock(), MagicMock(), MagicMock(), menu)
        return menu.page_renderer

    first, second = make_capture("first-pattern"), make_capture("second-pattern")
    for capture, expected in ((first, "first-pattern"), (second, "second-pattern")):
        text, markup = await capture("text", 7)
        assert expected in text
        assert "text:delete:7:9" in {
            button.callback_data for row in markup.inline_keyboard for button in row
        }
