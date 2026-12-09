from __future__ import annotations

import asyncio
import mimetypes
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from relay.authorization import settle_delivery
from relay.contracts import TelegramGateway
from relay.delete_sync import add_delete_receipts, aware
from relay.domain import (
    BatchPhase,
    BatchStatus,
    DeliveryOperationStatus,
    MediaRef,
    MessageBatch,
    SourceMessage,
    TextEntity,
)
from relay.models import DeliveryOperation, RelayBatch, RelayTask
from relay.snapshot_storage import (
    SnapshotDownloadStopped,
    download_pool,
    finish_safely,
    snapshot_lock,
    snapshot_storage,
    storage_io,
    write_snapshot_file,
)

TERMINAL_BATCH_STATUSES = (BatchStatus.SUCCESS, BatchStatus.SKIPPED)
BLOCKING_BATCH_STATUSES = (
    BatchStatus.FAILED,
    BatchStatus.AMBIGUOUS,
    BatchStatus.UNSUPPORTED,
)


def batch_key(batch: MessageBatch) -> str:
    if batch.grouped_id is not None:
        return f"album:{batch.grouped_id}"
    return f"message:{batch.first_message_id}"


def operation_key(task_id: int, key: str) -> str:
    return f"relay:{task_id}:{key}"


def _serialize_entity(entity: TextEntity) -> dict[str, object]:
    return {
        "kind": entity.kind,
        "offset": entity.offset,
        "length": entity.length,
        "data": entity.data,
    }


def _deserialize_entity(value: object) -> TextEntity:
    if not isinstance(value, dict):
        raise ValueError("invalid entity payload")
    data = value.get("data")
    return TextEntity(
        kind=str(value["kind"]),
        offset=int(value["offset"]),
        length=int(value["length"]),
        data=dict(data) if isinstance(data, dict) else {},
    )


def serialize_message(message: SourceMessage) -> dict[str, object]:
    media: dict[str, object] | None = None
    if message.media is not None:
        if message.media.kind != "snapshot":
            raise ValueError("media must be materialized before durable enqueue")
        media = {
            "kind": "snapshot",
            "path": str(message.media.value),
            "mime_type": message.media.mime_type,
            "size_bytes": message.media.size_bytes,
            "attributes": message.media.attributes,
        }
    return {
        "chat_id": message.chat_id,
        "message_id": message.message_id,
        "date": message.date.astimezone(UTC).isoformat(),
        "text": message.text,
        "media": media,
        "grouped_id": message.grouped_id,
        "reply_to_message_id": message.reply_to_message_id,
        "entities": [_serialize_entity(entity) for entity in message.entities],
        "supported": message.supported,
        "unsupported_reason": message.unsupported_reason,
    }


def deserialize_message(payload: object) -> SourceMessage:
    if not isinstance(payload, dict):
        raise ValueError("invalid message payload")
    media_value = payload.get("media")
    media = None
    if isinstance(media_value, dict):
        media = MediaRef(
            "snapshot",
            str(media_value["path"]),
            str(media_value["mime_type"]) if media_value.get("mime_type") else None,
            int(media_value["size_bytes"]) if media_value.get("size_bytes") is not None else None,
            [dict(item) for item in media_value.get("attributes", []) if isinstance(item, dict)],
        )
    entities = payload.get("entities")
    return SourceMessage(
        chat_id=int(payload["chat_id"]),
        message_id=int(payload["message_id"]),
        date=datetime.fromisoformat(str(payload["date"])),
        text=str(payload["text"]) if payload.get("text") is not None else None,
        media=media,
        grouped_id=int(payload["grouped_id"]) if payload.get("grouped_id") is not None else None,
        reply_to_message_id=(
            int(payload["reply_to_message_id"])
            if payload.get("reply_to_message_id") is not None
            else None
        ),
        entities=(
            [_deserialize_entity(item) for item in entities] if isinstance(entities, list) else []
        ),
        supported=bool(payload.get("supported", True)),
        unsupported_reason=(
            str(payload["unsupported_reason"])
            if payload.get("unsupported_reason") is not None
            else None
        ),
    )


