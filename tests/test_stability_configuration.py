from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_stability_runtime import add_task
from test_stability_runtime import database as _database_fixture

from relay.domain import HistoryPacingMode, RelayMode, TaskStatus
from relay.models import RelayTask
from relay.pacing import HistoryPacing
from relay.task_settings import (
    ConfigurationApplyError,
    ConfigurationConflict,
    apply_task_configuration,
)

database = _database_fixture


class Supervisor:
    def __init__(self, database, *, fail_reload=False):
        self.database = database
        self.fail_reload = fail_reload
        self.pauses = []

    async def pause_task(
        self, task_id, *, persist=True, invalidate_configuration=True, expected_generation=None
    ):
        self.pauses.append(task_id)
        if persist:
            async with self.database.session() as session:
                task = await session.get(RelayTask, task_id)
                task.paused = True
                task.status = TaskStatus.PAUSED

    async def activate_task(self, task_id):
        if self.fail_reload:
            raise RuntimeError("injected reload failure")


def fixed(seconds):
    return HistoryPacing(mode=HistoryPacingMode.FIXED_INTERVAL, fixed_delay_seconds=seconds)


async def test_bot_change_invalidates_old_web_form_without_overwrite(database):
    task = await add_task(database)
    supervisor = Supervisor(database)
    result = await apply_task_configuration(database, None, supervisor, task.id, history=fixed(30))
    assert result["revision"] == 2
    with pytest.raises(ConfigurationConflict):
        await apply_task_configuration(
            database, None, supervisor, task.id, history=fixed(5), expected_revision=1
        )
    async with database.session() as session:
        row = await session.get(RelayTask, task.id)
        assert row.history_fixed_delay_seconds == 30 and row.version == 2
        assert row.live_fixed_delay_seconds == 0


async def test_two_forms_same_revision_only_one_can_commit(database):
    task = await add_task(database)
    supervisor = Supervisor(database)
    results = await asyncio.gather(
        *[
            apply_task_configuration(
                database, None, supervisor, task.id, history=fixed(value), expected_revision=1
            )
            for value in (7, 19)
        ],
        return_exceptions=True,
    )
    assert sum(isinstance(result, ConfigurationConflict) for result in results) == 1
    async with database.session() as session:
        row = await session.get(RelayTask, task.id)
        assert row.version == 2 and row.history_fixed_delay_seconds in (7, 19)


async def test_failed_mode_boundary_does_not_partially_save_pacing(database):
    task = await add_task(database)
    supervisor = Supervisor(database)

    async def fail(*args):
        raise TimeoutError("injected source read timeout")

    gateway = SimpleNamespace(has_reader=True, latest_message_id=fail)
    with pytest.raises(ConfigurationApplyError, match="配置未更改"):
        await apply_task_configuration(
            database,
            gateway,
            supervisor,
            task.id,
            mode=RelayMode.LIVE_ONLY,
            history=fixed(37),
            expected_revision=1,
        )
    async with database.session() as session:
        row = await session.get(RelayTask, task.id)
        assert row.relay_mode == RelayMode.HISTORY_AND_LIVE
        assert row.history_fixed_delay_seconds == 5 and row.version == 1
        assert row.paused and row.status == TaskStatus.PAUSED


async def test_reload_failure_reports_saved_configuration_and_safe_pause(database):
    task = await add_task(database)
    result = await apply_task_configuration(
        database,
        None,
        Supervisor(database, fail_reload=True),
        task.id,
        history=fixed(37),
        expected_revision=1,
    )
    assert result["applied"] and result["reload_pending"] and result["paused"]
    async with database.session() as session:
        row = await session.get(RelayTask, task.id)
        assert row.history_fixed_delay_seconds == 37 and row.version == 2 and row.paused


async def test_missing_reader_rejects_before_pacing_mutation(database):
    task = await add_task(database)
    supervisor = Supervisor(database)
    with pytest.raises(ValueError, match="登录搬运账号"):
        await apply_task_configuration(
            database,
            None,
            supervisor,
            task.id,
            mode=RelayMode.LIVE_ONLY,
            history=fixed(37),
            expected_revision=1,
        )
    assert not supervisor.pauses
    async with database.session() as session:
        row = await session.get(RelayTask, task.id)
        assert row.version == 1 and row.history_fixed_delay_seconds == 5 and not row.paused


async def test_settings_of_other_task_are_isolated(database):
    task = await add_task(database)
    async with database.session() as session:
        other = RelayTask(
            source_chat_id=-2001,
            target_chat_id=-2002,
            source_title="C",
            target_title="D",
            start_message_id=1,
            normalized_start_message_id=1,
            status=TaskStatus.PAUSED,
            paused=True,
        )
        session.add(other)
        await session.flush()
        other_id = other.id
    await apply_task_configuration(
        database, None, Supervisor(database), task.id, history=fixed(23), expected_revision=1
    )
    async with database.session() as session:
        other = await session.scalar(select(RelayTask).where(RelayTask.id == other_id))
        assert other.version == 1 and other.history_fixed_delay_seconds == 5 and other.paused


async def test_configuration_commit_failure_rolls_back_all_settings(database, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    task = await add_task(database)
    commit = AsyncSession.commit
    count = 0

    async def fail_second_commit(self):
        nonlocal count
        count += 1
        if count == 2:
            raise RuntimeError("injected commit failure")
        await commit(self)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", fail_second_commit)
        with pytest.raises(RuntimeError, match="injected commit failure"):
            await apply_task_configuration(
                database,
                None,
                Supervisor(database),
                task.id,
                history=fixed(31),
                live=fixed(17),
                expected_revision=1,
            )
    async with database.session() as session:
        row = await session.get(RelayTask, task.id)
        assert row.version == 1 and row.history_fixed_delay_seconds == 5
        assert row.live_fixed_delay_seconds == 0
