from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from relay.account_pool import (
    AccountStore,
    MultiAccountGateway,
    TelegramAccountConfig,
    WebAccountLoginService,
)
from relay.authorization import (
    AuthorizationError,
    AuthorizationService,
    business_day,
    finish_delivery,
    reserve_delivery,
)
from relay.authorization_admin import delete_managed_account, register_authorization_routes
from relay.authorization_models import DailyPostUsage, DeliveryQuotaReservation, TaskOwnership
from relay.contracts import ChatAccess, ResolvedMessageLink
from relay.detectors import DetectionPipeline
from relay.domain import (
    BatchPhase,
    BatchStatus,
    DeliveryOperationStatus,
    MessageBatch,
    SourceMessage,
    TaskStatus,
)
from relay.models import Base, DeliveryOperation, RelayBatch, RelayTask
from relay.processing import BatchProcessor
from relay.queueing import BatchQueueRepository
from relay.scheduler import PersistentTaskScheduler, SchedulerResult
from relay.task_service import TaskApplicationService


class LocalDatabase:
    def __init__(self, factory):
        self.factory = factory

    @asynccontextmanager
    async def session(self):
        async with self.factory() as session:
            try:
                yield session
                await session.commit()
            except BaseException:
                await session.rollback()
                raise


@pytest.fixture
async def database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'grants.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    yield LocalDatabase(factory)
    await engine.dispose()


async def grant(database, user_id=7072105693, *, limit=2, maximum=2, **kwargs):
    service = AuthorizationService(database, {1})
    await service.save_grant(
        {
            "user_id": user_id,
            "label": "测试客户",
            "enabled": True,
            "expires_at": (datetime.now(UTC) + timedelta(days=7)).isoformat(),
            "max_tasks": maximum,
            "daily_post_limit": limit,
            **kwargs,
        }
    )
    return service


async def add_task(database, owner=7072105693, index=1):
    async with database.session() as session:
        task = RelayTask(
            source_chat_id=-1000 - index,
            source_title=f"来源{index}",
            target_chat_id=-2000 - index,
            target_title=f"接收{index}",
            start_message_id=1,
            normalized_start_message_id=1,
            status=TaskStatus.RUNNING,
        )
        session.add(task)
        await session.flush()
        if owner is not None:
            session.add(TaskOwnership(task_id=task.id, user_id=owner))
        return task.id


@pytest.mark.asyncio
async def test_grant_has_real_expiry_and_owned_task_isolation(database):
    service = await grant(database)
    own = await add_task(database)
    other = await add_task(database, owner=999, index=2)
    assert (await service.can_manage(7072105693, own)).allowed
    assert not (await service.can_manage(7072105693, other)).allowed
    assert [task.id for task in await service.list_owned_tasks(7072105693)] == [own]
    await service.save_grant(
        {
            "user_id": 7072105693,
            "label": "过期客户",
            "max_tasks": 2,
            "daily_post_limit": 2,
            "expires_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
        }
    )
    assert not (await service.can_manage(7072105693, own)).allowed
    assert await service.owns_task(7072105693, own)
    assert (await service.can_manage(1, other)).allowed
    assert not (await reserve_delivery(database, own, "batch:1", {1})).allowed


@pytest.mark.asyncio
async def test_create_checks_task_cap_and_persists_creator(database):
    service = await grant(database, maximum=1)
    gateway = SimpleNamespace()
    application_args = ResolvedMessageLink(-900, "source", 1, None, None)
    draft = SimpleNamespace(
        source=application_args,
        target_chat_id=-901,
        target_title="target",
        normalized_start_message_id=1,
        relay_mode="live_only",
        history_pacing=SimpleNamespace(
            mode="source_interval",
            speed_factor=1,
            min_delay_seconds=0,
            max_delay_seconds=0,
            fixed_delay_seconds=0,
        ),
        history_end_message_id=1,
        normalized_end_message_id=1,
        live_pacing=SimpleNamespace(
            mode="immediate", fixed_delay_seconds=0, min_delay_seconds=0, max_delay_seconds=0
        ),
    )
    async with database.session() as session:
        task = await TaskApplicationService(session, gateway, {1}).create(draft, 7072105693)
    assert await service.owns_task(7072105693, task.id)
    async with database.session() as session:
        with pytest.raises(AuthorizationError, match="上限"):
            await TaskApplicationService(session, gateway, {1}).create(draft, 7072105693)


