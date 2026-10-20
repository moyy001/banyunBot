from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from test_stability_runtime import add_task
from test_stability_runtime import database as _database_fixture

from relay.config import Settings
from relay.domain import BatchPhase, MessageBatch, SourceMessage, TaskStatus
from relay.locks import LockRegistry
from relay.models import AuditLog, RelayBatch, RelayTask, RunLog
from relay.operator_tools import health_payload
from relay.snapshot_storage import SnapshotDownloadStopped
from relay.supervisor import RelaySupervisor, TaskRuntime
from relay.telegram_gateway import MediaTooLargeError

database = _database_fixture


def settings(**values):
    return Settings(
        _env_file=None,
        telegram_bot_token="123:TEST_TOKEN",
        database_url="sqlite+aiosqlite:///:memory:",
        **values,
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_total_snapshot_bytes", 0),
        ("snapshot_min_free_bytes", -1),
        ("snapshot_download_concurrency", 0),
        ("snapshot_download_concurrency", 17),
    ],
)
def test_resource_settings_reject_invalid_limits(field, value):
    with pytest.raises(ValidationError):
        settings(**{field: value})


def test_resource_settings_have_safe_defaults():
    config = settings()
    assert config.max_total_snapshot_bytes == 100 * 1024**3
    assert config.snapshot_min_free_bytes == 1024**3
    assert config.snapshot_download_concurrency == 2


def batch(task):
    return MessageBatch(
        task.id,
        task.source_chat_id,
        [SourceMessage(task.source_chat_id, 1, datetime.now(UTC), text="synthetic")],
    )


@pytest.mark.parametrize(
    "error",
    [
        ValueError("synthetic capacity cap"),
        OSError("synthetic disk"),
        MediaTooLargeError("stream cap"),
        sqlite3.OperationalError("synthetic ledger failure"),
    ],
)
async def test_snapshot_failure_pauses_only_affected_binding_without_advancing(
    database, monkeypatch, error
):
    task = await add_task(database)
    async with database.session() as session:
        row = await session.get(RelayTask, task.id)
        row.delivery_cursor, row.discovered_highwater = 11, 17
        other = RelayTask(
            source_chat_id=-1003,
            target_chat_id=-1004,
            source_title="C",
            target_title="D",
            start_message_id=1,
            normalized_start_message_id=1,
            paused=False,
            status=TaskStatus.RUNNING,
        )
        session.add(other)
        await session.flush()
        other_id = other.id

    async def failed(*args, **kwargs):
        raise error

    monkeypatch.setattr("relay.supervisor.materialize_batch", failed)
    supervisor = RelaySupervisor(database, None, None, None, LockRegistry(), max_task_concurrency=1)
    runtime = TaskRuntime(task, [], {})
    supervisor.runtimes[task.id] = runtime
    await supervisor._enqueue_batch(runtime, batch(task), BatchPhase.LIVE)
    assert runtime.stop_requested and runtime.stop_event.is_set()
    async with database.session() as session:
        row = await session.get(RelayTask, task.id)
        assert row.paused and row.status == TaskStatus.ERROR
        assert row.delivery_cursor == 11 and row.discovered_highwater == 17
        other = await session.get(RelayTask, other_id)
        assert not other.paused and other.status == TaskStatus.RUNNING
        assert await session.scalar(select(func.count()).select_from(RelayBatch)) == 0
        assert await session.scalar(select(func.count()).select_from(AuditLog)) == 1
        record = await session.scalar(select(RunLog))
        assert record.event == "快照准备失败，任务已暂停"
        assert record.detail["cursor_unchanged"] is True


async def test_user_pause_during_snapshot_wait_is_not_recorded_as_resource_failure(
    database, monkeypatch
):
    task = await add_task(database)
    supervisor = RelaySupervisor(database, None, None, None, LockRegistry(), max_task_concurrency=1)
    runtime = TaskRuntime(task, [], {})

    async def stopped(*args, **kwargs):
        runtime.stop_requested = True
        runtime.stop_event.set()
        raise SnapshotDownloadStopped()

    monkeypatch.setattr("relay.supervisor.materialize_batch", stopped)
    await supervisor._enqueue_batch(runtime, batch(task), BatchPhase.LIVE)
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(AuditLog)) == 0
        assert await session.scalar(select(func.count()).select_from(RelayBatch)) == 0


async def test_supervisor_passes_shared_resource_limits_to_materialization(database, monkeypatch):
    task = await add_task(database)
    received = {}

    async def freeze(gateway, source, root, **kwargs):
        received.update(kwargs)
        return source

    monkeypatch.setattr("relay.supervisor.materialize_batch", freeze)
    supervisor = RelaySupervisor(
        database,
        None,
        None,
        None,
        LockRegistry(),
        max_task_concurrency=1,
        max_total_snapshot_bytes=1000,
        min_free_disk_bytes=123,
        max_concurrent_downloads=3,
    )
    runtime = TaskRuntime(task, [], {})
    await supervisor._enqueue_batch(runtime, batch(task), BatchPhase.LIVE)
    assert received["max_total_snapshot_bytes"] == 1000
    assert received["min_free_disk_bytes"] == 123
    assert received["max_concurrent_downloads"] == 3
    assert received["stop_event"] is runtime.stop_event


async def test_health_exposes_budget_without_creating_or_scanning_snapshot_directory(
    database, tmp_path
):
    config = settings(
        media_snapshot_dir=tmp_path / "uncreated",
        temp_dir=tmp_path / "temp",
        backup_dir=tmp_path / "backups",
        account_store_path=tmp_path / "accounts/store.json",
        health_file=tmp_path / "health",
    )
    result = await health_payload(database, SimpleNamespace(runtimes={}), config, None, 0, 20)
    assert result["resources"]["usage"]["state"] == "unknown"
    assert result["resources"]["limits"]["download_concurrency"] == 2
    assert result["resources"]["limits"]["max_total_bytes"] == 100 * 1024**3
    assert not config.media_snapshot_dir.exists()
