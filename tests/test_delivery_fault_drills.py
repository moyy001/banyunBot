"""Offline failure drills: the target's ledger is independent of the relay database."""

from __future__ import annotations

import asyncio
import multiprocessing
import os
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from relay.account_pool import AccountStore, MultiAccountGateway, TelegramAccountConfig
from relay.batching import BatchAssembler
from relay.config import Settings
from relay.contracts import ChatAccess, FloodWait
from relay.db import Database
from relay.detectors import DetectionPipeline
from relay.domain import (
    AuditStatus,
    BatchPhase,
    BatchStatus,
    HistoryPacingMode,
    MediaRef,
    MessageBatch,
    RelayMode,
    SourceMessage,
    TaskStatus,
)
from relay.locks import LockRegistry
from relay.models import Base, RelayAuditRun, RelayBatch, RelayTask
from relay.processing import BatchProcessor
from relay.queueing import BatchQueueRepository
from relay.reconciliation import RelayReconciler
from relay.scheduler import PersistentTaskScheduler, SchedulerResult
from relay.supervisor import RelaySupervisor

NOW = datetime(2026, 1, 1, tzinfo=UTC)
SOURCE, TARGET = -101, -202


@dataclass
class Ledger:
    """One accepted post always gets a fresh ID; duplicates are *not* suppressed here."""

    source: dict[int, SourceMessage] = field(default_factory=dict)
    target: dict[int, SourceMessage] = field(default_factory=dict)
    calls: list[tuple[str, int]] = field(default_factory=list)

    def source_message(self, n: int) -> SourceMessage:
        return self.source.setdefault(n, SourceMessage(SOURCE, n, NOW, text=f"drill:{n}"))

    def accept(self, message: SourceMessage) -> int:
        n = max(self.target, default=1000) + 1
        self.target[n] = replace(message, chat_id=TARGET, message_id=n)
        return n

    @property
    def posts(self):
        return [message.text for message in self.target.values()]


class Account:
    def __init__(self, label, ledger, *outcomes):
        self.label = label
        self.ledger = ledger
        self.outcomes = deque(outcomes)
        self.online = True

    async def account_is_premium(self):
        return False

    async def inspect_chat_access(self, chat_id):
        if not self.online:
            raise OSError("offline during read-only health probe")
        return ChatAccess(chat_id, "drill", True, chat_id == TARGET, chat_id == TARGET)

    async def send_batch(self, chat_id, batch):
        assert chat_id == TARGET
        (message,) = batch.messages
        self.ledger.calls.append((self.label, message.message_id))
        outcome = self.outcomes.popleft() if self.outcomes else "ok"
        if isinstance(outcome, Exception):
            # No write; the relay still must not infer that from a transport exception.
            raise outcome
        target_id = self.ledger.accept(message)
        if outcome == "receipt_lost_after_commit":
            raise ConnectionResetError("reply lost after target commit")
        assert outcome == "ok"
        return [target_id]

    async def iter_history(self, chat_id, *, min_message_id, max_message_id):
        assert chat_id == SOURCE
        for n in sorted(self.ledger.source):
            if min_message_id <= n <= max_message_id:
                yield self.ledger.source[n]

    async def fetch_messages(self, chat_id, ids):
        assert chat_id == TARGET
        return [self.ledger.target[n] for n in ids if n in self.ledger.target]


@pytest.fixture
async def drill(tmp_path):
    # model_construct avoids environment, .env and credentials; no network transport is created.
    settings = Settings.model_construct(
        database_url=SecretStr(f"sqlite+aiosqlite:///{tmp_path / 'drill.db'}"),
        max_retry_attempts=3,
    )
    db = Database(settings)
    try:
        async with db.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with db.session() as session:
            task = RelayTask(
                source_chat_id=SOURCE,
                source_title="test source",
                target_chat_id=TARGET,
                target_title="test target",
                start_message_id=1,
                normalized_start_message_id=1,
                status=TaskStatus.BACKFILLING,
                history_pacing_mode=HistoryPacingMode.IMMEDIATE,
            )
            session.add(task)
            await session.flush()
        yield db, task.id, settings
    finally:
        await db.close()


async def enqueue(db, task_id, ledger, *ids):
    async with db.session() as session:
        repo = BatchQueueRepository(session)
        return [
            (
                await repo.enqueue(
                    MessageBatch(task_id, SOURCE, [ledger.source_message(n)]), BatchPhase.BACKFILL
                )
            ).id
            for n in ids
        ]


def scheduler(db, settings, gateway):
    processor = BatchProcessor(db, gateway, AsyncMock(), DetectionPipeline([]), settings)
    return PersistentTaskScheduler(db, processor)