@pytest.mark.asyncio
async def test_concurrent_delivery_reservation_cannot_exceed_user_cap(database):
    await grant(database, limit=2, maximum=0)
    tasks = [await add_task(database, index=index) for index in range(1, 7)]
    decisions = await asyncio.gather(
        *[reserve_delivery(database, task_id, f"album:{task_id}", {1}) for task_id in tasks]
    )
    assert sum(result.allowed for result in decisions) == 2
    service = AuthorizationService(database)
    info = await service.get_grant(7072105693)
    assert info["reserved_today"] == 2
    assert info["used_today"] == 0


@pytest.mark.asyncio
async def test_album_one_post_idempotent_success_and_failed_release(database):
    service = await grant(database, limit=1)
    task_id = await add_task(database)
    first = await reserve_delivery(database, task_id, "album:123:1,2,3", {1})
    again = await reserve_delivery(database, task_id, "album:123:1,2,3", {1})
    assert first.allowed and again.allowed and again.existing
    assert again.reserved_posts == 1
    await finish_delivery(database, task_id, "album:123:1,2,3", success=False)
    assert (await service.get_grant(7072105693))["reserved_today"] == 0
    assert (await reserve_delivery(database, task_id, "album:123:1,2,3", {1})).allowed
    await finish_delivery(database, task_id, "album:123:1,2,3", success=True)
    await finish_delivery(database, task_id, "album:123:1,2,3", success=True)
    info = await service.get_grant(7072105693)
    assert info["used_today"] == 1 and info["reserved_today"] == 0
    assert not (await reserve_delivery(database, task_id, "batch:next", {1})).allowed
    assert (await reserve_delivery(database, task_id, "album:123:1,2,3", {1})).state == "success"


@pytest.mark.asyncio
async def test_ambiguous_reservation_survives_restart_and_cannot_double_send(database):
    await grant(database, limit=1)
    task_id = await add_task(database)
    assert (await reserve_delivery(database, task_id, "batch:uncertain", {1})).allowed
    await finish_delivery(database, task_id, "batch:uncertain", success=False, ambiguous=True)
    restarted = LocalDatabase(database.factory)
    result = await reserve_delivery(restarted, task_id, "batch:uncertain", {1})
    assert not result.allowed and result.state == "ambiguous"
    assert not (await reserve_delivery(restarted, task_id, "batch:new", {1})).allowed
    await finish_delivery(restarted, task_id, "batch:uncertain", success=True)
    assert (await AuthorizationService(restarted).get_grant(7072105693))["used_today"] == 1


@pytest.mark.asyncio
async def test_unlimited_admin_and_legacy_tasks_remain_compatible(database):
    await grant(database, limit=0, maximum=0)
    task_id = await add_task(database)
    for index in range(3):
        assert (await reserve_delivery(database, task_id, f"post:{index}", {1})).allowed
        await finish_delivery(database, task_id, f"post:{index}", success=True)
    assert (await AuthorizationService(database).get_grant(7072105693))["used_today"] == 3
    admin_task = await add_task(database, owner=1, index=2)
    old_task = await add_task(database, owner=None, index=3)
    assert (await reserve_delivery(database, admin_task, "a", {1})).state == "exempt"
    assert (await reserve_delivery(database, old_task, "b", {1})).state == "exempt"


def test_daily_counter_uses_china_midnight():
    assert business_day(datetime(2026, 10, 2, 15, 59, tzinfo=UTC)).isoformat() == "2026-10-02"
    assert business_day(datetime(2026, 10, 2, 16, 0, tzinfo=UTC)).isoformat() == "2026-10-03"


@pytest.mark.asyncio
async def test_owner_reassignment_blocked_for_pending_delivery(database):
    service = await grant(database)
    await grant(database, user_id=999)
    task_id = await add_task(database)
    await reserve_delivery(database, task_id, "active", {1})
    with pytest.raises(AuthorizationError, match="预占"):
        await service.claim_owner(task_id, 999)
    await finish_delivery(database, task_id, "active", success=False)
    await service.claim_owner(task_id, 999)
    assert await service.owns_task(999, task_id)


