from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog
from sqlalchemy import delete, select, update

from relay.config import Settings
from relay.db import Database
from relay.domain import BatchStatus
from relay.image_api import cleanup_image_api_cache
from relay.models import AuditLog, BotConversation, DetectionEvent, RelayAuditRun, RelayBatch
from relay.repositories import MaintenanceRepository, ProcessingRepository, affected_rows
from relay.snapshot_storage import snapshot_storage

log = structlog.get_logger()


class MaintenanceService:
    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings
        self.last_success_at: datetime | None = None
        self.last_error: str | None = None

    async def startup_recover(self) -> int:
        cutoff = datetime.now(UTC) - timedelta(minutes=self.settings.stale_processing_minutes)
        async with self.database.session() as session:
            recovered = await ProcessingRepository(session).recover_stale(cutoff)
        if recovered:
            await log.awarning("stale_processing_recovered", count=recovered)
        return recovered

    async def run(self) -> None:
        while True:
            try:
                await self._cycle()
                self.last_error = None
                self.last_success_at = datetime.now(UTC)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = type(exc).__name__
                await log.aerror(
                    "maintenance_cycle_failed",
                    error=f"{type(exc).__name__}: {exc}",
                )
            await asyncio.sleep(self.settings.maintenance_interval_seconds)

    async def _cycle(self) -> None:
        now = datetime.now(UTC)
        log_cutoff = now - timedelta(days=self.settings.log_retention_days)
        snapshot_cutoff = now - timedelta(days=self.settings.snapshot_retention_days)
        async with self.database.session() as session:
            purged_logs = await MaintenanceRepository(session).purge_logs(log_cutoff)
            purged_audits = affected_rows(
                await session.execute(
                    delete(RelayAuditRun).where(RelayAuditRun.completed_at < log_cutoff)
                )
            )
            purged_detections = affected_rows(
                await session.execute(
                    delete(DetectionEvent).where(DetectionEvent.created_at < log_cutoff)
                )
            )
            purged_admin_audit = affected_rows(
                await session.execute(delete(AuditLog).where(AuditLog.created_at < log_cutoff))
            )
            expired_fsm = await session.execute(
                delete(BotConversation).where(BotConversation.expires_at < now)
            )
            purged_fsm = affected_rows(expired_fsm)
        purged_snapshots = await self._purge_expired_snapshots(snapshot_cutoff, now)
        await asyncio.to_thread(
            cleanup_image_api_cache, self.settings.media_snapshot_dir, snapshot_cutoff
        )
        self.settings.health_file.parent.mkdir(parents=True, exist_ok=True)
        self.settings.health_file.touch()
        if any(
            (
                purged_logs,
                purged_fsm,
                purged_audits,
                purged_detections,
                purged_admin_audit,
                purged_snapshots,
            )
        ):
            await log.ainfo(
                "maintenance_cleanup",
                purged_logs=purged_logs,
                purged_fsm=purged_fsm,
                purged_audits=purged_audits,
                purged_detections=purged_detections,
                purged_admin_audit=purged_admin_audit,
                purged_snapshots=purged_snapshots,
            )

    async def _purge_expired_snapshots(self, cutoff: datetime, now: datetime) -> int:
        """Bound memory and work per cycle; checkpoint only after disk cleanup succeeds."""
        purged = 0
        cursor = 0
        for _ in range(5):  # At most 1,000 records, 200 JSON payloads in memory at once.
            async with self.database.session() as session:
                rows = list(
                    (
                        await session.execute(
                            select(RelayBatch.id, RelayBatch.payload, RelayBatch.delivered_payload)
                            .where(
                                RelayBatch.id > cursor,
                                RelayBatch.snapshots_purged_at.is_(None),
                                RelayBatch.status.in_([BatchStatus.SUCCESS, BatchStatus.SKIPPED]),
                                RelayBatch.completed_at < cutoff,
                            )
                            .order_by(RelayBatch.id)
                            .limit(200)
                        )
                    ).all()
                )
            if not rows:
                break
            purged += await asyncio.to_thread(
                self._purge_snapshot_files,
                [(row.id, row.payload + (row.delivered_payload or [])) for row in rows],
                self.settings.media_snapshot_dir,
            )
            ids = [row.id for row in rows]
            async with self.database.session() as session:
                await session.execute(
                    update(RelayBatch)
                    .where(
                        RelayBatch.id.in_(ids),
                        RelayBatch.status.in_([BatchStatus.SUCCESS, BatchStatus.SKIPPED]),
                        RelayBatch.completed_at < cutoff,
                        RelayBatch.snapshots_purged_at.is_(None),
                    )
                    .values(snapshots_purged_at=now)
                )
            cursor = ids[-1]
        return purged

    @staticmethod
    def _purge_snapshot_files(
        rows: list[tuple[int, list[dict[str, object]]]], snapshot_root: Path
    ) -> int:
        root = snapshot_root.resolve()
        store = snapshot_storage(root)
        purged = 0
        for _, payload in rows:
            for item in payload:
                media = item.get("media")
                if not isinstance(media, dict) or media.get("kind") != "snapshot":
                    continue
                candidate = Path(str(media.get("path", ""))).resolve()
                if candidate == root or root not in candidate.parents:
                    continue
                try:
                    deleted = store.purge(candidate)
                except FileNotFoundError:
                    continue
                except ValueError:
                    continue
                if not deleted:
                    if candidate.exists():
                        # A live reservation can defer deletion. Do not checkpoint
                        # the batch as purged while its file still needs cleanup.
                        raise OSError("snapshot cleanup deferred by an active reservation")
                    continue
                purged += 1
                parent = candidate.parent
                while parent != root and root in parent.parents:
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
        return purged
