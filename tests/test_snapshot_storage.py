from __future__ import annotations

import asyncio
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from relay.domain import MediaRef, MessageBatch, SourceMessage
from relay.maintenance import MaintenanceService
from relay.queueing import materialize_batch
from relay.snapshot_storage import (
    LEDGER_NAME,
    SnapshotDownloadStopped,
    SnapshotStorage,
    download_pool,
    inspect_usage,
    save_cache_bytes,
    save_snapshot_bytes,
    snapshot_storage,
)


def batch(task_id=1, message_id=1, size=8, *, media=True):
    return MessageBatch(
        task_id,
        -1001,
        [
            SourceMessage(
                -1001,
                message_id,
                datetime(2026, 10, 18, tzinfo=UTC),
                text="test",
                media=MediaRef("telegram", object(), "image/jpeg", size) if media else None,
            )
        ],
    )


class Gateway:
    def __init__(self, data=b"12345678", *, fail=False, block=False, partial=False):
        self.data = data
        self.fail = fail
        self.block = block
        self.partial = partial
        self.calls = []
        self.active = 0
        self.maximum = 0
        self.entered = asyncio.Event()
        self.two_entered = asyncio.Event()
        self.release = asyncio.Event()

    async def download_media_to(self, message, destination, max_bytes):
        self.calls.append((message.message_id, max_bytes))
        self.active += 1
        self.maximum = max(self.maximum, self.active)
        path = destination.with_name(destination.name + ".part") if self.partial else destination
        try:
            if self.partial:
                path.write_bytes(self.data[:2])
            self.entered.set()
            if self.active >= 2:
                self.two_entered.set()
            if self.block:
                await self.release.wait()
            if len(self.data) > max_bytes:
                raise ValueError("streaming cap reached")
            path.write_bytes(self.data)
            if self.fail:
                raise OSError("synthetic download failure")
            if self.partial:
                path.replace(destination)
            return len(self.data)
        finally:
            self.active -= 1


async def materialize(gateway, source, root, **kwargs):
    return await materialize_batch(
        gateway,
        source,
        root,
        max_media_bytes=kwargs.pop("max_media_bytes", 32),
        max_task_snapshot_bytes=kwargs.pop("max_task_snapshot_bytes", 100),
        max_total_snapshot_bytes=kwargs.pop("max_total_snapshot_bytes", 1000),
        min_free_disk_bytes=kwargs.pop("min_free_disk_bytes", 0),
        **kwargs,
    )


async def test_text_does_not_initialize_or_scan_snapshot_storage(tmp_path, monkeypatch):
    def unexpected(*args):
        raise AssertionError("text must not scan storage")

    monkeypatch.setattr(SnapshotStorage, "_scan", unexpected)
    root = tmp_path / "absent"
    for _ in range(2):
        result = await materialize(Gateway(), batch(media=False), root)
        assert result.messages[0].text == "test"
    assert not root.exists()
    assert inspect_usage(root)["state"] == "unknown"
    assert not root.exists()


async def test_first_rebuild_then_incremental_reuse_without_scans(tmp_path, monkeypatch):
    root = tmp_path / "snapshots"
    existing = root / "1" / "old"
    existing.mkdir(parents=True)
    for number in range(100):
        (existing / str(number)).write_bytes(b"x")
    cache = root / ".image-api" / "excluded.png"
    cache.parent.mkdir()
    cache.write_bytes(b"not part of task quotas")
    scans = 0
    original = SnapshotStorage._scan

    def scan(self):
        nonlocal scans
        scans += 1
        return original(self)

    monkeypatch.setattr(SnapshotStorage, "_scan", scan)
    gateway = Gateway()
    await materialize(gateway, batch(), root, max_task_snapshot_bytes=200)
    await materialize(gateway, batch(size=10000), root, max_task_snapshot_bytes=200)
    await materialize(gateway, batch(message_id=2), root, max_task_snapshot_bytes=200)
    assert scans == 1
    assert len(gateway.calls) == 2
    assert inspect_usage(root)["used_bytes"] == 116
    assert inspect_usage(root)["file_count"] == 102
    assert inspect_usage(root)["reserved_bytes"] == 0


async def test_existing_snapshot_survives_smaller_new_media_limit(tmp_path):
    frozen = await materialize(Gateway(), batch(), tmp_path)
    path = Path(frozen.messages[0].media.value)
    with pytest.raises(ValueError, match="MAX_MEDIA_BYTES"):
        await materialize(Gateway(), batch(), tmp_path, max_media_bytes=4)
    assert await asyncio.to_thread(path.read_bytes) == b"12345678"
    assert inspect_usage(tmp_path)["used_bytes"] == 8


