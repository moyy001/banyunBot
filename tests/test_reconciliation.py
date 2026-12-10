from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from io import BytesIO

import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from relay.config import Settings
from relay.domain import (
    AuditScope,
    AuditStatus,
    BatchPhase,
    BatchStatus,
    MediaRef,
    SourceMessage,
    TaskStatus,
    TextEntity,
)
from relay.maintenance import MaintenanceService
from relay.models import AuditLog, Base, RelayAuditRun, RelayBatch, RelayTask
from relay.queueing import serialize_message
from relay.reconciliation import RelayReconciler
from relay.repositories import TaskRepository

NOW = datetime(2026, 9, 1, 8, 0, tzinfo=UTC)


class LocalDatabase:
    def __init__(self, factory: async_sessionmaker) -> None:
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


class AuditGateway:
    def __init__(
        self,
        source_messages: list[SourceMessage],
        target_messages: list[SourceMessage],
    ) -> None:
        self.source_messages = source_messages
        self.target_messages = {message.message_id: message for message in target_messages}

    async def fetch_messages(self, _chat_id: int, message_ids: list[int]):
        return [self.target_messages[item] for item in message_ids if item in self.target_messages]

    async def existing_message_ids(self, _chat_id: int, message_ids: list[int]):
        return {item for item in message_ids if item in self.target_messages}

    async def read_media_bytes(self, message: SourceMessage) -> bytes:
        assert message.media is not None
        value = message.media.value
        return value if isinstance(value, bytes) else bytes(value)

    async def iter_history(self, _chat_id: int, *, min_message_id: int, max_message_id: int):
        for message in self.source_messages:
            if min_message_id <= message.message_id <= max_message_id:
                yield message


@pytest.fixture
async def database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'audit.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield LocalDatabase(factory)
    await engine.dispose()


async def create_task(database: LocalDatabase, *, target_chat_id: int = -2001) -> RelayTask:
    async with database.session() as session:
        task = RelayTask(
            source_chat_id=-1001,
            source_title="source",
            target_chat_id=target_chat_id,
            target_title="target",
            start_message_id=1,
            normalized_start_message_id=1,
            normalized_end_message_id=20,
            history_end_message_id=20,
            status=TaskStatus.BACKFILLING,
        )
        session.add(task)
        await session.flush()
        return task


@pytest.mark.asyncio
async def test_task_audit_stops_at_configured_message_limit(database) -> None:
    task = await create_task(database)
    source = [
        SourceMessage(-1001, 1, NOW, text="one"),
        SourceMessage(-1001, 2, NOW + timedelta(seconds=1), text="two"),
    ]
    report = await RelayReconciler(database, AuditGateway(source, []), max_messages=1).audit_task(
        task.id
    )

    assert report.status is AuditStatus.FAILED
    assert any(issue.code == "AUDIT_RANGE_LIMIT_EXCEEDED" for issue in report.issues)
    assert report.checked_messages == 1


def text_message(chat_id: int, message_id: int, date: datetime) -> SourceMessage:
    return SourceMessage(chat_id, message_id, date, text=f"message-{message_id}")


def batch_row(
    task_id: int,
    source: list[SourceMessage],
    target_ids: list[int],
    *,
    grouped_id: int | None = None,
    planned_delay: float = 0,
) -> RelayBatch:
    first = min(item.message_id for item in source)
    last = max(item.message_id for item in source)
    return RelayBatch(
        task_id=task_id,
        source_chat_id=-1001,
        batch_key=f"album:{grouped_id}" if grouped_id is not None else f"message:{first}",
        grouped_id=grouped_id,
        source_first_message_id=first,
        source_last_message_id=last,
        source_time=min(item.date for item in source),
        member_message_ids=[item.message_id for item in source],
        payload=[serialize_message(item) for item in source],
        phase=BatchPhase.BACKFILL,
        status=BatchStatus.SUCCESS,
        planned_delay_seconds=planned_delay,
        target_message_ids=target_ids,
        operation_key=f"audit:{task_id}:{first}:{last}",
        completed_at=NOW,
    )


async def save_rows(database: LocalDatabase, *rows: RelayBatch) -> None:
    async with database.session() as session:
        session.add_all(rows)
        await session.flush()


@pytest.mark.asyncio
async def test_inline_reconciliation_passes_existing_ordered_message(database) -> None:
    task = await create_task(database)
    source = text_message(-1001, 1, NOW)
    target = text_message(-2001, 101, NOW + timedelta(seconds=1))
    row = batch_row(task.id, [source], [101])
    await save_rows(database, row)

    report = await RelayReconciler(database, AuditGateway([source], [target])).audit_batch(row.id)
    assert report.status is AuditStatus.PASSED
    assert report.issues == ()
    async with database.session() as session:
        stored = await session.get(RelayBatch, row.id)
        assert stored is not None
        assert stored.audit_status is AuditStatus.PASSED
        assert stored.audited_at is not None


