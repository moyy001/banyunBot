from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from relay.account_pool import MultiAccountGateway
from relay.config import Settings
from relay.db import Database
from relay.domain import BatchPhase, BatchStatus, TaskPhase, TaskStatus
from relay.models import Base, RelayBatch, RelayTask, RunLog
from relay.ops_alerts import OpsAlerts

NOW = datetime(2026, 12, 9, 9, tzinfo=UTC)


def settings(tmp_path: Path, recipient: int | None) -> Settings:
    return Settings(
        _env_file=None,
        telegram_bot_token="000000:offline",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'ops.db'}",
        ADMIN_USER_IDS="88",
        ops_alert_admin_id=recipient,
    )


@pytest.fixture
async def db(tmp_path):
    db = Database(settings(tmp_path, 88))
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield db
    finally:
        await db.close()


async def seed_task(db, serial, *, paused=False):
    async with db.session() as session:
        t = RelayTask(
            source_chat_id=-1000 - serial,
            source_title=f"来源{serial}",
            target_chat_id=-2000 - serial,
            target_title=f"目标{serial}",
            start_message_id=1,
            normalized_start_message_id=1,
            status=TaskStatus.RUNNING,
            phase=TaskPhase.LIVE,
            paused=paused,
        )
        session.add(t)
        await session.flush()
        return t.id


async def seed_batch(db, task, index, status, due=None, *, old=True, phase=BatchPhase.LIVE):
    async with db.session() as session:
        t = await session.get(RelayTask, task)
        row = RelayBatch(
            task_id=task,
            source_chat_id=t.source_chat_id,
            batch_key=f"message:{index}",
            source_first_message_id=index,
            source_last_message_id=index,
            source_time=NOW - timedelta(days=7),
            member_message_ids=[index],
            payload=[],
            phase=phase,
            status=status,
            operation_key=f"ops:{task}:{index}",
            due_at=due,
            created_at=NOW - timedelta(minutes=40) if old else NOW,
        )
        session.add(row)
        await session.flush()
        return row.id


@pytest.mark.parametrize("recipient", [None, 99, -100001])
async def test_disabled_or_non_admin_never_reads_account_or_sends(db, tmp_path, recipient):
    health = AsyncMock()
    send = AsyncMock()
    assert await OpsAlerts(db, settings(tmp_path, recipient), health, send).check_once(NOW) == 0
    health.assert_not_awaited()
    send.assert_not_awaited()


async def test_only_real_unpaused_head_overdue_and_ambiguous_and_persistent_dedup(db, tmp_path):
    unconfirmed = await seed_task(db, 1)
    delayed = await seed_task(db, 2)
    intentionally_later = await seed_task(db, 3)
    paused = await seed_task(db, 4, paused=True)
    undated_history = await seed_task(db, 5)

    uncertain_batch = await seed_batch(db, unconfirmed, 1, BatchStatus.AMBIGUOUS)
    await seed_batch(db, unconfirmed, 2, BatchStatus.QUEUED)
    late_batch = await seed_batch(db, delayed, 1, BatchStatus.QUEUED)
    await seed_batch(db, intentionally_later, 1, BatchStatus.QUEUED, NOW + timedelta(minutes=30))
    await seed_batch(db, paused, 1, BatchStatus.AMBIGUOUS)
    await seed_batch(db, undated_history, 1, BatchStatus.QUEUED, phase=BatchPhase.BACKFILL)
    send = AsyncMock()
    account = AsyncMock(return_value="online")

    assert await OpsAlerts(db, settings(tmp_path, 88), account, send).check_once(NOW) == 2
    rid, body = send.await_args.args
    assert rid == 88 and "不要直接补搬" in body
    assert f"批次 #{uncertain_batch}" in body and f"批次 #{late_batch}" in body
    assert "来源3" not in body and "来源4" not in body and "来源5" not in body
    assert await OpsAlerts(db, settings(tmp_path, 88), account, send).check_once(NOW) == 0
    assert send.await_count == 1
    async with db.session() as session:
        assert (await session.get(RelayBatch, uncertain_batch)).status == BatchStatus.AMBIGUOUS
        assert (await session.get(RelayBatch, late_batch)).status == BatchStatus.QUEUED
        assert (await session.get(RelayTask, paused)).paused
        assert await session.scalar(select(func.count()).select_from(RunLog)) == 2


async def test_session_warning_needs_consecutive_known_state_and_failed_send_is_rate_limited(
    db, tmp_path
):
    await seed_task(db, 1)
    health = AsyncMock(
        side_effect=["invalid_session", "unknown", "invalid_session", "invalid_session"]
    )
    send = AsyncMock(side_effect=OSError("network"))
    service = OpsAlerts(db, settings(tmp_path, 88), health, send)
    for n in range(4):
        assert await service.check_once(NOW + timedelta(minutes=n)) == 0
    assert send.await_count == 1 and "会话已失效" in send.await_args.args[1]
    health = AsyncMock(return_value="invalid_session")
    fresh = OpsAlerts(db, settings(tmp_path, 88), health, send)
    await fresh.check_once(NOW + timedelta(minutes=4))
    assert await fresh.check_once(NOW + timedelta(minutes=5)) == 0
    assert send.await_count == 1


async def test_reader_probe_transient_error_is_unknown_and_does_not_use_other_readers():
    reader = SimpleNamespace(
        client=SimpleNamespace(
            is_connected=lambda: True, get_me=AsyncMock(side_effect=TimeoutError())
        )
    )
    pool = MultiAccountGateway(reader, None)
    assert await pool.ops_reader_health() == "unknown"
    reader.client.get_me = AsyncMock(return_value=None)
    assert await pool.ops_reader_health() == "invalid_session"
    pool.primary = None
    assert await pool.ops_reader_health() == "missing"


async def test_recently_notified_heads_do_not_hide_other_alerts(db, tmp_path, monkeypatch):
    # Reproduce the sampling edge with a small bound instead of seeding dozens of tasks.
    monkeypatch.setattr("relay.ops_alerts._MAX_SAMPLE", 2)
    for serial in range(1, 5):
        task = await seed_task(db, serial)
        await seed_batch(db, task, 1, BatchStatus.AMBIGUOUS)
    send = AsyncMock()
    service = OpsAlerts(db, settings(tmp_path, 88), AsyncMock(return_value="online"), send)
    assert await service.check_once(NOW) == 2
    assert await service.check_once(NOW + timedelta(minutes=1)) == 2
    assert await service.check_once(NOW + timedelta(minutes=2)) == 0
    assert "来源3" in send.await_args.args[1] and "来源1" not in send.await_args.args[1]