async def test_cancelled_reuse_never_deletes_frozen_snapshot(tmp_path, monkeypatch):
    frozen = await materialize(Gateway(), batch(), tmp_path)
    path = Path(frozen.messages[0].media.value)
    store = snapshot_storage(tmp_path)
    original = store.reserve
    entered = threading.Event()
    release = threading.Event()

    def delayed(*args):
        reservation = original(*args)
        entered.set()
        assert release.wait(5)
        return reservation

    monkeypatch.setattr(store, "reserve", delayed)
    operation = asyncio.create_task(materialize(Gateway(), batch(), tmp_path))
    await asyncio.wait_for(asyncio.to_thread(entered.wait), 2)
    operation.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await operation
    assert await asyncio.to_thread(path.read_bytes) == b"12345678"
    assert inspect_usage(tmp_path)["reserved_bytes"] == 0


async def test_global_pre_reservation_blocks_second_binding(tmp_path):
    gateway = Gateway(block=True)
    first = asyncio.create_task(materialize(gateway, batch(), tmp_path, max_total_snapshot_bytes=8))
    await gateway.entered.wait()
    assert inspect_usage(tmp_path)["reserved_bytes"] == 8
    with pytest.raises(ValueError, match="MAX_TOTAL_SNAPSHOT_BYTES"):
        await materialize(gateway, batch(task_id=2), tmp_path, max_total_snapshot_bytes=8)
    gateway.release.set()
    await first
    assert gateway.calls == [(1, 8)]
    assert inspect_usage(tmp_path)["used_bytes"] == 8
    assert inspect_usage(tmp_path)["reserved_bytes"] == 0


async def test_unknown_size_reserves_only_available_task_space(tmp_path):
    gateway = Gateway(data=b"123456")
    with pytest.raises(ValueError, match="streaming cap"):
        await materialize(gateway, batch(size=None), tmp_path, max_task_snapshot_bytes=5)
    assert gateway.calls == [(1, 5)]
    assert inspect_usage(tmp_path)["used_bytes"] == 0
    assert inspect_usage(tmp_path)["reserved_bytes"] == 0
    assert not list((tmp_path / "1").rglob("*.jpg"))


async def test_unknown_size_without_streaming_never_reads_unbounded_bytes(tmp_path):
    class MemoryGateway:
        called = False

        async def read_media_bytes(self, message):
            self.called = True
            return b"unsafe"

    gateway = MemoryGateway()
    with pytest.raises(ValueError, match="streaming downloader"):
        await materialize(gateway, batch(size=None), tmp_path)
    assert gateway.called is False
    assert inspect_usage(tmp_path)["reserved_bytes"] == 0


async def test_concurrent_download_slots_and_waiting_stop_are_shared(tmp_path):
    gateway = Gateway(block=True)
    first = asyncio.create_task(materialize(gateway, batch(task_id=1), tmp_path))
    second = asyncio.create_task(materialize(gateway, batch(task_id=2), tmp_path))
    await gateway.two_entered.wait()
    stop = asyncio.Event()
    third = asyncio.create_task(materialize(gateway, batch(task_id=3), tmp_path, stop_event=stop))
    await asyncio.sleep(0.03)
    stop.set()
    with pytest.raises(SnapshotDownloadStopped):
        await third
    assert gateway.maximum == 2
    assert inspect_usage(tmp_path)["reserved_bytes"] == 16
    gateway.release.set()
    await asyncio.gather(first, second)
    assert inspect_usage(tmp_path)["used_bytes"] == 16
    assert inspect_usage(tmp_path)["reserved_bytes"] == 0


@pytest.mark.parametrize("explicit_stop", [False, True])
async def test_cancellation_cleans_partial_and_releases_slot_and_bytes(tmp_path, explicit_stop):
    gateway = Gateway(block=True, partial=True)
    stop = asyncio.Event()
    operation = asyncio.create_task(
        materialize(gateway, batch(size=None), tmp_path, stop_event=stop)
    )
    await gateway.entered.wait()
    assert inspect_usage(tmp_path)["reserved_bytes"] == 32
    if explicit_stop:
        stop.set()
    else:
        operation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await operation
    assert inspect_usage(tmp_path)["used_bytes"] == 0
    assert inspect_usage(tmp_path)["reserved_bytes"] == 0
    assert not list((tmp_path / "1").rglob("*.part"))
    await asyncio.wait_for(materialize(Gateway(), batch(), tmp_path), 2)
    assert inspect_usage(tmp_path)["used_bytes"] == 8