class AccountGateway:
    def __init__(self, access=True):
        self.label = "fixture account"
        self.access = access
        self.disconnected = False

    async def inspect_chat_access(self, chat_id):
        return ChatAccess(chat_id, "channel", True, self.access, self.access)

    async def disconnect(self):
        self.disconnected = True

    async def account_is_premium(self):
        return False

    def install_live_handler(self, callback):
        self.callback = callback


class Supervisor:
    def __init__(self, database):
        self.database = database
        self.paused = []

    async def pause_task(self, task_id):
        self.paused.append(task_id)
        async with self.database.session() as session:
            task = await session.get(RelayTask, task_id)
            task.paused = True


@pytest.mark.asyncio
async def test_account_delete_preview_then_pause_keep_task_and_other_account(database, tmp_path):
    store = AccountStore(tmp_path / "accounts.json")
    item = TelegramAccountConfig("second", "备用", 123, "fixture", "fixture", "***1234")
    await store.upsert(item)
    await store.set_rotation_enabled(False)
    primary, second = AccountGateway(False), AccountGateway()
    pool = MultiAccountGateway(primary, store)
    pool.gateways.append((item, second))
    login = WebAccountLoginService(pool)
    supervisor = Supervisor(database)
    task_id = await add_task(database, owner=None)
    preview = await delete_managed_account(database, supervisor, login, "second")
    assert preview["preview"]["allowed"]
    assert preview["preview"]["tasks"][0]["id"] == task_id
    assert not second.disconnected and supervisor.paused == []
    result = await delete_managed_account(database, supervisor, login, "second", confirm=True)
    assert result["paused_tasks"] == [task_id]
    assert second.disconnected and not primary.disconnected
    assert await store.load() == [] and await store.rotation_enabled() is False
    async with database.session() as session:
        assert (await session.get(RelayTask, task_id)).paused
    with pytest.raises(AuthorizationError, match="外置监听主号"):
        await delete_managed_account(database, supervisor, login, "primary", confirm=True)


@pytest.mark.asyncio
async def test_delete_stored_reader_promotes_backup_and_preserves_callback(database, tmp_path):
    store = AccountStore(tmp_path / "accounts.json")
    reader_item = TelegramAccountConfig("reader", "监听", 123, "fixture", "fixture", "***1111")
    backup_item = TelegramAccountConfig("backup", "备用", 123, "fixture", "fixture", "***2222")
    await store.upsert(reader_item)
    await store.upsert(backup_item)
    reader, backup = AccountGateway(), AccountGateway()
    pool = MultiAccountGateway(None, store)
    pool.primary = reader
    pool.gateways = [(reader_item, reader), (backup_item, backup)]

    async def callback(_message):
        pass

    pool.install_live_handler(callback)
    first, second = await add_task(database, index=1), await add_task(database, index=2)
    supervisor = Supervisor(database)
    preview = await delete_managed_account(
        database, supervisor, WebAccountLoginService(pool), "reader"
    )
    assert preview["preview"]["reader"] and preview["preview"]["task_count"] == 2
    await delete_managed_account(
        database, supervisor, WebAccountLoginService(pool), "reader", confirm=True
    )
    assert supervisor.paused == [first, second]
    assert reader.disconnected and pool.primary is backup
    assert backup.callback is callback and pool.has_reader
    assert [item.id for item in await store.load()] == ["backup"]


@pytest.mark.asyncio
async def test_delete_only_reader_waits_for_new_login_then_rebinds(database, tmp_path, monkeypatch):
    store = AccountStore(tmp_path / "accounts.json")
    item = TelegramAccountConfig("reader", "监听", 123, "fixture", "fixture", "***1111")
    await store.upsert(item)
    reader = AccountGateway()
    pool = MultiAccountGateway(None, store)
    pool.primary = reader
    pool.gateways = [(item, reader)]

    async def callback(_message):
        pass

    pool.install_live_handler(callback)
    await add_task(database)
    await delete_managed_account(
        database, Supervisor(database), WebAccountLoginService(pool), "reader", confirm=True
    )
    assert not pool.has_reader and not pool._ready.is_set()
    replacement = AccountGateway()

    async def connect():
        pass

    replacement.connect = connect
    monkeypatch.setattr(
        "relay.account_pool.TelethonGateway.from_credentials", lambda *args, **kwargs: replacement
    )
    await pool.add_account(
        TelegramAccountConfig("new", "新号", 123, "fixture", "fixture", "***3333")
    )
    assert pool.primary is replacement and replacement.callback is callback and pool._ready.is_set()