def account_pool(tmp_path, primary, backup):
    pool = MultiAccountGateway(primary, AccountStore(tmp_path / "unused.json"))
    pool.gateways.append((TelegramAccountConfig("backup", "backup", 0, "", "", ""), backup))
    return pool


@pytest.mark.parametrize("accepted", [True, False], ids=["delivered", "not-delivered"])
async def test_lost_receipt_restart_and_operator_resolution(drill, tmp_path, accepted):
    db, task_id, settings = drill
    ledger = Ledger()
    primary = Account(
        "primary",
        ledger,
        "receipt_lost_after_commit" if accepted else ConnectionResetError("send outcome unknown"),
    )
    backup = Account("backup", ledger)
    pool = account_pool(tmp_path, primary, backup)
    first, second = await enqueue(db, task_id, ledger, 1, 2)
    assert await scheduler(db, settings, pool).run_once(task_id, [], {}) is SchedulerResult.BLOCKED
    assert ledger.calls == [("primary", 1)]  # no same-attempt failover
    assert ledger.posts == (["drill:1"] if accepted else [])

    # Reopen the SQLite file with new connections, queue scheduler and account pool.
    await db.close()
    new_db = Database(settings)
    try:
        fresh = scheduler(new_db, settings, account_pool(tmp_path, primary, backup))
        async with new_db.session() as session:
            r = BatchQueueRepository(session)
            assert (await session.get(RelayBatch, first)).status is BatchStatus.AMBIGUOUS
            assert (await session.get(RelayBatch, second)).status is BatchStatus.QUEUED
            stored_task = await session.get(RelayTask, task_id)
            assert not stored_task.delivery_cursor
            assert stored_task.failure_count == 1
            await r.recover_inflight()
            assert await r.retry(task_id, first) == 0
        assert await fresh.run_once(task_id, [], {}) is SchedulerResult.BLOCKED
        assert ledger.calls == [("primary", 1)]

        # Model an operator checking the independent destination before deciding.
        async with new_db.session() as session:
            r = BatchQueueRepository(session)
            if ledger.posts == ["drill:1"]:
                assert await r.skip(task_id, first, confirmed_received=True)
            else:
                assert ledger.posts == []
                assert await r.retry(task_id, first, confirmed_not_delivered=True) == 1
        if not accepted:
            assert await fresh.run_once(task_id, [], {}) is SchedulerResult.SENT
        assert await fresh.run_once(task_id, [], {}) is SchedulerResult.SENT
        assert await fresh.run_once(task_id, [], {}) is SchedulerResult.IDLE
        assert [n for _, n in ledger.calls] == ([1, 2] if accepted else [1, 1, 2])
        assert ledger.posts == ["drill:1", "drill:2"]
        async with new_db.session() as session:
            stored_task = await session.get(RelayTask, task_id)
            assert stored_task.delivery_cursor == 2
            assert stored_task.failure_count == 0
            assert (await session.get(RelayBatch, first)).status is (
                BatchStatus.SKIPPED if accepted else BatchStatus.SUCCESS
            )
        report = await RelayReconciler(new_db, primary).audit_task(task_id)
        if accepted:
            assert report.status is AuditStatus.WARNING
            assert {i.code for i in report.issues} == {"SKIPPED_BATCHES_PRESENT"}
        else:
            assert report.status is AuditStatus.PASSED
    finally:
        await new_db.close()


class JournalAccount(Account):
    """The file represents destination commits that survive a relay process exit."""

    def __init__(self, journal, *, crash_after_accept=False):
        super().__init__("journal", Ledger())
        self.journal = journal
        self.crash_after_accept = crash_after_accept

    async def send_batch(self, chat_id, batch):
        assert chat_id == TARGET
        (message,) = batch.messages
        with self.journal.open("a", encoding="utf-8") as stream:
            stream.write(f"{message.message_id}\n")
        if self.crash_after_accept:
            os._exit(73)  # Only in the spawned worker: intentionally bypass finally/except.
        return [1000 + message.message_id]


def _crash_worker(db_url: str, task_id: int, journal: Path):
    async def run():
        settings = Settings.model_construct(database_url=SecretStr(db_url))
        queue = scheduler(
            Database(settings), settings, JournalAccount(journal, crash_after_accept=True)
        )
        await queue.run_once(task_id, [], {})

    asyncio.run(run())


