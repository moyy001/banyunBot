from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import relay.main as entry
from relay.config import Settings
from relay.runtime_health import RuntimeHealth, read_health


@pytest.fixture
def application(monkeypatch, tmp_path):
    settings = Settings(
        _env_file=None,
        telegram_bot_token="123456:TEST_TOKEN",
        database_url="sqlite+aiosqlite:///:memory:",
        health_file=tmp_path / "healthy",
        account_store_path=tmp_path / "accounts.json",
        qr_enabled=False,
    )
    reader, crash = asyncio.Event(), asyncio.Event()

    async def forever(*args, **kwargs):
        await asyncio.Event().wait()

    pool = SimpleNamespace(
        has_reader=False,
        reader_ready=True,
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        check_reader_readiness=AsyncMock(),
        monitor_reader_readiness=forever,
    )

    async def wait_reader():
        await reader.wait()
        pool.has_reader = True

    pool.wait_until_ready = wait_reader

    async def polling(*args, **kwargs):
        await crash.wait()
        raise RuntimeError("synthetic polling failure")

    database = SimpleNamespace(acquire_instance_lock=AsyncMock(), close=AsyncMock())
    admin = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
    supervisor = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
    menu = SimpleNamespace(middleware=Mock(), synchronize=AsyncMock(), run=forever)
    notifier = SimpleNamespace(start=AsyncMock(), close=AsyncMock())
    closeable = SimpleNamespace(close=AsyncMock())
    bot = SimpleNamespace(
        session=SimpleNamespace(middleware=Mock(), close=AsyncMock()), get_me=AsyncMock()
    )
    dispatcher = SimpleNamespace(
        include_router=Mock(), resolve_used_update_types=lambda: [], start_polling=polling
    )
    maintenance = SimpleNamespace(
        startup_recover=AsyncMock(), run=forever, last_error=None, last_success_at=datetime.now(UTC)
    )
    replacements = {
        "Database": database,
        "AccountStore": object(),
        "MultiAccountGateway": pool,
        "WebAccountLoginService": closeable,
        "Bot": bot,
        "BotMenuService": menu,
        "BotLoginCoordinator": closeable,
        "BotNotifier": notifier,
        "RelaySupervisor": supervisor,
        "AdminWebService": admin,
        "Dispatcher": dispatcher,
        "SqlAlchemyFsmStorage": closeable,
        "MaintenanceService": maintenance,
        "StartupChecker": SimpleNamespace(run=AsyncMock()),
    }
    for name, instance in replacements.items():
        monkeypatch.setattr(entry, name, lambda *args, _instance=instance, **kwargs: _instance)
    monkeypatch.setattr(entry, "get_settings", lambda: settings)
    monkeypatch.setattr(entry, "configure_logging", lambda _: None)
    monkeypatch.setattr(entry, "build_router", lambda *args: object())
    monkeypatch.setattr(entry, "RuntimeHealth", lambda path: RuntimeHealth(path, interval=0.005))
    return SimpleNamespace(
        settings=settings,
        reader=reader,
        pool=pool,
        crash=crash,
        admin=admin,
        supervisor=supervisor,
        database=database,
    )


async def wait_state(application, job, state):
    for _ in range(200):
        value = read_health(application.settings.health_file, 1)
        if value.get("state") == state:
            return value
        if job.done():
            await job
        await asyncio.sleep(0.005)
    pytest.fail("startup state did not reach " + state)


async def test_real_entry_control_flow_waits_for_reader_then_becomes_ready(application):
    app = application
    job = asyncio.create_task(entry.run())
    try:
        waiting = await wait_state(app, job, "waiting_account")
        assert waiting["live"] and not waiting["ready"]
        app.admin.start.assert_awaited_once()
        app.supervisor.start.assert_not_awaited()
        await asyncio.sleep(0.02)
        assert read_health(app.settings.health_file, 1)["updated_at"] != waiting["updated_at"]
        app.reader.set()
        ready = await wait_state(app, job, "ready")
        assert ready["ready"] and ready["live"]
        app.supervisor.start.assert_awaited_once()
        app.pool.check_reader_readiness.assert_awaited_once()
        app.pool.reader_ready = False
        degraded = await wait_state(app, job, "degraded")
        assert degraded["live"] and not degraded["ready"]
        assert degraded["readiness_checks"]["reader"] is False
        app.pool.reader_ready = True
        assert (await wait_state(app, job, "ready"))["ready"]
        app.crash.set()
        with pytest.raises(RuntimeError, match="critical component exited"):
            await asyncio.wait_for(job, 1)
        app.database.close.assert_awaited_once()
    finally:
        if not job.done():
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)


async def test_critical_polling_failure_is_observed_even_before_account_login(application):
    app = application
    job = asyncio.create_task(entry.run())
    try:
        await wait_state(app, job, "waiting_account")
        app.crash.set()
        with pytest.raises(RuntimeError, match="bot_polling"):
            await asyncio.wait_for(job, 1)
        assert not read_health(app.settings.health_file, 1)["live"]
        app.supervisor.start.assert_not_awaited()
        app.admin.stop.assert_awaited_once()
    finally:
        if not job.done():
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