@pytest.mark.asyncio
async def test_inline_reconciliation_detects_missing_target_member(database) -> None:
    task = await create_task(database)
    source = [text_message(-1001, 1, NOW), text_message(-1001, 2, NOW)]
    row = batch_row(task.id, source, [101, 102])
    await save_rows(database, row)

    gateway = AuditGateway(source, [text_message(-2001, 101, NOW)])
    report = await RelayReconciler(database, gateway).audit_batch(row.id)
    assert report.status is AuditStatus.FAILED
    assert "TARGET_MESSAGES_MISSING" in {item.code for item in report.issues}


@pytest.mark.asyncio
async def test_inline_reconciliation_detects_cross_batch_order_and_short_interval(database) -> None:
    task = await create_task(database)
    first_source = text_message(-1001, 1, NOW)
    second_source = text_message(-1001, 2, NOW + timedelta(seconds=10))
    first = batch_row(task.id, [first_source], [102])
    second = batch_row(task.id, [second_source], [101], planned_delay=10)
    await save_rows(database, first, second)
    gateway = AuditGateway(
        [first_source, second_source],
        [
            text_message(-2001, 102, NOW),
            text_message(-2001, 101, NOW + timedelta(seconds=1)),
        ],
    )

    report = await RelayReconciler(database, gateway).audit_batch(second.id)
    codes = {item.code for item in report.issues}
    assert report.status is AuditStatus.FAILED
    assert "CROSS_BATCH_ORDER_MISMATCH" in codes
    assert "TIME_INTERVAL_TOO_SHORT" in codes


def image_bytes(reverse: bool) -> bytes:
    image = Image.new("L", (32, 32))
    for y in range(32):
        for x in range(32):
            value = (31 - x if reverse else x) * 8
            image.putpixel((x, y), value)
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


@pytest.mark.asyncio
async def test_inline_reconciliation_detects_swapped_album_images(database, tmp_path) -> None:
    task = await create_task(database)
    first_bytes, second_bytes = image_bytes(False), image_bytes(True)
    first_path, second_path = tmp_path / "first.png", tmp_path / "second.png"
    first_path.write_bytes(first_bytes)
    second_path.write_bytes(second_bytes)
    source = [
        SourceMessage(
            -1001,
            1,
            NOW,
            media=MediaRef("snapshot", str(first_path), "image/png"),
            grouped_id=77,
        ),
        SourceMessage(
            -1001,
            2,
            NOW,
            media=MediaRef("snapshot", str(second_path), "image/png"),
            grouped_id=77,
        ),
    ]
    targets = [
        SourceMessage(
            -2001,
            101,
            NOW,
            media=MediaRef("telegram", second_bytes, "image/png"),
            grouped_id=88,
        ),
        SourceMessage(
            -2001,
            102,
            NOW,
            media=MediaRef("telegram", first_bytes, "image/png"),
            grouped_id=88,
        ),
    ]
    row = batch_row(task.id, source, [101, 102], grouped_id=77)
    await save_rows(database, row)

    reconciler = RelayReconciler(database, AuditGateway(source, targets))
    report = await reconciler.audit_batch(row.id)
    assert report.status is AuditStatus.FAILED
    assert "ALBUM_IMAGE_ORDER_MISMATCH" in {item.code for item in report.issues}
    final_report = await reconciler.audit_task(task.id, AuditScope.FINAL, end_message_id=2)
    assert final_report.status is AuditStatus.FAILED
    assert "ALBUM_IMAGE_ORDER_MISMATCH" in {item.code for item in final_report.issues}


@pytest.mark.asyncio
async def test_final_reconciliation_detects_source_message_not_queued(database) -> None:
    task = await create_task(database)
    source = [text_message(-1001, 1, NOW), text_message(-1001, 2, NOW)]
    target = text_message(-2001, 101, NOW)
    row = batch_row(task.id, [source[0]], [101])
    await save_rows(database, row)

    report = await RelayReconciler(database, AuditGateway(source, [target])).audit_task(
        task.id, AuditScope.FINAL, end_message_id=2
    )
    assert report.status is AuditStatus.FAILED
    assert "SOURCE_MESSAGES_NOT_QUEUED" in {item.code for item in report.issues}


@pytest.mark.asyncio
async def test_final_reconciliation_detects_deleted_target(database) -> None:
    task = await create_task(database)
    source = text_message(-1001, 1, NOW)
    row = batch_row(task.id, [source], [101])
    await save_rows(database, row)

    report = await RelayReconciler(database, AuditGateway([source], [])).audit_task(
        task.id, AuditScope.MANUAL, end_message_id=1
    )
    assert report.status is AuditStatus.FAILED
    assert "TARGET_MESSAGES_MISSING" in {item.code for item in report.issues}


