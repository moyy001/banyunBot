from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import cast

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation

from relay.account_pool import AccountStore, MultiAccountGateway, WebAccountLoginService
from relay.admin_web import AdminWebService
from relay.batching import BatchAssembler
from relay.bot_login import BotLoginCoordinator
from relay.bot_menu import BotMenuService
from relay.bot_ui import build_router
from relay.config import get_settings
from relay.contracts import Detector, TelegramGateway
from relay.db import Database
from relay.detectors import DetectionPipeline, LogoDetector, OcrDetector, QrDetector
from relay.domain import NotificationMode
from relay.fsm_storage import SqlAlchemyFsmStorage
from relay.image_api import ApiOcrDetector, ImageApiService
from relay.locks import LockRegistry
from relay.logging import configure_logging
from relay.maintenance import MaintenanceService
from relay.notifier import BotNotifier
from relay.ops_alerts import OpsAlerts
from relay.processing import BatchProcessor
from relay.rate_limit import AccountRateLimiter
from relay.reconciliation import RelayReconciler
from relay.runtime_health import RuntimeHealth, guarded
from relay.startup import StartupChecker
from relay.supervisor import RelaySupervisor
from relay.telegram_gateway import TelethonGateway


async def run() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    # The tmp directory is a Docker volume, so a previous heartbeat can survive a restart.
    # Remove it before any startup checks; only the live maintenance loop may recreate it.
    settings.health_file.unlink(missing_ok=True)
    database = Database(settings)
    primary_fields = (
        settings.telegram_api_id > 0,
        bool(settings.telegram_api_hash.get_secret_value()),
        bool(settings.telegram_user_session.get_secret_value()),
    )
    if primary_fields[0] != primary_fields[1] or (primary_fields[2] and not all(primary_fields)):
        raise RuntimeError(
            "TELEGRAM_API_ID and TELEGRAM_API_HASH must be configured together; "
            "TELEGRAM_USER_SESSION requires both"
        )
    primary_gateway = TelethonGateway(settings) if all(primary_fields) else None
    account_store = AccountStore(settings.account_store_path)
    account_pool = MultiAccountGateway(
        primary_gateway,
        account_store,
        assignment_ttl_seconds=settings.account_assignment_ttl_seconds,
    )
    gateway = cast(TelegramGateway, account_pool)
    account_login = WebAccountLoginService(account_pool)
    bot = Bot(settings.telegram_bot_token.get_secret_value())
    bot_menu = BotMenuService(settings.account_store_path.parent / "bot-menu.json", bot, database)
    bot_login = BotLoginCoordinator(settings, account_login, bot_menu)
    bot.session.middleware(bot_menu.middleware)
    notifier = BotNotifier(
        bot,
        database,
        private_user_ids=tuple(settings.admin_user_ids),
        default_mode=NotificationMode(settings.default_notification_mode),
        channel_id=settings.default_notification_channel_id,
    )
    reconciler = RelayReconciler(
        database,
        gateway,
        notifier,
        max_messages=settings.reconciliation_max_messages,
    )
    locks = LockRegistry()

    detectors: list[Detector] = []
    image_api = ImageApiService(database, settings)
    detectors.append(
        ApiOcrDetector(
            image_api, OcrDetector(settings.tesseract_lang) if settings.ocr_enabled else None
        )
    )
    if settings.qr_enabled:
        detectors.append(QrDetector())
    if settings.logo_enabled:
        detectors.append(LogoDetector())
    pipeline = DetectionPipeline(detectors)
    rate_limiter = AccountRateLimiter(settings.global_send_min_interval_seconds)
    processor = BatchProcessor(
        database,
        gateway,
        notifier,
        pipeline,
        settings,
        rate_limiter=rate_limiter,
        image_api=image_api,
    )
    assembler = BatchAssembler(
        gateway,
        notifier,
        locks,
        settle_ms=settings.album_settle_ms,
        recheck_ms=settings.album_recheck_ms,
    )
    supervisor = RelaySupervisor(
        database,
        gateway,
        processor,
        assembler,
        locks,
        notifier,
        reconciler,
        max_task_concurrency=settings.max_task_concurrency,
        history_prefetch_batches=settings.history_prefetch_batches,
        snapshot_root=settings.media_snapshot_dir,
        gap_scan_interval_seconds=settings.gap_scan_interval_seconds,
        max_media_bytes=settings.max_media_bytes,
        max_task_snapshot_bytes=settings.max_task_snapshot_bytes,
        max_total_snapshot_bytes=settings.max_total_snapshot_bytes,
        min_free_disk_bytes=settings.snapshot_min_free_bytes,
        max_concurrent_downloads=settings.snapshot_download_concurrency,
    )
    admin_web = AdminWebService(
        database,
        supervisor,
        reconciler,
        gateway,
        account_login,
        enabled=settings.admin_web_enabled,
        host=settings.admin_web_host,
        port=settings.admin_web_port,
        token=settings.admin_web_token.get_secret_value(),
        cookie_secure=settings.admin_web_cookie_secure,
        settings=settings,
        bot_probe=bot.get_me,
        bot_menu=bot_menu,
    )
    bot_menu.supervisor = supervisor
    storage = SqlAlchemyFsmStorage(database)
    dispatcher = Dispatcher(storage=storage, events_isolation=SimpleEventIsolation())
    dispatcher.include_router(
        build_router(
            settings,
            database,
            gateway,
            supervisor,
            notifier,
            reconciler,
            bot_menu,
            account_login,
            bot_login,
        )
    )

    maintenance = MaintenanceService(database, settings)
    health = RuntimeHealth(settings.health_file)
    maintenance_task: asyncio.Task[None] | None = None
    polling_task: asyncio.Task[None] | None = None
    menu_task: asyncio.Task[None] | None = None
    ops_alert_task: asyncio.Task[None] | None = None

    async def send_ops_alert(recipient: int, text: str) -> None:
        await bot.send_message(recipient, text, parse_mode=None)

    try:
        health.start()
        await database.acquire_instance_lock()
        await notifier.start()
        await account_pool.connect()
        await admin_web.start()
        if settings.ops_alert_admin_id is not None:
            alerts = OpsAlerts(database, settings, account_pool.ops_reader_health, send_ops_alert)
            ops_alert_task = asyncio.create_task(alerts.run(), name="relay-ops-alerts")
        await bot_menu.synchronize(settings.admin_user_ids)
        menu_task = asyncio.create_task(bot_menu.run(), name="relay-bot-menu-sync")
        polling_task = asyncio.create_task(
            dispatcher.start_polling(
                bot, allowed_updates=dispatcher.resolve_used_update_types(), handle_signals=False
            ),
            name="relay-admin-bot",
        )
        health.components.update(bot_polling=polling_task, bot_menu=menu_task)
        if health.task is not None:
            health.components["health_publisher"] = health.task
        if not account_pool.has_reader:
            health.state = "waiting_account"
            health.publish()
            await guarded(account_pool.wait_until_ready(), health.components)
        health.state = "initializing"
        health.publish()
        await guarded(StartupChecker(settings, database, gateway).run(), health.components)
        await maintenance.startup_recover()
        await supervisor.start()
        maintenance_task = asyncio.create_task(maintenance.run(), name="relay-maintenance")
        health.components["maintenance"] = maintenance_task
        health.readiness_checks["maintenance"] = lambda: (
            maintenance.last_error is None
            and (
                datetime.now(UTC) - (maintenance.last_success_at or health.started_at)
            ).total_seconds()
            <= settings.maintenance_interval_seconds * 3
        )
        health.state = "ready"
        health.publish()
        await guarded(asyncio.Future(), health.components)
    finally:
        await health.close()
        if ops_alert_task is not None:
            ops_alert_task.cancel()
            await asyncio.gather(ops_alert_task, return_exceptions=True)
        if menu_task is not None:
            menu_task.cancel()
            await asyncio.gather(menu_task, return_exceptions=True)
        if polling_task is not None:
            polling_task.cancel()
            await asyncio.gather(polling_task, return_exceptions=True)
        if maintenance_task is not None:
            maintenance_task.cancel()
            await asyncio.gather(maintenance_task, return_exceptions=True)
        await admin_web.stop()
        await bot_login.close()
        await account_login.close()
        await supervisor.stop()
        await notifier.close()
        await gateway.disconnect()
        await bot.session.close()
        await storage.close()
        await database.close()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
