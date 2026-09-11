from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from io import BytesIO

import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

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
from relay.models import Base, RelayAuditRun, RelayBatch, RelayTask
from relay.queueing import serialize_message
from relay.reconciliation import RelayReconciler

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


async def create_task(database: LocalDatabase) -> RelayTask:
    async with database.session() as session:
        task = RelayTask(
            source_chat_id=-1001,
            source_title="source",
            target_chat_id=-2001,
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