@pytest.mark.asyncio
async def test_authorization_api_save_assign_detail_and_disable_pause(database):
    supervisor = Supervisor(database)
    app = web.Application()
    register_authorization_routes(app, database, SimpleNamespace(admin_user_ids={1}), supervisor)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        payload = {"user_id": 7072105693, "label": "客户", "max_tasks": 1, "daily_post_limit": 5}
        response = await client.post("/admin/api/authorization/users", json=payload)
        assert response.status == 200
        task_id = await add_task(database, owner=None)
        response = await client.post(
            f"/admin/api/tasks/{task_id}/owner", json={"user_id": 7072105693}
        )
        assert response.status == 200
        info = await (await client.get("/admin/api/authorization/users/7072105693")).json()
        assert info["user"]["tasks"][0]["id"] == task_id
        payload["enabled"] = False
        assert (await client.post("/admin/api/authorization/users", json=payload)).status == 200
        assert supervisor.paused == [task_id]
        users = await (await client.get("/admin/api/authorization/users")).json()
        assert users["users"][0]["status"] == "disabled"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_overnight_reservation_moves_before_send_and_success_uses_publication_day(database):
    await grant(database, limit=1)
    task_id = await add_task(database)
    before_midnight = datetime.now(UTC).replace(hour=15, minute=59, second=59)
    after_midnight = before_midnight + timedelta(seconds=2)
    first = await reserve_delivery(database, task_id, "delayed", {1}, now=before_midnight)
    second = await reserve_delivery(database, task_id, "delayed", {1}, now=after_midnight)
    assert first.day != second.day
    assert second.allowed and second.reserved_posts == 1
    await finish_delivery(database, task_id, "delayed", success=True, now=after_midnight)
    async with database.session() as session:
        old = await session.get(DailyPostUsage, (7072105693, business_day(before_midnight)))
        today = await session.get(DailyPostUsage, (7072105693, business_day(after_midnight)))
        assert old.reserved_posts == 0 and old.successful_posts == 0
        assert today.reserved_posts == 0 and today.successful_posts == 1
    assert not (await reserve_delivery(database, task_id, "next", {1}, now=after_midnight)).allowed


@pytest.mark.asyncio
async def test_overnight_reservation_does_not_bypass_next_day_spent_budget(database):
    await grant(database, limit=1)
    task_id = await add_task(database)
    before = datetime.now(UTC).replace(hour=15, minute=59, second=59)
    after = before + timedelta(seconds=2)
    assert (await reserve_delivery(database, task_id, "waiting", {1}, now=before)).allowed
    assert (await reserve_delivery(database, task_id, "new-day", {1}, now=after)).allowed
    await finish_delivery(database, task_id, "new-day", success=True, now=after)
    assert not (await reserve_delivery(database, task_id, "waiting", {1}, now=after)).allowed


class SendingGateway:
    def __init__(self, fail_once=False):
        self.calls = 0
        self.fail_once = fail_once

    async def send_batch(self, _target, batch):
        self.calls += 1
        if self.fail_once:
            self.fail_once = False
            raise OSError("receipt lost fixture")
        return [1000 + self.calls * 10 + index for index in range(len(batch.messages))]


class Notifier:
    async def failure(self, *_args):
        pass

    async def detection(self, *_args):
        pass

    async def album_anomaly(self, *_args):
        pass


def processor(database, gateway):
    return BatchProcessor(
        database,
        gateway,
        Notifier(),
        DetectionPipeline([]),
        SimpleNamespace(
            admin_user_ids=frozenset({1}),
            max_retry_attempts=1,
            retry_base_seconds=0.1,
            retry_max_seconds=1,
        ),
    )