@pytest.mark.asyncio
async def test_final_reconciliation_passes_and_persists_summary(database) -> None:
    task = await create_task(database)
    source = [text_message(-1001, 1, NOW), text_message(-1001, 2, NOW + timedelta(seconds=10))]
    targets = [
        text_message(-2001, 101, NOW),
        text_message(-2001, 102, NOW + timedelta(seconds=10)),
    ]
    first = batch_row(task.id, [source[0]], [101])
    second = batch_row(task.id, [source[1]], [102], planned_delay=10)
    await save_rows(database, first, second)

    report = await RelayReconciler(database, AuditGateway(source, targets)).audit_task(
        task.id, AuditScope.FINAL, end_message_id=2
    )
    assert report.status is AuditStatus.PASSED
    assert report.metrics["source_visible_messages"] == 2
    assert report.metrics["target_messages_found"] == 2
    async with database.session() as session:
        stored = await session.scalar(select(RelayAuditRun).where(RelayAuditRun.task_id == task.id))
        assert stored is not None
        assert stored.status is AuditStatus.PASSED


def custom_message(
    chat_id: int,
    message_id: int,
    document_ids: list[int],
) -> SourceMessage:
    text = " ".join("😀" for _ in document_ids)
    entities = [
        TextEntity(
            "MessageEntityCustomEmoji",
            index * 3,
            2,
            {"document_id": document_id},
        )
        for index, document_id in enumerate(document_ids)
    ]
    return SourceMessage(chat_id, message_id, NOW, text=text, entities=entities)


@pytest.mark.asyncio
async def test_inline_reconciliation_passes_custom_emoji_identity_and_order(database) -> None:
    task = await create_task(database)
    source = custom_message(-1001, 1, [11, 22, 33])
    target = custom_message(-2001, 101, [11, 22, 33])
    row = batch_row(task.id, [source], [101])
    await save_rows(database, row)

    report = await RelayReconciler(database, AuditGateway([source], [target])).audit_batch(row.id)

    assert report.status is AuditStatus.PASSED
    assert report.metrics["expected_custom_emoji"] == report.metrics["actual_custom_emoji"]


@pytest.mark.asyncio
async def test_inline_reconciliation_detects_custom_emoji_order_mismatch(database) -> None:
    task = await create_task(database)
    source = custom_message(-1001, 1, [11, 22, 33])
    target = custom_message(-2001, 101, [11, 33, 22])
    row = batch_row(task.id, [source], [101])
    await save_rows(database, row)

    report = await RelayReconciler(database, AuditGateway([source], [target])).audit_batch(row.id)

    assert report.status is AuditStatus.FAILED
    assert "CUSTOM_EMOJI_ORDER_MISMATCH" in {item.code for item in report.issues}


@pytest.mark.asyncio
async def test_final_reconciliation_detects_missing_custom_emoji(database) -> None:
    task = await create_task(database)
    source = custom_message(-1001, 1, [11, 22])
    target = custom_message(-2001, 101, [11])
    row = batch_row(task.id, [source], [101])
    await save_rows(database, row)

    report = await RelayReconciler(database, AuditGateway([source], [target])).audit_task(
        task.id, AuditScope.FINAL, end_message_id=1
    )

    assert report.status is AuditStatus.FAILED
    assert "CUSTOM_EMOJI_COUNT_MISMATCH" in {item.code for item in report.issues}


@pytest.mark.asyncio
async def test_live_only_exclusion_survives_log_cleanup_without_hiding_loss(database, tmp_path):
    task = await create_task(database)
    other_task = await create_task(database, target_chat_id=-2002)
    source = [text_message(-1001, item, NOW) for item in [1, 2, 3]]
    first = batch_row(task.id, [source[0]], [101])
    await save_rows(database, first)
    async with database.session() as session:
        repository = TaskRepository(session)
        await repository.record_source_exclusion(task.id, 2, 2)
        # A different task's exclusion must never hide this task's missing post 3.
        await repository.record_source_exclusion(other_task.id, 3, 3)
        for log in await session.scalars(select(AuditLog)):
            log.created_at = datetime.now(UTC) - timedelta(days=31)
    settings = Settings(
        _env_file=None,
        telegram_bot_token="123456:TEST_TOKEN",
        database_url="sqlite+aiosqlite://",
        media_snapshot_dir=tmp_path / "snapshots",
        health_file=tmp_path / "healthy",
    )
    await MaintenanceService(database, settings)._cycle()
    async with database.session() as session:
        assert not (await session.scalars(select(AuditLog))).all()
    report = await RelayReconciler(
        database, AuditGateway(source, [text_message(-2001, 101, NOW)])
    ).audit_task(task.id, end_message_id=3)
    missing = [issue for issue in report.issues if issue.code == "SOURCE_MESSAGES_NOT_QUEUED"]
    assert report.status is AuditStatus.FAILED
    assert len(missing) == 1 and missing[0].detail == "missing=[3]"
    assert report.metrics["intentionally_excluded_messages"] == 1