def row_to_batch(row: RelayBatch) -> MessageBatch:
    return MessageBatch(
        task_id=row.task_id,
        source_chat_id=row.source_chat_id,
        messages=[deserialize_message(item) for item in row.payload],
    ).ordered()


async def materialize_batch(
    gateway: TelegramGateway,
    batch: MessageBatch,
    snapshot_root: Path,
    *,
    max_media_bytes: int = 2 * 1024 * 1024 * 1024,
    max_task_snapshot_bytes: int = 20 * 1024 * 1024 * 1024,
    max_total_snapshot_bytes: int | None = 100 * 1024 * 1024 * 1024,
    min_free_disk_bytes: int = 64 * 1024 * 1024,
    max_concurrent_downloads: int = 2,
    stop_event: asyncio.Event | None = None,
) -> MessageBatch:
    """Freeze text/entities/media at discovery so later source edits/deletes are irrelevant."""
    if stop_event is not None and stop_event.is_set():
        raise SnapshotDownloadStopped()
    if not any(message.media is not None for message in batch.messages):
        # Text has no disk side effects and must not initialize/scan a snapshot tree.
        return MessageBatch(
            batch.task_id,
            batch.source_chat_id,
            [replace(message, entities=list(message.entities)) for message in batch.messages],
        ).ordered()
    if (
        max_media_bytes <= 0
        or max_task_snapshot_bytes <= 0
        or (max_total_snapshot_bytes is not None and max_total_snapshot_bytes <= 0)
        or min_free_disk_bytes < 0
        or max_concurrent_downloads <= 0
    ):
        raise ValueError("snapshot budget settings must be positive")

    async def materialize() -> MessageBatch:
        root = await storage_io(snapshot_root.resolve)
        async with snapshot_lock(root, batch.task_id):
            return await _materialize_batch_locked(
                gateway,
                batch,
                root,
                max_media_bytes=max_media_bytes,
                max_task_snapshot_bytes=max_task_snapshot_bytes,
                max_total_snapshot_bytes=max_total_snapshot_bytes,
                min_free_disk_bytes=min_free_disk_bytes,
                max_concurrent_downloads=max_concurrent_downloads,
            )

    if stop_event is None:
        return await materialize()
    operation = asyncio.create_task(materialize())
    stopped = asyncio.create_task(stop_event.wait())
    try:
        done, _ = await asyncio.wait((operation, stopped), return_when=asyncio.FIRST_COMPLETED)
        if operation in done:
            return await operation
        operation.cancel()
        results = await finish_safely(asyncio.gather(operation, return_exceptions=True))
        if isinstance(results[0], BaseException) and not isinstance(
            results[0], asyncio.CancelledError
        ):
            raise results[0]
        raise SnapshotDownloadStopped()
    finally:
        stopped.cancel()
        if not operation.done():
            operation.cancel()
        await finish_safely(asyncio.gather(operation, stopped, return_exceptions=True))