async def enqueue(database, task_id, ids, grouped_id=None):
    async with database.session() as session:
        task = await session.get(RelayTask, task_id)
        row = await BatchQueueRepository(session).enqueue(
            MessageBatch(
                task_id,
                task.source_chat_id,
                [
                    SourceMessage(
                        task.source_chat_id,
                        message_id,
                        datetime.now(UTC),
                        text="post",
                        grouped_id=grouped_id,
                    )
                    for message_id in ids
                ],
            ),
            BatchPhase.LIVE,
        )
        return row.id


@pytest.mark.asyncio
async def test_real_scheduler_album_counts_one_and_quota_pause_preserves_queue(database):
    service = await grant(database, limit=1)
    task_id = await add_task(database)
    album_id = await enqueue(database, task_id, [1, 2], grouped_id=88)
    next_id = await enqueue(database, task_id, [3])
    gateway = SendingGateway()
    scheduler = PersistentTaskScheduler(database, processor(database, gateway))
    assert await scheduler.run_once(task_id, [], {}) is SchedulerResult.SENT
    assert (await service.get_grant(7072105693))["used_today"] == 1
    assert await scheduler.run_once(task_id, [], {}) is SchedulerResult.BLOCKED
    assert gateway.calls == 1
    async with database.session() as session:
        task = await session.get(RelayTask, task_id)
        album, waiting = (
            await session.get(RelayBatch, album_id),
            await session.get(RelayBatch, next_id),
        )
        assert album.status == BatchStatus.SUCCESS
        assert (
            waiting.status == BatchStatus.QUEUED and waiting.error_code == "AUTHORIZATION_BLOCKED"
        )
        assert task.paused and task.failure_count == 0
    await grant(database, limit=2)
    async with database.session() as session:
        task = await session.get(RelayTask, task_id)
        task.paused = False
    assert await scheduler.run_once(task_id, [], {}) is SchedulerResult.SENT
    assert gateway.calls == 2 and (await service.get_grant(7072105693))["used_today"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("returned_ids", [[], [9001]])
async def test_incomplete_album_receipt_holds_quota_and_blocks_repeat_and_other_task(
    database, returned_ids
):
    service = await grant(database, limit=1)
    task_id = await add_task(database)
    other_task_id = await add_task(database, index=2)
    album_id = await enqueue(database, task_id, [1, 2], grouped_id=88)
    other_id = await enqueue(database, other_task_id, [1])

    class IncompleteReceiptGateway:
        calls = 0

        async def send_batch(self, _target, _batch):
            self.calls += 1
            return list(returned_ids)

    gateway = IncompleteReceiptGateway()
    scheduler = PersistentTaskScheduler(database, processor(database, gateway))
    assert await scheduler.run_once(task_id, [], {}) is SchedulerResult.BLOCKED
    info = await service.get_grant(7072105693)
    assert info["used_today"] == 0 and info["reserved_today"] == 1
    async with database.session() as session:
        row = await session.get(RelayBatch, album_id)
        operation = await session.scalar(
            select(DeliveryOperation).where(DeliveryOperation.batch_id == album_id)
        )
        reservation = await session.scalar(
            select(DeliveryQuotaReservation).where(DeliveryQuotaReservation.task_id == task_id)
        )
        assert row.status == BatchStatus.AMBIGUOUS and row.error_code == "AMBIGUOUS_SEND"
        assert "DeliveryInvariantError: target member count mismatch" in row.error_detail
        assert f"received_target_ids={returned_ids}" in row.error_detail
        assert operation.status == DeliveryOperationStatus.AMBIGUOUS
        assert reservation.state == "ambiguous"
        assert await BatchQueueRepository(session).retry(task_id, album_id) == 0
    assert await scheduler.run_once(task_id, [], {}) is SchedulerResult.BLOCKED
    assert await scheduler.run_once(other_task_id, [], {}) is SchedulerResult.BLOCKED
    assert gateway.calls == 1
    async with database.session() as session:
        other = await session.get(RelayBatch, other_id)
        assert other.status == BatchStatus.QUEUED and other.attempt_count == 0
        assert (await session.get(RelayTask, other_task_id)).paused
        # A normal skip still cannot establish that the incomplete receipt meant no send.
        assert await BatchQueueRepository(session).skip(task_id, album_id)
    assert (await service.get_grant(7072105693))["reserved_today"] == 1


@pytest.mark.asyncio
async def test_explicit_checked_retry_releases_ambiguous_hold_in_queue_transaction(database):
    service = await grant(database, limit=1)
    task_id = await add_task(database)
    batch_id = await enqueue(database, task_id, [1])
    gateway = SendingGateway(fail_once=True)
    scheduler = PersistentTaskScheduler(database, processor(database, gateway))
    assert await scheduler.run_once(task_id, [], {}) is SchedulerResult.BLOCKED
    assert (await service.get_grant(7072105693))["reserved_today"] == 1
    async with database.session() as session:
        queue = BatchQueueRepository(session)
        assert await queue.retry(task_id, batch_id) == 0
    async with database.session() as session:
        queue = BatchQueueRepository(session)
        assert await queue.retry(task_id, batch_id, confirmed_not_delivered=True) == 1
    assert (await service.get_grant(7072105693))["reserved_today"] == 0
    assert await scheduler.run_once(task_id, [], {}) is SchedulerResult.SENT
    assert gateway.calls == 2 and (await service.get_grant(7072105693))["used_today"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [False, True])
async def test_skipping_uncertain_batch_never_silently_releases_budget(database, confirmed):
    service = await grant(database, limit=1)
    task_id = await add_task(database)
    batch_id = await enqueue(database, task_id, [1])
    await reserve_delivery(database, task_id, "message:1", {1})
    await finish_delivery(database, task_id, "message:1", success=False, ambiguous=True)
    async with database.session() as session:
        row = await session.get(RelayBatch, batch_id)
        row.status = BatchStatus.AMBIGUOUS
    async with database.session() as session:
        assert await BatchQueueRepository(session).skip(
            task_id, batch_id, confirmed_received=confirmed
        )
    info = await service.get_grant(7072105693)
    assert info["reserved_today"] == (0 if confirmed else 1)
    assert info["used_today"] == (1 if confirmed else 0)
    assert not (await reserve_delivery(database, task_id, "message:2", {1})).allowed


@pytest.mark.asyncio
async def test_revocation_while_waiting_closes_known_unsent_operation_and_can_resume(database):
    service = await grant(database, limit=1)
    task_id = await add_task(database)
    batch_id = await enqueue(database, task_id, [1])
    gateway = SendingGateway()
    sending = processor(database, gateway)

    class RevokingLimiter:
        async def wait(self):
            await grant(database, limit=1, enabled=False)

    sending.rate_limiter = RevokingLimiter()
    scheduler = PersistentTaskScheduler(database, sending)
    assert await scheduler.run_once(task_id, [], {}) is SchedulerResult.BLOCKED
    assert gateway.calls == 0
    info = await service.get_grant(7072105693)
    assert info["used_today"] == 0 and info["reserved_today"] == 0
    async with database.session() as session:
        row = await session.get(RelayBatch, batch_id)
        operation = await session.scalar(
            select(DeliveryOperation).where(DeliveryOperation.batch_id == batch_id)
        )
        assert row.status == BatchStatus.QUEUED and row.sending_started_at is None
        assert row.attempt_count == 0
        assert operation.status == DeliveryOperationStatus.FAILED
        assert operation.attempt_count == 0 and operation.target_message_ids is None
        assert "发送前阻止" in operation.error_detail
        assert (await session.get(RelayTask, task_id)).failure_count == 0
        assert await BatchQueueRepository(session).recover_inflight() == 0
    await grant(database, limit=1)
    async with database.session() as session:
        task = await session.get(RelayTask, task_id)
        task.paused = False
    recovered = PersistentTaskScheduler(database, processor(database, gateway))
    assert await recovered.run_once(task_id, [], {}) is SchedulerResult.SENT
    assert gateway.calls == 1 and (await service.get_grant(7072105693))["used_today"] == 1
    async with database.session() as session:
        operation = await session.scalar(
            select(DeliveryOperation).where(DeliveryOperation.batch_id == batch_id)
        )
        assert (
            operation.status == DeliveryOperationStatus.CONFIRMED and operation.attempt_count == 1
        )