@pytest.mark.asyncio
async def test_declared_exclusion_includes_complete_ignored_album(database) -> None:
    task = await create_task(database)
    source = [SourceMessage(-1001, item, NOW, text="old album", grouped_id=77) for item in [1, 2]]
    async with database.session() as session:
        await TaskRepository(session).record_source_exclusion(task.id, 1, 2)
    report = await RelayReconciler(database, AuditGateway(source, [])).audit_task(
        task.id, end_message_id=2
    )
    assert report.status is AuditStatus.PASSED
    assert report.metrics["intentionally_excluded_messages"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason,expected",
    [
        ("MODE_SWITCH_LIVE_ONLY", AuditStatus.PASSED),
        ("LIVE_ONLY_BOUNDARY", AuditStatus.PASSED),
        ("MANUAL_SKIP", AuditStatus.WARNING),
    ],
)
async def test_mode_boundary_skips_are_distinct_from_manual_skips(
    database, reason, expected
) -> None:
    task = await create_task(database)
    message = text_message(-1001, 1, NOW)
    row = batch_row(task.id, [message], [])
    row.status = BatchStatus.SKIPPED
    row.error_code = reason
    await save_rows(database, row)
    reconciler = RelayReconciler(database, AuditGateway([message], []))
    report = await reconciler.audit_task(task.id, end_message_id=1)
    assert report.status is expected
    if expected is AuditStatus.PASSED:
        assert report.metrics["intentionally_skipped_batches"] == 1
        assert (await reconciler.audit_batch(row.id)).status is AuditStatus.PASSED
    else:
        assert "SKIPPED_BATCHES_PRESENT" in {issue.code for issue in report.issues}


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["inline", "task"])
@pytest.mark.parametrize(
    "scenario,status,code",
    [
        ("idle", AuditStatus.PASSED, None),
        ("paused", AuditStatus.PASSED, None),
        ("queued_stall", AuditStatus.WARNING, "TIME_INTERVAL_LATE"),
        ("ingestion_stall", AuditStatus.WARNING, "TIME_INTERVAL_LATE"),
        ("too_early", AuditStatus.FAILED, "TIME_INTERVAL_TOO_SHORT"),
    ],
)
async def test_interval_audit_distinguishes_waiting_and_pauses_from_stalls(
    database, scope, scenario, status, code
) -> None:
    task = await create_task(database)
    delay = 1 if scenario == "too_early" else 314
    source = [text_message(-1001, 1, NOW), text_message(-1001, 2, NOW + timedelta(seconds=delay))]
    if scenario == "ingestion_stall":
        source[1] = text_message(-1001, 2, NOW + timedelta(seconds=1))
    targets = [
        text_message(-2001, 101, NOW),
        text_message(-2001, 102, NOW + timedelta(seconds=delay)),
    ]
    first = batch_row(task.id, [source[0]], [101])
    second = batch_row(task.id, [source[1]], [102], planned_delay=6)
    first.completed_at = NOW
    first.created_at = NOW - timedelta(seconds=10)
    second.created_at = (
        NOW + timedelta(seconds=300)
        if scenario in {"idle", "ingestion_stall"}
        else NOW - timedelta(seconds=5)
    )
    second.sending_started_at = NOW + timedelta(seconds=delay)
    second.completed_at = second.sending_started_at
    await save_rows(database, first, second)
    if scenario == "paused":
        async with database.session() as session:
            session.add(
                AuditLog(
                    admin_user_id=0,
                    action="relay.task_paused",
                    object_type="relay_task",
                    object_id=str(task.id),
                    created_at=NOW + timedelta(seconds=3),
                )
            )
            session.add(
                AuditLog(
                    admin_user_id=0,
                    action="relay.task_resumed",
                    object_type="relay_task",
                    object_id=str(task.id),
                    created_at=NOW + timedelta(seconds=300),
                )
            )
    reconciler = RelayReconciler(database, AuditGateway(source, targets))
    report = (
        await reconciler.audit_batch(second.id)
        if scope == "inline"
        else await reconciler.audit_task(task.id, end_message_id=2)
    )
    assert report.status is status
    assert {issue.code for issue in report.issues} == ({code} if code else set())
