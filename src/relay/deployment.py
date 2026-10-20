from __future__ import annotations

from sqlalchemy import select, update

from relay.config import Settings
from relay.db import Database
from relay.domain import TaskStatus
from relay.models import AuditLog, RelayTask


async def pause_for_upgrade(settings: Settings) -> list[int]:
    """Offline fence: requires the old process's instance lock to be released."""
    database = Database(settings)
    try:
        await database.acquire_instance_lock()
        async with database.session() as session:
            ids = list(
                await session.scalars(
                    select(RelayTask.id)
                    .where(
                        RelayTask.paused.is_(False),
                        RelayTask.status.in_(
                            [TaskStatus.BACKFILLING, TaskStatus.CATCHING_UP, TaskStatus.RUNNING]
                        ),
                    )
                    .order_by(RelayTask.id)
                )
            )
            if ids:
                await session.execute(
                    update(RelayTask)
                    .where(RelayTask.id.in_(ids))
                    .values(paused=True, status=TaskStatus.PAUSED)
                )
                session.add(
                    AuditLog(
                        admin_user_id=0,
                        action="deployment.pause_all",
                        object_type="deployment",
                        object_id="upgrade",
                        after={"task_ids": ids, "manual_resume_required": True},
                    )
                )
        return ids
    finally:
        await database.close()
