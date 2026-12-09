from __future__ import annotations

import asyncio
import random

import structlog
from sqlalchemy import select

from relay.authorization import finish_delivery, reserve_delivery
from relay.config import Settings
from relay.content_policy import FilteredBatch, apply_content_policy, load_content_settings
from relay.contracts import AmbiguousDeliveryError, FloodWait, Notifier, TelegramGateway
from relay.db import Database
from relay.delivery_timing import timed_stage
from relay.detectors import DetectionPipeline
from relay.domain import DetectionHit, MessageBatch
from relay.image_api import ImageApiService
from relay.models import Album, DetectionEvent, RelayTask
from relay.queueing import batch_key
from relay.rate_limit import AccountRateLimiter, DeliveryPaused, wait_or_stop
from relay.repositories import ProcessingRepository
from relay.rules import (
    ReplacementRule,
    contains_custom_emoji,
)

log = structlog.get_logger()


class DeliveryInvariantError(RuntimeError):
    """Target response proves that an album was not accepted as the expected unit."""


class PremiumRequiredError(RuntimeError):
    """A batch contains custom emoji that this sender account cannot preserve."""


class AuthorizationDeliveryDenied(RuntimeError):
    """A retained batch must wait for its owner's authorization or daily allowance."""


class BatchProcessor:
    def __init__(
        self,
        database: Database,
        gateway: TelegramGateway,
        notifier: Notifier,
        pipeline: DetectionPipeline,
        settings: Settings,
        rate_limiter: AccountRateLimiter | None = None,
        image_api: ImageApiService | None = None,
    ) -> None:
        self.database = database
        self.gateway = gateway
        self.notifier = notifier
        self.pipeline = pipeline
        self.settings = settings
        self.rate_limiter = rate_limiter or AccountRateLimiter()
        self.image_api = image_api

    async def process(
        self,
        task: RelayTask,
        batch: MessageBatch,
        replacement_rules: list[ReplacementRule],
        detector_rules: dict[str, list[str]],
    ) -> bool:
        result = await self.deliver(
            task,
            batch,
            replacement_rules,
            detector_rules,
        )
        return result is not None and not isinstance(result, FilteredBatch)

    async def deliver(
        self,
        task: RelayTask,
        batch: MessageBatch,
        replacement_rules: list[ReplacementRule],
        detector_rules: dict[str, list[str]],
        *,
        durable_delivery: bool = False,
        prepared_batch: MessageBatch | None = None,
        stop_event: asyncio.Event | None = None,
    ) -> list[int] | FilteredBatch | None:
        batch.ordered()
        try:
            if prepared_batch is None:
                async with self.database.session() as session:
                    content_settings = await load_content_settings(session, task.id)
                content_result = apply_content_policy(batch, content_settings, replacement_rules)
                if content_result.filtered:
                    return FilteredBatch(content_result.reason or "已按内容规则跳过")
                transformed = content_result.batch
                if self.image_api is not None:
                    transformed = await self.image_api.prepare_batch(transformed)
            else:
                transformed = prepared_batch
        except ValueError as exc:
            await self._final_failure(task.id, batch, exc)
            return None
        unsupported = [message for message in batch.messages if not message.supported]
        if unsupported:
            detail = "; ".join(
                message.unsupported_reason or f"message {message.message_id} unsupported"
                for message in unsupported
            )
            await self._final_failure(task.id, batch, RuntimeError(detail))
            return None
        claimed_ids = [message.message_id for message in batch.messages]
        if not durable_delivery:
            async with self.database.session() as session:
                claimed_ids = await ProcessingRepository(session).reserve_batch(batch)
            if not claimed_ids:
                await log.ainfo(
                    "dedupe_skip",
                    task_id=task.id,
                    source_chat_id=batch.source_chat_id,
                    source_ids=[item.message_id for item in batch.messages],
                )
                return []

        original_batch = batch
        batch = MessageBatch(
            batch.task_id,
            batch.source_chat_id,
            [message for message in batch.messages if message.message_id in claimed_ids],
        ).ordered()
        if (
            len(batch.messages) != len(original_batch.messages)
            and original_batch.grouped_id is not None
        ):
            error = DeliveryInvariantError("相册成员存在部分历史状态，拒绝拆组发送")
            await self._final_failure(task.id, batch, error)
            return None
        await self._record_album(original_batch)

        transformed = MessageBatch(
            task.id,
            batch.source_chat_id,
            [message for message in transformed.messages if message.message_id in claimed_ids],
        ).ordered()
        if any(contains_custom_emoji(message.entities) for message in transformed.messages):
            if not await self.gateway.account_is_premium():
                premium_error = PremiumRequiredError(
                    "搬运账号不是 Telegram Premium；已在发送前阻断会员自定义表情帖子"
                )
                await self._final_failure(task.id, batch, premium_error)
                return None

        hits = await self._detect(task.id, batch, detector_rules)
        if hits:
            try:
                await self._save_hits(task.id, batch, hits)
            except Exception as exc:
                await log.aerror("detection_evidence_failed", error=type(exc).__name__)
            try:
                await self.notifier.detection(task.id, hits)
            except Exception as exc:
                await log.aerror("detection_notification_failed", error=type(exc).__name__)

        return await self._send_authorized(task, batch, transformed, durable_delivery, stop_event)

    async def _send_authorized(
        self,
        task: RelayTask,
        batch: MessageBatch,
        transformed: MessageBatch,
        durable_delivery: bool,
        stop_event: asyncio.Event | None = None,
    ) -> list[int] | None:
        key = batch_key(batch)
        decision = await reserve_delivery(
            self.database,
            task.id,
            key,
            getattr(self.settings, "admin_user_ids", frozenset()),
        )
        if not decision.allowed:
            raise AuthorizationDeliveryDenied(decision.reason)
        try:
            result = await self._send_attempts(
                task, batch, transformed, durable_delivery, stop_event
            )
        except (AuthorizationDeliveryDenied, DeliveryPaused):
            await finish_delivery(
                self.database, task.id, key, success=False, confirmed_not_delivered=True
            )
            raise
        except BaseException:
            # A cancellation or exception may cross a network send boundary. Retain the
            # reservation until an administrator verifies its receipt instead of double spending.
            await finish_delivery(self.database, task.id, key, success=False, ambiguous=True)
            raise
        await finish_delivery(self.database, task.id, key, success=bool(result))
        return result

    async def _send_attempts(
        self,
        task: RelayTask,
        batch: MessageBatch,
        transformed: MessageBatch,
        durable_delivery: bool,
        stop_event: asyncio.Event | None = None,
    ) -> list[int] | None:
        for attempt in range(1, self.settings.max_retry_attempts + 1):
            processing_marked = False
            while True:
                try:
                    with timed_stage("account_wait"):
                        if stop_event is None:
                            await self.rate_limiter.wait()
                        else:
                            await self.rate_limiter.wait(stop_event)
                    allowance = await reserve_delivery(
                        self.database,
                        task.id,
                        batch_key(batch),
                        getattr(self.settings, "admin_user_ids", frozenset()),
                    )
                    if not allowance.allowed:
                        raise AuthorizationDeliveryDenied(allowance.reason)
                    if not durable_delivery and not processing_marked:
                        async with self.database.session() as session:
                            await ProcessingRepository(session).mark_processing(batch)
                        processing_marked = True
                    if stop_event is not None and stop_event.is_set():
                        raise DeliveryPaused("已在发送前安全停止")
                    with timed_stage("send"):
                        target_ids = await self.gateway.send_batch(task.target_chat_id, transformed)
                    if len(target_ids) != len(transformed.messages):
                        mismatch = DeliveryInvariantError(
                            "target member count mismatch: "
                            f"expected={len(transformed.messages)} actual={len(target_ids)} "
                            f"received_target_ids={target_ids}"
                        )
                        # The gateway has crossed the send boundary. A partial or empty
                        # receipt cannot prove that nothing was delivered to Telegram.
                        raise AmbiguousDeliveryError(
                            f"DeliveryInvariantError: {mismatch}; "
                            "目标发送回执不完整，禁止自动重发，请先核对目标频道"
                        ) from mismatch
                    if not durable_delivery:
                        async with self.database.session() as session:
                            await ProcessingRepository(session).mark_success(batch, target_ids)
                    await log.ainfo(
                        "batch_success",
                        task_id=task.id,
                        source_ids=[item.message_id for item in batch.messages],
                        target_ids=target_ids,
                    )
                    return target_ids
                except (AuthorizationDeliveryDenied, DeliveryPaused):
                    raise
                except FloodWait as exc:
                    # Server-mandated waiting is not a failed attempt. Stay in this inner loop.
                    await log.awarning("flood_wait", task_id=task.id, seconds=exc.seconds)
                    await self.rate_limiter.flood_wait(exc.seconds)
                    with timed_stage("telegram_wait"):
                        await wait_or_stop(exc.seconds + 1, stop_event)
                    continue
                except DeliveryInvariantError as exc:
                    await self._final_failure(task.id, batch, exc)
                    return None
                except AmbiguousDeliveryError as exc:
                    await self._final_failure(task.id, batch, exc)
                    raise
                except (OSError, TimeoutError) as exc:
                    # Retrying a send without its receipt can duplicate an accepted post.
                    ambiguous_error = AmbiguousDeliveryError(
                        f"发送结果不明，禁止自动重发，请先核对目标频道：{type(exc).__name__}"
                    )
                    await self._final_failure(task.id, batch, ambiguous_error)
                    raise ambiguous_error from exc
                except Exception as exc:
                    if attempt >= self.settings.max_retry_attempts:
                        await self._final_failure(task.id, batch, exc)
                        return None

                    delay = min(
                        self.settings.retry_max_seconds,
                        self.settings.retry_base_seconds * (2 ** (attempt - 1)),
                    )
                    delay += random.uniform(0, delay * 0.2)
                    await log.awarning(
                        "batch_retry",
                        task_id=task.id,
                        attempt=attempt,
                        delay=delay,
                        error=type(exc).__name__,
                    )
                    with timed_stage("retry_wait"):
                        await wait_or_stop(delay, stop_event)
                    break
        return None

    async def _final_failure(self, task_id: int, batch: MessageBatch, error: Exception) -> None:
        detail = f"{type(error).__name__}: {error}"
        async with self.database.session() as session:
            await ProcessingRepository(session).mark_failed(
                batch,
                error_code=type(error).__name__,
                error_detail=detail,
                retry_after_seconds=None,
            )
        try:
            await self.notifier.failure(task_id, batch, detail)
        except Exception as notify_exc:
            await log.aerror("failure_notification_failed", error=type(notify_exc).__name__)
        await log.aerror(
            "batch_failed",
            task_id=task_id,
            source_ids=[item.message_id for item in batch.messages],
            error=detail,
        )

    async def _detect(
        self, task_id: int, batch: MessageBatch, rules: dict[str, list[str]]
    ) -> list[DetectionHit]:
        hits: list[DetectionHit] = []
        if not rules:
            return hits
        for message in batch.messages:
            if message.media is None or not (message.media.mime_type or "").startswith("image/"):
                continue
            try:
                image_bytes = await self.gateway.read_media_bytes(message)
                hits.extend(await self.pipeline.inspect(message, image_bytes, rules))
            except Exception as exc:
                # Detector failure is observable but does not block the required normal relay.
                await log.aerror(
                    "image_detection_failed",
                    task_id=task_id,
                    source_message_id=message.message_id,
                    error=f"{type(exc).__name__}: {exc}",
                )
        return hits

    async def _save_hits(self, task_id: int, batch: MessageBatch, hits: list[DetectionHit]) -> None:
        async with self.database.session() as session:
            session.add_all(
                DetectionEvent(
                    task_id=task_id,
                    source_chat_id=batch.source_chat_id,
                    source_message_id=hit.message_id,
                    grouped_id=batch.grouped_id,
                    detector=hit.detector,
                    rule=hit.rule,
                    detail=hit.detail,
                )
                for hit in hits
            )

    async def _record_album(self, batch: MessageBatch) -> None:
        if batch.grouped_id is None:
            return
        member_ids = sorted(message.message_id for message in batch.messages)
        async with self.database.session() as session:
            row = await session.scalar(
                select(Album).where(
                    Album.task_id == batch.task_id,
                    Album.source_chat_id == batch.source_chat_id,
                    Album.grouped_id == batch.grouped_id,
                )
            )
            if row is None:
                session.add(
                    Album(
                        task_id=batch.task_id,
                        source_chat_id=batch.source_chat_id,
                        grouped_id=batch.grouped_id,
                        member_message_ids=member_ids,
                        first_message_id=member_ids[0],
                        last_message_id=member_ids[-1],
                        member_count=len(member_ids),
                        complete=len(member_ids) > 1,
                    )
                )
            else:
                merged = sorted(set(row.member_message_ids).union(member_ids))
                row.member_message_ids = merged
                row.first_message_id = merged[0]
                row.last_message_id = merged[-1]
                row.member_count = len(merged)
                row.complete = len(merged) > 1
