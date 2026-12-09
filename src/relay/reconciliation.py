from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, cast

import structlog
from PIL import Image
from sqlalchemy import select

from relay.contracts import TelegramGateway
from relay.db import Database
from relay.delete_sync import confirmed_tombstones
from relay.domain import (
    AuditIssue,
    AuditReport,
    AuditScope,
    AuditStatus,
    BatchStatus,
    SourceMessage,
)
from relay.models import AuditLog, RelayAuditRun, RelayBatch, RelayTask
from relay.queueing import deserialize_message, row_to_batch
from relay.rules import custom_emoji_signature

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from relay.notifier import BotNotifier

log = structlog.get_logger()

_BLOCKING = {BatchStatus.FAILED, BatchStatus.AMBIGUOUS, BatchStatus.UNSUPPORTED}


class RelayReconciler:
    """Read-after-write and end-of-range reconciliation for durable relay batches."""

    def __init__(
        self,
        database: Database,
        gateway: TelegramGateway,
        notifier: BotNotifier | None = None,
        *,
        max_messages: int = 50_000,
    ) -> None:
        self.database = database
        self.gateway = gateway
        self.notifier = notifier
        self.max_messages = max_messages

    async def audit_batch(self, batch_id: int) -> AuditReport:
        async with self.database.session() as session:
            batch = await session.get(RelayBatch, batch_id)
            if batch is None:
                return self._report(
                    0,
                    AuditScope.INLINE,
                    [AuditIssue("BATCH_NOT_FOUND", AuditStatus.FAILED, str(batch_id), batch_id)],
                    0,
                    0,
                    {},
                )
            task = await session.get(RelayTask, batch.task_id)
            previous = await session.scalar(
                select(RelayBatch)
                .where(
                    RelayBatch.task_id == batch.task_id,
                    RelayBatch.status == BatchStatus.SUCCESS,
                    RelayBatch.source_first_message_id < batch.source_first_message_id,
                )
                .order_by(RelayBatch.source_first_message_id.desc(), RelayBatch.id.desc())
                .limit(1)
            )
            interruptions = await self._timing_interruptions(session, batch.task_id)

        issues: list[AuditIssue] = []
        if batch.status is BatchStatus.SKIPPED and batch.error_code in {
            "MODE_SWITCH_LIVE_ONLY",
            "LIVE_ONLY_BOUNDARY",
        }:
            return self._report(
                batch.task_id,
                AuditScope.INLINE,
                [],
                1,
                len(batch.member_message_ids),
                {"intentionally_skipped_batches": 1},
            )
        if batch.status is BatchStatus.SKIPPED and batch.filter_reason:
            return self._report(
                batch.task_id,
                AuditScope.INLINE,
                [],
                1,
                len(batch.member_message_ids),
                {"filtered_batches": 1, "filter_reason": batch.filter_reason},
            )
        target_ids = [int(item) for item in (batch.target_message_ids or [])]
        source_ids = [int(item) for item in batch.member_message_ids]
        metrics: dict[str, object] = {
            "source_ids": source_ids,
            "target_ids": target_ids,
            "expected_members": len(source_ids),
            "actual_target_ids": len(target_ids),
        }
        if task is None:
            issues.append(
                AuditIssue("TASK_NOT_FOUND", AuditStatus.FAILED, str(batch.task_id), batch.id)
            )
        if len(target_ids) != len(source_ids):
            issues.append(
                AuditIssue(
                    "TARGET_COUNT_MISMATCH",
                    AuditStatus.FAILED,
                    f"expected={len(source_ids)} actual={len(target_ids)}",
                    batch.id,
                )
            )
        if target_ids != sorted(target_ids) or len(target_ids) != len(set(target_ids)):
            issues.append(
                AuditIssue(
                    "TARGET_ID_ORDER_MISMATCH",
                    AuditStatus.FAILED,
                    f"target_ids={target_ids}",
                    batch.id,
                )
            )

        target_messages = []
        found: set[int] | None = None
        if task is not None and target_ids:
            try:
                target_messages = await self.gateway.fetch_messages(task.target_chat_id, target_ids)
            except Exception as exc:
                issues.append(
                    AuditIssue(
                        "TARGET_READBACK_UNAVAILABLE",
                        AuditStatus.WARNING,
                        f"{type(exc).__name__}: {exc}",
                        batch.id,
                    )
                )
            else:
                found = {message.message_id for message in target_messages}
        _, removed_targets = await confirmed_tombstones(self.database, batch.task_id, [batch.id])
        metrics["intentionally_deleted_targets"] = len(set(target_ids) & removed_targets)
        if found is not None:
            missing = [i for i in target_ids if i not in found and i not in removed_targets]
            if missing:
                issues.append(
                    AuditIssue(
                        "TARGET_MESSAGES_MISSING",
                        AuditStatus.FAILED,
                        f"missing={missing}",
                        batch.id,
                    )
                )

        by_id = {message.message_id: message for message in target_messages}
        ordered_target = [by_id[item] for item in target_ids if item in by_id]
        expected = (
            [deserialize_message(item) for item in batch.delivered_payload]
            if batch.delivered_payload is not None
            else row_to_batch(batch).messages
        )
        # Validate remaining album members without pairing a survivor to a deleted sibling.
        if len(expected) == len(target_ids):
            expected = [
                m for m, i in zip(expected, target_ids, strict=True) if i not in removed_targets
            ]
            ordered_target = [m for m in ordered_target if m.message_id not in removed_targets]
        if expected and len(expected) == len(ordered_target):
            issues.extend(self._audit_custom_emoji(batch.id, expected, ordered_target, metrics))
            expected_media = [self._media_signature(message.media) for message in expected]
            actual_media = [self._media_signature(message.media) for message in ordered_target]
            metrics["expected_media"] = expected_media
            metrics["actual_media"] = actual_media
            if expected_media != actual_media:
                code = (
                    "ALBUM_MEDIA_ORDER_MISMATCH"
                    if sorted(expected_media) == sorted(actual_media)
                    else "MEDIA_SEQUENCE_MISMATCH"
                )
                issues.append(
                    AuditIssue(
                        code,
                        AuditStatus.FAILED,
                        f"expected={expected_media} actual={actual_media}",
                        batch.id,
                    )
                )
            if len(expected) > 1:
                grouped = {message.grouped_id for message in ordered_target}
                if len(grouped) != 1 or None in grouped:
                    issues.append(
                        AuditIssue(
                            "TARGET_ALBUM_SPLIT",
                            AuditStatus.FAILED,
                            f"target_grouped_ids={sorted(str(item) for item in grouped)}",
                            batch.id,
                        )
                    )
                issues.extend(await self._audit_image_order(batch.id, expected, ordered_target))

        if previous is not None and target_ids and previous.target_message_ids:
            previous_ids = [int(item) for item in previous.target_message_ids]
            if previous_ids and min(target_ids) <= max(previous_ids):
                issues.append(
                    AuditIssue(
                        "CROSS_BATCH_ORDER_MISMATCH",
                        AuditStatus.FAILED,
                        f"previous={previous_ids} current={target_ids}",
                        batch.id,
                    )
                )
            if ordered_target:
                try:
                    previous_messages = await self.gateway.fetch_messages(
                        task.target_chat_id if task is not None else 0, previous_ids
                    )
                except Exception as exc:
                    issues.append(
                        AuditIssue(
                            "INTERVAL_READBACK_UNAVAILABLE",
                            AuditStatus.WARNING,
                            f"{type(exc).__name__}: {exc}",
                            batch.id,
                        )
                    )
                else:
                    if previous_messages:
                        actual_delay = (
                            min(item.date for item in ordered_target)
                            - max(item.date for item in previous_messages)
                        ).total_seconds()
                        expected_delay = float(batch.planned_delay_seconds or 0)
                        metrics["planned_delay_seconds"] = expected_delay
                        metrics["actual_delay_seconds"] = actual_delay
                        issues.extend(
                            self._interval_issues(
                                expected_delay,
                                actual_delay,
                                batch.id,
                                previous.id,
                                allow_late=self._check_lateness(previous, batch, interruptions),
                            )
                        )

        report = self._report(
            batch.task_id,
            AuditScope.INLINE,
            issues,
            1,
            len(source_ids),
            metrics,
        )
        async with self.database.session() as session:
            stored = await session.get(RelayBatch, batch.id)
            if stored is not None:
                stored.audit_status = report.status
                stored.audit_issues = [self._issue_payload(item) for item in report.issues]
                stored.audited_at = datetime.now(UTC)
        await self._notify(report)
        return report

    async def audit_task(
        self,
        task_id: int,
        scope: AuditScope = AuditScope.MANUAL,
        *,
        end_message_id: int | None = None,
    ) -> AuditReport:
        async with self.database.session() as session:
            task = await session.get(RelayTask, task_id)
            if task is None:
                return self._report(
                    task_id,
                    scope,
                    [AuditIssue("TASK_NOT_FOUND", AuditStatus.FAILED, str(task_id))],
                    0,
                    0,
                    {},
                )
            end = end_message_id or task.discovered_highwater or task.normalized_end_message_id
            end = end or task.normalized_start_message_id
            batches = list(
                await session.scalars(
                    select(RelayBatch)
                    .where(
                        RelayBatch.task_id == task_id,
                        RelayBatch.source_last_message_id >= task.normalized_start_message_id,
                        RelayBatch.source_first_message_id <= end,
                    )
                    .order_by(RelayBatch.source_first_message_id, RelayBatch.id)
                    .limit(self.max_messages + 1)
                )
            )
            boundary_logs = list(
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.object_type == "relay_task",
                        AuditLog.object_id == str(task_id),
                        AuditLog.action == "relay.live_only_boundary",
                    )
                )
            )
            excluded_ranges = [
                (cast(int, item.after["excluded_start"]), cast(int, item.after["excluded_end"]))
                for item in boundary_logs
                if item.after is not None
                and type(item.after.get("excluded_start")) is int
                and type(item.after.get("excluded_end")) is int
            ]
            interruptions = await self._timing_interruptions(session, task_id)

        issues: list[AuditIssue] = []
        if len(batches) > self.max_messages:
            issues.append(
                AuditIssue(
                    "AUDIT_RANGE_LIMIT_EXCEEDED",
                    AuditStatus.FAILED,
                    f"batch_limit={self.max_messages}",
                )
            )
            batches = batches[: self.max_messages]
        source_messages = []
        try:
            async for message in self.gateway.iter_history(
                task.source_chat_id,
                min_message_id=task.normalized_start_message_id,
                max_message_id=end,
            ):
                source_messages.append(message)
                if len(source_messages) > self.max_messages:
                    issues.append(
                        AuditIssue(
                            "AUDIT_RANGE_LIMIT_EXCEEDED",
                            AuditStatus.FAILED,
                            f"message_limit={self.max_messages}",
                        )
                    )
                    source_messages.pop()
                    break
        except Exception as exc:
            issues.append(
                AuditIssue(
                    "SOURCE_RESCAN_UNAVAILABLE",
                    AuditStatus.WARNING,
                    f"{type(exc).__name__}: {exc}",
                )
            )

        source_ids = [message.message_id for message in source_messages]
        queued_ids = [int(item) for batch in batches for item in batch.member_message_ids]
        intentionally_excluded = {
            item
            for item in source_ids
            if any(start <= item <= stop for start, stop in excluded_ranges)
        }
        missing_queue = sorted(set(source_ids) - set(queued_ids) - intentionally_excluded)
        duplicate_source = self._duplicates(queued_ids)
        if missing_queue:
            issues.append(
                AuditIssue(
                    "SOURCE_MESSAGES_NOT_QUEUED",
                    AuditStatus.FAILED,
                    f"missing={missing_queue[:100]}",
                )
            )
        if duplicate_source:
            issues.append(
                AuditIssue(
                    "SOURCE_MESSAGE_DUPLICATED",
                    AuditStatus.FAILED,
                    f"duplicates={duplicate_source[:100]}",
                )
            )

        blocking = [batch.id for batch in batches if BatchStatus(batch.status) in _BLOCKING]
        skipped = [
            batch.id
            for batch in batches
            if BatchStatus(batch.status) is BatchStatus.SKIPPED
            and not batch.filter_reason
            and batch.error_code not in {"MODE_SWITCH_LIVE_ONLY", "LIVE_ONLY_BOUNDARY"}
        ]
        filtered = [batch for batch in batches if batch.filter_reason]
        if blocking:
            issues.append(
                AuditIssue(
                    "BLOCKING_BATCHES_PRESENT",
                    AuditStatus.FAILED,
                    f"batch_ids={blocking[:100]}",
                )
            )
        if skipped:
            issues.append(
                AuditIssue(
                    "SKIPPED_BATCHES_PRESENT",
                    AuditStatus.WARNING,
                    f"batch_ids={skipped[:100]}",
                )
            )

        successful = [
            batch for batch in batches if BatchStatus(batch.status) is BatchStatus.SUCCESS
        ]
        target_ids = [
            int(item) for batch in successful for item in (batch.target_message_ids or [])
        ]
        duplicate_target = self._duplicates(target_ids)
        if duplicate_target:
            issues.append(
                AuditIssue(
                    "TARGET_MESSAGE_DUPLICATED",
                    AuditStatus.FAILED,
                    f"duplicates={duplicate_target[:100]}",
                )
            )
        if target_ids != sorted(target_ids):
            issues.append(
                AuditIssue(
                    "GLOBAL_TARGET_ORDER_MISMATCH",
                    AuditStatus.FAILED,
                    f"target_ids={target_ids[:100]}",
                )
            )

        target_messages = []
        found: set[int] | None = None
        if target_ids:
            try:
                target_messages = await self.gateway.fetch_messages(task.target_chat_id, target_ids)
            except Exception as exc:
                issues.append(
                    AuditIssue(
                        "TARGET_RESCAN_UNAVAILABLE",
                        AuditStatus.WARNING,
                        f"{type(exc).__name__}: {exc}",
                    )
                )
            else:
                found = {message.message_id for message in target_messages}
        removed_sources, removed_targets = await confirmed_tombstones(
            self.database, task_id, [batch.id for batch in successful]
        )
        if found is not None:
            missing_target = [i for i in target_ids if i not in found and i not in removed_targets]
            if missing_target:
                issues.append(
                    AuditIssue(
                        "TARGET_MESSAGES_MISSING",
                        AuditStatus.FAILED,
                        f"missing={missing_target[:100]}",
                    )
                )
        extra_queue = (
            sorted(set(queued_ids) - set(source_ids) - removed_sources) if source_messages else []
        )
        if extra_queue:
            issues.append(
                AuditIssue(
                    "SOURCE_MESSAGES_NO_LONGER_VISIBLE",
                    AuditStatus.WARNING,
                    f"snapshot_preserved={extra_queue[:100]}",
                )
            )

        source_groups: dict[int, list[int]] = {}
        for message in source_messages:
            if (
                message.grouped_id is not None
                and message.message_id not in intentionally_excluded
                and message.message_id not in removed_sources
            ):
                source_groups.setdefault(message.grouped_id, []).append(message.message_id)
        queued_groups = {
            int(batch.grouped_id): [
                int(item) for item in batch.member_message_ids if item not in removed_sources
            ]
            for batch in batches
            if batch.grouped_id is not None
        }
        for grouped_id, members in source_groups.items():
            if queued_groups.get(grouped_id) != sorted(members):
                issues.append(
                    AuditIssue(
                        "SOURCE_ALBUM_MEMBERS_MISMATCH",
                        AuditStatus.FAILED,
                        f"grouped_id={grouped_id} source={sorted(members)} "
                        f"queued={queued_groups.get(grouped_id)}",
                    )
                )

        by_target_id = {message.message_id: message for message in target_messages}
        for batch in successful:
            current_ids = [int(item) for item in (batch.target_message_ids or [])]
            current_found = [by_target_id[item] for item in current_ids if item in by_target_id]
            expected_messages = (
                [deserialize_message(item) for item in batch.delivered_payload]
                if batch.delivered_payload is not None
                else row_to_batch(batch).messages
            )
            if len(expected_messages) == len(current_ids):
                expected_messages = [
                    m
                    for m, i in zip(expected_messages, current_ids, strict=True)
                    if i not in removed_targets
                ]
                current_found = [m for m in current_found if m.message_id not in removed_targets]
            if not expected_messages or len(expected_messages) != len(current_found):
                # The missing-ID issue above contains the concrete target IDs.
                continue
            issues.extend(self._audit_custom_emoji(batch.id, expected_messages, current_found))
            expected_media = [self._media_signature(message.media) for message in expected_messages]
            actual_media = [self._media_signature(message.media) for message in current_found]
            if expected_media != actual_media:
                code = (
                    "ALBUM_MEDIA_ORDER_MISMATCH"
                    if sorted(expected_media) == sorted(actual_media)
                    else "MEDIA_SEQUENCE_MISMATCH"
                )
                issues.append(
                    AuditIssue(
                        code,
                        AuditStatus.FAILED,
                        f"expected={expected_media} actual={actual_media}",
                        batch.id,
                    )
                )
            if len(expected_messages) > 1:
                grouped = {message.grouped_id for message in current_found}
                if len(grouped) != 1 or None in grouped:
                    issues.append(
                        AuditIssue(
                            "TARGET_ALBUM_SPLIT",
                            AuditStatus.FAILED,
                            f"target_grouped_ids={sorted(str(item) for item in grouped)}",
                            batch.id,
                        )
                    )
                issues.extend(
                    await self._audit_image_order(batch.id, expected_messages, current_found)
                )

        for previous, current in zip(successful, successful[1:], strict=False):
            previous_ids = [int(item) for item in (previous.target_message_ids or [])]
            current_ids = [int(item) for item in (current.target_message_ids or [])]
            previous_found = [by_target_id[item] for item in previous_ids if item in by_target_id]
            current_found = [by_target_id[item] for item in current_ids if item in by_target_id]
            if previous_found and current_found:
                actual_delay = (
                    min(item.date for item in current_found)
                    - max(item.date for item in previous_found)
                ).total_seconds()
                issues.extend(
                    self._interval_issues(
                        float(current.planned_delay_seconds or 0),
                        actual_delay,
                        current.id,
                        previous.id,
                        allow_late=self._check_lateness(previous, current, interruptions),
                    )
                )

        inline_failed = sum(batch.audit_status is AuditStatus.FAILED for batch in successful)
        inline_warning = sum(batch.audit_status is AuditStatus.WARNING for batch in successful)
        metrics: dict[str, object] = {
            "start_message_id": task.normalized_start_message_id,
            "end_message_id": end,
            "source_visible_messages": len(source_ids),
            "queued_messages": len(queued_ids),
            "successful_batches": len(successful),
            "target_message_ids": len(target_ids),
            "target_messages_found": len(target_messages),
            "intentionally_deleted_targets": len(set(target_ids) & removed_targets),
            "blocking_batches": len(blocking),
            "skipped_batches": len(skipped),
            "filtered_batches": len(filtered),
            "filtered_messages": sum(len(batch.member_message_ids) for batch in filtered),
            "inline_failed_batches": inline_failed,
            "inline_warning_batches": inline_warning,
            "intentionally_excluded_messages": len(intentionally_excluded),
            "intentionally_skipped_batches": sum(
                BatchStatus(batch.status) is BatchStatus.SKIPPED
                and batch.error_code in {"MODE_SWITCH_LIVE_ONLY", "LIVE_ONLY_BOUNDARY"}
                for batch in batches
            ),
        }
        report = self._report(
            task_id,
            scope,
            issues,
            len(batches),
            len(source_ids),
            metrics,
        )
        async with self.database.session() as session:
            session.add(
                RelayAuditRun(
                    task_id=task_id,
                    scope=scope,
                    status=report.status,
                    checked_batches=report.checked_batches,
                    checked_messages=report.checked_messages,
                    issues=[self._issue_payload(item) for item in report.issues[:200]],
                    metrics=report.metrics,
                    completed_at=datetime.now(UTC),
                )
            )
        await self._notify(report)
        return report

    @staticmethod
    def _audit_custom_emoji(
        batch_id: int,
        expected: list[SourceMessage],
        actual: list[SourceMessage],
        metrics: dict[str, object] | None = None,
    ) -> list[AuditIssue]:
        expected_signatures = [
            custom_emoji_signature(message.text, message.entities) for message in expected
        ]
        actual_signatures = [
            custom_emoji_signature(message.text, message.entities) for message in actual
        ]
        if metrics is not None and any(expected_signatures + actual_signatures):
            metrics["expected_custom_emoji"] = expected_signatures
            metrics["actual_custom_emoji"] = actual_signatures
        if expected_signatures == actual_signatures:
            return []

        expected_flat = [item for message in expected_signatures for item in message]
        actual_flat = [item for message in actual_signatures for item in message]
        if len(expected_flat) != len(actual_flat):
            code = "CUSTOM_EMOJI_COUNT_MISMATCH"
        else:
            expected_ids = [item["document_id"] for item in expected_flat]
            actual_ids = [item["document_id"] for item in actual_flat]
            if expected_ids != actual_ids:
                code = "CUSTOM_EMOJI_ORDER_MISMATCH"
            else:
                code = "CUSTOM_EMOJI_FALLBACK_MISMATCH"
        return [
            AuditIssue(
                code,
                AuditStatus.FAILED,
                f"expected={expected_signatures} actual={actual_signatures}",
                batch_id,
            )
        ]

    async def _audit_image_order(
        self,
        batch_id: int,
        expected: list[SourceMessage],
        actual: list[SourceMessage],
    ) -> list[AuditIssue]:
        if not all(
            message.media is not None and (message.media.mime_type or "").startswith("image/")
            for message in expected + actual
        ):
            return []
        try:
            expected_paths: list[Path] = []
            for message in expected:
                media = message.media
                if media is None:  # Kept explicit so type checking mirrors the guard above.
                    return []
                expected_paths.append(Path(str(media.value)))
            expected_bytes = await asyncio.gather(
                *[asyncio.to_thread(path.read_bytes) for path in expected_paths]
            )
            expected_hashes = [self._dhash(data) for data in expected_bytes]
            actual_hashes = [
                self._dhash(await self.gateway.read_media_bytes(message)) for message in actual
            ]
        except Exception as exc:
            return [
                AuditIssue(
                    "IMAGE_FINGERPRINT_UNAVAILABLE",
                    AuditStatus.WARNING,
                    f"{type(exc).__name__}: {exc}",
                    batch_id,
                )
            ]

        threshold = 12
        positional = [
            self._hamming(left, right)
            for left, right in zip(expected_hashes, actual_hashes, strict=True)
        ]
        if all(distance <= threshold for distance in positional):
            return []
        mapping: list[int] = []
        available = set(range(len(actual_hashes)))
        for expected_hash in expected_hashes:
            best = min(
                available,
                key=lambda index: self._hamming(expected_hash, actual_hashes[index]),
            )
            if self._hamming(expected_hash, actual_hashes[best]) > threshold:
                return [
                    AuditIssue(
                        "ALBUM_IMAGE_CONTENT_MISMATCH",
                        AuditStatus.FAILED,
                        f"position_distances={positional}",
                        batch_id,
                    )
                ]
            mapping.append(best)
            available.remove(best)
        return [
            AuditIssue(
                "ALBUM_IMAGE_ORDER_MISMATCH",
                AuditStatus.FAILED,
                f"expected_positions={list(range(len(mapping)))} actual_positions={mapping}",
                batch_id,
            )
        ]

    @staticmethod
    def _media_signature(media: object) -> str:
        if media is None:
            return "text"
        mime = str(getattr(media, "mime_type", None) or "application/octet-stream")
        return mime.split("/", 1)[0]

    @staticmethod
    def _dhash(data: bytes) -> int:
        with Image.open(BytesIO(data)) as image:
            pixels = cast(list[int], list(image.convert("L").resize((9, 8)).get_flattened_data()))
        value = 0
        for row in range(8):
            for column in range(8):
                left = pixels[row * 9 + column]
                right = pixels[row * 9 + column + 1]
                value = (value << 1) | int(left > right)
        return value

    @staticmethod
    def _hamming(left: int, right: int) -> int:
        return (left ^ right).bit_count()

    @staticmethod
    def _interval_issues(
        expected: float,
        actual: float,
        batch_id: int,
        previous_batch_id: int,
        *,
        allow_late: bool = True,
    ) -> list[AuditIssue]:
        if expected <= 0:
            return []
        early_tolerance = 2.0
        late_tolerance = max(10.0, expected * 0.25)
        if actual < expected - early_tolerance:
            return [
                AuditIssue(
                    "TIME_INTERVAL_TOO_SHORT",
                    AuditStatus.FAILED,
                    f"previous_batch={previous_batch_id} expected={expected:.3f}s "
                    f"actual={actual:.3f}s",
                    batch_id,
                )
            ]
        if allow_late and actual > expected + late_tolerance:
            return [
                AuditIssue(
                    "TIME_INTERVAL_LATE",
                    AuditStatus.WARNING,
                    f"previous_batch={previous_batch_id} expected={expected:.3f}s "
                    f"actual={actual:.3f}s tolerance={late_tolerance:.3f}s",
                    batch_id,
                )
            ]
        return []

    @staticmethod
    def _was_unavailable(previous: RelayBatch, current: RelayBatch) -> bool:
        if previous.completed_at is None or current.created_at is None:
            return False
        delay = float(current.planned_delay_seconds or 0)
        elapsed = (
            RelayReconciler._utc(current.created_at) - RelayReconciler._utc(previous.completed_at)
        ).total_seconds()
        source_gap = (
            RelayReconciler._utc(current.source_time) - RelayReconciler._utc(previous.completed_at)
        ).total_seconds()
        tolerance = delay + max(10.0, delay * 0.25)
        # Late ingestion of an already published post still deserves a warning.
        return elapsed > tolerance and source_gap > tolerance

    @staticmethod
    def _utc(value: datetime) -> datetime:
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

    @classmethod
    def _check_lateness(
        cls, previous: RelayBatch, current: RelayBatch, interruptions: list[datetime]
    ) -> bool:
        if cls._was_unavailable(previous, current):
            # A quiet source channel does not owe a new post every configured N seconds.
            return False
        if previous.completed_at is None:
            return True
        started = current.sending_started_at or current.completed_at
        if started is None:
            return True
        return not any(
            cls._utc(previous.completed_at) <= cls._utc(event) <= cls._utc(started)
            for event in interruptions
        )

    @staticmethod
    async def _timing_interruptions(session: AsyncSession, task_id: int) -> list[datetime]:
        return list(
            await session.scalars(
                select(AuditLog.created_at).where(
                    AuditLog.object_type == "relay_task",
                    AuditLog.object_id == str(task_id),
                    AuditLog.action.in_(["relay.task_paused", "relay.task_resumed"]),
                )
            )
        )

    @staticmethod
    def _duplicates(values: list[int]) -> list[int]:
        seen: set[int] = set()
        duplicates: set[int] = set()
        for value in values:
            if value in seen:
                duplicates.add(value)
            seen.add(value)
        return sorted(duplicates)

    @staticmethod
    def _report(
        task_id: int,
        scope: AuditScope,
        issues: list[AuditIssue],
        checked_batches: int,
        checked_messages: int,
        metrics: dict[str, object],
    ) -> AuditReport:
        status = AuditStatus.PASSED
        if any(issue.severity is AuditStatus.FAILED for issue in issues):
            status = AuditStatus.FAILED
        elif issues:
            status = AuditStatus.WARNING
        return AuditReport(
            task_id,
            scope,
            status,
            checked_batches,
            checked_messages,
            tuple(issues),
            metrics,
        )

    @staticmethod
    def _issue_payload(issue: AuditIssue) -> dict[str, object]:
        return {
            "code": issue.code,
            "severity": issue.severity.value,
            "detail": issue.detail,
            "batch_id": issue.batch_id,
        }

    async def _notify(self, report: AuditReport) -> None:
        if self.notifier is None:
            return
        try:
            await self.notifier.audit_report(report)
        except Exception as exc:
            await log.aerror(
                "audit_notification_failed",
                task_id=report.task_id,
                scope=report.scope,
                error=type(exc).__name__,
            )