async def test_repeated_cancellation_waits_for_download_slot_release(tmp_path):
    gateway = Gateway(block=True)
    operation = asyncio.create_task(materialize(gateway, batch(), tmp_path))
    await gateway.entered.wait()
    pool = download_pool(tmp_path.resolve())
    async with pool.condition:
        gateway.release.set()
        for _ in range(100):
            if inspect_usage(tmp_path)["used_bytes"] == 8:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.03)
        operation.cancel()
        await asyncio.sleep(0.01)
        operation.cancel()
        await asyncio.sleep(0.01)
        assert not operation.done()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(operation, 2)
    assert pool.active == 0
    assert inspect_usage(tmp_path)["reserved_bytes"] == 0
    await asyncio.wait_for(materialize(Gateway(), batch(message_id=2), tmp_path), 2)


async def test_stop_does_not_hide_cleanup_failure(tmp_path, monkeypatch):
    gateway = Gateway(block=True, partial=True)
    stop = asyncio.Event()
    operation = asyncio.create_task(materialize(gateway, batch(), tmp_path, stop_event=stop))
    await gateway.entered.wait()
    original = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.name == "1.jpg.part":
            raise PermissionError("synthetic failed stop cleanup")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    stop.set()
    with pytest.raises(PermissionError, match="failed stop cleanup"):
        await operation
    assert inspect_usage(tmp_path)["used_bytes"] == 2
    assert inspect_usage(tmp_path)["reserved_bytes"] == 0


async def test_download_failure_after_final_write_cleans_owned_file(tmp_path):
    with pytest.raises(OSError, match="synthetic download failure"):
        await materialize(Gateway(fail=True), batch(), tmp_path)
    assert inspect_usage(tmp_path)["used_bytes"] == 0
    assert inspect_usage(tmp_path)["file_count"] == 0
    assert inspect_usage(tmp_path)["reserved_bytes"] == 0


async def test_failed_cleanup_keeps_actual_residual_bytes_charged(tmp_path, monkeypatch):
    original = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.name == "1.jpg" and self.exists():
            raise PermissionError("synthetic file busy")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(PermissionError, match="file busy"):
        await materialize(Gateway(fail=True), batch(), tmp_path, max_task_snapshot_bytes=8)
    assert inspect_usage(tmp_path)["used_bytes"] == 8
    assert inspect_usage(tmp_path)["reserved_bytes"] == 0
    with pytest.raises(ValueError, match="MAX_TASK_SNAPSHOT_BYTES"):
        await materialize(Gateway(), batch(message_id=2), tmp_path, max_task_snapshot_bytes=8)


def test_restart_rebuild_charges_orphan_partial_and_clears_stale_reservation(tmp_path):
    store = SnapshotStorage(tmp_path)
    path = tmp_path / "1" / "message-1" / "1.jpg"
    store.reserve(path, None, 32, 100, 1000, 0)
    path.with_name(path.name + ".part").write_bytes(b"orphan")
    assert inspect_usage(tmp_path)["reserved_bytes"] == 32
    restarted = SnapshotStorage(tmp_path)
    restarted.rebuild()
    assert inspect_usage(tmp_path)["used_bytes"] == 6
    assert inspect_usage(tmp_path)["file_count"] == 1
    assert inspect_usage(tmp_path)["reserved_bytes"] == 0
    reservation = restarted.reserve(path, 8, 32, 8, 1000, 0)
    assert reservation.size == 8
    assert not path.with_name(path.name + ".part").exists()
    restarted.settle(path, True)
    assert inspect_usage(tmp_path)["used_bytes"] == 0


def test_explicit_rebuild_rejects_live_reservations(tmp_path):
    store = SnapshotStorage(tmp_path)
    path = tmp_path / "1" / "message-1" / "1.jpg"
    store.reserve(path, 8, 32, 100, 1000, 0)
    with pytest.raises(RuntimeError, match="active reservations"):
        store.rebuild()
    assert inspect_usage(tmp_path)["reserved_bytes"] == 8
    store.settle(path, True)


