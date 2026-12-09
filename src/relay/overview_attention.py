"""Bounded, read-only attention summary for the operator's landing page."""

from collections.abc import Sequence

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from relay.delivery_timing import DeliveryTimings
from relay.domain import BatchStatus, TaskStatus
from relay.models import RelayBatch, RelayTask
from relay.queueing import BLOCKING_BATCH_STATUSES

_LIMIT = 5
_REASONS = ("ambiguous", "failed", "unsupported")


async def overview_attention(
    session: AsyncSession,
    timings: DeliveryTimings | None,
    recent_tasks: list[RelayTask],
    *,
    has_blockers: bool,
) -> dict[str, object]:
    # Existing aggregate counts don't tell the operator what's wrong. Pull a bounded
    # cross-task list so an old task with unconfirmed delivery isn't buried by newer IDs.
    rows: Sequence[tuple[int, str, str, int]] = ()
    if has_blockers:
        rank = func.min(
            case(
                (RelayBatch.status == BatchStatus.AMBIGUOUS, 0),
                (RelayBatch.status == BatchStatus.FAILED, 1),
                else_=2,
            )
        )
        blockers = (
            select(RelayBatch.task_id, rank.label("reason"))
            .where(RelayBatch.status.in_(BLOCKING_BATCH_STATUSES))
            .group_by(RelayBatch.task_id)
            .subquery()
        )
        rows = (
            (
                await session.execute(
                    select(
                        RelayTask.id,
                        RelayTask.source_title,
                        RelayTask.target_title,
                        blockers.c.reason,
                    )
                    .join(blockers, RelayTask.id == blockers.c.task_id)
                    .order_by(blockers.c.reason, RelayTask.id.desc())
                    .limit(_LIMIT + 1)
                )
            )
            .tuples()
            .all()
        )

    items: list[dict[str, object]] = [
        {"task_id": tid, "source": source, "target": target, "reason": _REASONS[rank]}
        for tid, source, target, rank in rows[:_LIMIT]
    ]
    seen = {row[0] for row in rows}
    limited = len(rows) > _LIMIT
    waiting = (
        {tid for (tid, _), trace in timings.active.items() if trace.stage == "telegram_wait"}
        if timings is not None
        else set()
    )
    for reason in ("task_error", "telegram_wait"):
        for task in recent_tasks:
            if task.id in seen:
                continue
            if reason == "task_error" and task.status != TaskStatus.ERROR:
                continue
            if reason == "telegram_wait" and (task.id not in waiting or task.paused):
                continue
            if len(items) == _LIMIT:
                limited = True
                break
            items.append(
                {
                    "task_id": task.id,
                    "source": task.source_title,
                    "target": task.target_title,
                    "reason": reason,
                }
            )
            seen.add(task.id)
    return {"items": items, "limited": limited}
