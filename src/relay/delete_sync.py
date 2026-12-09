"""Conservative, online-only mirroring of scoped channel deletions."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import UTC, datetime
from weakref import WeakValueDictionary

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from relay.authorization import _grant_decision
from relay.authorization_models import CommercialGrant, TaskOwnership
from relay.db import Database
from relay.domain import BatchPhase, MessageBatch, RelayMode, TaskStatus
from relay.models import RelayBatch, RelayDeleteMapping, RelayTask, RunLog

_guards: WeakValueDictionary[tuple[int, int], asyncio.Lock] = WeakValueDictionary()


def delete_guard(database: Database, task_id: int) -> asyncio.Lock:
    return _guards.setdefault((id(database), task_id), asyncio.Lock())


def aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


async def add_delete_receipts(
    session: AsyncSession,
    task: RelayTask,
    row: RelayBatch,
    delivered: MessageBatch | None,
    targets: list[int],
) -> None:
    epoch = task.delete_sync_enabled_at
    if (
        epoch is None
        or task.paused
        or delivered is None
        or row.phase != BatchPhase.LIVE
        or task.relay_mode == RelayMode.HISTORY_ONLY
        or delivered.task_id != task.id
        or delivered.source_chat_id != row.source_chat_id
        or row.source_chat_id != task.source_chat_id
        or task.target_chat_id == task.source_chat_id
        or not targets
    ):
        return
    sources = [m.message_id for m in delivered.messages]
    if (
        len(sources) != len(targets)
        or sources != row.member_message_ids
        or any(type(i) is not int or i <= 0 for i in (*sources, *targets))
        or targets != sorted(set(targets))
        or sources != sorted(set(sources))
        or any(
            m.chat_id != task.source_chat_id or aware(m.date) <= aware(epoch)
            for m in delivered.messages
        )
    ):
        return
    # If two batch shapes ever claim the same source member, there is no longer
    # a provable 1:1 mapping. Finish the send normally, but disarm that receipt.
    conflicting = list(
        await session.scalars(
            select(RelayDeleteMapping).where(
                RelayDeleteMapping.task_id == task.id,
                RelayDeleteMapping.source_chat_id == task.source_chat_id,
                RelayDeleteMapping.source_message_id.in_(sources),
            )
        )
    )
    if conflicting:
        for item in conflicting:
            if item.outcome is None:
                item.outcome = "conflict"
        session.add(
            RunLog(
                task_id=task.id,
                level="warning",
                event="source_delete_conflict",
                detail={"source": task.source_chat_id, "source_ids": sources},
            )
        )
        return
    session.add_all(
        RelayDeleteMapping(
            task_id=task.id,
            source_chat_id=task.source_chat_id,
            source_message_id=s,
            target_chat_id=task.target_chat_id,
            target_message_id=t,
            enabled_at=epoch,
            batch_id=row.id,
        )
        for s, t in zip(sources, targets, strict=True)
    )


async def mirror_channel_delete(
    database: Database,
    task_id: int,
    source: int,
    message_ids: list[int],
    remove: Callable[[int, list[int]], Awaitable[None]],
    active: Callable[[], bool],
    admins: Collection[int] = (),
) -> None:
    if (
        not active()
        or not message_ids
        or len(message_ids) > 100
        or any(type(i) is not int or i <= 0 for i in message_ids)
    ):
        return
    async with delete_guard(database, task_id), database.session() as session:
        task = await session.scalar(
            select(RelayTask).where(RelayTask.id == task_id).with_for_update()
        )
        if (
            task is None
            or task.delete_sync_enabled_at is None
            or task.paused
            or task.status
            not in {TaskStatus.RUNNING, TaskStatus.BACKFILLING, TaskStatus.CATCHING_UP}
            or task.relay_mode == RelayMode.HISTORY_ONLY
            or task.source_chat_id != source
            or task.source_chat_id == task.target_chat_id
        ):
            return
        owner = await session.get(TaskOwnership, task_id)
        if owner is not None and owner.user_id not in admins:
            grant = await session.get(CommercialGrant, owner.user_id)
            if not _grant_decision(grant).allowed:
                return
        mappings = list(
            await session.scalars(
                select(RelayDeleteMapping).where(
                    RelayDeleteMapping.task_id == task.id,
                    RelayDeleteMapping.source_chat_id == source,
                    RelayDeleteMapping.source_message_id.in_(set(message_ids)),
                    RelayDeleteMapping.target_chat_id == task.target_chat_id,
                    RelayDeleteMapping.enabled_at == task.delete_sync_enabled_at,
                    RelayDeleteMapping.outcome.is_(None),
                )
            )
        )
        if not mappings or not active():
            return
        targets = sorted({item.target_message_id for item in mappings})
        if len(targets) != len(mappings) or any(i <= 0 for i in targets):
            return
        detail: dict[str, object] = {
            "source": source,
            "source_ids": [item.source_message_id for item in mappings],
            "target": task.target_chat_id,
            "target_ids": targets,
        }
        # Keep the task lock until this bounded request returns: disabling the option
        # cannot acknowledge success while an already-authorized delete is in flight.
        outcome = "deleted"
        try:
            async with asyncio.timeout(12):
                await remove(task.target_chat_id, targets)
        except Exception as exc:
            # Unknown results are never automatically retried or masked during readback.
            outcome = "unconfirmed"
            detail["error"] = type(exc).__name__
        for item in mappings:
            item.outcome = outcome
        session.add(
            RunLog(
                task_id=task.id,
                level="info" if outcome == "deleted" else "warning",
                event="source_delete_" + outcome,
                detail=detail,
            )
        )


async def confirmed_tombstones(
    database: Database,
    task_id: int,
    batch_ids: Sequence[int],
) -> tuple[set[int], set[int]]:
    # Scope to the exact bounded audit selection, even if source ID ranges overlap.
    # Wait for an in-flight deletion to record its readback before classifying a miss.
    sources, targets = set[int](), set[int]()
    if batch_ids:
        async with delete_guard(database, task_id), database.session() as session:
            for start in range(0, len(batch_ids), 500):
                values = await session.execute(
                    select(
                        RelayDeleteMapping.source_message_id, RelayDeleteMapping.target_message_id
                    ).where(
                        RelayDeleteMapping.task_id == task_id,
                        RelayDeleteMapping.outcome == "deleted",
                        RelayDeleteMapping.batch_id.in_(batch_ids[start : start + 500]),
                    )
                )
                for source, target in values:
                    sources.add(source)
                    targets.add(target)
    return sources, targets
