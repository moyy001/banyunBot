"""Read delivery timing via the authenticated admin UI during an offline send."""
# ruff: noqa: F811 -- pytest resolves the imported drill fixture by signature.

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from test_admin_web import TOKEN, FakeReconciler, login
from test_delivery_fault_drills import Account, Ledger, drill, enqueue, scheduler  # noqa: F401

from relay.admin_web import create_admin_app
from relay.contracts import FloodWait
from relay.delivery_timing import DeliveryTimings, timed_stage
from relay.domain import BatchStatus
from relay.latency_web import latency_payload
from relay.models import RelayBatch, RelayTask
from relay.scheduler import SchedulerResult


async def test_flood_wait_is_visible_before_retry_through_authenticated_ui(drill, monkeypatch):
    database, task_id, settings = drill
    ledger = Ledger()
    sending = scheduler(database, settings, Account("fake", ledger, FloodWait(4), "ok"))
    await enqueue(database, task_id, ledger, 1, 2)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def freeze_wait(delay, stop_event):
        assert delay == 5
        entered.set()
        await resume.wait()

    async def simulated_cooldown(_seconds):
        pass

    monkeypatch.setattr("relay.processing.wait_or_stop", freeze_wait)
    monkeypatch.setattr(sending.processor.rate_limiter, "flood_wait", simulated_cooldown)
    app = create_admin_app(
        database,
        SimpleNamespace(timings=sending.timings, runtimes={}),
        FakeReconciler(),
        token=TOKEN,
    )
    api = f"/admin/api/tasks/{task_id}/latency"
    view = f"/admin/tasks/{task_id}/latency"
    async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as client:
        assert (await client.get(api)).status == 401
        assert (await client.get(view, allow_redirects=False)).status == 302
        await login(client)
        work = asyncio.create_task(sending.run_once(task_id, [], {}))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            snap = await (await client.get(api)).json()
            assert [(b["first"], b["stage"]) for b in snap["pending"]] == [
                (1, "telegram_wait"),
                (2, "behind"),
            ]
            assert "telegram_wait" in snap["pending"][0]["sample_seconds"]
            html = await (await client.get(view)).text()
            assert "Telegram 明确限流等待" in html and "等待前序批次" in html
            assert "drill:1" not in html and "payload" not in str(snap)
            assert not ledger.posts
        finally:
            resume.set()
            assert await work is SchedulerResult.SENT
        complete = await (await client.get(api)).json()
        (sent,) = complete["sent"]
        assert sent["stage"] == "success"
        assert sent["pre_send_seconds"] is not None and sent["elapsed_seconds"] < 15
        assert set(sent["sample_seconds"]) >= {
            "processing",
            "telegram_wait",
            "send",
            "account_wait",
        }
        assert [row["stage"] for row in complete["pending"]] == ["queued"]
        assert ledger.posts == ["drill:1"]
        assert (await client.get("/admin/api/tasks/9223372036854775808/latency")).status == 400
        assert (await client.get("/admin/api/tasks/99999/latency")).status == 404


async def test_persisted_only_stages_and_bounded_oldest_first(drill):
    database, task_id, _ = drill
    ids = await enqueue(database, task_id, Ledger(), *range(1, 26))
    async with database.session() as session:
        first = await session.get(RelayBatch, ids[0])
        first.due_at = datetime.now(UTC) + timedelta(minutes=2)
    snap = await latency_payload(database, None, task_id)
    assert [r["first"] for r in snap["pending"]] == list(range(1, 21))
    first = snap["pending"][0]
    assert first["stage"] == "pacing" and 0 < first["due_in_seconds"] <= 120
    assert first["sample_seconds"] is None
    async with database.session() as session:
        (await session.get(RelayTask, task_id)).paused = True
    assert (await latency_payload(database, None, task_id))["pending"][0]["stage"] == "paused"
    async with database.session() as session:
        (await session.get(RelayBatch, ids[0])).status = BatchStatus.AMBIGUOUS
    assert (await latency_payload(database, None, task_id))["pending"][0]["stage"] == "ambiguous"


async def test_process_samples_buffer_is_bounded_and_clears_on_cancel(drill):
    database, task_id, _ = drill
    store = DeliveryTimings(capacity=1)
    with store.before_queue(task_id, 101, 103, "snapshot"):
        assert await latency_payload(database, store, task_id + 1) is None
        with store.before_queue(task_id, 201, 203, "album"):
            prep = (await latency_payload(database, store, task_id))["preparing"]
            assert [(p["first"], p["last"], p["stage"]) for p in prep] == [(101, 103, "snapshot")]
    assert not store.preparing
    with pytest.raises(asyncio.CancelledError), store.measure(task_id, 1, "processing"):
        with timed_stage("send"):
            raise asyncio.CancelledError
    assert not store.active and "send" in store.recent[(task_id, 1)].snapshot()
    with store.measure(task_id, 2, "image"):
        pass
    with store.measure(task_id, 2, "processing", resume=True):
        pass
    assert list(store.recent) == [(task_id, 2)]
    assert set(store.recent[(task_id, 2)].snapshot()) == {"image", "processing"}


async def test_album_and_snapshot_steps_are_instrumented_outside_queue(
    drill, tmp_path, monkeypatch
):
    from dataclasses import replace

    from test_live_only_boundary import register, supervisor_for

    from relay.domain import MediaRef, MessageBatch

    db, task_id, _ = drill
    async with db.session() as session:
        task = await session.get(RelayTask, task_id)
    message = replace(Ledger().source_message(45), grouped_id=77, media=MediaRef("telegram", 1))
    album_entered, album_release = asyncio.Event(), asyncio.Event()
    media_entered, media_release = asyncio.Event(), asyncio.Event()

    class Gateway:
        async def fetch_album(self, *_args):
            album_entered.set()
            await album_release.wait()
            return [message]

    async def freeze_media(_gateway, batch, *args, **kwargs):
        media_entered.set()
        await media_release.wait()
        return MessageBatch(task_id, task.source_chat_id, [replace(batch.messages[0], media=None)])

    monkeypatch.setattr("relay.supervisor.materialize_batch", freeze_media)
    supervisor = supervisor_for(db, Gateway(), tmp_path)
    register(supervisor, task)
    work = asyncio.create_task(supervisor.on_live_message(message))
    try:
        await asyncio.wait_for(album_entered.wait(), 2)
        snap = await latency_payload(db, supervisor.timings, task_id)
        assert [s["stage"] for s in snap["preparing"]] == ["album"]
        assert snap["pending"] == []
        album_release.set()
        await asyncio.wait_for(media_entered.wait(), 2)
        snap = await latency_payload(db, supervisor.timings, task_id)
        assert [s["stage"] for s in snap["preparing"]] == ["snapshot"]
        assert snap["recent_preparations"][0]["stage"] == "album"
    finally:
        album_release.set()
        media_release.set()
        await work
    snap = await latency_payload(db, supervisor.timings, task_id)
    assert not snap["preparing"]
    assert [s["stage"] for s in snap["recent_preparations"]] == ["snapshot", "album"]
    assert [(r["first"], r["stage"]) for r in snap["pending"]] == [(45, "queued")]
