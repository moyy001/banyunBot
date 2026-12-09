"""Optional operator-only watchdog. Never changes a task, queue, or account."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import case, or_, select
from sqlalchemy.orm import aliased

from relay.config import Settings
from relay.db import Database
from relay.domain import BatchPhase, BatchStatus, HistoryPacingMode, TaskPhase, TaskStatus
from relay.models import RelayBatch, RelayTask, RunLog
from relay.queueing import TERMINAL_BATCH_STATUSES

log = structlog.get_logger()
_ACTIVE_TASK_STATES = (TaskStatus.RUNNING, TaskStatus.BACKFILLING, TaskStatus.CATCHING_UP)
_MAX_SAMPLE = 50
_MAX_SEND = 8
_COOLDOWN = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class Incident:
    event: str
    text: str
    task_id: int | None = None
    batch_id: int | None = None


class OpsAlerts:
    def __init__(
        self,
        database: Database,
        settings: Settings,
        account_health: Callable[[], Awaitable[str]],
        send: Callable[[int, str], Awaitable[None]],
    ) -> None:
        self.database = database
        self.settings = settings
        self.account_health = account_health
        self.send = send
        self._last_account_state: str | None = None

    async def run(self) -> None:
        while True:
            try:
                await self.check_once()
            except Exception as exc:
                await log.awarning("ops_alert_check_failed", error=type(exc).__name__)
            await asyncio.sleep(60)

    async def check_once(self, now: datetime | None = None) -> int:
        recipient = self.settings.ops_alert_admin_id
        if recipient is None:
            return 0
        # Never route operating alerts to task notification groups or channels.
        if recipient <= 0 or recipient not in self.settings.admin_user_ids:
            await log.awarning("ops_alert_admin_not_allowlisted")
            return 0
        now = now or datetime.now(UTC)
        incidents = await self._incidents(now)
        selected: list[Incident] = []
        # Reserve the contact attempt before the network call. If its result is ambiguous,
        # a restart cannot immediately resend the same notification.
        async with self.database.session() as session:
            for item in incidents:
                if len(selected) == _MAX_SEND:
                    break
                recent = select(RunLog.id).where(
                    RunLog.task_id == item.task_id,
                    RunLog.event == item.event,
                    RunLog.created_at > now - _COOLDOWN,
                )
                if item.batch_id is not None:
                    recent = recent.where(RunLog.detail["batch_id"].as_integer() == item.batch_id)
                if await session.scalar(recent.limit(1)) is not None:
                    continue
                selected.append(item)
                session.add(
                    RunLog(
                        task_id=item.task_id,
                        level="warning",
                        event=item.event,
                        detail={"batch_id": item.batch_id},
                        created_at=now,
                    )
                )
        if not selected:
            return 0
        try:
            async with asyncio.timeout(12):
                await self.send(
                    recipient, "搬运运维告警\n\n" + "\n\n".join(x.text for x in selected)
                )
        except Exception as exc:
            await log.awarning("ops_alert_send_unconfirmed", error=type(exc).__name__)
            return 0
        return len(selected)

    async def _incidents(self, now: datetime) -> list[Incident]:
        active = (RelayTask.paused.is_(False), RelayTask.status.in_(_ACTIVE_TASK_STATES))
        cutoff = now - timedelta(minutes=self.settings.ops_alert_queue_minutes)
        candidate = aliased(RelayBatch)
        head = (
            select(candidate.id)
            .where(
                candidate.task_id == RelayTask.id, candidate.status.not_in(TERMINAL_BATCH_STATUSES)
            )
            .order_by(candidate.source_first_message_id, candidate.id)
            .limit(1)
            .correlate(RelayTask)
            .scalar_subquery()
        )
        event = case(
            (RelayBatch.status == BatchStatus.AMBIGUOUS, "ops_alert_ambiguous"),
            else_="ops_alert_queue",
        )
        contacted = (
            select(RunLog.id)
            .where(
                RunLog.task_id == RelayTask.id,
                RunLog.event == event,
                RunLog.created_at > now - _COOLDOWN,
                RunLog.detail["batch_id"].as_integer() == RelayBatch.id,
            )
            .correlate(RelayTask, RelayBatch)
            .exists()
        )
        async with self.database.session() as session:
            has_active = await session.scalar(select(RelayTask.id).where(*active).limit(1))
            rows = (
                await session.execute(
                    select(
                        RelayTask.id,
                        RelayTask.source_title,
                        RelayTask.target_title,
                        RelayBatch.id,
                        RelayBatch.status,
                        RelayBatch.source_first_message_id,
                        RelayBatch.source_last_message_id,
                    )
                    .join(RelayBatch, RelayBatch.id == head)
                    .where(
                        *active,
                        ~contacted,
                        or_(
                            RelayBatch.status == BatchStatus.AMBIGUOUS,
                            (RelayBatch.status == BatchStatus.QUEUED)
                            & or_(
                                RelayBatch.due_at <= cutoff,
                                RelayBatch.due_at.is_(None)
                                & (RelayBatch.created_at <= cutoff)
                                & (RelayBatch.phase == BatchPhase.LIVE)
                                & (RelayTask.phase == TaskPhase.LIVE)
                                & (RelayTask.live_pacing_mode == HistoryPacingMode.IMMEDIATE),
                            ),
                            (RelayBatch.status == BatchStatus.SENDING)
                            & (RelayBatch.sending_started_at <= cutoff),
                        ),
                    )
                    .order_by(
                        case((RelayBatch.status == BatchStatus.AMBIGUOUS, 0), else_=1),
                        RelayTask.id,
                    )
                    .limit(_MAX_SAMPLE)
                )
            ).all()
        incidents: list[Incident] = []
        state = await self.account_health() if has_active is not None else None
        account_labels = {
            "missing": "主读取账号未连接",
            "invalid_session": "主读取账号会话已失效",
            "frozen": "主读取账号不可用",
            "offline": "主读取账号持续断开",
        }
        if state is not None and state in account_labels and self._last_account_state == state:
            incidents.append(
                Incident("ops_alert_reader", f"{account_labels[state]}：到「搬运账号」检查连接。")
            )
        self._last_account_state = state
        for task, source, target, batch, status, first, last in rows:
            context = (
                f"任务 #{task} · {source[:50]} → {target[:50]}\n"
                f"批次 #{batch} · 来源帖 {first}–{last}"
            )
            if status == BatchStatus.AMBIGUOUS:
                incidents.append(
                    Incident(
                        "ops_alert_ambiguous",
                        "发送结果不明\n" + context + "\n先核对目标频道，不要直接补搬。",
                        task,
                        batch,
                    )
                )
            else:
                incidents.append(
                    Incident(
                        "ops_alert_queue",
                        f"队首已等待至少 {self.settings.ops_alert_queue_minutes} 分钟\n"
                        + context
                        + "\n查看「投递延迟」判断是处理、限流还是其他等待。",
                        task,
                        batch,
                    )
                )
        return incidents