async def test_corrupt_ledger_rebuilds_without_losing_existing_usage(tmp_path):
    existing = tmp_path / "1" / "old.bin"
    existing.parent.mkdir()
    existing.write_bytes(b"existing")
    (tmp_path / LEDGER_NAME).write_bytes(b"invalid sqlite file")
    assert inspect_usage(tmp_path)["state"] == "unavailable"
    await materialize(Gateway(), batch(), tmp_path)
    assert inspect_usage(tmp_path)["used_bytes"] == 16
    assert list(tmp_path.glob(f"{LEDGER_NAME}.corrupt-*"))


async def test_successful_maintenance_purge_updates_ledger_once(tmp_path):
    result = await materialize(Gateway(), batch(), tmp_path)
    path = result.messages[0].media.value
    rows = [(1, [{"media": {"kind": "snapshot", "path": path}}])]
    assert await asyncio.to_thread(MaintenanceService._purge_snapshot_files, rows, tmp_path) == 1
    assert inspect_usage(tmp_path)["used_bytes"] == 0
    assert inspect_usage(tmp_path)["file_count"] == 0
    assert await asyncio.to_thread(MaintenanceService._purge_snapshot_files, rows, tmp_path) == 0


async def test_failed_maintenance_delete_does_not_release_capacity(tmp_path, monkeypatch):
    result = await materialize(Gateway(), batch(), tmp_path)
    path = result.messages[0].media.value
    original = Path.unlink

    def unlink(self, *args, **kwargs):
        if str(self) == path:
            raise PermissionError("synthetic file busy")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    rows = [(1, [{"media": {"kind": "snapshot", "path": path}}])]
    with pytest.raises(PermissionError):
        await asyncio.to_thread(MaintenanceService._purge_snapshot_files, rows, tmp_path)
    assert inspect_usage(tmp_path)["used_bytes"] == 8


async def test_disk_headroom_reservation_is_shared_between_cache_and_media(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "relay.snapshot_storage.shutil.disk_usage", lambda _: SimpleNamespace(free=16)
    )
    store = snapshot_storage(tmp_path)
    cache = tmp_path / ".image-api" / "pending.png"
    assert await asyncio.to_thread(store.reserve_cache, cache, 9, 0)
    with pytest.raises(OSError, match="disk space"):
        await materialize(Gateway(), batch(), tmp_path)
    assert inspect_usage(tmp_path)["reserved_bytes"] == 0
    assert inspect_usage(tmp_path)["disk_reserved_bytes"] == 9
    await asyncio.to_thread(store.settle_cache, cache, True)
    await materialize(Gateway(), batch(), tmp_path)


async def test_derived_snapshot_is_immutable_and_cache_not_in_task_quota(tmp_path):
    derived = tmp_path / "1" / "image-edits" / "immutable.png"
    kwargs = dict(max_task_snapshot_bytes=8, max_total_snapshot_bytes=8, min_free_disk_bytes=0)
    assert await save_snapshot_bytes(tmp_path, 1, derived, b"12345678", **kwargs) == 8
    assert await save_snapshot_bytes(tmp_path, 1, derived, b"changed", **kwargs) == 8
    assert derived.read_bytes() == b"12345678"
    assert inspect_usage(tmp_path)["used_bytes"] == 8
    cache = tmp_path / ".image-api" / "cache.json"
    await save_cache_bytes(tmp_path, cache, b'{"test": true}', min_free_disk_bytes=0)
    assert inspect_usage(tmp_path)["used_bytes"] == 8
    assert inspect_usage(tmp_path)["reserved_bytes"] == 0
    assert inspect_usage(tmp_path)["disk_reserved_bytes"] == 0
    with pytest.raises(ValueError, match="does not match"):
        await save_snapshot_bytes(tmp_path, 2, derived, b"bad", **kwargs)


async def test_symlink_escape_does_not_read_write_or_delete_outside(tmp_path):
    root = tmp_path / "snapshots"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    protected = outside / "1.jpg"
    protected.write_bytes(b"protected")
    try:
        (root / "1").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable on this host")
    with pytest.raises(ValueError, match="symbolic link|escapes"):
        await materialize(Gateway(), batch(), root)
    assert protected.read_bytes() == b"protected"


def test_read_only_inspection_does_not_write_ledger(tmp_path):
    store = SnapshotStorage(tmp_path)
    store.rebuild()
    path = tmp_path / LEDGER_NAME
    before = path.stat().st_mtime_ns
    assert inspect_usage(tmp_path)["used_bytes"] == 0
    assert path.stat().st_mtime_ns == before
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM files").fetchone()[0] == 0