async def test_abrupt_process_exit_after_target_commit_leaves_no_replay(drill, tmp_path):
    db, task_id, settings = drill
    first, _ = await enqueue(db, task_id, Ledger(), 1, 2)
    journal = tmp_path / "target-commits.txt"
    worker = multiprocessing.get_context("spawn").Process(
        target=_crash_worker,
        args=(settings.database_url.get_secret_value(), task_id, journal),
    )
    worker.start()
    try:
        await asyncio.to_thread(worker.join, 30)
        assert worker.exitcode == 73
    finally:
        if worker.is_alive():
            worker.kill()
            await asyncio.to_thread(worker.join, 5)
        worker.close()

    assert journal.read_text().splitlines() == ["1"]
    async with db.session() as session:
        r = BatchQueueRepository(session)
        row = await session.get(RelayBatch, first)
        assert row.status is BatchStatus.SENDING
        assert await r.recover_inflight() == 1
        assert row.status is BatchStatus.AMBIGUOUS
        assert row.error_code == "AMBIGUOUS_SEND_AFTER_RESTART"
    async with db.session() as session:
        r = BatchQueueRepository(session)
        assert (await session.get(RelayTask, task_id)).failure_count == 1
        assert await r.recover_inflight() == 0
        assert await r.retry(task_id, first) == 0
    queue = scheduler(db, settings, JournalAccount(journal))
    assert await queue.run_once(task_id, [], {}) is SchedulerResult.BLOCKED
    assert journal.read_text().splitlines() == ["1"]
    async with db.session() as session:
        assert await BatchQueueRepository(session).skip(task_id, first, confirmed_received=True)
    assert await queue.run_once(task_id, [], {}) is SchedulerResult.SENT
    assert await queue.run_once(task_id, [], {}) is SchedulerResult.IDLE
    assert journal.read_text().splitlines() == ["1", "2"]


async def test_primary_offline_before_send_uses_healthy_authorized_route(drill, tmp_path):
    db, task_id, settings = drill
    ledger = Ledger()
    primary, backup = Account("primary", ledger), Account("backup", ledger)
    primary.online = False
    pool = account_pool(tmp_path, primary, backup)
    (first,) = await enqueue(db, task_id, ledger, 1)
    assert await scheduler(db, settings, pool).run_once(task_id, [], {}) is SchedulerResult.SENT
    assert ledger.calls == [("backup", 1)]
    assert ledger.posts == ["drill:1"]
    async with db.session() as session:
        assert (await session.get(RelayBatch, first)).target_message_ids == list(ledger.target)


async def test_server_wait_and_retry_budget_use_logical_time(drill, monkeypatch):
    db, task_id, settings = drill
    ledger = Ledger()
    account = Account(
        "solo",
        ledger,
        FloodWait(7),
        ValueError("rejected before write"),
        ValueError("still rejected"),
        ValueError("rejected"),
    )
    waits = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW + timedelta(seconds=sum(waits))

    async def advance(seconds, _stop_event):
        waits.append(seconds)

    monkeypatch.setattr("relay.rate_limit.datetime", Clock)
    monkeypatch.setattr("relay.rate_limit.wait_or_stop", advance)
    monkeypatch.setattr("relay.processing.wait_or_stop", advance)
    # Clamp jitter to its lower bound so the exact backoff is deterministic.
    monkeypatch.setattr("relay.processing.random.uniform", lambda low, _high: low)
    queue = scheduler(db, settings, account)
    first, _ = await enqueue(db, task_id, ledger, 1, 2)
    assert await queue.run_once(task_id, [], {}) is SchedulerResult.BLOCKED
    assert waits == [8, 2, 4]  # wait 7+1, then back off for the two retryable rejections
    assert ledger.calls == [("solo", 1)] * 4
    assert ledger.posts == []
    assert await queue.run_once(task_id, [], {}) is SchedulerResult.BLOCKED
    async with db.session() as session:
        row = await session.get(RelayBatch, first)
        assert row.status is BatchStatus.FAILED and row.error_code == "DELIVERY_FAILED"
        assert await BatchQueueRepository(session).retry(task_id, first) == 1
    assert await queue.run_once(task_id, [], {}) is SchedulerResult.SENT
    assert await queue.run_once(task_id, [], {}) is SchedulerResult.SENT
    assert ledger.posts == ["drill:1", "drill:2"]


async def test_reconciliation_detects_and_clears_missing_and_duplicate_evidence(drill):
    db, task_id, settings = drill
    ledger = Ledger()
    account = Account("solo", ledger)
    first, second, _ = await enqueue(db, task_id, ledger, 1, 2, 3)
    queue = scheduler(db, settings, account)
    for _ in range(3):
        assert await queue.run_once(task_id, [], {}) is SchedulerResult.SENT
    ledger.source_message(4)  # visible source post not yet ingested
    async with db.session() as session:
        row = await session.get(RelayBatch, second)
        genuine_receipt = row.target_message_ids
        row.target_message_ids = (await session.get(RelayBatch, first)).target_message_ids
    missing = ledger.target.pop(1003)
    audit = RelayReconciler(db, account)
    report = await audit.audit_task(task_id, end_message_id=4)
    assert report.status is AuditStatus.FAILED
    assert {issue.code for issue in report.issues} >= {
        "SOURCE_MESSAGES_NOT_QUEUED",
        "TARGET_MESSAGES_MISSING",
        "TARGET_MESSAGE_DUPLICATED",
    }
    assert ledger.calls == [("solo", 1), ("solo", 2), ("solo", 3)]  # read-only audit

    # Undo only the injected receipt corruption/read-visibility fault, then ingest the gap.
    async with db.session() as session:
        (await session.get(RelayBatch, second)).target_message_ids = genuine_receipt
    ledger.target[1003] = missing
    await enqueue(db, task_id, ledger, 4)
    assert await queue.run_once(task_id, [], {}) is SchedulerResult.SENT
    assert (await audit.audit_task(task_id, end_message_id=4)).status is AuditStatus.PASSED
    assert ledger.posts == [f"drill:{i}" for i in range(1, 5)]
    async with db.session() as session:
        assert list(
            await session.scalars(select(RelayAuditRun.status).order_by(RelayAuditRun.id))
        ) == [AuditStatus.FAILED, AuditStatus.PASSED]


