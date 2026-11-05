from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_admin_web import client_for, create_task, csrf_token, login
from test_admin_web import database as _database_fixture
from test_bot_menu import RecordingMenuBot

import relay.admin_web as admin_web_module
import relay.bot_menu as bot_menu_module
from relay.bot_menu import BotMenuService, default_markup
from relay.bot_ui import task_card
from relay.domain import BatchStatus, TaskStatus
from relay.models import AuditLog, RelayBatch, RelayTask

database = _database_fixture


class HangingMenu:
    def __init__(self):
        self.calls = 0
        self.release = asyncio.Event()

    async def synchronize(self, *args, **kwargs):
        self.calls += 1
        await self.release.wait()
        return {}


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["pause", "resume", "retry"])
async def test_control_commits_audit_and_invalidates_overview_without_waiting_for_menu(
    database, monkeypatch, action
):
    task = await create_task(database)
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        stored.paused = action != "pause"
        stored.status = TaskStatus.PAUSED if stored.paused else TaskStatus.RUNNING
        if action == "retry":
            batch = await session.scalar(select(RelayBatch).where(RelayBatch.task_id == task.id))
            batch.status = BatchStatus.FAILED
            batch.target_message_ids = []

    overview_calls = []
    original_overview = admin_web_module._overview_payload

    async def overview(*args, **kwargs):
        overview_calls.append(True)
        return await original_overview(*args, **kwargs)

    monkeypatch.setattr(admin_web_module, "_overview_payload", overview)
    # Freeze only this module's clock: a second overview cannot pass by TTL expiry.
    monkeypatch.setattr(admin_web_module, "time", SimpleNamespace(monotonic=lambda: 100.0))
    menu = HangingMenu()
    client = await client_for(database, bot_menu=menu)
    try:
        await login(client)
        headers = {"X-Relay-CSRF": await csrf_token(client)}
        assert (await client.get("/admin/api/overview")).status == 200
        assert len(overview_calls) == 1
        response = await asyncio.wait_for(
            client.post(f"/admin/api/tasks/{task.id}/{action}", json={}, headers=headers),
            timeout=2,
        )
        assert response.status == 200
        result = await response.json()
        assert result["ok"] is True
        assert result["bot_sync"] == {"pending": True}
        # Retrying requeues batches; only explicit resume changes paused state.
        expected_paused = action != "resume"
        assert result["task"]["paused"] is expected_paused
        if action == "retry":
            assert result["retry_count"] == 1
        # Neither the HTTP handler nor an untracked spawned task calls Telegram.
        await asyncio.sleep(0)
        assert menu.calls == 0
        async with database.session() as session:
            stored = await session.get(RelayTask, task.id)
            assert stored.paused is expected_paused
            audit = await session.scalar(select(AuditLog).where(AuditLog.action == f"web.{action}"))
            assert audit is not None
            assert audit.before["paused"] is (action != "pause")
            assert audit.after["paused"] is expected_paused
            if action == "retry":
                batch = await session.scalar(
                    select(RelayBatch).where(RelayBatch.task_id == task.id)
                )
                assert batch.status == BatchStatus.QUEUED
        assert (await client.get("/admin/api/overview")).status == 200
        assert len(overview_calls) == 2
    finally:
        menu.release.set()
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["pause", "resume"])
async def test_periodic_menu_run_refreshes_committed_task_control_card(
    database, tmp_path, monkeypatch, action
):
    task = await create_task(database)
    async with database.session() as session:
        stored = await session.get(RelayTask, task.id)
        stored.paused = action == "resume"
        stored.status = TaskStatus.PAUSED if stored.paused else TaskStatus.RUNNING

    service = BotMenuService(tmp_path / "menu.json", database=database, sync_interval=0)
    bot = RecordingMenuBot(service)
    service.bot = bot
    card = await task_card(database, task.id)
    assert card is not None
    text, stored = card
    await bot.send_message(
        123, text, reply_markup=default_markup("task", task.id, paused=stored.paused)
    )
    bot.requests.clear()
    client = await client_for(database, bot_menu=service)
    try:
        await login(client)
        response = await client.post(
            f"/admin/api/tasks/{task.id}/{action}",
            headers={"X-Relay-CSRF": await csrf_token(client)},
        )
        assert response.status == 200
        assert (await response.json())["bot_sync"] == {"pending": True}
        assert bot.requests == []

        intervals = []

        async def one_tick(delay):
            intervals.append(delay)
            if len(intervals) == 2:
                raise asyncio.CancelledError

        # Exercise the real loop and real task-card renderer without waiting 30 s.
        monkeypatch.setattr(bot_menu_module, "asyncio", SimpleNamespace(sleep=one_tick))
        with pytest.raises(asyncio.CancelledError):
            await service.run()
        assert intervals == [30, 30]
        assert len(bot.requests) == 1
        expected = await task_card(database, task.id)
        assert expected is not None
        assert bot.requests[0].text == expected[0]
        callbacks = [
            button.callback_data
            for row in bot.requests[0].reply_markup.inline_keyboard
            for button in row
        ]
        expected_control = "resume_confirm" if action == "pause" else "pause_confirm"
        assert f"task:{expected_control}:{task.id}" in callbacks
    finally:
        await client.close()