async def _materialize_batch_locked(
    gateway: TelegramGateway,
    batch: MessageBatch,
    snapshot_root: Path,
    *,
    max_media_bytes: int,
    max_task_snapshot_bytes: int,
    max_total_snapshot_bytes: int | None,
    min_free_disk_bytes: int,
    max_concurrent_downloads: int,
) -> MessageBatch:
    frozen: list[SourceMessage] = []
    key = batch_key(batch).replace(":", "-")
    task_root = snapshot_root / str(batch.task_id)
    destination = task_root / key
    store = snapshot_storage(snapshot_root)
    pool = download_pool(snapshot_root)
    for message in batch.ordered().messages:
        if message.media is None:
            frozen.append(replace(message, entities=list(message.entities)))
            continue
        suffix = mimetypes.guess_extension(message.media.mime_type or "") or ".bin"
        path = destination / f"{message.message_id}{suffix}"
        # The slot covers disk admission and download; cancellation of a waiter cannot
        # strand a reservation. Independent bindings still share one global slot pool.
        await pool.acquire(max_concurrent_downloads)
        try:
            try:
                reservation = await storage_io(
                    store.reserve,
                    path,
                    message.media.size_bytes,
                    max_media_bytes,
                    max_task_snapshot_bytes,
                    max_total_snapshot_bytes,
                    min_free_disk_bytes,
                )
                if reservation.reused:
                    size = reservation.size
                else:
                    downloader = getattr(gateway, "download_media_to", None)
                    if downloader is not None:
                        await downloader(message, path, reservation.size)
                    else:
                        if message.media.size_bytes is None:
                            raise ValueError("unknown media size requires a streaming downloader")
                        data = await gateway.read_media_bytes(message)
                        if len(data) > reservation.size:
                            raise ValueError("media exceeds reserved snapshot budget")
                        await storage_io(write_snapshot_file, path, data)
                    size = (await storage_io(path.stat)).st_size
                    if size > reservation.size:
                        raise ValueError("media exceeds reserved snapshot budget")
                    await storage_io(store.settle, path)
            except BaseException:
                await storage_io(store.settle, path, True)
                raise
        finally:
            await finish_safely(pool.release())
        frozen.append(
            replace(
                message,
                media=MediaRef(
                    "snapshot",
                    str(path),
                    message.media.mime_type,
                    size,
                    [dict(item) for item in message.media.attributes],
                ),
                entities=list(message.entities),
            )
        )
    return MessageBatch(batch.task_id, batch.source_chat_id, frozen).ordered()


class BatchQueueRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def enqueue(self, batch: MessageBatch, phase: BatchPhase) -> RelayBatch:
        batch.ordered()
        key = batch_key(batch)
        existing = await self.session.scalar(
            select(RelayBatch).where(
                RelayBatch.task_id == batch.task_id, RelayBatch.batch_key == key
            )
        )
        if existing is not None:
            return existing
        unsupported = [message for message in batch.messages if not message.supported]
        status = BatchStatus.UNSUPPORTED if unsupported else BatchStatus.QUEUED
        reason = "; ".join(
            message.unsupported_reason or f"message {message.message_id} unsupported"
            for message in unsupported
        )
        row = RelayBatch(
            task_id=batch.task_id,
            source_chat_id=batch.source_chat_id,
            batch_key=key,
            grouped_id=batch.grouped_id,
            source_first_message_id=batch.first_message_id,
            source_last_message_id=batch.last_message_id,
            source_time=min(message.date for message in batch.messages),
            member_message_ids=[message.message_id for message in batch.messages],
            payload=[serialize_message(message) for message in batch.messages],
            phase=phase,
            status=status,
            error_code="UNSUPPORTED_MESSAGE_TYPE" if unsupported else None,
            error_detail=reason or None,
            operation_key=operation_key(batch.task_id, key),
        )
        try:
            async with self.session.begin_nested():
                self.session.add(row)
                await self.session.flush()
        except IntegrityError:
            # Live events and the periodic gap scanner can discover the same Telegram batch.
            # The unique key is authoritative; recover the winner instead of killing a worker.
            existing_after_conflict = cast(
                RelayBatch | None,
                await self.session.scalar(
                    select(RelayBatch).where(
                        RelayBatch.task_id == batch.task_id, RelayBatch.batch_key == key
                    )
                ),
            )
            if existing_after_conflict is None:
                raise
            return existing_after_conflict
        task = await self.session.get(RelayTask, batch.task_id)
        if task is not None:
            task.discovered_highwater = max(task.discovered_highwater or 0, batch.last_message_id)
            task.high_water_message_id = task.discovered_highwater
            if unsupported:
                task.blocked_batch_id = row.id
        return row

    async def head(self, task_id: int) -> RelayBatch | None:
        return cast(
            RelayBatch | None,
            await self.session.scalar(
                select(RelayBatch)
                .where(
                    RelayBatch.task_id == task_id,
                    RelayBatch.status.not_in(TERMINAL_BATCH_STATUSES),
                )
                .order_by(RelayBatch.source_first_message_id, RelayBatch.id)
                .limit(1)
                .with_for_update()
            ),
        )

    async def last_success(self, task_id: int) -> RelayBatch | None:
        return cast(
            RelayBatch | None,
            await self.session.scalar(
                select(RelayBatch)
                .where(RelayBatch.task_id == task_id, RelayBatch.status == BatchStatus.SUCCESS)
                .order_by(RelayBatch.source_first_message_id.desc(), RelayBatch.id.desc())
                .limit(1)
            ),
        )

    async def mark_sending(self, row: RelayBatch) -> DeliveryOperation:
        now = datetime.now(UTC)
        row.status = BatchStatus.SENDING
        row.sending_started_at = now
        row.attempt_count += 1
        operation = await self.session.scalar(
            select(DeliveryOperation).where(DeliveryOperation.batch_id == row.id)
        )
        if operation is None:
            operation = DeliveryOperation(
                batch_id=row.id,
                operation_key=row.operation_key,
                status=DeliveryOperationStatus.STARTED,
            )
            self.session.add(operation)
        else:
            operation.status = DeliveryOperationStatus.STARTED
            operation.attempt_count += 1
            operation.error_detail = None
        await self.session.flush()
        return operation

    async def mark_success(
        self,
        row: RelayBatch,
        target_ids: list[int],
        *,
        delivered_batch: MessageBatch | None = None,
        sent_to: int | None = None,
        delete_epoch: datetime | None = None,
    ) -> None:
        now = datetime.now(UTC)
        await settle_delivery(self.session, row.task_id, row.batch_key, success=True, now=now)
        was_sending = row.status == BatchStatus.SENDING
        row.status = BatchStatus.SUCCESS
        row.target_message_ids = target_ids
        row.completed_at = now
        row.error_code = None
        row.error_detail = None
        if delivered_batch is not None:
            row.delivered_payload = [serialize_message(item) for item in delivered_batch.messages]
        operation = await self.session.scalar(
            select(DeliveryOperation).where(DeliveryOperation.batch_id == row.id)
        )
        started = operation is not None and operation.status == DeliveryOperationStatus.STARTED
        if operation is not None:
            operation.status = DeliveryOperationStatus.CONFIRMED
            operation.target_message_ids = target_ids
        task = await self.session.get(RelayTask, row.task_id)
        if task is not None:
            if (
                started
                and was_sending
                and sent_to == task.target_chat_id
                and delete_epoch is not None
                and task.delete_sync_enabled_at is not None
                and aware(task.delete_sync_enabled_at) == aware(delete_epoch)
            ):
                await add_delete_receipts(self.session, task, row, delivered_batch, target_ids)
            if task.stats_day is None or task.stats_day.date() != now.date():
                task.today_success_count = len(row.member_message_ids)
                task.stats_day = now
            else:
                task.today_success_count += len(row.member_message_ids)
            task.delivery_cursor = max(task.delivery_cursor or 0, row.source_last_message_id)
            task.latest_processed_message_id = task.delivery_cursor
            task.last_delivery_succeeded_at = now
            task.blocked_batch_id = None

    async def mark_filtered(self, row: RelayBatch, reason: str) -> None:
        """A normal content decision advances discovery without a delivery or failure count."""
        row.status = BatchStatus.SKIPPED
        await settle_delivery(self.session, row.task_id, row.batch_key, success=False)
        row.filter_reason = reason[:500]
        row.error_code = None
        row.error_detail = None
        row.target_message_ids = []
        row.completed_at = datetime.now(UTC)
        task = await self.session.get(RelayTask, row.task_id)
        if task is not None:
            task.delivery_cursor = max(task.delivery_cursor or 0, row.source_last_message_id)
            task.latest_processed_message_id = task.delivery_cursor
            task.blocked_batch_id = None
            task.failure_count = await self.count_blocking(task.id)

    async def count_filtered(self, task_id: int) -> int:
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(RelayBatch)
                .where(
                    RelayBatch.task_id == task_id,
                    RelayBatch.status == BatchStatus.SKIPPED,
                    RelayBatch.filter_reason.is_not(None),
                )
            )
            or 0
        )

    async def mark_failed(
        self,
        row: RelayBatch,
        *,
        code: str,
        detail: str,
        ambiguous: bool = False,
    ) -> None:
        await settle_delivery(
            self.session, row.task_id, row.batch_key, success=False, ambiguous=ambiguous
        )
        row.status = BatchStatus.AMBIGUOUS if ambiguous else BatchStatus.FAILED
        row.error_code = code[:100]
        row.error_detail = detail[:8000]
        operation = await self.session.scalar(
            select(DeliveryOperation).where(DeliveryOperation.batch_id == row.id)
        )
        if operation is not None:
            operation.status = (
                DeliveryOperationStatus.AMBIGUOUS if ambiguous else DeliveryOperationStatus.FAILED
            )
            operation.error_detail = detail[:8000]
        task = await self.session.get(RelayTask, row.task_id)
        if task is not None:
            task.blocked_batch_id = row.id
            task.failure_count = await self.count_blocking(row.task_id)

    async def retry(
        self,
        task_id: int,
        batch_id: int | None = None,
        *,
        confirmed_not_delivered: bool = False,
    ) -> int:
        statement = select(RelayBatch).where(
            RelayBatch.task_id == task_id,
            RelayBatch.status.in_(BLOCKING_BATCH_STATUSES),
        )
        if batch_id is not None:
            statement = statement.where(RelayBatch.id == batch_id)
        rows = list(await self.session.scalars(statement))
        changed = 0
        for row in rows:
            if row.status == BatchStatus.AMBIGUOUS and not confirmed_not_delivered:
                continue
            state = await settle_delivery(
                self.session,
                task_id,
                row.batch_key,
                success=False,
                confirmed_not_delivered=confirmed_not_delivered,
            )
            if state in {"success", "ambiguous"}:
                continue
            row.status = BatchStatus.QUEUED
            row.error_code = row.error_detail = None
            row.sending_started_at = None
            changed += 1
        remaining = await self.count_blocking(task_id)
        task = await self.session.get(RelayTask, task_id)
        if task is not None:
            task.failure_count = remaining
            if not remaining:
                task.blocked_batch_id = None
        return changed

    async def skip(
        self,
        task_id: int,
        batch_id: int,
        *,
        confirmed_received: bool = False,
        confirmed_not_delivered: bool = False,
    ) -> bool:
        row = await self.session.get(RelayBatch, batch_id)
        if row is None or row.task_id != task_id or row.status not in BLOCKING_BATCH_STATUSES:
            return False
        await settle_delivery(
            self.session,
            task_id,
            row.batch_key,
            success=confirmed_received,
            ambiguous=row.status == BatchStatus.AMBIGUOUS
            and not confirmed_not_delivered
            and not confirmed_received,
            confirmed_not_delivered=confirmed_not_delivered,
        )
        row.status = BatchStatus.SKIPPED
        row.completed_at = datetime.now(UTC)
        await self.session.flush()
        task = await self.session.get(RelayTask, task_id)
        if task is not None:
            task.delivery_cursor = max(task.delivery_cursor or 0, row.source_last_message_id)
            task.latest_processed_message_id = task.delivery_cursor
            task.blocked_batch_id = None
            task.failure_count = await self.count_blocking(task_id)
        return True

    async def recover_inflight(self) -> int:
        rows = list(
            await self.session.scalars(
                select(RelayBatch).where(RelayBatch.status == BatchStatus.SENDING)
            )
        )
        for row in rows:
            await self.mark_failed(
                row,
                code="AMBIGUOUS_SEND_AFTER_RESTART",
                detail=(
                    "发送操作已开始但目标消息号尚未原子落库；为避免自动重复，任务已阻塞，"
                    "需管理员核对后重试或跳过"
                ),
                ambiguous=True,
            )
        return len(rows)

    async def count_blocking(self, task_id: int) -> int:
        # Production sessions disable autoflush: include pending state transitions in this count.
        await self.session.flush()
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(RelayBatch)
                .where(
                    RelayBatch.task_id == task_id,
                    RelayBatch.status.in_(BLOCKING_BATCH_STATUSES),
                )
            )
            or 0
        )