async def test_live_worker_recovers_missing_album_update_while_another_target_is_busy(
    drill, tmp_path
):
    db, first_id, settings = drill
    second_source, second_target = -102, -203
    async with db.session() as session:
        first = await session.get(RelayTask, first_id)
        first.relay_mode = RelayMode.LIVE_ONLY
        first.normalized_end_message_id = 0
        second = RelayTask(
            source_chat_id=second_source,
            source_title="second source",
            target_chat_id=second_target,
            target_title="second target",
            start_message_id=1,
            normalized_start_message_id=1,
            normalized_end_message_id=0,
            relay_mode=RelayMode.LIVE_ONLY,
            status=TaskStatus.BACKFILLING,
        )
        session.add(second)
        await session.flush()
        second_id = second.id

    sources = defaultdict(dict)
    deliveries = defaultdict(list)
    busy, release, recovered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    payloads = [b"album member one", b"album member two"]

    class LiveGateway:
        def install_live_handler(self, callback):
            self.callback = callback

        async def latest_message_id(self, chat_id):
            return max(sources[chat_id], default=0)

        async def iter_history(self, chat_id, *, min_message_id, max_message_id):
            for message_id in sorted(sources[chat_id]):
                if min_message_id <= message_id <= max_message_id:
                    yield sources[chat_id][message_id]

        async def read_media_bytes(self, message):
            return message.media.value

        async def send_batch(self, chat_id, batch):
            if chat_id == TARGET:
                busy.set()
                await release.wait()
            else:
                assert batch.grouped_id == 7
                assert (
                    await asyncio.gather(
                        *(
                            asyncio.to_thread(Path(message.media.value).read_bytes)
                            for message in batch.messages
                        )
                    )
                    == payloads
                )
            ids = [msg.message_id for msg in batch.messages]
            deliveries[chat_id].append(ids)
            if chat_id == second_target:
                recovered.set()
            return ids

    gateway = LiveGateway()
    locks = LockRegistry()
    notifier = AsyncMock()
    supervisor = RelaySupervisor(
        db,
        gateway,
        BatchProcessor(db, gateway, notifier, DetectionPipeline([]), settings),
        BatchAssembler(gateway, notifier, locks, settle_ms=0, recheck_ms=0),
        locks,
        max_task_concurrency=2,
        snapshot_root=tmp_path / "snapshots",
        gap_scan_interval_seconds=1,
    )
    await supervisor.start()
    try:
        async with asyncio.timeout(10):
            await asyncio.gather(*(runtime.bootstrap for runtime in supervisor.runtimes.values()))
            normal = SourceMessage(SOURCE, 1, datetime.now(UTC), text="text event")
            sources[SOURCE][1] = normal
            await gateway.callback(normal)
            await busy.wait()
            for message_id, payload in enumerate(payloads, 1):
                sources[second_source][message_id] = SourceMessage(
                    second_source,
                    message_id,
                    datetime.now(UTC),
                    grouped_id=7,
                    media=MediaRef("bytes", payload, "image/png", len(payload)),
                )
            # The second binding receives no event. A gap scan should recover both members together.
            await recovered.wait()
            assert deliveries[TARGET] == []
            release.set()
            while True:
                async with db.session() as session:
                    states = list(
                        await session.scalars(
                            select(RelayBatch.status).order_by(RelayBatch.task_id)
                        )
                    )
                if states == [BatchStatus.SUCCESS, BatchStatus.SUCCESS]:
                    break
                await asyncio.sleep(0.01)
            assert deliveries == {TARGET: [[1]], second_target: [[1, 2]]}
            async with db.session() as session:
                assert (await session.get(RelayTask, first_id)).delivery_cursor == 1
                assert (await session.get(RelayTask, second_id)).delivery_cursor == 2
    finally:
        release.set()
        await supervisor.stop()
